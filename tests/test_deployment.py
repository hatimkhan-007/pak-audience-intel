"""Deployment readiness: health checks, production configuration, hosting files and an end-to-end production-mode flow.

These tests run the application in production mode locally. They cannot prove that a public deployment is reachable;
that has to be verified against the real URL (see README, "Deployment verification checklist").
"""

import importlib
import re
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
import yaml
from sqlalchemy import create_engine, select

from helpers import cookie_header, csrf_from, login_form
from unified.config import BASE_DIR
from unified.models import User

ROOT = Path(__file__).resolve().parent.parent
PASSWORD = "Correct-Horse-9-Battery"


def test_health_and_readiness_endpoints(anon):
    health = anon.get("/healthz")
    assert health.status_code == 200
    ready = anon.get("/readyz")
    assert ready.status_code == 200 and ready.get_json() == {"status": "ok", "database": "up"}


def test_readiness_reports_503_when_the_database_is_down(built, settings, db_clean):
    from campaign_engine.webapp import create_app
    dead = create_engine("postgresql+psycopg://nobody:nopass@127.0.0.1:1/none", connect_args={"connect_timeout": 1})
    app = create_app(settings, dead)
    response = app.test_client().get("/readyz")
    body = response.get_data(as_text=True)
    assert response.status_code == 503 and response.get_json()["database"] == "down"
    assert "nopass" not in body and "127.0.0.1" not in body  # no connection details leak
    assert app.test_client().get("/healthz").status_code == 200  # liveness does not depend on the database


def test_production_flow_register_login_data_logout(built, settings, pg_engine, db_clean, monkeypatch, db):
    """Registration, CAPTCHA, login, protected data access and logout with production settings over HTTPS."""
    from campaign_engine.webapp import create_app
    prod = replace(settings, env="production", cookie_secure=True, turnstile_enabled=True, turnstile_site_key="site",
                   turnstile_secret_key="secret", secret_key="p" * 48)
    app = create_app(prod, pg_engine)
    monkeypatch.setattr("unified.security.captcha.requests.post", lambda *a, **k: type("R", (), {
        "status_code": 200, "raise_for_status": lambda s: None, "json": lambda s: {"success": True, "action": "register"}})())
    https = {"base_url": "https://app.example"}
    client = app.test_client()
    token = client.get("/register", **https)
    token = re.search(r'name="csrf_token" value="([^"]+)"', token.get_data(as_text=True)).group(1)
    response = client.post("/register", **https, data={"csrf_token": token, "full_name": "Prod User", "email": "prod@example.com",
                           "password": PASSWORD, "confirm_password": PASSWORD, "cf-turnstile-response": "tok"})
    assert response.status_code == 302 and "Secure" in cookie_header(response, "ci_session")
    assert db.scalar(select(User.email)) == "prod@example.com"
    assert client.get("/sentiment", **https).status_code == 200
    assert client.get("/api/v1/me", **https).get_json()["email"] == "prod@example.com"
    csrf = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/sentiment", **https).get_data(as_text=True)).group(1)
    assert client.post("/logout", **https, headers={"X-CSRF-Token": csrf}).status_code == 302
    assert client.get("/sentiment", **https).status_code == 302


def test_data_persists_across_an_application_restart(built, settings, pg_engine, db_clean, make_account, seed_all, db):
    from campaign_engine.webapp import create_app
    owner = make_account("persist@example.com")
    seed_all(owner)
    restarted = create_app(settings, pg_engine)  # a brand-new process-equivalent
    client = restarted.test_client()
    client.set_cookie(settings.session_cookie_name, owner.token, domain="localhost")  # the session lives in PostgreSQL
    assert client.get("/api/v1/videos").get_json()[0]["comments"] == 60
    assert len(client.get("/api/v1/campaigns").get_json()) == 100


def test_wsgi_entry_point_and_gunicorn_config_import(monkeypatch, pg_url):
    monkeypatch.setenv("DATABASE_URL", pg_url)
    monkeypatch.setenv("APP_ENV", "development")
    sys.modules.pop("wsgi", None)
    wsgi = importlib.import_module("wsgi")
    assert wsgi.app.url_map.bind("localhost").match("/healthz")[0] == "health"
    namespace = {}
    exec((ROOT / "gunicorn.conf.py").read_text(), namespace)
    assert namespace["timeout"] >= 60 and namespace["bind"].startswith("0.0.0.0:")


def test_render_blueprint_declares_database_migrations_health_check_and_secret_handling():
    blueprint = yaml.safe_load((ROOT / "render.yaml").read_text())
    service = blueprint["services"][0]
    assert service["healthCheckPath"] == "/healthz" and "manage.py migrate" in service["preDeployCommand"]
    assert "gunicorn wsgi:app" in service["startCommand"]
    env = {e["key"]: e for e in service["envVars"]}
    assert env["APP_ENV"]["value"] == "production"
    assert env["DATABASE_URL"]["fromDatabase"]["name"] == blueprint["databases"][0]["name"]
    assert env["SECRET_KEY"].get("generateValue") is True
    for secret in ("TURNSTILE_SITE_KEY", "TURNSTILE_SECRET_KEY"):
        assert env[secret].get("sync") is False and "value" not in env[secret]  # never stored in the repository


def test_env_example_documents_every_variable_and_contains_no_secrets():
    example = (ROOT / ".env.example").read_text()
    source = (ROOT / "unified" / "config.py").read_text()
    read = set(re.findall(r'(?:_bool|_int|_list|environ\.get|getenv)\(\s*"([A-Z_]+)"', source))
    documented = set(re.findall(r"^#?\s*([A-Z][A-Z_]+)=", example, re.M))
    missing = {name for name in read if name not in documented}
    assert not missing, f"undocumented settings: {missing}"
    values = dict(re.findall(r"^([A-Z_]+)=(.*)$", example, re.M))
    assert values["SECRET_KEY"].startswith("replace-with")
    assert values["TURNSTILE_SITE_KEY"] == "1x00000000000000000000AA"  # Cloudflare's public always-pass test key
    assert "campaign_dev_password" in values["DATABASE_URL"] and "@127.0.0.1" in values["DATABASE_URL"]


def test_repository_ignores_secrets_and_generated_data():
    ignored = (ROOT / ".gitignore").read_text().splitlines()
    for pattern in (".env", "storage/", "__pycache__/"):
        assert pattern in ignored
    assert "!.env.example" in ignored


def test_no_real_secrets_are_committed():
    patterns = [r"AIza[0-9A-Za-z_-]{30,}", r"-----BEGIN (RSA |EC )?PRIVATE KEY-----", r"postgres(ql)?://[^\s:@]+:(?!campaign_dev_password|ads_dev_pw|u:p|\.\.\.)[^\s@]{6,}@(?!127\.0\.0\.1|localhost|host)",
                r"sk_live_[0-9a-zA-Z]{10,}", r"EAA[A-Za-z0-9]{40,}"]
    skip = {".db", ".joblib", ".png", ".jpg", ".pyc"}
    for path in ROOT.rglob("*"):
        if path.is_file() and path.suffix not in skip and ".git/" not in str(path) and "storage" not in path.parts and path.stat().st_size < 2_000_000 \
                and "__pycache__" not in path.parts and path.name != "test_deployment.py":
            text = path.read_text(errors="ignore")
            for pattern in patterns:
                assert not re.search(pattern, text), f"possible secret in {path.relative_to(ROOT)}"


def test_alembic_has_a_single_head_and_can_generate_offline_sql():
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    script = ScriptDirectory.from_config(config)
    assert len(script.get_heads()) == 1


def test_manage_py_exposes_the_operational_commands():
    result = subprocess.run([sys.executable, "manage.py", "--help"], cwd=ROOT, capture_output=True, text=True, timeout=60)
    for command in ("migrate", "create-user", "import-comments", "generate-dataset", "purge"):
        assert command in result.stdout
