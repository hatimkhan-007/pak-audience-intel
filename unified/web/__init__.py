"""Wires database, authentication, authorisation and security controls into the Flask application.

Every route is *private by default*: unless an endpoint is explicitly listed in ``PUBLIC_ENDPOINTS`` the request
must carry a valid server-side session. This includes all pre-existing Campaign Intelligence pages.
"""

from __future__ import annotations

import logging
import secrets
import uuid
from urllib.parse import urlsplit

from flask import Flask, Response, g, jsonify, redirect, render_template, request, url_for
from sqlalchemy import text
from werkzeug.middleware.proxy_fix import ProxyFix

from ..config import Settings, load_settings
from ..db import make_engine, make_session_factory
from ..security import csrf, headers, ratelimit
from ..security.captcha import CaptchaRejected, CaptchaUnavailable
from ..security.sessions import lookup_session
from ..services.common import ServiceError

logger = logging.getLogger("unified")

PUBLIC_ENDPOINTS = {"static", "auth.login", "auth.register", "health", "ready"}
ADMIN_ENDPOINTS = {"api_sql"}
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
ANON_COOKIE = "ci_anon"
# endpoint -> (limit, window seconds), keyed per user
ENDPOINT_LIMITS = {
    "api_analyze": (60, 60), "api_sql": (30, 60),
    "sentiment.import_comments": (20, 3600), "sentiment.import_metadata": (20, 3600),
    "ads.import_dataset": (20, 3600), "ads.generate_dataset": (10, 3600), "ads.run_optimization": (30, 3600),
    "ads.run_benchmark": (5, 3600),
}


def get_db():
    """Request-scoped SQLAlchemy session (created lazily)."""
    if getattr(g, "db", None) is None:
        g.db = current_app_factory()()
    return g.db


def current_app_factory():
    from flask import current_app
    return current_app.extensions["unified_session_factory"]


def settings() -> Settings:
    from flask import current_app
    return current_app.extensions["unified_settings"]


def client_ip() -> str:
    return request.remote_addr or ""


def csrf_binding() -> str | None:
    if getattr(g, "auth_session", None) is not None:
        return g.auth_session.token_hash
    return request.cookies.get(ANON_COOKIE) or getattr(g, "new_anon_id", None)


def csrf_token() -> str:
    """Token for forms and fetch() calls. Creates an anonymous browser id first if needed."""
    binding = csrf_binding()
    if binding is None:
        g.new_anon_id = binding = secrets.token_urlsafe(16)
    return csrf.generate_token(settings().secret_key, binding)


def wants_json() -> bool:
    return request.path.startswith("/api/") or request.is_json or request.accept_mimetypes.best == "application/json"


def _error_response(status: int, message: str, field_errors: dict | None = None, retry_after: int | None = None):
    if wants_json():
        body = {"error": message}
        if field_errors:
            body["fields"] = field_errors
        response = jsonify(body)
    else:
        response = Response(render_template("error.html", page="", code=status, msg=message), mimetype="text/html")
    response.status_code = status
    if retry_after:
        response.headers["Retry-After"] = str(retry_after)
    return response


def safe_next(target: str | None) -> str:
    """Only allow same-site relative redirects (prevents open redirects)."""
    if not target or not target.startswith("/") or target.startswith("//") or "\\" in target:
        return url_for("dashboard")
    parts = urlsplit(target)
    return target if not parts.netloc and not parts.scheme else url_for("dashboard")


def init_unified(app: Flask, config: Settings | None = None, engine=None) -> Settings:
    """Attach the unified layer to a Flask app. Safe to call once per app instance."""
    config = config or load_settings()
    logging.basicConfig(level=getattr(logging, config.log_level, logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    app.secret_key = config.secret_key
    app.config.update(MAX_CONTENT_LENGTH=config.max_upload_mb * 1024 * 1024, JSON_SORT_KEYS=False,
                      SESSION_COOKIE_SECURE=config.cookie_secure, SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SAMESITE=config.cookie_samesite)
    if config.trusted_proxy_hops:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=config.trusted_proxy_hops, x_proto=config.trusted_proxy_hops,
                                x_host=config.trusted_proxy_hops)
    engine = engine or make_engine(config.database_url)
    app.extensions["unified_engine"] = engine
    app.extensions["unified_session_factory"] = make_session_factory(engine)
    app.extensions["unified_settings"] = config
    config.upload_dir.mkdir(parents=True, exist_ok=True)

    headers.install_headers(app, config)

    @app.before_request
    def gate():
        g.db = None
        g.user = None
        g.auth_session = None
        g.request_id = uuid.uuid4().hex[:12]
        endpoint = request.endpoint
        token = request.cookies.get(config.session_cookie_name)
        if token and endpoint != "static":
            found = lookup_session(get_db(), token, config)
            if found:
                g.auth_session, g.user = found

        if request.method not in SAFE_METHODS and endpoint != "static":
            origin = request.headers.get("Origin")
            if origin and not headers.origin_allowed(origin, request.host, []):
                logger.warning("Cross-origin write blocked (rid=%s)", g.request_id)
                return _error_response(403, "Cross-origin request blocked.")
            submitted = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token")
            if not csrf.validate_token(config.secret_key, submitted, csrf_binding() or ""):
                return _error_response(403, "Your form expired or is invalid. Reload the page and try again.")

        if endpoint is None or endpoint in PUBLIC_ENDPOINTS:
            return None
        if g.user is None:
            if wants_json():
                return _error_response(401, "Authentication required.")
            return redirect(url_for("auth.login", next=request.full_path.rstrip("?")))
        if endpoint in ADMIN_ENDPOINTS and g.user.role != "admin":
            return _error_response(403, "You do not have permission to do that.")
        limit = ENDPOINT_LIMITS.get(endpoint)
        if limit:
            try:
                ratelimit.hit(get_db(), f"{endpoint}:{g.user.id}", *limit)
            except ratelimit.RateLimited as limited:
                return _error_response(429, limited.message, retry_after=limited.retry_after)
        return None

    @app.after_request
    def finish(response: Response) -> Response:
        db = getattr(g, "db", None)
        if db is not None:
            try:
                if response.status_code < 500:
                    db.commit()
                else:
                    db.rollback()
            except Exception:
                logger.exception("Commit failed (rid=%s)", getattr(g, "request_id", "-"))
                db.rollback()
                response = _error_response(500, "Something went wrong on our side.")
        new_anon = getattr(g, "new_anon_id", None)
        if new_anon and not request.cookies.get(ANON_COOKIE):
            response.set_cookie(ANON_COOKIE, new_anon, httponly=True, secure=config.cookie_secure,
                                samesite=config.cookie_samesite, max_age=8 * 3600)
        response.headers["X-Request-ID"] = getattr(g, "request_id", "-")
        return response

    @app.teardown_request
    def close_db(exc):
        db = getattr(g, "db", None)
        if db is not None:
            if exc is not None:
                db.rollback()
            db.close()

    app.jinja_env.globals["csrf_token"] = csrf_token  # global so imported macros can use it too

    @app.context_processor
    def unified_context():
        current = settings()
        return dict(csrf_token=csrf_token, current_user=getattr(g, "user", None), csp_nonce=getattr(g, "csp_nonce", ""),
                    turnstile_site_key=current.turnstile_site_key, turnstile_enabled=current.turnstile_enabled,
                    is_admin=bool(getattr(g, "user", None) and g.user.role == "admin"))

    # ---------------------------------------------------------------- errors
    @app.errorhandler(ServiceError)
    def service_error(error: ServiceError):
        return _error_response(error.status_code, error.message, error.field_errors)

    @app.errorhandler(ratelimit.RateLimited)
    def rate_limited(error: ratelimit.RateLimited):
        return _error_response(429, error.message, retry_after=error.retry_after)

    @app.errorhandler(CaptchaRejected)
    def captcha_rejected(error: CaptchaRejected):
        return _error_response(400, error.message)

    @app.errorhandler(CaptchaUnavailable)
    def captcha_unavailable(error: CaptchaUnavailable):
        return _error_response(503, error.message)

    for code, message in ((400, "That request could not be understood."), (401, "Authentication required."),
                          (403, "You do not have permission to do that."), (404, "We couldn't find that page."),
                          (405, "That action is not allowed here."), (413, "The uploaded file is too large."),
                          (429, "Too many requests. Please try again later.")):
        app.register_error_handler(code, lambda e, c=code, m=message: _error_response(c, m))

    @app.errorhandler(500)
    def server_error(error):
        logger.error("Unhandled error (rid=%s)", getattr(g, "request_id", "-"), exc_info=getattr(error, "original_exception", error))
        return _error_response(500, "Something went wrong on our side.")

    @app.get("/readyz")
    def ready():
        try:
            get_db().execute(text("SELECT 1"))
        except Exception:
            logger.exception("Readiness check failed")
            return jsonify(status="unavailable", database="down"), 503
        return jsonify(status="ok", database="up")

    from .ads import bp as ads_bp
    from .api import bp as api_bp
    from .auth import bp as auth_bp
    from .imports import bp as imports_bp
    from .sentiment import bp as sentiment_bp
    from .unified import bp as unified_bp
    for blueprint in (auth_bp, sentiment_bp, ads_bp, unified_bp, imports_bp, api_bp):
        app.register_blueprint(blueprint)
    return config
