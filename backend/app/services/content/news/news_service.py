import json
import logging
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

from app.core.llm import groq_client02
from app.models.article import Article
from app.models.summary import Summary
from app.prompts.news import TODAY_BRIEF_PROMPT
from app.utils.category_validator import ALLOWED_CATEGORIES
from app.utils.dedup import normalize_title
from fastapi import HTTPException
from groq import RateLimitError
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

BRIEF_MODEL = "openai/gpt-oss-120b"
# Groq budgets tokens per model, so this one usually still has room when the
# main model is rate limited.
BRIEF_FALLBACK_MODEL = "openai/gpt-oss-20b"

# The site counts as stale when no new story has been saved for this long.
STALE_AFTER = timedelta(hours=12)


def clean_title(title: str) -> str:
    if " - " in title:
        return title.rsplit(" - ", 1)[0]
    return title


def _dedupe_by_title(rows: list[dict], limit: int) -> list[dict]:
    """Drop rows whose (normalized) title repeats one already kept.

    ``rows`` must already be sorted by priority (popularity / recency) so
    the first occurrence of a story - i.e. the one worth showing - wins.
    Different sources covering the same story under the same or a near-
    identical headline is exactly the case this exists to catch; ingestion
    only dedupes within a single source, so it lets that case through.
    """
    seen: set[str] = set()
    deduped: list[dict] = []
    for row in rows:
        key = normalize_title(row["title"])
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        deduped.append(row)
        if len(deduped) >= limit:
            break
    return deduped


class NewsService:
    def __init__(self, db: AsyncSession):
        self.db = db

    def get_domain(self, url: str) -> str:
        parsed = urlparse(url)
        return f"{parsed.scheme}://{parsed.netloc}"

    async def get_top_stories(self):
        now = datetime.now(UTC)
        try:
            # Anchor the window to the newest story rather than to now, so an
            # ingestion outage shows the latest day we have (each story keeps
            # its real date) instead of an empty page.
            newest = await self.db.scalar(
                select(func.max(Article.published_at)).where(
                    Article.summary.is_not(None),
                    Article.published_at <= now,
                    Article.image_url.is_not(None),
                    Article.image_url != "",
                )
            )
            if newest is None:
                return []

            result = await self.db.execute(
                select(
                    Article.id,
                    Article.title,
                    Article.summary,
                    Article.url,
                    Article.author,
                    Article.published_at,
                    Article.source_name,
                    Article.image_url,
                    Article.why_it_matters,
                    Article.category,
                    Article.popularity_score,
                )
                .where(
                    Article.summary.is_not(None),
                    Article.published_at >= newest - timedelta(hours=24),
                    Article.published_at <= now,
                    Article.image_url.is_not(None),
                    Article.image_url != "",
                )
                .order_by(
                    Article.popularity_score.desc(),
                    Article.published_at.desc(),
                )
                # Fetch extra candidates so deduping same-story rows below
                # still leaves a full page of 10 distinct stories.
                .limit(40)
            )

            # Use fetchall() for better performance
            rows = result.fetchall()

            candidates = [
                {
                    "id": id,
                    "title": title,
                    "summary": summary,
                    "url": url,
                    "author": author,
                    "domain": self.get_domain(url),
                    "published_at": published_at,
                    "source_name": source_name,
                    "image_url": image_url,
                    "why_it_matters": why_it_matters,
                    "category": category,
                    "popularity_score": popularity_score,
                }
                for id, title, summary, url, author, published_at, source_name, image_url, why_it_matters, category, popularity_score in rows
            ]
            return _dedupe_by_title(candidates, 10)
        except Exception as e:
            logger.error(f"Error in get_latest_news:{e}")
            raise HTTPException(
                status_code=500, detail="Failed to retrieve news"
            ) from e

    async def get_freshness(self) -> dict:
        """How long ago the newest story was saved. Uses ``created_at`` (when
        we stored it), not ``published_at``, which lags by the feed's delay."""
        latest = await self.db.scalar(select(func.max(Article.created_at)))
        age = datetime.now(UTC) - latest if latest else None
        return {
            "status": "ok" if age is not None and age <= STALE_AFTER else "stale",
            "latest_story_saved_at": latest,
            "hours_since_last_story": (
                round(age.total_seconds() / 3600, 1) if age is not None else None
            ),
            "alert_after_hours": STALE_AFTER.total_seconds() / 3600,
        }

    async def get_today_summary(self):
        # Try to get recent summary from last 24 hours
        today = datetime.now(UTC) - timedelta(hours=24)
        result = await self.db.execute(
            select(Summary)
            .where(Summary.updated_at >= today)
            .order_by(Summary.updated_at.desc())
            .limit(1)
        )
        summary = result.scalar_one_or_none()

        # If no recent summary, fall back to the most recent one regardless of age
        if summary is None:
            result = await self.db.execute(
                select(Summary).order_by(Summary.updated_at.desc()).limit(1)
            )
            summary = result.scalar_one_or_none()

        if summary is None:
            return {"message": "No summary found"}

        # Check if summary is outdated (older than 24 hours)
        is_outdated = summary.updated_at < today

        # Parse JSON fields only once
        return {
            "id": summary.id,
            "headline": summary.headline,
            "theme": summary.theme,
            "summary": json.loads(summary.summary_json),
            "key_takeaways": json.loads(summary.key_takeaways_json),
            "categories": json.loads(summary.categories_json),
            "created_at": summary.created_at,
            "updated_at": summary.updated_at,
            "is_outdated": is_outdated,
        }

    async def get_categories(self):
        try:
            result = await self.db.execute(
                select(Article.category)
                .group_by(Article.category)
                .having(func.count(Article.id) >= 3)
                .order_by(Article.category)
            )
            return [row[0] for row in result.all() if row[0]]
        except Exception as e:
            logger.exception("Error retrieving categories")
            raise HTTPException(
                status_code=500, detail="Failed to retrieve categories"
            ) from e

    async def get_news_by_category(self, category: str):
        # Validate category against allowed categories
        if category not in ALLOWED_CATEGORIES:
            logger.warning("Invalid category requested: %s", category)
            raise HTTPException(
                status_code=400,
                detail=f"Invalid category '{category}'. Must be one of: {', '.join(sorted(ALLOWED_CATEGORIES))}",
            )

        try:
            result = await self.db.execute(
                select(
                    Article.id,
                    Article.title,
                    Article.summary,
                    Article.url,
                    Article.author,
                    Article.published_at,
                    Article.source_name,
                    Article.source_url,
                    Article.image_url,
                    Article.why_it_matters,
                    Article.category,
                    Article.popularity_score,
                )
                .where(
                    Article.category == category,
                    Article.image_url.is_not(None),
                    Article.image_url != "",
                )
                .order_by(Article.published_at.desc())
                # Fetch extra candidates so deduping same-story rows below
                # still leaves a full page of 10 distinct stories.
                .limit(40)
            )

        except Exception as e:
            logger.exception("Error retrieving news for category: %s", category)
            raise HTTPException(
                status_code=500,
                detail="Failed to retrieve news category",
            ) from e

        # Select only the columns the clients render instead of the full ORM
        # row (which serializes the 384-dim embedding and full article body).
        candidates = [
            {
                "id": row.id,
                "title": row.title,
                "summary": row.summary,
                "url": row.url,
                "author": row.author,
                "domain": self.get_domain(row.url),
                "published_at": row.published_at,
                "source_name": row.source_name,
                "source_url": row.source_url,
                "image_url": row.image_url,
                "why_it_matters": row.why_it_matters,
                "category": row.category,
                "popularity_score": row.popularity_score,
            }
            for row in result.all()
        ]
        return _dedupe_by_title(candidates, 10)

    async def _write_brief(self, articles: list[dict]) -> dict:
        """Ask the LLM for the brief, trying a second time if it fails."""
        try:
            return await self._request_brief(BRIEF_MODEL, articles)
        except Exception as e:
            logger.warning("Brief attempt failed, trying once more: %s", e)
            rate_limited = isinstance(e, RateLimitError)

        return await self._request_brief(
            BRIEF_FALLBACK_MODEL if rate_limited else BRIEF_MODEL, articles
        )

    async def _request_brief(self, model: str, articles: list[dict]) -> dict:
        response = await groq_client02.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": TODAY_BRIEF_PROMPT},
                {"role": "user", "content": json.dumps(articles, default=str)},
            ],
            # Hidden reasoning is billed to max_tokens. At the default effort
            # it used most of it up and cut the JSON off halfway.
            reasoning_effort="low",
            response_format={"type": "json_object"},
            max_tokens=4000,
        )
        brief = json.loads(response.choices[0].message.content)

        required = {"headline", "theme", "summary", "key_takeaways", "categories"}
        if required - brief.keys() or not brief["summary"]:
            raise ValueError("Brief is incomplete")
        return brief

    async def generate_and_save_today_summary(self):
        # 1. Fetch latest articles from DB
        today = datetime.now(UTC) - timedelta(hours=24)
        result = await self.db.execute(
            select(
                Article.title,
                Article.summary,
                Article.why_it_matters,
                Article.category,
                Article.published_at,
                Article.source_name,
                Article.url,
            )
            .where(
                Article.summary.is_not(None),
                Article.published_at >= today,
                Article.image_url.is_not(None),
                Article.image_url != "",
                text("feed_types @> ARRAY['top_headlines']::varchar[]"),
            )
            .order_by(Article.popularity_score.desc(), Article.published_at.desc())
            .limit(10)
        )
        input = [
            {
                "title": title,
                "summary": summary,
                "why_it_matters": why_it_matters,
                "category": category,
                "published_at": published_at,
                "source_name": source_name,
                "url": url,
            }
            for title, summary, why_it_matters, category, published_at, source_name, url in result.all()
        ]

        # With nothing to summarize the model would have to make news up.
        if not input:
            raise ValueError("No recent top headlines to build a brief from")

        # 2. Generate summary using LLM
        result = await self._write_brief(input)

        # 3. Insert/update Summary table
        # Only update if there's a recent summary (last 24 hours), otherwise create new
        today = datetime.now(UTC) - timedelta(hours=24)
        existing_summary = await self.db.scalar(
            select(Summary)
            .where(Summary.updated_at >= today)
            .order_by(Summary.updated_at.desc())
            .limit(1)
        )

        if existing_summary:
            existing_summary.headline = result["headline"]
            existing_summary.theme = result["theme"]
            existing_summary.summary_json = json.dumps(result["summary"])
            existing_summary.key_takeaways_json = json.dumps(result["key_takeaways"])
            existing_summary.categories_json = json.dumps(result["categories"])
        else:
            existing_summary = Summary(
                headline=result["headline"],
                theme=result["theme"],
                summary_json=json.dumps(result["summary"]),
                key_takeaways_json=json.dumps(result["key_takeaways"]),
                categories_json=json.dumps(result["categories"]),
            )
            self.db.add(existing_summary)

        await self.db.commit()
        await self.db.refresh(existing_summary)
        return existing_summary
