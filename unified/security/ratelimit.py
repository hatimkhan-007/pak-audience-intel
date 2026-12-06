"""Database-backed sliding-window rate limiting (consistent across multiple worker processes)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ..models import LoginAttempt, RateLimitHit


class RateLimited(Exception):
    def __init__(self, retry_after: int, message: str = "Too many requests. Please try again later."):
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))
        self.message = message


def hit(db: Session, bucket: str, limit: int, window_seconds: int) -> None:
    """Record one event in ``bucket``; raise RateLimited if more than ``limit`` happened inside the window."""
    since = datetime.now(timezone.utc) - timedelta(seconds=window_seconds)
    count, oldest = db.execute(select(func.count(RateLimitHit.id), func.min(RateLimitHit.created_at))
                               .where(RateLimitHit.bucket == bucket, RateLimitHit.created_at >= since)).one()
    if count >= limit:
        wait = window_seconds if oldest is None else window_seconds - (datetime.now(timezone.utc) - oldest).total_seconds()
        raise RateLimited(wait)
    db.add(RateLimitHit(bucket=bucket))
    db.flush()


def purge(db: Session, older_than_hours: int = 24) -> None:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=older_than_hours)
    db.execute(delete(RateLimitHit).where(RateLimitHit.created_at < cutoff))
    db.execute(delete(LoginAttempt).where(LoginAttempt.created_at < cutoff))
