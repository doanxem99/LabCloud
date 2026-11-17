"""FastAPI application: login, sessions, CSRF and the shared page layout."""

from __future__ import annotations

import secrets
import sqlite3
import time
from pathlib import Path

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from labcloud.config import Settings, load_settings
from labcloud.db import connect
from labcloud.repo import add_audit, get_user, get_user_by_username
from labcloud.security import (
    SESSION_MAX_AGE_S,
    LoginLimiter,
    decode_session,
    encode_session,
    hash_password,
    new_csrf_token,
    verify_password,
)

COOKIE_NAME = "labcloud_session"
LOGIN_URL = "/login"
TEMPLATES_DIR = Path(__file__).with_name("templates")
STATIC_DIR = Path(__file__).with_name("static")

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

# Unknown usernames still pay one Argon2 verification, so response timing does not
# reveal whether the account exists.
DUMMY_PASSWORD_HASH = hash_password(secrets.token_urlsafe(16))


def login_required(request: Request) -> sqlite3.Row:
    user = request.state.user
    if user is None:
        raise HTTPException(status_code=303, detail="login required", headers={"Location": LOGIN_URL})
    return user


def admin_required(user: sqlite3.Row = Depends(login_required)) -> sqlite3.Row:
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="admin only")
    return user


def verify_csrf(request: Request, csrf: str | None = Form(None)) -> None:
    if not csrf or not secrets.compare_digest(csrf, request.state.csrf):
        raise HTTPException(status_code=400, detail="invalid CSRF token")


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    limiter = LoginLimiter()
    app = FastAPI(title="LabCloud")
    app.state.settings = settings
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.middleware("http")
    async def load_session(request: Request, call_next):
        request.state.user = None
        request.state.csrf = ""
        token = request.cookies.get(COOKIE_NAME)
        data = decode_session(settings.session_secret, token) if token else None
        if data is not None:
            conn = connect(settings.db_path)
            try:
                user = get_user(conn, data["uid"])
            finally:
                conn.close()
            if user is not None:
                request.state.user = user
                request.state.csrf = data["csrf"]
        return await call_next(request)

    def db_conn():
        connection = connect(settings.db_path)
        try:
            yield connection
        finally:
            connection.close()

    @app.get("/")
    def index(user: sqlite3.Row = Depends(login_required)):
        return RedirectResponse("/machines", status_code=303)

    @app.get("/login")
    def login_form(request: Request):
        if request.state.user is not None:
            return RedirectResponse("/machines", status_code=303)
        return templates.TemplateResponse(
            request, "login.html", {"user": None, "page_title": "Log in"}
        )

    @app.post("/login")
    def login_submit(
        request: Request,
        username: str = Form(...),
        password: str = Form(...),
        conn: sqlite3.Connection = Depends(db_conn),
    ):
        key = f"{_client_ip(request)}:{username}"
        now = int(time.time())
        if not limiter.allow(key, now):
            raise HTTPException(status_code=429, detail="too many login attempts")

        user = get_user_by_username(conn, username)
        password_hash = user["password_hash"] if user is not None else DUMMY_PASSWORD_HASH
        password_ok = verify_password(password, password_hash)
        if user is None or not password_ok:
            limiter.fail(key, now)
            return templates.TemplateResponse(
                request,
                "login.html",
                {
                    "user": None,
                    "page_title": "Log in",
                    "error": "Invalid username or password.",
                },
                status_code=401,
            )

        limiter.reset(key)
        csrf = new_csrf_token()
        token = encode_session(settings.session_secret, user["id"], csrf)
        add_audit(conn, user["id"], "login")
        response = RedirectResponse("/machines", status_code=303)
        response.set_cookie(
            COOKIE_NAME,
            token,
            max_age=SESSION_MAX_AGE_S,
            httponly=True,
            samesite="lax",
            secure=False,
        )
        return response

    @app.post("/logout")
    def logout(
        _user: sqlite3.Row = Depends(login_required),
        _csrf: None = Depends(verify_csrf),
    ):
        response = RedirectResponse(LOGIN_URL, status_code=303)
        response.delete_cookie(COOKIE_NAME)
        return response

    @app.get("/machines")
    def machines(request: Request, user: sqlite3.Row = Depends(login_required)):
        # shortcut: placeholder page until Task 13 adds the machine list
        return templates.TemplateResponse(
            request, "base.html", {"user": user, "page_title": "Machines"}
        )

    @app.get("/admin/users")
    def admin_users(request: Request, user: sqlite3.Row = Depends(admin_required)):
        # shortcut: placeholder page until Task 13 adds user management
        return templates.TemplateResponse(
            request, "base.html", {"user": user, "page_title": "Users"}
        )

    return app
