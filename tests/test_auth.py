"""Registration, login, logout, sessions, password security, CSRF and brute-force protection."""

from datetime import datetime, timedelta, timezone
from dataclasses import replace
import pytest
from sqlalchemy import select, update

from helpers import cookie_header, csrf_from, login_form, register_form
from unified.models import AuthSession, LoginAttempt, User
from unified.security import csrf as csrf_module
from unified.security import passwords

PASSWORD = "Correct-Horse-9-Battery"


def user_row(db, email):
    return db.scalar(select(User).where(User.email == email))


# ------------------------------------------------------------------ registration
def test_registration_creates_user_logs_in_and_hashes_password(anon, db, settings):
    response = register_form(anon, "alice@example.com")
    assert response.status_code == 302
    user = user_row(db, "alice@example.com")
    assert user.full_name == "New Person" and user.role == "user" and user.status == "active"
    assert user.password_hash.startswith("$argon2id$") and PASSWORD not in user.password_hash
    assert anon.get("/account").status_code == 200


def test_email_is_normalised_and_duplicates_are_rejected(anon, db):
    register_form(anon, "Mixed.Case@Example.com")
    assert user_row(db, "mixed.case@example.com") is not None
    other = anon.application.test_client()
    response = register_form(other, "MIXED.case@example.COM")
    assert response.status_code == 409
    assert b"already registered" in response.data
    assert db.query(User).count() == 1


@pytest.mark.parametrize("password,fragment", [
    ("short1A!", "at least 12"), ("alllowercase12345", "three of"), ("Aaaaaaaaaaaa1!", "repeating")])
def test_weak_passwords_are_rejected(anon, password, fragment):
    response = register_form(anon, "weak@example.com", password)
    assert response.status_code == 422 and fragment.encode() in response.data


def test_password_must_not_contain_email_name_or_be_common(anon):
    assert register_form(anon, "johnsmith@example.com", "Xjohnsmith-2024!").status_code == 422
    assert passwords.validate_password("password123", "a@b.co")


def test_confirmation_mismatch_and_invalid_inputs(anon, db):
    assert register_form(anon, "m@example.com", confirm_password="Different-Pass-1234").status_code == 422
    assert register_form(anon, "not-an-email").status_code == 422
    assert register_form(anon, "x@example.com", full_name="A").status_code == 422
    assert register_form(anon, "a..b@example.com").status_code == 422
    assert db.query(User).count() == 0


def test_password_hash_is_never_exposed(anon, account):
    for path in ("/account", "/api/v1/me"):
        body = account.client.get(path).get_data(as_text=True)
        assert "argon2" not in body and "password_hash" not in body


# ------------------------------------------------------------------ login / logout
def test_login_success_sets_secure_session_cookie(anon, account, db):
    anon2 = anon.application.test_client()
    response = login_form(anon2, "alice@example.com", PASSWORD)
    assert response.status_code == 302
    cookie = cookie_header(response, "ci_session")
    assert "HttpOnly" in cookie and "SameSite=Lax" in cookie and "Path=/" in cookie
    assert user_row(db, "alice@example.com").last_login_at is not None
    stored = db.scalars(select(AuthSession.token_hash)).all()
    token = cookie.split(";")[0].split("=", 1)[1]
    assert token not in stored and len(stored[-1]) == 64  # only the hash is stored


def test_invalid_credentials_give_one_generic_message(anon, account):
    wrong_password = login_form(anon, "alice@example.com", "Wrong-Password-123")
    unknown_user = login_form(anon.application.test_client(), "ghost@example.com", "Wrong-Password-123")
    assert wrong_password.status_code == unknown_user.status_code == 401
    assert b"Invalid email or password." in wrong_password.data and b"Invalid email or password." in unknown_user.data
    assert cookie_header(wrong_password, "ci_session") is None


def test_logout_invalidates_the_session_server_side(account, app):
    token = account.token
    assert account.client.get("/account").status_code == 200
    assert account.client.post("/logout").status_code == 302
    replay = app.test_client()
    replay.set_cookie("ci_session", token, domain="localhost")
    assert replay.get("/account").status_code == 302  # the old cookie is dead


def test_logout_all_revokes_every_session(account, app, settings, db):
    other_browser = app.test_client()
    login_form(other_browser, "alice@example.com", PASSWORD)
    assert other_browser.get("/account").status_code == 200
    assert account.client.post("/account/logout-all").status_code == 302
    assert other_browser.get("/account").status_code == 302


def test_session_expiry_and_idle_timeout(account, db, app):
    assert account.client.get("/account").status_code == 200
    db.execute(update(AuthSession).values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
    db.commit()
    assert account.client.get("/account").status_code == 302

    fresh = app.test_client()
    login_form(fresh, "alice@example.com", PASSWORD)
    db.execute(update(AuthSession).where(AuthSession.revoked_at.is_(None)).values(
        last_seen_at=datetime.now(timezone.utc) - timedelta(hours=5)))
    db.commit()
    assert fresh.get("/account").status_code == 302


def test_disabled_account_loses_access_immediately(account, db):
    db.execute(update(User).where(User.email == "alice@example.com").values(status="disabled"))
    db.commit()
    assert account.client.get("/account").status_code == 302


def test_forged_or_garbage_cookies_are_ignored(app):
    client = app.test_client()
    for value in ("garbage", "a" * 500, ""):
        client.set_cookie("ci_session", value, domain="localhost")
        assert client.get("/account").status_code == 302


def test_login_redirect_is_same_site_only(anon, account):
    response = login_form(anon, "alice@example.com", PASSWORD, next="https://evil.example/phish")
    assert response.status_code == 302 and "evil.example" not in response.headers["Location"]
    other = anon.application.test_client()
    response = login_form(other, "alice@example.com", PASSWORD, next="//evil.example")
    assert "evil.example" not in response.headers["Location"]
    third = anon.application.test_client()
    assert login_form(third, "alice@example.com", PASSWORD, next="/sentiment").headers["Location"].endswith("/sentiment")


def test_anonymous_visitors_are_redirected_to_login_with_return_path(anon):
    response = anon.get("/sentiment")
    assert response.status_code == 302 and "/login?next=" in response.headers["Location"]


# ------------------------------------------------------------------ brute force
def test_captcha_required_after_repeated_failures_then_lockout(app, settings, account, db, monkeypatch):
    strict = replace(settings, turnstile_enabled=True, turnstile_site_key="site", turnstile_secret_key="secret")
    app.extensions["unified_settings"] = strict
    client = app.test_client()
    calls = []

    class Reply:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"success": True, "action": "login"}
    monkeypatch.setattr("unified.security.captcha.requests.post", lambda *a, **k: calls.append(k) or Reply())

    for _ in range(3):
        assert login_form(client, "alice@example.com", "Wrong-Password-123").status_code == 401
    page = login_form(client, "alice@example.com", PASSWORD)  # no captcha token supplied now
    assert page.status_code == 400 and b"human verification" in page.data.lower()
    assert calls == []
    ok = login_form(client, "alice@example.com", PASSWORD, **{"cf-turnstile-response": "good-token"})
    assert ok.status_code == 302 and len(calls) == 1


def test_lockout_after_too_many_failures_even_with_correct_password(app, settings, account, db):
    client = app.test_client()
    for _ in range(settings.login_lockout_after_failures):
        login_form(client, "alice@example.com", "Wrong-Password-123")
    locked = login_form(client, "alice@example.com", PASSWORD)
    assert locked.status_code == 429 and b"Too many failed attempts" in locked.data
    assert db.query(LoginAttempt).filter_by(succeeded=False).count() >= settings.login_lockout_after_failures


def test_successful_login_resets_failure_count(app, account):
    client = app.test_client()
    for _ in range(2):
        login_form(client, "alice@example.com", "Wrong-Password-123")
    assert login_form(client, "alice@example.com", PASSWORD).status_code == 302


# ------------------------------------------------------------------ CSRF
def test_post_without_csrf_token_is_rejected(app, account):
    bare = app.test_client()
    bare.set_cookie("ci_session", account.token, domain="localhost")
    assert bare.post("/logout").status_code == 403
    assert bare.post("/account/logout-all").status_code == 403
    assert bare.get("/account").status_code == 200


def test_csrf_token_is_bound_to_the_session(app, account, other):
    bare = app.test_client()
    bare.set_cookie("ci_session", account.token, domain="localhost")
    assert bare.post("/logout", headers={"X-CSRF-Token": other.csrf_token}).status_code == 403
    assert bare.post("/logout", headers={"X-CSRF-Token": "x.y.z"}).status_code == 403
    assert bare.post("/logout", headers={"X-CSRF-Token": account.csrf_token}).status_code == 302


def test_csrf_token_expiry_and_tampering():
    token = csrf_module.generate_token("secret-key", "binding")
    assert csrf_module.validate_token("secret-key", token, "binding")
    assert not csrf_module.validate_token("other-secret", token, "binding")
    assert not csrf_module.validate_token("secret-key", token, "other-binding")
    assert not csrf_module.validate_token("secret-key", token, "binding", max_age=-10)
    ts, nonce, sig = token.split(".")
    assert not csrf_module.validate_token("secret-key", f"{ts}.{nonce}.{'0' * len(sig)}", "binding")


def test_login_form_requires_csrf_and_cross_origin_posts_are_blocked(anon, account):
    assert anon.post("/login", data={"email": "alice@example.com", "password": PASSWORD}).status_code == 403
    token = csrf_from(anon, "/login")
    cross = anon.post("/login", data={"csrf_token": token, "email": "alice@example.com", "password": PASSWORD},
                      headers={"Origin": "https://evil.example"})
    assert cross.status_code == 403


# ------------------------------------------------------------------ password hashing
def test_argon2id_hash_verify_and_rehash():
    hashed = passwords.hash_password(PASSWORD)
    assert hashed.startswith("$argon2id$")
    assert passwords.verify_password(hashed, PASSWORD) and not passwords.verify_password(hashed, PASSWORD + "x")
    assert not passwords.verify_password("not-a-hash", PASSWORD)
    assert passwords.hash_password(PASSWORD) != hashed  # unique salts
    assert passwords.needs_rehash("not-a-hash")
