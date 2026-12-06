"""Registration, login, logout and account pages."""

from __future__ import annotations

import logging

from flask import Blueprint, Response, g, redirect, render_template, request, url_for

from ..security import ratelimit
from ..security.captcha import CaptchaRejected, CaptchaUnavailable, verify_turnstile
from ..security.sessions import create_session, revoke_all_sessions, revoke_session
from ..services import auth_service
from ..services.common import ServiceError
from . import client_ip, get_db, safe_next, settings

bp = Blueprint("auth", __name__, template_folder="templates")
logger = logging.getLogger("unified.auth")
NOTICES = {"logged_out": "You have been signed out.", "registered": "Account created.",
           "signed_out_everywhere": "All of your sessions were signed out."}


def _start_session(user, redirect_to: str) -> Response:
    config = settings()
    token, _ = create_session(get_db(), user, config, client_ip(), request.headers.get("User-Agent"))
    response = redirect(redirect_to)
    response.set_cookie(config.session_cookie_name, token, httponly=True, secure=config.cookie_secure,
                        samesite=config.cookie_samesite, max_age=config.session_lifetime_hours * 3600, path="/")
    return response


def _render(template: str, status: int = 200, **context) -> Response:
    response = Response(render_template(template, **context), status=status, mimetype="text/html")
    return response


@bp.route("/register", methods=["GET", "POST"])
def register():
    if g.user is not None:
        return redirect(url_for("dashboard"))
    form = {"full_name": request.form.get("full_name", ""), "email": request.form.get("email", "")}
    if request.method == "GET":
        return _render("auth/register.html", form=form, errors={})
    db, config = get_db(), settings()
    try:
        ratelimit.hit(db, f"register:{client_ip()}", 10, 3600)
        verify_turnstile(db, config, request.form.get("cf-turnstile-response"), client_ip(), "register")
        user = auth_service.register_user(db, form["full_name"], form["email"], request.form.get("password", ""),
                                          request.form.get("confirm_password", ""))
    except ratelimit.RateLimited as limited:
        return _render("auth/register.html", 429, form=form, errors={}, error=limited.message)
    except (CaptchaRejected, CaptchaUnavailable) as failure:
        return _render("auth/register.html", failure.status_code, form=form, errors={}, error=failure.message)
    except ServiceError as failure:
        return _render("auth/register.html", failure.status_code, form=form, errors=failure.field_errors, error=failure.message)
    return _start_session(user, url_for("dashboard", notice="registered"))


@bp.route("/login", methods=["GET", "POST"])
def login():
    if g.user is not None:
        return redirect(url_for("dashboard"))
    config, db = settings(), get_db()
    next_url = request.values.get("next", "")
    ip = client_ip()
    notice = NOTICES.get(request.args.get("msg", ""))
    if request.method == "GET":
        needs = auth_service.captcha_required_for_login(db, config, None, ip)
        return _render("auth/login.html", form={"email": ""}, next_url=next_url, needs_captcha=needs, notice=notice)

    email = auth_service.normalize_email(request.form.get("email", ""))
    form = {"email": email}
    try:
        ratelimit.hit(db, f"login:{ip}", 60, 600)
        auth_service.enforce_lockout(db, config, email, ip)
    except ratelimit.RateLimited as limited:
        return _render("auth/login.html", 429, form=form, next_url=next_url, needs_captcha=True, error=limited.message)
    except auth_service.AccountLocked as locked:
        minutes = max(1, locked.retry_after // 60)
        return _render("auth/login.html", 429, form=form, next_url=next_url, needs_captcha=True,
                       error=f"Too many failed attempts. Try again in about {minutes} minutes.")

    needs = auth_service.captcha_required_for_login(db, config, email, ip)
    if needs:
        try:
            verify_turnstile(db, config, request.form.get("cf-turnstile-response"), ip, "login")
        except (CaptchaRejected, CaptchaUnavailable) as failure:
            return _render("auth/login.html", failure.status_code, form=form, next_url=next_url, needs_captcha=True,
                           error=failure.message)
    try:
        user = auth_service.authenticate(db, email, request.form.get("password", ""))
    except auth_service.InvalidCredentials:
        auth_service.record_attempt(db, email, ip, False)
        logger.info("Failed login (ip=%s)", ip)
        needs_now = auth_service.captcha_required_for_login(db, config, email, ip)
        return _render("auth/login.html", 401, form=form, next_url=next_url, needs_captcha=needs_now,
                       error=auth_service.GENERIC_LOGIN_ERROR)
    auth_service.record_attempt(db, email, ip, True)
    logger.info("Login succeeded: %s", user.id)
    return _start_session(user, safe_next(next_url))


@bp.post("/logout")
def logout():
    config = settings()
    if g.auth_session is not None:
        revoke_session(get_db(), g.auth_session)
    response = redirect(url_for("auth.login", msg="logged_out"))
    response.delete_cookie(config.session_cookie_name, path="/")
    return response


@bp.get("/account")
def account():
    return _render("auth/account.html", page="account", notice=NOTICES.get(request.args.get("msg", "")))


@bp.post("/account/logout-all")
def logout_all():
    config = settings()
    revoke_all_sessions(get_db(), g.user.id)
    response = redirect(url_for("auth.login", msg="signed_out_everywhere"))
    response.delete_cookie(config.session_cookie_name, path="/")
    return response
