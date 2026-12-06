"""Stateless CSRF tokens: ``timestamp.nonce.HMAC`` bound to the session (or an anonymous browser id)."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time

MAX_AGE_SECONDS = 8 * 3600


def _sign(secret: str, binding: str, ts: str, nonce: str) -> str:
    message = f"{binding}|{ts}|{nonce}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def generate_token(secret: str, binding: str) -> str:
    ts, nonce = str(int(time.time())), secrets.token_urlsafe(12)
    return f"{ts}.{nonce}.{_sign(secret, binding, ts, nonce)}"


def validate_token(secret: str, token: str | None, binding: str, max_age: int = MAX_AGE_SECONDS) -> bool:
    if not token or not binding or token.count(".") != 2:
        return False
    ts, nonce, signature = token.split(".")
    if not ts.isdigit() or int(ts) + max_age < time.time() or int(ts) > time.time() + 60:
        return False
    return hmac.compare_digest(signature, _sign(secret, binding, ts, nonce))
