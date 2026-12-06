"""Security hardening: headers, cookies, CORS, rate limiting, validation, injection, XSS, error handling, logging."""

import logging
import re
from dataclasses import replace
import pandas as pd
import pytest
from sqlalchemy import func, select

from helpers import cookie_header, login_form, register_form, upload
from unified.config import ConfigError, Settings, load_settings, normalize_database_url
from unified.models import RateLimitHit, User, YoutubeComment
from unified.security import ratelimit

PASSWORD = "Correct-Horse-9-Battery"


@pytest.fixture()
def prod_settings(settings):
    return replace(settings, env="production", cookie_secure=True, turnstile_enabled=True, turnstile_site_key="real-site-key",
                   turnstile_secret_key="real-secret-key", secret_key="x" * 48)


@pytest.fixture()
def prod_app(built, prod_settings, pg_engine, db_clean):
    from campaign_engine.webapp import create_app
    return create_app(prod_settings, pg_engine)


# ------------------------------------------------------------------ headers & cookies
def test_security_headers_and_csp_nonce(anon):
    response = anon.get("/login")
    csp = response.headers["Content-Security-Policy"]
    nonce = re.search(r"'nonce-([^']+)'", csp).group(1)
    assert f'nonce="{nonce}"' in response.get_data(as_text=True)  # the inline theme script carries the nonce
    for directive in ("default-src 'self'", "object-src 'none'", "frame-ancestors 'none'", "base-uri 'self'", "form-action 'self'"):
        assert directive in csp
    assert "unsafe-eval" not in csp and "unsafe-inline" not in csp.split("script-src")[1].split(";")[0]
    assert response.headers["X-Content-Type-Options"] == "nosniff" and response.headers["X-Frame-Options"] == "DENY"
    assert "strict-origin" in response.headers["Referrer-Policy"] and "camera=()" in response.headers["Permissions-Policy"]
    assert anon.get("/login").headers["Content-Security-Policy"] != csp  # a fresh nonce for every response


def test_hsts_and_secure_cookies_in_production(prod_app, prod_settings, pg_engine, monkeypatch):
    from conftest import Account
    account = Account(prod_app, prod_settings, pg_engine, "prod@example.com")
    assert "Strict-Transport-Security" in prod_app.test_client().get("/login", base_url="https://app.example").headers
    monkeypatch.setattr("unified.security.captcha.requests.post", lambda *a, **k: type("R", (), {
        "status_code": 200, "raise_for_status": lambda s: None, "json": lambda s: {"success": True}})())
    client = prod_app.test_client()
    response = login_form(client, "prod@example.com", PASSWORD)  # no failures yet, so no CAPTCHA needed
    cookie = cookie_header(response, "ci_session")
    assert "Secure" in cookie and "HttpOnly" in cookie and "SameSite=Lax" in cookie


def test_dynamic_pages_are_not_cached(account):
    assert account.client.get("/sentiment").headers["Cache-Control"] == "no-store"
    assert account.client.get("/api/v1/me").headers["Cache-Control"] == "no-store"


def test_every_response_gets_a_request_id(anon):
    assert len(anon.get("/healthz").headers["X-Request-ID"]) == 12


# ------------------------------------------------------------------ CORS
def test_cors_is_denied_by_default_and_allow_listed_when_configured(app, settings, account):
    evil = {"Origin": "https://evil.example"}
    response = account.client.get("/api/v1/me", headers=evil)
    assert "Access-Control-Allow-Origin" not in response.headers
    assert app.test_client().options("/api/v1/me", headers=evil).status_code == 403
    app.extensions["unified_settings"] = replace(settings, cors_allowed_origins=["https://good.example"])
    good = account.client.get("/api/v1/me", headers={"Origin": "https://good.example"})
    assert good.headers["Access-Control-Allow-Origin"] == "https://good.example" and good.headers["Access-Control-Allow-Credentials"] == "true"
    assert "Access-Control-Allow-Origin" not in account.client.get("/api/v1/me", headers=evil).headers
    assert app.test_client().options("/api/v1/me", headers={"Origin": "https://good.example"}).status_code == 204


# ------------------------------------------------------------------ rate limiting
def test_registration_is_rate_limited_per_ip(app, db):
    statuses = [register_form(app.test_client(), f"flood{i}@example.com").status_code for i in range(12)]
    assert 429 in statuses and statuses.count(302) <= 10


def test_rate_limit_unit_and_retry_after(db):
    for _ in range(3):
        ratelimit.hit(db, "unit", 3, 60)
    with pytest.raises(ratelimit.RateLimited) as limited:
        ratelimit.hit(db, "unit", 3, 60)
    assert 1 <= limited.value.retry_after <= 60
    ratelimit.hit(db, "other-bucket", 3, 60)  # buckets are independent


def test_api_endpoint_limits_return_429_with_retry_after(make_account):
    admin = make_account(role="admin")
    codes = [admin.client.post("/api/sql", json={"sql": "SELECT 1"}).status_code for _ in range(32)]
    assert codes.count(429) >= 1 and codes[0] == 200
    limited = admin.client.post("/api/sql", json={"sql": "SELECT 1"})
    assert limited.status_code == 429 and int(limited.headers["Retry-After"]) >= 1 and limited.get_json()["error"]


def test_old_rate_limit_rows_are_purged(db):
    ratelimit.hit(db, "old", 10, 60)
    db.execute(RateLimitHit.__table__.update().values(created_at=func.now() - func.make_interval(0, 0, 0, 0, 48)))
    ratelimit.purge(db, 24)
    assert db.scalar(select(func.count(RateLimitHit.id))) == 0


# ------------------------------------------------------------------ input validation & injection
SQLI = ["' OR '1'='1", "'; DROP TABLE users; --", "1; SELECT pg_sleep(5)", "%' UNION SELECT password_hash FROM users --", "\\"]


@pytest.mark.parametrize("payload", SQLI)
def test_sql_injection_payloads_are_inert(account, seed_all, db, payload):
    ids = seed_all(account)
    users_before = db.scalar(select(func.count(User.id)))
    page = account.client.get(f"/sentiment/videos/{ids['video']}", query_string={"q": payload, "sentiment": payload, "grain": payload})
    assert page.status_code == 200 and "argon2" not in page.get_data(as_text=True)
    assert account.client.get("/ads", query_string={"platform": payload}).status_code == 200
    assert login_form(account.client.application.test_client(), payload, payload).status_code == 401
    assert db.scalar(select(func.count(User.id))) == users_before


def test_stored_xss_is_escaped_everywhere(account, db):
    bad = pd.DataFrame([{"comment_id": "x1", "video_id": "XSSVIDEO123", "comment": "<script>alert('xss')</script><img src=x onerror=alert(1)>",
                         "sentiment": "Positive", "like_count": 5, "published_at": "2020-01-01"}])
    assert upload(account.client, "/sentiment/import/comments", bad, "x.csv", method="xss test").status_code == 302
    video = db.scalar(select(YoutubeComment.video_pk))
    html = account.client.get(f"/sentiment/videos/{video}").get_data(as_text=True)
    assert "<script>alert" not in html and "&lt;script&gt;alert" in html and "<img src=x" not in html
    campaign = {"name": "<b onmouseover=alert(1)>Bad</b>", "platform": "<script>x</script>", "objective": "Objective", "external_key": "XSS-1"}
    assert account.client.post("/ads/campaigns", data=campaign).status_code == 302
    page = account.client.get("/ads").get_data(as_text=True)
    assert "<b onmouseover" not in page and "<script>x</script>" not in page


def test_csv_formula_injection_is_neutralised_in_exports(account, db):
    bad = pd.DataFrame([{"comment_id": "=cmd|' /C calc'!A0", "video_id": "FORMULA1234", "comment": "ok", "sentiment": "Happy"}])
    response = upload(account.client, "/sentiment/import/comments", bad, "f.csv", method="formula test")
    export = account.client.get(response.headers["Location"] + "/rejections.csv").get_data(as_text=True)
    for line in export.splitlines()[1:]:
        for cell in line.split(","):
            assert not cell.startswith(("=", "+", "-", "@"))


def test_hostile_upload_filenames_cannot_escape_the_storage_directory(account, settings):
    csv = "comment_id,video_id,comment,sentiment\na1,TRAVERSAL123,hello,Positive\n"
    response = upload(account.client, "/sentiment/import/comments", csv, "../../../../tmp/evil.csv", method="traversal test")
    assert response.status_code == 302
    files = [p for p in settings.upload_dir.rglob("*") if p.is_file()]
    assert files and all(settings.upload_dir in p.parents and str(account.id) in str(p) for p in files)
    assert all(re.fullmatch(r"[0-9a-f]{64}\.csv", p.name) for p in files)


@pytest.mark.parametrize("name", ["malware.exe", "page.html", "data.csv.php", "noextension"])
def test_non_csv_uploads_are_refused(account, name):
    assert upload(account.client, "/sentiment/import/comments", "a,b\n1,2\n", name, method="type test").status_code == 422


def test_oversized_request_is_rejected_with_413(account):
    response = upload(account.client, "/sentiment/import/comments", b"x" * (6 * 1024 * 1024), "big.csv", method="size test")
    assert response.status_code == 413


def test_validation_errors_are_structured_for_api_clients(account):
    response = account.client.post("/api/analyze", json={})
    assert response.status_code in (400, 422) and response.get_json()


# ------------------------------------------------------------------ error handling & logging
def test_unhandled_errors_do_not_leak_internals(app, account):
    @app.get("/boom")
    def boom():
        raise RuntimeError("secret database password=hunter2 at /srv/app/internal.py")
    app.config.update(TESTING=False, PROPAGATE_EXCEPTIONS=False)
    response = account.client.get("/boom")
    body = response.get_data(as_text=True)
    assert response.status_code == 500 and "hunter2" not in body and "Traceback" not in body and "/srv/app" not in body
    api = account.client.get("/api/v1/does-not-exist")
    assert api.status_code == 404 and api.get_json() == {"error": "We couldn't find that page."}


def test_passwords_are_never_logged(anon, account, caplog):
    with caplog.at_level(logging.DEBUG):
        login_form(anon, "alice@example.com", "Wrong-Password-123")
        register_form(anon.application.test_client(), "log@example.com", "Another-Strong-Pass-77")
    assert "Wrong-Password-123" not in caplog.text and "Another-Strong-Pass-77" not in caplog.text


# ------------------------------------------------------------------ configuration safety
def prod_env(**overrides):
    env = {"APP_ENV": "production", "DATABASE_URL": "postgres://u:p@host:5432/db", "SECRET_KEY": "k" * 48,
           "TURNSTILE_SITE_KEY": "site", "TURNSTILE_SECRET_KEY": "secret"}
    env.update(overrides)
    return {k: v for k, v in env.items() if v is not None}


def test_valid_production_configuration_loads():
    config = load_settings(prod_env())
    assert config.is_production and config.cookie_secure and config.database_url.startswith("postgresql+psycopg://u:p@host")
    assert config.trusted_proxy_hops == 1


@pytest.mark.parametrize("overrides,fragment", [
    ({"SECRET_KEY": None}, "SECRET_KEY"), ({"SECRET_KEY": "short"}, "SECRET_KEY"), ({"SECRET_KEY": "change-me"}, "SECRET_KEY"),
    ({"DATABASE_URL": None}, "DATABASE_URL"), ({"COOKIE_SECURE": "false"}, "COOKIE_SECURE"),
    ({"TURNSTILE_ENABLED": "false"}, "TURNSTILE_ENABLED"), ({"TURNSTILE_SECRET_KEY": None}, "TURNSTILE"),
    ({"TURNSTILE_SITE_KEY": "1x00000000000000000000AA"}, "test Turnstile keys"), ({"CORS_ALLOWED_ORIGINS": "*"}, "CORS")])
def test_unsafe_production_configuration_is_refused(overrides, fragment):
    with pytest.raises(ConfigError, match=fragment):
        load_settings(prod_env(**overrides))


def test_invalid_settings_and_url_normalisation():
    with pytest.raises(ConfigError):
        load_settings({"APP_ENV": "staging"})
    with pytest.raises(ConfigError):
        load_settings({"MAX_UPLOAD_MB": "lots"})
    assert normalize_database_url("postgres://a/b") == "postgresql+psycopg://a/b"
    assert normalize_database_url("postgresql://a/b") == "postgresql+psycopg://a/b"
    assert normalize_database_url("postgresql+psycopg://a/b") == "postgresql+psycopg://a/b"
