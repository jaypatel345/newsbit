import asyncio
import logging

from app.core.config import settings
from app.services.content.news.news_processor import NewsProcessor
from fastapi import HTTPException
from httpx import AsyncClient, HTTPStatusError, TimeoutException
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# GNews' free plan allows one request per second and answers 429 beyond that.
REQUEST_SPACING_SECONDS = 1.1


class GNewsService:
    def __init__(self, db: AsyncSession):
        self.base_url = settings.G_NEWS_API_URL
        self.api_key = settings.G_NEWS_API_KEY
        self.timeout = 30.0
        self.db = db
        self.processor = NewsProcessor(db)

    async def _fetch_articles(
        self, params: dict[str, str], error_context: str
    ) -> list[dict]:
        """Shared method to fetch articles with error handling."""
        try:
            async with AsyncClient(timeout=self.timeout) as client:
                await asyncio.sleep(REQUEST_SPACING_SECONDS)
                response = await client.get(self.base_url, params=params)
                if response.status_code == 429:
                    await asyncio.sleep(REQUEST_SPACING_SECONDS * 2)
                    response = await client.get(self.base_url, params=params)
                response.raise_for_status()
                data = response.json()
                articles = data.get("articles", [])

                if not articles:
                    logger.warning(f"No articles found for {error_context}")

                return articles

        # httpx error messages contain the request URL, and that URL contains
        # the API key - so never log them or put them in a response.
        except TimeoutException:
            logger.error(f"Timeout fetching {error_context}")
            raise HTTPException(status_code=504, detail="External API timeout") from None
        except HTTPStatusError as e:
            logger.error(
                f"HTTP error fetching {error_context}: {e.response.status_code}"
            )
            raise HTTPException(
                status_code=e.response.status_code,
                detail=f"External API error: {e.response.status_code}",
            ) from None
        except Exception as e:
            logger.error(
                f"Unexpected {type(e).__name__} fetching {error_context}"
            )
            raise HTTPException(
                status_code=502, detail="Failed to fetch news"
            ) from None

    async def fetch_top_headlines(self) -> list[dict]:
        """Fetch top headlines in English."""
        params = {"lang": "en", "apikey": self.api_key}
        return await self._fetch_articles(params, "top headlines")

    async def fetch_category(self, category: str) -> list[dict]:
        """Fetch articles by category."""
        if not category or not category.strip():
            raise HTTPException(status_code=400, detail="Category cannot be empty")

        params = {
            "category": category.strip().lower(),
            "lang": "en",
            "apikey": self.api_key,
        }
        return await self._fetch_articles(params, f"category '{category}'")

    async def sync_top_headlines(self, max_new: int | None = None):

        # Fetch Top Headlines
        articles = await self.fetch_top_headlines()

        # Add feed type

        for article in articles:
            article["feed_types"] = "top_headlines"

        # Process articles
        return await self.processor.process_articles(
            articles=articles,
            max_new=max_new,
        )

    async def sync_category(self, category: str, max_new: int | None = None):

        # Fetch category news
        articles = await self.fetch_category(category)

        # Add feed type
        for article in articles:
            article["feed_types"] = f"category:{category}"

        # Process articles
        return await self.processor.process_articles(
            articles=articles,
            max_new=max_new,
        )
