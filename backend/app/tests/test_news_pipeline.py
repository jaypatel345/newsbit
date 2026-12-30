"""The news pipeline must degrade honestly: alert when it stops, keep partial
results, and never report success for a run that saved nothing."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import app.scheduler as scheduler_module
import httpx
import pytest
from app.core.config import settings
from app.db.database import get_db
from app.main import app
from app.services.content.news import news_service
from app.services.content.news.news_processor import NewsProcessor
from app.services.content.news.news_service import NewsService
from app.services.infrastructure.ai import embedding_processor
from app.services.infrastructure.external import gnews_service
from app.services.infrastructure.external.gnews_service import GNewsService
from fastapi import HTTPException
from fastapi.testclient import TestClient
from groq import RateLimitError

FRESHNESS = "/api/v1/news/freshness"
BRIEF = {
    "headline": "h",
    "theme": "t",
    "summary": [{"text": "s"}],
    "key_takeaways": ["k"],
    "categories": ["World"],
}


def rate_limit(message="tokens per minute (TPM)"):
    response = httpx.Response(429, request=httpx.Request("POST", "https://x.test"))
    return RateLimitError(message, response=response, body=None)


@pytest.fixture
def client_with_latest():
    """A client whose database last saved a story at the given time."""

    def build(latest):
        db = SimpleNamespace(scalar=AsyncMock(return_value=latest))
        app.dependency_overrides[get_db] = lambda: db
        return TestClient(app)  # not entered, so the scheduler never starts

    yield build
    app.dependency_overrides.clear()


class TestFreshnessAlert:
    @pytest.mark.parametrize("method", ["GET", "HEAD"])
    def test_healthy_while_stories_arrive(self, client_with_latest, method):
        client = client_with_latest(datetime.now(UTC) - timedelta(hours=11))
        assert client.request(method, FRESHNESS).status_code == 200

    @pytest.mark.parametrize("method", ["GET", "HEAD"])
    def test_alert_fires_after_12_hours(self, client_with_latest, method):
        client = client_with_latest(datetime.now(UTC) - timedelta(hours=12, minutes=1))
        assert client.request(method, FRESHNESS).status_code == 503

    def test_alert_fires_when_there_are_no_stories(self, client_with_latest):
        response = client_with_latest(None).get(FRESHNESS)
        assert response.status_code == 503
        assert response.json()["status"] == "stale"


class TestProtectedEndpoints:
    PATHS = [
        "/api/v1/admin/news/fetch",
        "/api/v1/admin/news/fetch/World",
        "/api/v1/news/rank",
        "/api/v1/news/run-job",
    ]

    @pytest.mark.parametrize("path", PATHS)
    def test_rejects_missing_or_wrong_secret(
        self, client_with_latest, monkeypatch, path
    ):
        monkeypatch.setattr(settings, "SCHEDULER_SECRET", "test-value")
        client = client_with_latest(None)
        assert client.post(path).status_code == 401
        headers = {"Authorization": "Bearer wrong"}
        assert client.post(path, headers=headers).status_code == 401

    @pytest.mark.parametrize("path", PATHS)
    def test_public_default_secret_is_refused(
        self, client_with_latest, monkeypatch, path
    ):
        default = "default_secret_change_in_production"
        monkeypatch.setattr(settings, "SCHEDULER_SECRET", default)
        headers = {"Authorization": f"Bearer {default}"}
        response = client_with_latest(None).post(path, headers=headers)
        assert response.status_code == 503

    def test_accepts_the_right_secret(self, client_with_latest, monkeypatch):
        monkeypatch.setattr(settings, "SCHEDULER_SECRET", "test-value")
        job = AsyncMock()
        monkeypatch.setattr("app.api.v1.news.run_news_fetch_job", job)
        headers = {"Authorization": "Bearer test-value"}
        response = client_with_latest(None).post(self.PATHS[-1], headers=headers)
        assert response.status_code == 200
        job.assert_awaited_once()


class FakeSession:
    def __init__(self):
        self.rollback = AsyncMock()
        self.scalar = AsyncMock()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


@pytest.fixture
def job(monkeypatch):
    """The scheduler job with every collaborator faked out."""
    session = FakeSession()
    feeds = SimpleNamespace(
        sync_top_headlines=AsyncMock(return_value=["story"]),
        sync_category=AsyncMock(return_value=["story"]),
    )
    brief = AsyncMock()
    embed = AsyncMock()
    monkeypatch.setattr(settings, "GOOGLE_TTS_API_KEY", "")
    for name, value in {
        "AsyncSessionLocal": lambda: session,
        "GNewsService": lambda _: feeds,
        "RankingService": lambda _: SimpleNamespace(rank_articles=AsyncMock()),
        "NewsService": lambda _: SimpleNamespace(
            generate_and_save_today_summary=brief
        ),
        "EmbeddingProcessor": lambda _: SimpleNamespace(embedding_job=embed),
    }.items():
        monkeypatch.setattr(scheduler_module, name, value)
    return SimpleNamespace(session=session, feeds=feeds, brief=brief, embed=embed)


class TestJob:
    def test_one_failed_feed_does_not_stop_the_run(self, job):
        async def sync_category(category, max_new):
            if category == "health":
                raise HTTPException(429)
            return ["story"]

        job.feeds.sync_category = AsyncMock(side_effect=sync_category)
        asyncio.run(scheduler_module.run_news_fetch_job())
        assert job.feeds.sync_category.await_count == 7
        job.brief.assert_awaited_once()
        job.embed.assert_awaited_once()

    def test_four_daily_runs_fit_the_request_budget(self, job):
        asyncio.run(scheduler_module.run_news_fetch_job())
        stories = job.feeds.sync_top_headlines.await_args.kwargs["max_new"] + sum(
            call.kwargs["max_new"] for call in job.feeds.sync_category.await_args_list
        )
        assert stories * 2 * 4 <= 80

    def test_run_fails_when_nothing_was_saved(self, job):
        job.feeds.sync_top_headlines.return_value = []
        job.feeds.sync_category.return_value = []
        with pytest.raises(scheduler_module.NewsJobError, match="no new stories"):
            asyncio.run(scheduler_module.run_news_fetch_job())

    def test_run_fails_after_finishing_when_the_brief_failed(self, job):
        job.brief.side_effect = ValueError("boom")
        with pytest.raises(scheduler_module.NewsJobError, match="brief"):
            asyncio.run(scheduler_module.run_news_fetch_job())
        job.embed.assert_awaited_once()

    @pytest.mark.parametrize(("hours", "runs"), [(1, 0), (4, 1)])
    def test_backup_only_runs_when_stories_are_old(self, job, monkeypatch, hours, runs):
        job.session.scalar.return_value = datetime.now(UTC) - timedelta(hours=hours)
        main_job = AsyncMock()
        monkeypatch.setattr(scheduler_module, "run_news_fetch_job", main_job)
        asyncio.run(scheduler_module.run_backup_news_fetch_job())
        assert main_job.await_count == runs


class TestBrief:
    def write(self, monkeypatch, *replies):
        create = AsyncMock(
            side_effect=[
                r
                if isinstance(r, Exception)
                else SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content=r))]
                )
                for r in replies
            ]
        )
        fake = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )
        monkeypatch.setattr(news_service, "groq_client02", fake)
        return create, NewsService(None)._write_brief([{"title": "x"}])

    def test_retries_after_a_cut_off_reply(self, monkeypatch):
        create, call = self.write(monkeypatch, '{"headline": "cut', json.dumps(BRIEF))
        assert asyncio.run(call) == BRIEF
        assert create.await_count == 2

    def test_rate_limit_switches_model(self, monkeypatch):
        create, call = self.write(monkeypatch, rate_limit(), json.dumps(BRIEF))
        assert asyncio.run(call) == BRIEF
        assert create.await_args.kwargs["model"] == news_service.BRIEF_FALLBACK_MODEL

    def test_incomplete_twice_is_an_error(self, monkeypatch):
        _, call = self.write(monkeypatch, "{}", "{}")
        with pytest.raises(ValueError, match="incomplete"):
            asyncio.run(call)

    def test_never_writes_a_brief_from_no_stories(self, monkeypatch):
        create, call = self.write(monkeypatch)
        call.close()
        db = SimpleNamespace(
            execute=AsyncMock(return_value=MagicMock(all=list))
        )
        with pytest.raises(ValueError, match="No recent"):
            asyncio.run(NewsService(db).generate_and_save_today_summary())
        create.assert_not_awaited()


def raw_articles(count):
    return [
        {
            "url": f"https://example.com/{i}",
            "title": f"Story {i}",
            "image": "https://example.com/i.jpg",
            "publishedAt": "2026-12-30T00:00:00Z",
            "source": {"name": "Example"},
            "feed_types": "top_headlines",
        }
        for i in range(count)
    ]


class TestTokenBudget:
    def processor(self, monkeypatch, error=None):
        monkeypatch.setattr(
            NewsProcessor, "_find_existing_article", AsyncMock(return_value=None)
        )
        db = MagicMock(commit=AsyncMock(), flush=AsyncMock(), refresh=AsyncMock())
        db.begin_nested.return_value = FakeSession()
        processor = NewsProcessor(db)
        processor.llm_service = SimpleNamespace(
            generate_summary=AsyncMock(
                side_effect=error, return_value={"category": "World"}
            )
        )
        processor.entity_service = SimpleNamespace(
            extract_entities=AsyncMock(), save_entities=AsyncMock()
        )
        return processor

    def test_stops_at_the_cap(self, monkeypatch):
        processor = self.processor(monkeypatch)
        saved = asyncio.run(processor.process_articles(raw_articles(5), max_new=2))
        assert len(saved) == 2
        assert processor.llm_service.generate_summary.await_count == 2

    @pytest.mark.parametrize("limit", ["tokens per day (TPD)", "requests per day (RPD)"])
    def test_stops_when_the_daily_budget_is_spent(self, monkeypatch, limit):
        processor = self.processor(monkeypatch, rate_limit(limit))
        assert asyncio.run(processor.process_articles(raw_articles(5))) == []
        assert processor.llm_service.generate_summary.await_count == 1

    def test_other_failures_only_skip_that_story(self, monkeypatch):
        processor = self.processor(monkeypatch, ValueError("bad json"))
        assert asyncio.run(processor.process_articles(raw_articles(3))) == []
        assert processor.llm_service.generate_summary.await_count == 3


def test_gnews_error_does_not_leak_the_api_key(monkeypatch, caplog):
    monkeypatch.setattr(gnews_service, "REQUEST_SPACING_SECONDS", 0)
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda _: httpx.Response(403))
    monkeypatch.setattr(
        gnews_service,
        "AsyncClient",
        lambda **_: real_client(transport=transport),
    )
    service = GNewsService(None)
    service.base_url, service.api_key = "https://gnews.test", "key-under-test"
    with pytest.raises(HTTPException) as error:
        asyncio.run(service.fetch_top_headlines())
    assert error.value.status_code == 403
    assert "key-under-test" not in str(error.value.detail)
    assert error.value.__suppress_context__
    ours = [r.getMessage() for r in caplog.records if r.name.startswith("app")]
    assert "key-under-test" not in "".join(ours)


def test_embedding_job_ends_when_an_article_has_no_text(monkeypatch):
    monkeypatch.setattr(embedding_processor, "EmbeddingService", MagicMock())
    monkeypatch.setattr(embedding_processor.asyncio, "sleep", AsyncMock())
    incomplete = SimpleNamespace(id=7, title="t", summary="s", content=None)

    async def execute(statement):
        last_id = statement.compile().params["id_1"]
        rows = [incomplete] if last_id < incomplete.id else []
        return MagicMock(scalars=lambda: MagicMock(all=lambda: rows))

    db = SimpleNamespace(execute=execute, commit=AsyncMock())
    processor = embedding_processor.EmbeddingProcessor(db)
    asyncio.run(asyncio.wait_for(processor.embedding_job(), timeout=5))
