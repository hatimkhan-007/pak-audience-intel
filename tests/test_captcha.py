"""Cloudflare Turnstile: server-side verification, replay protection, outage handling, endpoint enforcement."""

from dataclasses import replace
import pytest
import requests
from sqlalchemy import select

from helpers import csrf_from
from unified.models import UsedCaptchaToken, User
from unified.security.captcha import CaptchaRejected, CaptchaUnavailable, verify_turnstile


class Reply:
    def __init__(self, body=None, status=200, bad_json=False):
        self.body, self.status_code, self.bad_json = body, status, bad_json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}")

    def json(self):
        if self.bad_json:
            raise ValueError("not json")
        return self.body


def fake(reply, calls=None):
    def post(url, data=None, timeout=None):
        if calls is not None:
            calls.append({"url": url, "data": data, "timeout": timeout})
        if isinstance(reply, Exception):
            raise reply
        return reply
    return post


@pytest.fixture()
def strict(settings):
    return replace(settings, turnstile_enabled=True, turnstile_site_key="site-key", turnstile_secret_key="the-secret")


def test_valid_token_is_verified_with_the_provider_secret_and_ip(db, strict):
    calls = []
    outcome = verify_turnstile(db, strict, "token-1", "203.0.113.9", "register", fake(Reply({"success": True, "action": "register"}), calls))
    assert outcome.verified
    assert calls[0]["url"].startswith("https://challenges.cloudflare.com/") and calls[0]["data"] == {
        "secret": "the-secret", "response": "token-1", "remoteip": "203.0.113.9"}
    assert db.scalars(select(UsedCaptchaToken)).all()


@pytest.mark.parametrize("token", [None, "", "   "])
def test_missing_token_is_rejected_without_calling_the_provider(db, strict, token):
    calls = []
    with pytest.raises(CaptchaRejected) as error:
        verify_turnstile(db, strict, token, None, None, fake(Reply({"success": True}), calls))
    assert error.value.reason == "missing" and calls == []


def test_oversized_token_is_rejected(db, strict):
    with pytest.raises(CaptchaRejected):
        verify_turnstile(db, strict, "x" * 5000, None, None, fake(Reply({"success": True})))


def test_provider_says_invalid(db, strict):
    with pytest.raises(CaptchaRejected) as error:
        verify_turnstile(db, strict, "bad", None, None, fake(Reply({"success": False, "error-codes": ["invalid-input-response"]})))
    assert error.value.reason == "invalid"


def test_expired_or_duplicate_token_from_provider(db, strict):
    with pytest.raises(CaptchaRejected) as error:
        verify_turnstile(db, strict, "old", None, None, fake(Reply({"success": False, "error-codes": ["timeout-or-duplicate"]})))
    assert error.value.reason == "expired_or_reused"


def test_reused_token_is_rejected_locally(db, strict):
    ok = fake(Reply({"success": True}))
    verify_turnstile(db, strict, "once", None, None, ok)
    db.commit()
    calls = []
    with pytest.raises(CaptchaRejected) as error:
        verify_turnstile(db, strict, "once", None, None, fake(Reply({"success": True}), calls))
    assert error.value.reason == "reused" and calls == []


def test_token_for_a_different_form_is_rejected(db, strict):
    with pytest.raises(CaptchaRejected) as error:
        verify_turnstile(db, strict, "t", None, "register", fake(Reply({"success": True, "action": "login"})))
    assert error.value.reason == "wrong_action"


@pytest.mark.parametrize("reply", [
    requests.ConnectionError("down"), requests.Timeout("slow"), Reply(status=503), Reply(bad_json=True), Reply(["not", "a", "dict"]),
    Reply({"success": False, "error-codes": ["internal-error"]}), Reply({"success": False, "error-codes": ["invalid-input-secret"]}),
    Reply({"success": False, "error-codes": ["missing-input-secret"]})])
def test_provider_outage_or_misconfiguration_fails_closed(db, strict, reply):
    with pytest.raises(CaptchaUnavailable) as error:
        verify_turnstile(db, strict, "token", None, None, fake(reply))
    assert error.value.status_code == 503
    assert db.scalars(select(UsedCaptchaToken)).all() == []  # an outage must not burn the visitor's token


def test_missing_secret_fails_closed(db, strict):
    with pytest.raises(CaptchaUnavailable):
        verify_turnstile(db, replace(strict, turnstile_secret_key=""), "token", None, None, fake(Reply({"success": True})))


def test_disabled_only_allowed_outside_production(db, settings):
    assert verify_turnstile(db, settings, None).skipped
    with pytest.raises(CaptchaUnavailable):
        verify_turnstile(db, replace(settings, env="production"), None)


# ------------------------------------------------------------------ endpoint enforcement
def test_registration_requires_a_verified_captcha(app, strict, db, monkeypatch):
    app.extensions["unified_settings"] = strict
    client = app.test_client()
    token = csrf_from(client, "/register")
    form = {"csrf_token": token, "full_name": "Cap Tcha", "email": "cap@example.com", "password": "Correct-Horse-9-Battery",
            "confirm_password": "Correct-Horse-9-Battery"}
    assert client.post("/register", data=form).status_code == 400  # no captcha token at all
    assert db.query(User).count() == 0

    monkeypatch.setattr("unified.security.captcha.requests.post", fake(Reply({"success": False, "error-codes": ["invalid-input-response"]})))
    assert client.post("/register", data={**form, "cf-turnstile-response": "forged"}).status_code == 400
    assert db.query(User).count() == 0

    monkeypatch.setattr("unified.security.captcha.requests.post", fake(requests.ConnectionError("down")))
    assert client.post("/register", data={**form, "cf-turnstile-response": "t"}).status_code == 503
    assert db.query(User).count() == 0

    monkeypatch.setattr("unified.security.captcha.requests.post", fake(Reply({"success": True, "action": "register"})))
    assert client.post("/register", data={**form, "cf-turnstile-response": "t-ok"}).status_code == 302
    assert db.query(User).count() == 1


def test_register_page_renders_the_widget_with_the_site_key_only(app, strict):
    app.extensions["unified_settings"] = strict
    html = app.test_client().get("/register").get_data(as_text=True)
    assert 'class="cf-turnstile"' in html and 'data-sitekey="site-key"' in html and "challenges.cloudflare.com/turnstile" in html
    assert "the-secret" not in html


def test_secret_key_is_not_part_of_any_template_or_static_asset():
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    for folder in ("unified", "campaign_engine/templates", "campaign_engine/static/js"):
        for path in (root / folder).rglob("*"):
            if path.suffix in {".html", ".js"}:
                assert "TURNSTILE_SECRET" not in path.read_text(errors="ignore"), path
