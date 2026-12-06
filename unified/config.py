"""Environment-driven configuration with strict production validation."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
PLACEHOLDER_SECRETS = {"", "change-me", "changeme", "dev", "secret", "replace-with-a-long-random-string"}
TURNSTILE_TEST_SITE_KEYS = {"1x00000000000000000000AA", "2x00000000000000000000AB", "3x00000000000000000000FF"}


class ConfigError(RuntimeError):
    """Raised when the configuration is unsafe or incomplete."""


def normalize_database_url(url: str) -> str:
    """Accept postgres:// and postgresql:// (as given by hosting providers) and select the psycopg 3 driver."""
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    return default if raw is None else raw.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError as error:
        raise ConfigError(f"{name} must be an integer") from error


def _list(name: str) -> list[str]:
    return [v.strip() for v in os.environ.get(name, "").split(",") if v.strip()]


@dataclass(frozen=True)
class Settings:
    env: str = "development"
    database_url: str = ""
    secret_key: str = ""
    cookie_secure: bool = False
    cookie_samesite: str = "Lax"
    session_cookie_name: str = "ci_session"
    session_lifetime_hours: int = 12
    session_idle_minutes: int = 120
    turnstile_enabled: bool = True
    turnstile_site_key: str = ""
    turnstile_secret_key: str = ""
    turnstile_verify_url: str = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
    turnstile_timeout_seconds: float = 5.0
    cors_allowed_origins: list[str] = field(default_factory=list)
    upload_dir: Path = BASE_DIR / "storage"
    max_upload_mb: int = 50
    max_web_dataset_records: int = 1_000_000
    login_captcha_after_failures: int = 3
    login_lockout_after_failures: int = 10
    login_lockout_minutes: int = 15
    trusted_proxy_hops: int = 0
    log_level: str = "INFO"

    @property
    def is_production(self) -> bool:
        return self.env == "production"

    @property
    def is_testing(self) -> bool:
        return self.env == "testing"


def load_settings(environ: dict | None = None) -> Settings:
    """Read settings from the environment (``environ`` overrides ``os.environ`` for tests)."""
    if environ is not None:
        saved = dict(os.environ)
        os.environ.clear()
        os.environ.update(environ)
    try:
        return _load()
    finally:
        if environ is not None:
            os.environ.clear()
            os.environ.update(saved)


def _load() -> Settings:
    env = os.environ.get("APP_ENV", "development").strip().lower()
    if env not in {"development", "testing", "production"}:
        raise ConfigError("APP_ENV must be development, testing or production")
    production = env == "production"
    database_url = normalize_database_url(os.environ.get("DATABASE_URL", "").strip())
    secret = os.environ.get("SECRET_KEY", "").strip()
    turnstile_enabled = _bool("TURNSTILE_ENABLED", True)
    settings = Settings(
        env=env,
        database_url=database_url,
        secret_key=secret or ("dev-only-insecure-secret-key-do-not-use-in-production" if not production else ""),
        cookie_secure=_bool("COOKIE_SECURE", production),
        cookie_samesite=os.environ.get("COOKIE_SAMESITE", "Lax"),
        session_lifetime_hours=_int("SESSION_LIFETIME_HOURS", 12),
        session_idle_minutes=_int("SESSION_IDLE_MINUTES", 120),
        turnstile_enabled=turnstile_enabled,
        turnstile_site_key=os.environ.get("TURNSTILE_SITE_KEY", "").strip(),
        turnstile_secret_key=os.environ.get("TURNSTILE_SECRET_KEY", "").strip(),
        turnstile_timeout_seconds=float(os.environ.get("TURNSTILE_TIMEOUT_SECONDS", 5)),
        cors_allowed_origins=_list("CORS_ALLOWED_ORIGINS"),
        upload_dir=Path(os.environ.get("UPLOAD_DIR", BASE_DIR / "storage")),
        max_upload_mb=_int("MAX_UPLOAD_MB", 50),
        max_web_dataset_records=_int("MAX_WEB_DATASET_RECORDS", 1_000_000),
        login_captcha_after_failures=_int("LOGIN_CAPTCHA_AFTER_FAILURES", 3),
        login_lockout_after_failures=_int("LOGIN_LOCKOUT_AFTER_FAILURES", 10),
        login_lockout_minutes=_int("LOGIN_LOCKOUT_MINUTES", 15),
        trusted_proxy_hops=_int("TRUSTED_PROXY_HOPS", 1 if production else 0),
        log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    )
    validate(settings)
    return settings


def validate(settings: Settings) -> None:
    """Refuse to start in production with unsafe or missing configuration."""
    if not settings.is_production:
        return
    problems = []
    if not settings.database_url:
        problems.append("DATABASE_URL is required")
    if settings.secret_key in PLACEHOLDER_SECRETS or len(settings.secret_key) < 32:
        problems.append("SECRET_KEY must be a random string of at least 32 characters")
    if not settings.cookie_secure:
        problems.append("COOKIE_SECURE must be enabled in production (HTTPS)")
    if not settings.turnstile_enabled:
        problems.append("TURNSTILE_ENABLED cannot be disabled in production")
    elif not settings.turnstile_site_key or not settings.turnstile_secret_key:
        problems.append("TURNSTILE_SITE_KEY and TURNSTILE_SECRET_KEY are required in production")
    elif settings.turnstile_site_key in TURNSTILE_TEST_SITE_KEYS:
        problems.append("Cloudflare's public test Turnstile keys must not be used in production")
    if any(o == "*" for o in settings.cors_allowed_origins):
        problems.append("CORS_ALLOWED_ORIGINS must not contain '*'")
    if problems:
        raise ConfigError("Unsafe production configuration: " + "; ".join(problems))
