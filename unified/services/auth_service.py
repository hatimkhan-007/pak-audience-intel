"""Registration, credential verification and brute-force policy."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import Settings
from ..models import LoginAttempt, User
from ..security import passwords
from .common import Conflict, ValidationFailed

logger = logging.getLogger(__name__)
EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$")
ATTEMPT_WINDOW = timedelta(minutes=15)
GENERIC_LOGIN_ERROR = "Invalid email or password."


class InvalidCredentials(Exception):
    pass


class AccountLocked(Exception):
    def __init__(self, retry_after_seconds: int):
        super().__init__("locked")
        self.retry_after = retry_after_seconds


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def validate_registration(full_name: str, email: str, password: str, confirm: str) -> dict[str, list[str]]:
    errors: dict[str, list[str]] = {}
    name = " ".join((full_name or "").split())
    if not 2 <= len(name) <= 120:
        errors["full_name"] = ["Enter your full name (2 to 120 characters)."]
    if len(email) > 254 or ".." in email or not EMAIL_RE.match(email):
        errors["email"] = ["Enter a valid email address."]
    problems = passwords.validate_password(password or "", email, name)
    if problems:
        errors["password"] = problems
    if password != confirm:
        errors["confirm_password"] = ["The passwords do not match."]
    return errors


def register_user(db: Session, full_name: str, email: str, password: str, confirm: str) -> User:
    email = normalize_email(email)
    name = " ".join((full_name or "").split())
    errors = validate_registration(name, email, password, confirm)
    if errors:
        raise ValidationFailed("Please correct the highlighted fields.", errors)
    if db.scalar(select(User.id).where(User.email == email)) is not None:
        raise Conflict("An account with this email already exists.", {"email": ["This email is already registered."]})
    user = User(full_name=name, email=email, password_hash=passwords.hash_password(password),
                password_changed_at=datetime.now(timezone.utc))
    db.add(user)
    try:
        db.flush()
    except IntegrityError as error:
        db.rollback()
        raise Conflict("An account with this email already exists.", {"email": ["This email is already registered."]}) from error
    logger.info("User registered: %s", user.id)
    return user


def _failures_since(db: Session, column, value, since: datetime) -> int:
    last_success = db.scalar(select(func.max(LoginAttempt.created_at)).where(column == value, LoginAttempt.succeeded.is_(True)))
    start = max(since, last_success) if last_success else since
    return db.scalar(select(func.count(LoginAttempt.id)).where(
        column == value, LoginAttempt.succeeded.is_(False), LoginAttempt.created_at > start)) or 0


def failure_counts(db: Session, email: str | None, ip: str | None) -> tuple[int, int]:
    since = datetime.now(timezone.utc) - ATTEMPT_WINDOW
    by_email = _failures_since(db, LoginAttempt.email, email, since) if email else 0
    by_ip = _failures_since(db, LoginAttempt.ip_address, ip, since) if ip else 0
    return by_email, by_ip


def captcha_required_for_login(db: Session, settings: Settings, email: str | None, ip: str | None) -> bool:
    by_email, by_ip = failure_counts(db, email, ip)
    return max(by_email, by_ip) >= settings.login_captcha_after_failures


def enforce_lockout(db: Session, settings: Settings, email: str | None, ip: str | None) -> None:
    by_email, by_ip = failure_counts(db, email, ip)
    if by_email >= settings.login_lockout_after_failures or by_ip >= settings.login_lockout_after_failures * 2:
        raise AccountLocked(settings.login_lockout_minutes * 60)


def record_attempt(db: Session, email: str | None, ip: str | None, succeeded: bool) -> None:
    db.add(LoginAttempt(email=(email or None), ip_address=(ip or None), succeeded=succeeded))
    db.flush()


def authenticate(db: Session, email: str, password: str) -> User:
    """Verify credentials with timing-equalised failure paths. Raises InvalidCredentials on any failure."""
    user = db.scalar(select(User).where(User.email == normalize_email(email)))
    if user is None:
        passwords.verify_dummy(password or "")
        raise InvalidCredentials()
    if not passwords.verify_password(user.password_hash, password or "") or user.status != "active":
        raise InvalidCredentials()
    if passwords.needs_rehash(user.password_hash):
        user.password_hash = passwords.hash_password(password)
    user.last_login_at = datetime.now(timezone.utc)
    return user
