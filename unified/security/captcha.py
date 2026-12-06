"""Cloudflare Turnstile verification. The token is ALWAYS verified server-side with the provider."""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass

import requests
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from ..config import Settings
from ..models import UsedCaptchaToken

logger = logging.getLogger(__name__)
MAX_TOKEN_LENGTH = 2048
CONFIG_ERRORS = {"missing-input-secret", "invalid-input-secret"}
REUSED_OR_EXPIRED = {"timeout-or-duplicate"}


class CaptchaRejected(Exception):
    """The visitor failed verification (missing, invalid, expired or reused token). HTTP 400."""

    status_code = 400

    def __init__(self, message: str, reason: str):
        super().__init__(message)
        self.message, self.reason = message, reason


class CaptchaUnavailable(Exception):
    """Verification could not be completed (provider outage or server misconfiguration). HTTP 503, fail closed."""

    status_code = 503

    def __init__(self, message: str = "Human verification is temporarily unavailable. Please try again shortly."):
        super().__init__(message)
        self.message = message


@dataclass(frozen=True)
class CaptchaOutcome:
    verified: bool
    skipped: bool = False


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def verify_turnstile(db: Session, settings: Settings, token: str | None, remote_ip: str | None = None,
                     expected_action: str | None = None, http_post=None) -> CaptchaOutcome:
    """Verify a Turnstile response token. Raises CaptchaRejected or CaptchaUnavailable; never fails open."""
    http_post = http_post or requests.post
    if not settings.turnstile_enabled:
        if settings.is_production:
            raise CaptchaUnavailable()
        return CaptchaOutcome(verified=False, skipped=True)
    if not settings.turnstile_secret_key:
        logger.error("Turnstile is enabled but TURNSTILE_SECRET_KEY is not configured")
        raise CaptchaUnavailable()
    token = (token or "").strip()
    if not token:
        raise CaptchaRejected("Please complete the human verification.", "missing")
    if len(token) > MAX_TOKEN_LENGTH:
        raise CaptchaRejected("The verification response is invalid. Please retry.", "invalid")
    digest = _token_hash(token)
    if db.get(UsedCaptchaToken, digest) is not None:
        raise CaptchaRejected("This verification has already been used. Please retry.", "reused")

    payload = {"secret": settings.turnstile_secret_key, "response": token}
    if remote_ip:
        payload["remoteip"] = remote_ip
    try:
        response = http_post(settings.turnstile_verify_url, data=payload, timeout=settings.turnstile_timeout_seconds)
        response.raise_for_status()
        body = response.json()
    except (requests.RequestException, ValueError) as error:
        logger.warning("Turnstile verification unavailable: %s", type(error).__name__)
        raise CaptchaUnavailable() from error
    if not isinstance(body, dict):
        raise CaptchaUnavailable()

    if not body.get("success"):
        codes = set(body.get("error-codes") or [])
        if codes & CONFIG_ERRORS:
            logger.error("Turnstile rejected the server configuration: %s", sorted(codes))
            raise CaptchaUnavailable()
        if "internal-error" in codes:
            raise CaptchaUnavailable()
        if codes & REUSED_OR_EXPIRED:
            raise CaptchaRejected("The verification expired or was already used. Please retry.", "expired_or_reused")
        raise CaptchaRejected("Human verification failed. Please try again.", "invalid")

    action = body.get("action")
    if expected_action and action and action != expected_action:
        raise CaptchaRejected("The verification does not match this form. Please retry.", "wrong_action")
    result = db.execute(pg_insert(UsedCaptchaToken).values(token_hash=digest).on_conflict_do_nothing())
    if result.rowcount == 0:
        raise CaptchaRejected("This verification has already been used. Please retry.", "reused")
    return CaptchaOutcome(verified=True)
