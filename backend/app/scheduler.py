import logging
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from app.core.config import settings
from app.db.database import AsyncSessionLocal
from app.models.article import Article
from app.services.content.news.news_service import NewsService
from app.services.content.news.ranking_service import RankingService
from app.services.content.news.summary_audio_service import SummaryAudioService
from app.services.infrastructure.ai.embedding_processor import EmbeddingProcessor
from app.services.infrastructure.external.gnews_service import GNewsService
from app.utils.category_validator import ALLOWED_CATEGORIES
from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import func, select

logger = logging.getLogger(__name__)

scheduler = AsyncIOScheduler(timezone=ZoneInfo("Asia/Kolkata"))

# How many new stories each run may send to the LLM. Groq's free tier allows
# 100 requests a day (and 200,000 tokens), and a story takes two requests. With
# seven categories this is 10 stories a run, so 80 requests over four runs,
# which leaves some for chat. Raise these if the Groq plan changes.
MAX_NEW_TOP_HEADLINES = 3
MAX_NEW_PER_CATEGORY = 1

# The in-process job is only a backup for the GitHub Actions one, so it stands
# down when stories were saved this recently.
BACKUP_SKIP_WINDOW = timedelta(hours=3)


class NewsJobError(Exception):
    """The job finished but didn't produce what the site needs."""


async def run_news_fetch_job():
    logger.info("Scheduler fired")

    # Use lowercase versions of allowed categories for GNews API
    # Exclude categories GNews doesn't support, and Nation, which the site
    # doesn't show and so isn't worth spending the request budget on
    categories = [
        cat.lower()
        for cat in sorted(ALLOWED_CATEGORIES)
        if cat not in ["Other", "AI", "Education", "Space", "Politics", "Nation"]
    ]

    async with AsyncSessionLocal() as session:
        # 1. Fetch news
        logger.info("Scheduler started fetching news...")

        gnews_service = GNewsService(session)

        logger.info("Fetching top headlines...")
        saved = 0
        problems = []

        async def sync(name, fetch):
            # One feed failing must not cost us the others.
            nonlocal saved
            try:
                saved += len(await fetch)
            except Exception:
                logger.exception("Failed to sync %s", name)
                await session.rollback()

        await sync(
            "top headlines",
            gnews_service.sync_top_headlines(max_new=MAX_NEW_TOP_HEADLINES),
        )

        logger.info("Fetching category news...")
        for category in categories:
            await sync(
                category,
                gnews_service.sync_category(category, max_new=MAX_NEW_PER_CATEGORY),
            )

        logger.info("Saved %d new stories", saved)
        if saved == 0:
            problems.append("no new stories were saved")

        # 2. Update popularity
        logger.info("Updating popularity scores...")

        ranking_service = RankingService(session)
        await ranking_service.rank_articles()

        # 3. Generate today's summary
        logger.info("Generating today's summary...")

        news_service = NewsService(session)

        try:
            await news_service.generate_and_save_today_summary()
        except Exception as e:
            await session.rollback()
            problems.append("today's brief was not generated")
            if "rate limit" in str(e).lower() or "429" in str(e):
                logger.error(f"Rate limit reached while generating summary: {e}")
                logger.warning(
                    "Summary generation skipped due to rate limit. Will retry on next scheduled run."
                )
            else:
                logger.exception(f"Failed to generate today's summary: {e}")

        # 3b. Pre-warm the brief's "Listen" audio so it's already cached by
        # the time a real visitor clicks it, instead of every first listen
        # of the day paying for a live Google TTS call (~8-15s).
        if settings.GOOGLE_TTS_API_KEY:
            logger.info("Pre-warming today's brief audio...")

            try:
                await SummaryAudioService(session).get_or_create_audio()
            except Exception:
                logger.exception("Failed to pre-warm today's brief audio")

        # 4. Generate missing embeddings
        logger.info("Processing pending article embeddings...")

        try:
            embedding_processor = EmbeddingProcessor(session)

            await embedding_processor.embedding_job()

        except Exception:
            logger.exception("Failed to process article embeddings")

        # Everything that could run has run; now fail loudly, so a run that
        # saved nothing doesn't show up as a success.
        if problems:
            raise NewsJobError("; ".join(problems))

        logger.info("Scheduler job completed.")


async def run_backup_news_fetch_job():
    async with AsyncSessionLocal() as session:
        latest = await session.scalar(select(func.max(Article.created_at)))

    if latest and datetime.now(UTC) - latest < BACKUP_SKIP_WINDOW:
        logger.info("Stories are fresh, skipping the backup run")
        return

    await run_news_fetch_job()


scheduler.add_job(
    run_backup_news_fetch_job,
    trigger="cron",
    hour=6,
    minute=0,
)


def job_listener(event):
    if event.exception:
        logger.error(
            "Scheduler job failed",
            exc_info=event.exception,
        )
    else:
        logger.info("Scheduler job executed successfully")


scheduler.add_listener(
    job_listener,
    EVENT_JOB_EXECUTED | EVENT_JOB_ERROR,
)
