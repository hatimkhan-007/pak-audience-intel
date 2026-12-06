"""Server-side sessions: opaque random cookie token, only its SHA-256 is stored in PostgreSQL."""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from ..config import Settings
from ..models import AuthSession, User

TOUCH_INTERVAL = timedelta(minutes=1)


def now() -> datetime:
    return datetime.now(timezone.utc)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_session(db: Session, user: User, settings: Settings, ip: str | None, user_agent: str | None) -> tuple[str, AuthSession]:
    token = secrets.token_urlsafe(32)
    session = AuthSession(
        user_id=user.id, token_hash=hash_token(token), expires_at=now() + timedelta(hours=settings.session_lifetime_hours),
        last_seen_at=now(), ip_address=(ip or "")[:45] or None, user_agent=(user_agent or "")[:200] or None)
    db.add(session)
    db.flush()
    return token, session


def lookup_session(db: Session, token: str | None, settings: Settings) -> tuple[AuthSession, User] | None:
    """Return the live session and its active user, or None (expired, idle, revoked, unknown, disabled user)."""
    if not token or len(token) > 100:
        return None
    row = db.execute(select(AuthSession, User).join(User, User.id == AuthSession.user_id)
                     .where(AuthSession.token_hash == hash_token(token))).first()
    if row is None:
        return None
    session, user = row
    current = now()
    if session.revoked_at is not None or session.expires_at <= current or user.status != "active":
        return None
    if current - session.last_seen_at > timedelta(minutes=settings.session_idle_minutes):
        return None
    if current - session.last_seen_at > TOUCH_INTERVAL:
        session.last_seen_at = current
    return session, user


def revoke_session(db: Session, session: AuthSession) -> None:
    session.revoked_at = now()


def revoke_all_sessions(db: Session, user_id) -> int:
    result = db.execute(update(AuthSession).where(AuthSession.user_id == user_id, AuthSession.revoked_at.is_(None))
                        .values(revoked_at=now()))
    return result.rowcount or 0


def purge_expired(db: Session) -> int:
    cutoff = now() - timedelta(days=7)
    result = db.execute(delete(AuthSession).where((AuthSession.expires_at < cutoff) | (AuthSession.revoked_at < cutoff)))
    return result.rowcount or 0
