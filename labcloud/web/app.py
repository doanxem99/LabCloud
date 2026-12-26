"""FastAPI application: login, sessions, CSRF and the shared page layout."""

from __future__ import annotations

import html
import json
import logging
import secrets
import sqlite3
import time
import uuid
from pathlib import Path
from urllib.parse import quote

from fastapi import Depends, FastAPI, Form, HTTPException, Request, WebSocket
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.websockets import WebSocketState

from labcloud import repo
from labcloud.config import Settings, load_settings
from labcloud.console import BINARY_SUBPROTOCOL, bridge, token_from_subprotocols
from labcloud.db import connect
from labcloud.keys import normalize_pubkey
from labcloud.log import configure_logging
from labcloud.repo import add_audit, get_user, get_user_by_username
from labcloud.security import (
    MIN_PASSWORD_LEN,
    SESSION_MAX_AGE_S,
    LoginLimiter,
    decode_session,
    encode_session,
    generate_one_time_password,
    hash_password,
    new_csrf_token,
    verify_password,
)
from labcloud.validate import (
    SIZES,
    parse_ports,
    resolve_size,
    size_options,
    validate_dev,
    validate_key_name,
    validate_machine_name,
    validate_username,
)

COOKIE_NAME = "labcloud_session"
LOGIN_URL = "/login"
HEARTBEAT_STALE_S = 300

log = logging.getLogger(__name__)
TEMPLATES_DIR = Path(__file__).with_name("templates")
STATIC_DIR = Path(__file__).with_name("static")

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

# Unknown usernames still pay one Argon2 verification, so response timing does not
# reveal whether the account exists.
DUMMY_PASSWORD_HASH = hash_password(secrets.token_urlsafe(16))


def _ram_gb(ram_mb: int) -> str:
    return f"{ram_mb / 1024:g}"


def _size_label(machine: sqlite3.Row) -> str:
    return (
        f"{machine['vcpu']} vCPU / {_ram_gb(machine['ram_mb'])} GB"
        f" / {machine['disk_gb']} GB"
    )


def _created_label(created_at: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(created_at))


def _extra_ports(machine: sqlite3.Row) -> list[int]:
    return json.loads(machine["extra_ports"] or "[]")


def _age_label(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds} s ago"
    if seconds < 3600:
        return f"{seconds // 60} min ago"
    return f"{seconds // 3600} h ago"


def _health_label(machine: sqlite3.Row, now: int) -> str:
    checked_at = machine["checked_at"]
    disk_pct = machine["disk_pct"]
    if checked_at is None or disk_pct is None:
        return ""
    age = max(0, now - checked_at)
    return f"Checked {_age_label(age)}, disk {disk_pct} %"


def _heartbeat_warnings(conn: sqlite3.Connection, now: int) -> list[str]:
    warnings = []
    for label, key in (
        ("Provisioner", "provisioner_heartbeat"),
        ("Poller", "poller_heartbeat"),
    ):
        age = repo.heartbeat_age(conn, key, now)
        if age is None:
            warnings.append(f"{label} not running.")
        elif age > HEARTBEAT_STALE_S:
            warnings.append(f"{label} last seen {_age_label(max(0, age))}.")
    return warnings


def _size_key(machine: sqlite3.Row) -> str:
    actual = (machine["vcpu"], machine["ram_mb"], machine["disk_gb"])
    for name, spec in SIZES.items():
        if (spec.vcpu, spec.ram_mb, spec.disk_gb) == actual:
            return name
    return "small"


def _form_values(**fields: str) -> dict[str, str]:
    defaults = {
        "name": "",
        "size": "small",
        "dev_mode": "",
        "vcpu": "1",
        "ram_mb": "1024",
        "disk_gb": "10",
        "ports": "",
        "pubkey": "",
    }
    defaults.update({key: value for key, value in fields.items() if value})
    return defaults


def _flash_url(path: str, message: str) -> str:
    return f"{path}?flash={quote(message, safe='')}"


def _whole_number(raw: str, label: str) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{label} must be a whole number") from None


def _visible_machine(
    conn: sqlite3.Connection, machine_id: int, user: sqlite3.Row
) -> sqlite3.Row:
    machine = repo.get_machine(conn, machine_id)
    if machine is None or machine["state"] == "deleted":
        raise HTTPException(status_code=404, detail="machine not found")
    if user["role"] != "admin" and machine["owner_id"] != user["id"]:
        raise HTTPException(status_code=404, detail="machine not found")
    return machine


def _new_form_response(
    request: Request,
    user: sqlite3.Row,
    conn: sqlite3.Connection,
    error: str | None = None,
    values: dict[str, str] | None = None,
    status_code: int = 200,
    selected_key_ids: list[str] | None = None,
):
    desktop_ready = repo.get_meta(conn, "desktop_image_ready") == "1"
    sizes = size_options(desktop_ready)
    ssh_keys = repo.list_ssh_keys(conn, user["id"])
    used_machines = repo.machine_count_for_user(conn, user["id"])
    settings = request.app.state.settings
    budget_mb = settings.guest_ram_budget_mb
    free_mb = max(0, budget_mb - repo.reserved_ram_mb(conn))
    if selected_key_ids is None:
        selected = {str(key["id"]) for key in ssh_keys}
    else:
        selected = {
            str(value).strip()
            for value in selected_key_ids
            if str(value).strip().isdigit()
        }
    return templates.TemplateResponse(
        request,
        "machine_new.html",
        {
            "user": user,
            "page_title": "New machine",
            "sizes": sizes,
            "values": values or _form_values(),
            "ssh_keys": ssh_keys,
            "selected_key_ids": selected,
            "used_machines": used_machines,
            "per_user_limit": settings.per_user_limit,
            "free_mb": free_mb,
            "free_gb": _ram_gb(free_mb),
            "budget_gb": _ram_gb(budget_mb),
            "any_size_disabled": any(
                spec.ram_mb > free_mb for spec in sizes.values()
            ),
            "error": error,
        },
        status_code=status_code,
    )


def login_required(request: Request) -> sqlite3.Row:
    user = request.state.user
    if user is None:
        if "HX-Request" in request.headers:
            raise HTTPException(
                status_code=401,
                detail="login required",
                headers={"HX-Redirect": LOGIN_URL},
            )
        raise HTTPException(
            status_code=303, detail="login required", headers={"Location": LOGIN_URL}
        )
    return user


def admin_required(user: sqlite3.Row = Depends(login_required)) -> sqlite3.Row:
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="admin only")
    return user


def verify_csrf(request: Request, csrf: str | None = Form(None)) -> None:
    if not csrf or not secrets.compare_digest(
        csrf.encode("utf-8"), request.state.csrf.encode("utf-8")
    ):
        raise HTTPException(status_code=400, detail="invalid CSRF token")


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _set_session_cookie(
    response: Response,
    settings: Settings,
    user_id: int,
    csrf: str,
    epoch: int,
) -> None:
    response.set_cookie(
        COOKIE_NAME,
        encode_session(settings.session_secret, user_id, csrf, epoch=epoch),
        max_age=SESSION_MAX_AGE_S,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    configure_logging("web")
    settings = settings or load_settings()
    limiter = LoginLimiter()
    app = FastAPI(
        title="LabCloud", openapi_url=None, docs_url=None, redoc_url=None
    )
    app.state.settings = settings
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    def error_response(
        request: Request,
        status_code: int,
        message: str,
        headers: dict[str, str] | None = None,
    ):
        return templates.TemplateResponse(
            request,
            "error.html",
            {
                "user": getattr(request.state, "user", None),
                "page_title": "Error",
                "status_code": status_code,
                "message": message,
            },
            status_code=status_code,
            headers=headers or None,
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException):
        headers = dict(exc.headers or {})
        location = None
        for key in list(headers):
            if key.lower() == "location":
                location = headers.pop(key)
        if exc.status_code == 303 and location:
            return RedirectResponse(location, status_code=303, headers=headers or None)
        message = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
        return error_response(request, exc.status_code, message, headers)

    @app.exception_handler(RequestValidationError)
    async def request_validation_error(request: Request, exc: RequestValidationError):
        return error_response(request, 400, "Invalid request.")

    @app.exception_handler(OverflowError)
    async def overflow_error(request: Request, exc: OverflowError):
        return error_response(request, 400, "Invalid request.")

    @app.middleware("http")
    async def load_session(request: Request, call_next):
        request.state.user = None
        request.state.csrf = ""
        request_id = str(uuid.uuid4())
        token = request.cookies.get(COOKIE_NAME)
        data = decode_session(settings.session_secret, token) if token else None
        conn = connect(settings.db_path)
        try:
            request.state.heartbeat_warnings = _heartbeat_warnings(
                conn, int(time.time())
            )
            user = get_user(conn, data["uid"]) if data is not None else None
        finally:
            conn.close()
        if (
            user is not None
            and not user["disabled"]
            and data["epoch"] == user["session_epoch"]
        ):
            request.state.user = user
            request.state.csrf = data["csrf"]
            path = request.url.path
            if (
                user["must_change_password"]
                and path not in ("/account/password", "/logout")
                and not path.startswith("/static/")
            ):
                redirect = RedirectResponse("/account/password", status_code=303)
                redirect.headers["X-Frame-Options"] = "DENY"
                return redirect
        response = await call_next(request)
        response.headers["X-Frame-Options"] = "DENY"
        user = request.state.user
        log.info(
            "request",
            extra={
                "fields": {
                    "request_id": request_id,
                    "method": request.method,
                    "path": request.url.path,
                    "status": response.status_code,
                    "user_id": user["id"] if user is not None else None,
                }
            },
        )
        return response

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
            # One Argon2 run pads the refusal so timing does not reveal the limit.
            try:
                verify_password(password, DUMMY_PASSWORD_HASH)
            except Exception:
                pass
            raise HTTPException(
                status_code=429,
                detail="Too many login attempts. Wait 5 minutes, then try again.",
            )
        limiter.fail(key, now)

        user = get_user_by_username(conn, username)
        password_hash = user["password_hash"] if user is not None else DUMMY_PASSWORD_HASH
        password_ok = verify_password(password, password_hash)
        if user is None or not password_ok or user["disabled"]:
            add_audit(
                conn,
                user["id"] if user is not None else None,
                "login_failed",
                detail=_client_ip(request),
            )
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
        add_audit(conn, user["id"], "login")
        target = "/account/password" if user["must_change_password"] else "/machines"
        response = RedirectResponse(target, status_code=303)
        _set_session_cookie(
            response, settings, user["id"], csrf, user["session_epoch"]
        )
        return response

    @app.post("/logout")
    def logout(
        _user: sqlite3.Row = Depends(login_required),
        conn: sqlite3.Connection = Depends(db_conn),
        _csrf: None = Depends(verify_csrf),
    ):
        repo.bump_session_epoch(conn, _user["id"])
        response = RedirectResponse(LOGIN_URL, status_code=303)
        response.delete_cookie(COOKIE_NAME)
        return response

    def password_page(
        request: Request,
        user: sqlite3.Row,
        *,
        error: str | None = None,
        status_code: int = 200,
    ):
        return templates.TemplateResponse(
            request,
            "account_password.html",
            {
                "user": user,
                "page_title": "Password",
                "forced": bool(user["must_change_password"]),
                "error": error,
            },
            status_code=status_code,
        )

    @app.get("/account/password")
    def account_password(
        request: Request,
        user: sqlite3.Row = Depends(login_required),
    ):
        return password_page(request, user)

    @app.post("/account/password")
    def account_password_submit(
        request: Request,
        current_password: str = Form(""),
        new_password: str = Form(""),
        confirm_password: str = Form(""),
        user: sqlite3.Row = Depends(login_required),
        conn: sqlite3.Connection = Depends(db_conn),
        _csrf: None = Depends(verify_csrf),
    ):
        forced = bool(user["must_change_password"])
        if not forced and not verify_password(current_password, user["password_hash"]):
            error = "Current password is incorrect."
        elif len(new_password) < MIN_PASSWORD_LEN:
            error = f"New password must be at least {MIN_PASSWORD_LEN} characters."
        elif new_password != confirm_password:
            error = "The new passwords do not match."
        elif verify_password(new_password, user["password_hash"]):
            error = "New password must differ from the current password."
        else:
            error = None
        if error is not None:
            return password_page(request, user, error=error, status_code=400)

        epoch = repo.update_user_password(
            conn, user["id"], hash_password(new_password)
        )
        add_audit(conn, user["id"], "password_change")
        response = RedirectResponse(
            _flash_url("/machines", "Password changed."), status_code=303
        )
        _set_session_cookie(
            response, settings, user["id"], new_csrf_token(), epoch
        )
        return response

    def keys_page(
        request: Request,
        user: sqlite3.Row,
        conn: sqlite3.Connection,
        *,
        error: str | None = None,
        status_code: int = 200,
    ):
        rows = [
            {
                "id": row["id"],
                "name": row["name"],
                "fingerprint": row["fingerprint"],
                "created": _created_label(row["created_at"]),
            }
            for row in repo.list_ssh_keys(conn, user["id"])
        ]
        return templates.TemplateResponse(
            request,
            "account_keys.html",
            {
                "user": user,
                "page_title": "SSH keys",
                "keys": rows,
                "error": error,
            },
            status_code=status_code,
        )

    @app.get("/account/keys")
    def account_keys(
        request: Request,
        user: sqlite3.Row = Depends(login_required),
        conn: sqlite3.Connection = Depends(db_conn),
    ):
        return keys_page(request, user, conn)

    @app.post("/account/keys")
    def account_keys_add(
        request: Request,
        name: str = Form(""),
        pubkey: str = Form(""),
        user: sqlite3.Row = Depends(login_required),
        conn: sqlite3.Connection = Depends(db_conn),
        _csrf: None = Depends(verify_csrf),
    ):
        try:
            line, fingerprint = normalize_pubkey(pubkey.strip())
            repo.add_ssh_key(
                conn,
                user_id=user["id"],
                name=validate_key_name(name),
                pubkey=line,
                fingerprint=fingerprint,
            )
        except (ValueError, repo.DuplicateKey) as exc:
            return keys_page(request, user, conn, error=str(exc), status_code=400)
        add_audit(conn, user["id"], "key_add", detail=fingerprint)
        return RedirectResponse(
            _flash_url("/account/keys", "SSH key added."), status_code=303
        )

    @app.post("/account/keys/{key_id}/delete")
    def account_keys_delete(
        key_id: int,
        user: sqlite3.Row = Depends(login_required),
        conn: sqlite3.Connection = Depends(db_conn),
        _csrf: None = Depends(verify_csrf),
    ):
        try:
            key_row = conn.execute(
                "SELECT fingerprint FROM ssh_keys WHERE id = ? AND user_id = ?",
                (key_id, user["id"]),
            ).fetchone()
            repo.delete_ssh_key(conn, user_id=user["id"], key_id=key_id)
        except repo.NotFound:
            raise HTTPException(status_code=404, detail="key not found") from None
        add_audit(
            conn,
            user["id"],
            "key_delete",
            detail=key_row["fingerprint"] if key_row is not None else None,
        )
        return RedirectResponse(
            _flash_url("/account/keys", "SSH key removed."), status_code=303
        )

    @app.get("/machines")
    def machines(
        request: Request,
        user: sqlite3.Row = Depends(login_required),
        conn: sqlite3.Connection = Depends(db_conn),
    ):
        is_admin = user["role"] == "admin"
        now = int(time.time())
        rows = repo.list_machines(conn, None if is_admin else user["id"])
        owners = (
            {row["id"]: row["username"] for row in repo.list_users(conn)}
            if is_admin
            else {}
        )
        machine_ids = [row["id"] for row in rows]
        alerts_by_machine: dict[int, list[dict[str, str]]] = {
            machine_id: [] for machine_id in machine_ids
        }
        if machine_ids:
            marks = ", ".join("?" for _ in machine_ids)
            for alert in conn.execute(
                'SELECT machine_id, "check", severity, detail FROM alerts'
                f" WHERE state = 'firing' AND machine_id IN ({marks}) ORDER BY id",
                machine_ids,
            ):
                alerts_by_machine[alert["machine_id"]].append(
                    {
                        "check": alert["check"],
                        "severity": alert["severity"],
                        "detail": alert["detail"] or "",
                    }
                )
        items = [
            {
                "id": row["id"],
                "name": row["name"],
                "state": row["state"],
                "size": _size_label(row),
                "ssh_port": row["ssh_port"],
                "created": _created_label(row["created_at"]),
                "owner": owners.get(row["owner_id"], ""),
                "alerts": alerts_by_machine[row["id"]],
                "ssh_unreachable": any(
                    alert["check"] == "reachable"
                    for alert in alerts_by_machine[row["id"]]
                ),
                "health": _health_label(row, now),
            }
            for row in rows
        ]
        poll_machines = any(
            row["state"] in ("creating", "deleting") for row in rows
        )
        used_machines = repo.machine_count_for_user(conn, user["id"])
        budget_mb = settings.guest_ram_budget_mb
        free_mb = max(0, budget_mb - repo.reserved_ram_mb(conn))
        return templates.TemplateResponse(
            request,
            "machines.html",
            {
                "user": user,
                "page_title": "Machines",
                "machines": items,
                "is_admin": is_admin,
                "poll_machines": poll_machines,
                "used_machines": used_machines,
                "per_user_limit": settings.per_user_limit,
                "free_gb": _ram_gb(free_mb),
                "budget_gb": _ram_gb(budget_mb),
            },
        )

    @app.get("/machines/new")
    def machine_new(
        request: Request,
        name: str = "",
        size: str = "",
        user: sqlite3.Row = Depends(login_required),
        conn: sqlite3.Connection = Depends(db_conn),
    ):
        values = _form_values(name=name.strip(), size=size or "small")
        if values["size"] not in SIZES:
            values["size"] = "small"
        return _new_form_response(request, user, conn, values=values)

    @app.post("/machines")
    def machine_create(
        request: Request,
        name: str = Form(""),
        size: str = Form("small"),
        dev_mode: str | None = Form(None),
        vcpu: str = Form(""),
        ram_mb: str = Form(""),
        disk_gb: str = Form(""),
        ports: str = Form(""),
        pubkey: str = Form(""),
        key_ids: list[str] = Form([]),
        user: sqlite3.Row = Depends(login_required),
        conn: sqlite3.Connection = Depends(db_conn),
        _csrf: None = Depends(verify_csrf),
    ):
        values = _form_values(
            name=name,
            size=size,
            dev_mode=dev_mode or "",
            vcpu=vcpu,
            ram_mb=ram_mb,
            disk_gb=disk_gb,
            ports=ports,
            pubkey=pubkey,
        )
        try:
            clean_name = validate_machine_name(name)
            port_list = parse_ports(ports)
            size = size or "small"
            image = "desktop" if size == "desktop" else "base"
            if image == "desktop" and repo.get_meta(conn, "desktop_image_ready") != "1":
                raise ValueError("desktop size is not available")
            if dev_mode:
                machine_size = validate_dev(
                    _whole_number(vcpu, "vCPU count"),
                    _whole_number(ram_mb, "RAM (MB)"),
                    _whole_number(disk_gb, "disk (GB)"),
                    port_list,
                )
            else:
                machine_size = resolve_size(size)
            selected = [int(k) for k in key_ids if k.strip().isdigit()]
            rows = []
            if selected:
                rows = repo.get_ssh_keys_by_ids(conn, user["id"], selected)
                if len(rows) != len(set(selected)):
                    raise ValueError("Select from your own saved SSH keys")
            keys_by_fingerprint: dict[str, str] = {}
            for row in rows:
                keys_by_fingerprint.setdefault(row["fingerprint"], row["pubkey"])
            if pubkey.strip():
                pasted_line, pasted_fingerprint = normalize_pubkey(pubkey.strip())
                keys_by_fingerprint.setdefault(pasted_fingerprint, pasted_line)
            if not keys_by_fingerprint:
                raise ValueError("Select at least one SSH key")
            authorized_keys = list(keys_by_fingerprint.values())
            key_line = authorized_keys[0]
            fingerprint = ", ".join(keys_by_fingerprint)
            machine_id, _job_id = repo.create_machine(
                conn,
                owner_id=user["id"],
                name=clean_name,
                size=machine_size,
                pubkey=key_line,
                fingerprint=fingerprint,
                authorized_keys=authorized_keys,
                ports=port_list,
                ssh_user=user["username"],
                now=int(time.time()),
                image=image,
                bypass_user_limit=user["role"] == "admin",
                images_dir=settings.images_dir,
                limits=repo.Limits(
                    per_user_limit=settings.per_user_limit,
                    ram_budget_mb=settings.guest_ram_budget_mb,
                    port_start=settings.ssh_port_start,
                    port_end=settings.ssh_port_end,
                ),
            )
        except ValueError as exc:
            return _new_form_response(
                request,
                user,
                conn,
                f"{exc}. Adjust the value and try again.",
                values,
                400,
                key_ids,
            )
        except repo.QuotaExceeded:
            return _new_form_response(
                request,
                user,
                conn,
                "Quota reached: this machine would exceed the per-user machine limit"
                " or the host RAM budget. Delete a machine, then try again.",
                values,
                400,
                key_ids,
            )
        except repo.DuplicateMachineName:
            return _new_form_response(
                request,
                user,
                conn,
                f"The name {name.strip()!r} is already used by one of your machines,"
                " including deleted machines. Choose another name.",
                values,
                400,
                key_ids,
            )
        except repo.NoFreePort:
            return _new_form_response(
                request,
                user,
                conn,
                "No SSH port is free. Delete a machine to release a port, then try again.",
                values,
                400,
                key_ids,
            )

        add_audit(conn, user["id"], "create", machine_id)
        return RedirectResponse(f"/machines/{machine_id}", status_code=303)

    @app.get("/machines/{machine_id}")
    def machine_detail(
        machine_id: int,
        request: Request,
        user: sqlite3.Row = Depends(login_required),
        conn: sqlite3.Connection = Depends(db_conn),
    ):
        machine = _visible_machine(conn, machine_id, user)
        owner = repo.get_user(conn, machine["owner_id"])
        alerts = conn.execute(
            'SELECT "check", severity, detail, first_seen FROM alerts'
            " WHERE machine_id = ? AND state = 'firing' ORDER BY id",
            (machine_id,),
        ).fetchall()
        ssh_host = settings.ssh_host or "localhost"
        ssh_command = (
            f"ssh -p {machine['ssh_port']}"
            f" -o HostKeyAlias=labcloud-{machine['id']}"
            f" {machine['ssh_user']}@{ssh_host}"
            if machine["ssh_port"] is not None
            else ""
        )
        ssh_unreachable = any(alert["check"] == "reachable" for alert in alerts)
        extra_ports = _extra_ports(machine)
        tunnel_commands = [
            f"ssh -N -L {port}:localhost:{port} -p {machine['ssh_port']}"
            f" {machine['ssh_user']}@{ssh_host}"
            for port in extra_ports
            if machine["ssh_port"] is not None
        ]
        return templates.TemplateResponse(
            request,
            "machine_detail.html",
            {
                "user": user,
                "page_title": machine["name"],
                "machine": machine,
                "size": _size_label(machine),
                "created": _created_label(machine["created_at"]),
                "extra_ports": extra_ports,
                "ssh_command": ssh_command,
                "ssh_host_warning": not bool(settings.ssh_host),
                "ssh_unreachable": ssh_unreachable,
                "alerts": alerts,
                "is_admin": user["role"] == "admin",
                "owner": owner["username"] if owner is not None else "unknown",
                "tunnel_commands": tunnel_commands,
            },
        )

    @app.get("/machines/{machine_id}/console")
    def machine_console(
        machine_id: int,
        request: Request,
        user: sqlite3.Row = Depends(login_required),
        conn: sqlite3.Connection = Depends(db_conn),
    ):
        machine = _visible_machine(conn, machine_id, user)
        if machine["state"] != "running":
            raise HTTPException(
                status_code=409,
                detail=(
                    "Cannot open the console: the machine is"
                    f" {machine['state']}, not running."
                ),
            )
        if machine["vnc_port"] is None:
            raise HTTPException(
                status_code=409,
                detail="Cannot open the console: no VNC port is assigned yet.",
            )
        token = repo.create_console_token(
            conn,
            machine_id=machine_id,
            user_id=user["id"],
            now=int(time.time()),
        )
        add_audit(conn, user["id"], "console_open", machine_id)
        # The token never goes in a URL; the viewer sends it as a subprotocol.
        ws_path = f"/machines/{machine_id}/console/ws"
        page = templates.TemplateResponse(
            request,
            "console.html",
            {
                "user": user,
                "page_title": f"{machine['name']} console",
                "machine": machine,
                "token": token,
                "ws_path": ws_path,
            },
        )
        # The page carries the console token; never let a proxy or browser cache it.
        page.headers["Cache-Control"] = "no-store"
        return page

    @app.websocket("/machines/{machine_id}/console/ws")
    async def machine_console_ws(websocket: WebSocket, machine_id: int):
        offered = list(websocket.scope.get("subprotocols") or [])
        # The HTTP session middleware skips websocket scopes, so read the cookie here.
        data = decode_session(
            settings.session_secret, websocket.cookies.get(COOKIE_NAME, "")
        )
        port: int | None = None
        reject = 0
        conn = connect(settings.db_path)
        try:
            user = get_user(conn, data["uid"]) if data is not None else None
            if user is not None and (
                data["epoch"] != user["session_epoch"]
                or user["must_change_password"]
                or user["disabled"]
            ):
                user = None
            machine = repo.get_machine(conn, machine_id) if user is not None else None
            if user is None:
                reject = 4401
            elif machine is None or machine["state"] == "deleted":
                reject = 4404
            elif user["role"] != "admin" and machine["owner_id"] != user["id"]:
                reject = 4401
            elif not repo.consume_console_token(
                conn,
                token_from_subprotocols(offered),
                machine_id,
                user["id"],
                int(time.time()),
            ):
                reject = 4401
            elif machine["state"] != "running":
                reject = 4409
            elif machine["vnc_port"] is None:
                reject = 1011
            else:
                port = machine["vnc_port"]
        finally:
            conn.close()

        # A close before accept turns into an HTTP 403, so the codes only reach
        # the client after a normal handshake.
        await websocket.accept(
            subprotocol=BINARY_SUBPROTOCOL if BINARY_SUBPROTOCOL in offered else None
        )
        if reject:
            await websocket.close(code=reject)
            return
        try:
            await bridge(websocket, "127.0.0.1", port)
        except OSError:
            log.warning(
                "vnc bridge failed", extra={"fields": {"machine_id": machine_id}}
            )
            if websocket.client_state == WebSocketState.CONNECTED:
                await websocket.close(code=1011)
            return
        except RuntimeError:
            # send_bytes after an abrupt disconnect; the client is already gone.
            log.info(
                "vnc bridge stopped", extra={"fields": {"machine_id": machine_id}}
            )
            return
        # The peer already sent websocket.disconnect on a normal close; a second
        # close frame makes uvicorn raise "Unexpected ASGI message".
        if websocket.client_state == WebSocketState.CONNECTED:
            await websocket.close(code=1000)

    @app.get("/machines/{machine_id}/status")
    def machine_status(
        machine_id: int,
        request: Request,
        user: sqlite3.Row = Depends(login_required),
        conn: sqlite3.Connection = Depends(db_conn),
    ):
        machine = repo.get_machine(conn, machine_id)
        if machine is None or (
            user["role"] != "admin" and machine["owner_id"] != user["id"]
        ):
            raise HTTPException(status_code=404, detail="machine not found")
        # Deleted rows stay visible here so the final poll renders a terminal
        # fragment and stops instead of looping on a 404.
        headers = {}
        if machine["state"] == "deleted":
            headers["HX-Redirect"] = "/machines"
        elif machine["state"] not in ("creating", "deleting"):
            headers["HX-Refresh"] = "true"
        return templates.TemplateResponse(
            request,
            "_status.html",
            {"user": user, "machine": machine},
            headers=headers,
        )

    @app.post("/machines/{machine_id}/delete")
    def machine_delete(
        machine_id: int,
        user: sqlite3.Row = Depends(login_required),
        conn: sqlite3.Connection = Depends(db_conn),
        _csrf: None = Depends(verify_csrf),
    ):
        try:
            repo.request_delete(
                conn,
                machine_id,
                user["id"],
                user["role"] == "admin",
                int(time.time()),
            )
        except (repo.NotFound, repo.Forbidden):
            raise HTTPException(status_code=404, detail="machine not found") from None
        add_audit(conn, user["id"], "delete", machine_id)
        return RedirectResponse("/machines", status_code=303)

    def _lifecycle_redirect(machine_id: int, success: str):
        return RedirectResponse(
            _flash_url(f"/machines/{machine_id}", success), status_code=303
        )

    @app.post("/machines/{machine_id}/stop")
    def machine_stop(
        machine_id: int,
        user: sqlite3.Row = Depends(login_required),
        conn: sqlite3.Connection = Depends(db_conn),
        _csrf: None = Depends(verify_csrf),
    ):
        _visible_machine(conn, machine_id, user)
        try:
            repo.request_stop(conn, machine_id)
        except repo.NotFound:
            raise HTTPException(
                status_code=409, detail="Only a running machine can be stopped."
            ) from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        return _lifecycle_redirect(machine_id, "Stop requested.")

    @app.post("/machines/{machine_id}/start")
    def machine_start(
        machine_id: int,
        user: sqlite3.Row = Depends(login_required),
        conn: sqlite3.Connection = Depends(db_conn),
        _csrf: None = Depends(verify_csrf),
    ):
        _visible_machine(conn, machine_id, user)
        limits = repo.Limits(
            per_user_limit=settings.per_user_limit,
            ram_budget_mb=settings.guest_ram_budget_mb,
            port_start=settings.ssh_port_start,
            port_end=settings.ssh_port_end,
        )
        try:
            repo.request_start(conn, machine_id, limits)
        except repo.QuotaExceeded:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Quota reached: not enough host RAM is free to start this"
                    " machine. Stop another machine, then try again."
                ),
            ) from None
        except repo.NotFound:
            raise HTTPException(
                status_code=409, detail="Only a stopped machine can be started."
            ) from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        return _lifecycle_redirect(machine_id, "Start requested.")

    @app.post("/machines/{machine_id}/restart")
    def machine_restart(
        machine_id: int,
        user: sqlite3.Row = Depends(login_required),
        conn: sqlite3.Connection = Depends(db_conn),
        _csrf: None = Depends(verify_csrf),
    ):
        _visible_machine(conn, machine_id, user)
        try:
            repo.request_restart(conn, machine_id)
        except repo.NotFound:
            raise HTTPException(
                status_code=409, detail="Only a running machine can be restarted."
            ) from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        return _lifecycle_redirect(machine_id, "Restart requested.")

    @app.post("/machines/{machine_id}/create-again")
    def machine_create_again(
        machine_id: int,
        user: sqlite3.Row = Depends(login_required),
        conn: sqlite3.Connection = Depends(db_conn),
        _csrf: None = Depends(verify_csrf),
    ):
        machine = _visible_machine(conn, machine_id, user)
        if machine["state"] != "failed":
            raise HTTPException(
                status_code=409,
                detail="Only a failed machine can be created again.",
            )
        size = _size_key(machine)
        try:
            original = repo.release_failed_name(conn, machine_id)
        except repo.NotFound:
            raise HTTPException(
                status_code=409,
                detail="Only a failed machine can be created again.",
            ) from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        target = (
            f"/machines/new?name={quote(original, safe='')}"
            f"&size={quote(size, safe='')}"
        )
        return RedirectResponse(target, status_code=303)

    @app.post("/keys/preview")
    def key_preview(
        pubkey: str = Form(""),
        _user: sqlite3.Row = Depends(login_required),
        _csrf: None = Depends(verify_csrf),
    ):
        try:
            _line, fingerprint = normalize_pubkey(pubkey.strip())
        except ValueError as exc:
            return HTMLResponse(
                f'<span class="field-error">{html.escape(str(exc))}</span>'
            )
        return HTMLResponse(
            '<span class="key-fingerprint">Fingerprint'
            f" <code>{html.escape(fingerprint)}</code></span>"
        )

    def users_page(
        request: Request,
        user: sqlite3.Row,
        conn: sqlite3.Connection,
        *,
        created_credentials: dict[str, str] | None = None,
        error: str | None = None,
        status_code: int = 200,
    ):
        rows = [
            {
                "id": row["id"],
                "username": row["username"],
                "role": row["role"],
                "must_change_password": row["must_change_password"],
                "disabled": row["disabled"],
                "machines": repo.machine_count_for_user(conn, row["id"]),
            }
            for row in repo.list_users(conn)
        ]
        response = templates.TemplateResponse(
            request,
            "admin_users.html",
            {
                "user": user,
                "page_title": "Users",
                "users": rows,
                "created_credentials": created_credentials,
                "error": error,
            },
            status_code=status_code,
        )
        if created_credentials:
            # The page shows a one-time password; never let it be cached.
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/admin/users")
    def admin_users(
        request: Request,
        user: sqlite3.Row = Depends(admin_required),
        conn: sqlite3.Connection = Depends(db_conn),
    ):
        return users_page(request, user, conn)

    @app.post("/admin/users")
    def admin_create_user(
        request: Request,
        username: str = Form(""),
        user: sqlite3.Row = Depends(admin_required),
        conn: sqlite3.Connection = Depends(db_conn),
        _csrf: None = Depends(verify_csrf),
    ):
        try:
            clean = validate_username(username.strip())
        except ValueError as exc:
            return users_page(
                request, user, conn, error=str(exc), status_code=400
            )
        otp = generate_one_time_password()
        try:
            repo.create_user(
                conn,
                clean,
                hash_password(otp),
                role="user",
                must_change_password=True,
            )
        except repo.DuplicateUser:
            return users_page(
                request,
                user,
                conn,
                error=f"User {clean} already exists.",
                status_code=400,
            )
        add_audit(conn, user["id"], "user_create", detail=clean)
        return users_page(
            request,
            user,
            conn,
            created_credentials={"username": clean, "password": otp},
        )

    @app.post("/admin/users/{target_id}/reset-password")
    def admin_reset_password(
        request: Request,
        target_id: int,
        user: sqlite3.Row = Depends(admin_required),
        conn: sqlite3.Connection = Depends(db_conn),
        _csrf: None = Depends(verify_csrf),
    ):
        target = repo.get_user(conn, target_id)
        if target is None:
            raise HTTPException(status_code=404, detail="user not found")
        if target_id == user["id"]:
            raise HTTPException(
                status_code=400, detail="cannot reset your own password"
            )
        otp = generate_one_time_password()
        repo.update_user_password(
            conn, target_id, hash_password(otp), must_change=True
        )
        add_audit(conn, user["id"], "password_reset", detail=target["username"])
        return users_page(
            request,
            user,
            conn,
            created_credentials={"username": target["username"], "password": otp},
        )

    def _set_disabled(
        target_id: int,
        disabled: bool,
        user: sqlite3.Row,
        conn: sqlite3.Connection,
    ):
        target = repo.get_user(conn, target_id)
        if target is None:
            raise HTTPException(status_code=404, detail="user not found")
        try:
            repo.set_user_disabled(
                conn, target_id, disabled, actor_id=user["id"]
            )
        except repo.NotFound:
            raise HTTPException(status_code=404, detail="user not found") from None
        except repo.Forbidden:
            raise HTTPException(
                status_code=400, detail="cannot disable your own account"
            ) from None
        action = "user_disable" if disabled else "user_enable"
        add_audit(conn, user["id"], action, detail=target["username"])
        message = "User disabled." if disabled else "User enabled."
        return RedirectResponse(_flash_url("/admin/users", message), status_code=303)

    @app.post("/admin/users/{target_id}/disable")
    def admin_disable_user(
        request: Request,
        target_id: int,
        user: sqlite3.Row = Depends(admin_required),
        conn: sqlite3.Connection = Depends(db_conn),
        _csrf: None = Depends(verify_csrf),
    ):
        return _set_disabled(target_id, True, user, conn)

    @app.post("/admin/users/{target_id}/enable")
    def admin_enable_user(
        request: Request,
        target_id: int,
        user: sqlite3.Row = Depends(admin_required),
        conn: sqlite3.Connection = Depends(db_conn),
        _csrf: None = Depends(verify_csrf),
    ):
        return _set_disabled(target_id, False, user, conn)

    @app.get("/admin/audit")
    def admin_audit(
        request: Request,
        user: sqlite3.Row = Depends(admin_required),
        conn: sqlite3.Connection = Depends(db_conn),
    ):
        rows = [
            {
                "at": _created_label(row["at"]),
                "username": row["username"] or "",
                "action": row["action"],
                "machine_name": row["machine_name"] or "",
                "detail": row["detail"] or "",
            }
            for row in repo.list_audit(conn, 200)
        ]
        return templates.TemplateResponse(
            request,
            "admin_audit.html",
            {"user": user, "page_title": "Audit", "rows": rows},
        )

    return app
