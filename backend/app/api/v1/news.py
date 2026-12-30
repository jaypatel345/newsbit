import logging
from typing import Annotated, Any

from app.core.security import require_scheduler_secret
from app.db.database import get_db
from app.scheduler import run_news_fetch_job
from app.services.content.news.news_service import NewsService
from app.services.content.news.ranking_service import RankingService
from app.services.content.news.summary_audio_service import (
    SummaryAudioService,
    warm_today_audio,
)
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(prefix="/api/v1/news", tags=["news"])

DbSession = Annotated[AsyncSession, Depends(get_db)]
logger = logging.getLogger(__name__)


# HEAD as well as GET: uptime monitors often send HEAD by default.
@router.api_route("/freshness", methods=["GET", "HEAD"], response_model=None)
async def get_freshness(db: DbSession, response: Response) -> dict[str, Any]:
    """200 while stories are arriving, 503 once none has been saved for 12
    hours. An outside uptime monitor watches this and sends the alert."""
    freshness = await NewsService(db).get_freshness()
    if freshness["status"] != "ok":
        response.status_code = 503
    response.headers["Cache-Control"] = "no-store"
    return freshness


@router.get("/top-stories", response_model=None)
async def get_top_stories(db: DbSession, response: Response) -> list[dict[str, Any]]:
    service = NewsService(db)
    stories = await service.get_top_stories()

    # Add caching headers for better performance
    response.headers["Cache-Control"] = "public, max-age=300, s-maxage=300"  # 5 minutes
    response.headers["CDN-Cache-Control"] = "public, max-age=300"

    return stories


@router.get("/today-summary", response_model=None)
async def get_today_summary(
    db: DbSession, response: Response, background_tasks: BackgroundTasks
) -> dict[str, Any]:
    service = NewsService(db)
    summary = await service.get_today_summary()

    # The home page loads the brief well before anyone presses "Listen", so
    # start generating its audio now if it isn't cached - by the time they
    # click, the ~10-20s LLM + TTS run has usually finished.
    background_tasks.add_task(warm_today_audio)

    # Add caching headers for better performance
    response.headers["Cache-Control"] = "public, max-age=300, s-maxage=300"  # 5 minutes
    response.headers["CDN-Cache-Control"] = "public, max-age=300"

    return summary


@router.get("/today-summary/audio")
async def get_today_summary_audio(db: DbSession):
    """Return MP3 audio of the home page's daily brief, generating and
    caching it on first request."""
    service = SummaryAudioService(db)
    audio = await service.get_or_create_audio()
    return Response(
        content=audio.audio_content,
        media_type=audio.mime_type,
        # Matches /today-summary's own freshness window since the brief
        # itself can be regenerated during the day.
        headers={"Cache-Control": "public, max-age=300"},
    )


@router.get("/categories", response_model=None)
async def get_categories(db: DbSession, response: Response) -> dict[str, str]:
    service = NewsService(db)
    categories = await service.get_categories()

    # Add caching headers for better performance
    response.headers["Cache-Control"] = (
        "public, max-age=600, s-maxage=600"  # 10 minutes
    )
    response.headers["CDN-Cache-Control"] = "public, max-age=600"

    return categories


@router.get("/categories/{category}", response_model=None)
async def get_category_news(category: str, db: DbSession) -> list[dict[str, Any]]:
    service = NewsService(db)
    return await service.get_news_by_category(category)


@router.post("/rank", dependencies=[Depends(require_scheduler_secret)])
async def rank_articles(db: DbSession):
    service = RankingService(db)
    return await service.rank_articles()


@router.post("/run-job", dependencies=[Depends(require_scheduler_secret)])
async def run_job():
    try:
        logger.info("Manual scheduler started")
        await run_news_fetch_job()
        logger.info("Manual scheduler completed")
        return {"success": True, "message": "Scheduler completed successfully"}

    except Exception as e:
        logger.exception("Scheduler failed")
        raise HTTPException(
            status_code=500,
            detail=f"Scheduler failed: {str(e)}",
        ) from e
