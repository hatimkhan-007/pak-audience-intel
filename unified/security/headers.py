"""Security headers, CSP nonces, same-origin enforcement and allow-list CORS."""

from __future__ import annotations

import secrets
from urllib.parse import urlsplit

from flask import Flask, Response, current_app, g, request

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
CF = "https://challenges.cloudflare.com"


def build_csp(nonce: str) -> str:
    return "; ".join([
        "default-src 'self'",
        f"script-src 'self' 'nonce-{nonce}' {CF}",
        f"frame-src {CF}",
        f"connect-src 'self' {CF}",
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data:",
        "font-src 'self' data:",
        "object-src 'none'",
        "base-uri 'self'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    ])


def origin_allowed(origin: str, request_host: str, allowed: list[str]) -> bool:
    if origin in allowed:
        return True
    return urlsplit(origin).netloc == request_host


def install_headers(app: Flask, settings=None) -> None:
    """Install header hooks. Settings are read per request from the app so they always reflect the live configuration."""

    def live():
        return current_app.extensions["unified_settings"]

    @app.before_request
    def _nonce() -> None:
        g.csp_nonce = secrets.token_urlsafe(16)

    @app.after_request
    def _headers(response: Response) -> Response:
        nonce = getattr(g, "csp_nonce", "")
        response.headers.setdefault("Content-Security-Policy", build_csp(nonce))
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
        response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        settings = live()
        if settings.is_production:
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        if getattr(g, "user", None) is not None or request.path.startswith(("/api/", "/auth", "/login", "/register")):
            response.headers["Cache-Control"] = "no-store"
        origin = request.headers.get("Origin")
        if origin and origin in settings.cors_allowed_origins and request.path.startswith("/api/"):
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Access-Control-Allow-Credentials"] = "true"
            response.headers["Access-Control-Allow-Headers"] = "Content-Type, X-CSRF-Token"
            response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, PATCH, DELETE"
            response.headers.add("Vary", "Origin")
        return response

    @app.before_request
    def _preflight():
        settings = live()
        if request.method == "OPTIONS" and request.path.startswith("/api/"):
            origin = request.headers.get("Origin", "")
            if origin in settings.cors_allowed_origins:
                return Response(status=204)
            return Response(status=403)
        return None
