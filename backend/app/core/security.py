import hmac
from typing import Annotated

from app.core.config import Settings, settings
from fastapi import Header, HTTPException

# The repo is public, so its default value is no secret at all.
_DEFAULT_SECRET = Settings.model_fields["SCHEDULER_SECRET"].default


async def require_scheduler_secret(
    authorization: Annotated[str | None, Header()] = None,
) -> None:
    """Allow only callers sending ``Authorization: Bearer <SCHEDULER_SECRET>``.

    For endpoints that spend news-API and LLM quota."""
    secret = settings.SCHEDULER_SECRET
    if not secret or secret == _DEFAULT_SECRET:
        raise HTTPException(status_code=503, detail="SCHEDULER_SECRET is not set")

    if not hmac.compare_digest(
        (authorization or "").encode(), f"Bearer {secret}".encode()
    ):
        raise HTTPException(status_code=401, detail="Unauthorized")
