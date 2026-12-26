"""Repository layer: users, machines, quotas, ports and the job queue."""

from __future__ import annotations

import hashlib
import json
import secrets
import socket
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from labcloud.config import (
    DEFAULT_GUEST_RAM_BUDGET_MB,
    DEFAULT_PER_USER_LIMIT,
    DEFAULT_SSH_PORT_END,
    DEFAULT_SSH_PORT_START,
)
from labcloud.validate import MachineSize

QUOTA_STATES = ("creating", "running", "stopped")
RAM_STATES = ("creating", "running")
CLOSED_STATES = ("deleting", "deleted")
MACHINE_NAME_MAX_LEN = 32


@dataclass(frozen=True)
class Limits:
    """Quota and host-port bounds, usually built from Settings."""

    per_user_limit: int = DEFAULT_PER_USER_LIMIT
    ram_budget_mb: int = DEFAULT_GUEST_RAM_BUDGET_MB
    port_start: int = DEFAULT_SSH_PORT_START
    port_end: int = DEFAULT_SSH_PORT_END


class QuotaExceeded(Exception):
    """The per-user machine limit or the global RAM budget is exhausted."""


class DuplicateMachineName(Exception):
    """The owner already has a machine with this name."""


class NoFreePort(Exception):
    """Every SSH host port is taken."""


class DuplicateUser(Exception):
    """The username is already taken."""


class DuplicateKey(Exception):
    """This account already has a key with the same fingerprint."""


class NotFound(Exception):
    """The requested row does not exist or is already closed."""


class Forbidden(Exception):
    """The user may not perform this action."""


def _now(now: int | None) -> int:
    return int(time.time()) if now is None else now


def _placeholders(values) -> str:
    return ", ".join("?" for _ in values)


def create_user(
    conn: sqlite3.Connection,
    username: str,
    password_hash: str,
    role: str = "user",
    now: int | None = None,
    *,
    must_change_password: bool = False,
) -> int:
    """Insert a user and return its id. The caller commits.

    Raises DuplicateUser when the username is taken.
    """
    try:
        cursor = conn.execute(
            "INSERT INTO users (username, password_hash, role, must_change_password,"
            " created_at) VALUES (?, ?, ?, ?, ?)",
            (
                username,
                password_hash,
                role,
                1 if must_change_password else 0,
                _now(now),
            ),
        )
    except sqlite3.IntegrityError as exc:
        raise DuplicateUser(f"user {username!r} already exists") from exc
    return cursor.lastrowid


def get_user_by_username(conn: sqlite3.Connection, username: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()


def update_user_password(
    conn: sqlite3.Connection,
    user_id: int,
    password_hash: str,
    *,
    must_change: bool = False,
) -> int:
    """Set a new password hash, bump the session epoch and return the new epoch.

    The caller commits. Bumping the epoch invalidates every cookie minted
    before the change.
    """
    row = conn.execute(
        "UPDATE users"
        " SET password_hash = ?, must_change_password = ?, session_epoch = session_epoch + 1"
        " WHERE id = ?"
        " RETURNING session_epoch",
        (password_hash, 1 if must_change else 0, user_id),
    ).fetchone()
    if row is None:
        raise NotFound(f"user {user_id} not found")
    return row["session_epoch"]


def bump_session_epoch(conn: sqlite3.Connection, user_id: int) -> int:
    """Bump the session epoch and return the new value. The caller commits."""
    row = conn.execute(
        "UPDATE users SET session_epoch = session_epoch + 1"
        " WHERE id = ?"
        " RETURNING session_epoch",
        (user_id,),
    ).fetchone()
    if row is None:
        raise NotFound(f"user {user_id} not found")
    return row["session_epoch"]


def set_user_disabled(
    conn: sqlite3.Connection,
    user_id: int,
    disabled: bool,
    *,
    actor_id: int | None = None,
) -> None:
    """Disable or enable a user. Disabling bumps the session epoch."""
    target = get_user(conn, user_id)
    if target is None:
        raise NotFound(f"user {user_id} not found")
    if disabled and (
        actor_id == user_id or (actor_id is None and target["role"] == "admin")
    ):
        raise Forbidden(f"cannot disable user {user_id}")
    cursor = conn.execute(
        "UPDATE users SET disabled = ?, session_epoch = session_epoch + ? WHERE id = ?",
        (1 if disabled else 0, 1 if disabled else 0, user_id),
    )
    if cursor.rowcount == 0:
        raise NotFound(f"user {user_id} not found")


def get_user(conn: sqlite3.Connection, user_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()


def list_users(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM users ORDER BY id").fetchall()


def machine_count_for_user(conn: sqlite3.Connection, owner_id: int) -> int:
    sql = (
        "SELECT COUNT(*) FROM machines WHERE owner_id = ?"
        f" AND state IN ({_placeholders(QUOTA_STATES)})"
    )
    return conn.execute(sql, (owner_id, *QUOTA_STATES)).fetchone()[0]


def reserved_ram_mb(conn: sqlite3.Connection) -> int:
    sql = (
        "SELECT COALESCE(SUM(ram_mb), 0) FROM machines"
        f" WHERE state IN ({_placeholders(RAM_STATES)})"
    )
    return conn.execute(sql, RAM_STATES).fetchone()[0]


def _port_bindable(port: int) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("0.0.0.0", port))
    except OSError:
        return False
    finally:
        sock.close()
    return True


def _find_free_port(conn: sqlite3.Connection, limits: Limits) -> int | None:
    used = {
        row["ssh_port"]
        for row in conn.execute("SELECT ssh_port FROM machines WHERE ssh_port IS NOT NULL")
    }
    return next(
        (
            port
            for port in range(limits.port_start, limits.port_end + 1)
            if port not in used and _port_bindable(port)
        ),
        None,
    )


def create_machine(
    conn: sqlite3.Connection,
    *,
    owner_id: int,
    name: str,
    size: MachineSize,
    pubkey: str,
    fingerprint: str,
    authorized_keys: list[str] | None = None,
    ports: list[int],
    ssh_user: str,
    now: int,
    image: str = "base",
    bypass_user_limit: bool = False,
    limits: Limits | None = None,
    images_dir: Path | None = None,
    volume_path: str | Path | None = None,
    seed_path: str | Path | None = None,
) -> tuple[int, int]:
    limits = limits or Limits()
    conn.execute("BEGIN IMMEDIATE")
    try:
        if conn.execute(
            "SELECT 1 FROM machines WHERE owner_id = ? AND name = ?", (owner_id, name)
        ).fetchone():
            raise DuplicateMachineName(f"machine {name!r} already exists")
        if not bypass_user_limit and machine_count_for_user(conn, owner_id) >= limits.per_user_limit:
            raise QuotaExceeded(f"user {owner_id} already has {limits.per_user_limit} machines")
        ram_mb = reserved_ram_mb(conn) + size.ram_mb
        if ram_mb > limits.ram_budget_mb:
            raise QuotaExceeded(
                f"RAM budget exceeded: {ram_mb} MB > {limits.ram_budget_mb} MB"
            )
        ssh_port = _find_free_port(conn, limits)
        if ssh_port is None:
            raise NoFreePort(
                f"no free SSH port in {limits.port_start}-{limits.port_end}"
            )
        domain_uuid = str(uuid.uuid4())
        if images_dir is not None:
            if volume_path is None:
                volume_path = Path(images_dir) / f"{domain_uuid}.qcow2"
            if seed_path is None:
                seed_path = Path(images_dir) / f"{domain_uuid}-seed.iso"
        machine_id = conn.execute(
            "INSERT INTO machines (owner_id, name, state, vcpu, ram_mb, disk_gb, image,"
            " ssh_port, vnc_password, ssh_user, pubkey, authorized_keys, pubkey_fingerprint,"
            " extra_ports, domain_uuid, volume_path, seed_path, autostart, created_at)"
            " VALUES (?, ?, 'creating', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)",
            (
                owner_id,
                name,
                size.vcpu,
                size.ram_mb,
                size.disk_gb,
                image,
                ssh_port,
                secrets.token_urlsafe(6),
                ssh_user,
                pubkey,
                json.dumps(authorized_keys if authorized_keys is not None else [pubkey]),
                fingerprint,
                json.dumps(ports),
                domain_uuid,
                str(volume_path) if volume_path is not None else None,
                str(seed_path) if seed_path is not None else None,
                now,
            ),
        ).lastrowid
        job_id = conn.execute(
            "INSERT INTO jobs (machine_id, kind, state, created_at) VALUES (?, 'create', 'queued', ?)",
            (machine_id, now),
        ).lastrowid
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return machine_id, job_id


def get_machine(conn: sqlite3.Connection, machine_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM machines WHERE id = ?", (machine_id,)).fetchone()


def list_machines(
    conn: sqlite3.Connection, owner_id: int | None, include_deleted: bool = False
) -> list[sqlite3.Row]:
    clauses = []
    params: list[int] = []
    if owner_id is not None:
        clauses.append("owner_id = ?")
        params.append(owner_id)
    if not include_deleted:
        clauses.append("deleted_at IS NULL")
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    return conn.execute(f"SELECT * FROM machines{where} ORDER BY id", params).fetchall()


def _machine_columns(conn: sqlite3.Connection) -> set[str]:
    return {row["name"] for row in conn.execute("PRAGMA table_info(machines)")}


def set_machine(
    conn: sqlite3.Connection, machine_id: int, state: str, now: int, **fields
) -> None:
    if state == "deleted":
        fields.setdefault("deleted_at", now)
    unknown = set(fields) - _machine_columns(conn)
    if unknown:
        raise ValueError(f"unknown machine field: {', '.join(sorted(unknown))}")
    assignments = ["state = ?"]
    params: list = [state]
    for column, value in fields.items():
        assignments.append(f"{column} = ?")
        params.append(value)
    params.append(machine_id)
    cursor = conn.execute(
        f"UPDATE machines SET {', '.join(assignments)} WHERE id = ?", params
    )
    if cursor.rowcount == 0:
        raise NotFound(f"machine {machine_id} not found")


def free_port(conn: sqlite3.Connection, machine_id: int) -> None:
    cursor = conn.execute("UPDATE machines SET ssh_port = NULL WHERE id = ?", (machine_id,))
    if cursor.rowcount == 0:
        raise NotFound(f"machine {machine_id} not found")


def request_delete(
    conn: sqlite3.Connection, machine_id: int, user_id: int, is_admin: bool, now: int
) -> int:
    conn.execute("BEGIN IMMEDIATE")
    try:
        machine = get_machine(conn, machine_id)
        if machine is None or machine["state"] in CLOSED_STATES:
            raise NotFound(f"machine {machine_id} not found")
        if not is_admin and machine["owner_id"] != user_id:
            raise Forbidden(f"user {user_id} does not own machine {machine_id}")
        conn.execute("UPDATE machines SET state = 'deleting' WHERE id = ?", (machine_id,))
        job_id = conn.execute(
            "INSERT INTO jobs (machine_id, kind, state, created_at) VALUES (?, 'delete', 'queued', ?)",
            (machine_id, now),
        ).lastrowid
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return job_id


def request_stop(conn: sqlite3.Connection, machine_id: int) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = get_machine(conn, machine_id)
        if row is None or row["state"] != "running":
            raise NotFound(f"running machine {machine_id} not found")
        conn.execute(
            "UPDATE machines SET autostart = 0, restart_requested = 0 WHERE id = ?",
            (machine_id,),
        )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def request_start(
    conn: sqlite3.Connection, machine_id: int, limits: Limits | None = None
) -> None:
    limits = limits or Limits()
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = get_machine(conn, machine_id)
        if row is None or row["state"] != "stopped":
            raise NotFound(f"stopped machine {machine_id} not found")
        ram_mb = reserved_ram_mb(conn) + row["ram_mb"]
        if ram_mb > limits.ram_budget_mb:
            raise QuotaExceeded(
                f"RAM budget exceeded: {ram_mb} MB > {limits.ram_budget_mb} MB"
            )
        conn.execute(
            "UPDATE machines SET autostart = 1, restart_requested = 0 WHERE id = ?",
            (machine_id,),
        )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def request_restart(conn: sqlite3.Connection, machine_id: int) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = get_machine(conn, machine_id)
        if row is None or row["state"] != "running":
            raise NotFound(f"running machine {machine_id} not found")
        conn.execute(
            "UPDATE machines SET autostart = 1, restart_requested = 1 WHERE id = ?",
            (machine_id,),
        )
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def record_health(
    conn: sqlite3.Connection,
    machine_id: int,
    checked_at: int,
    disk_pct: int | None,
) -> None:
    cursor = conn.execute(
        "UPDATE machines SET checked_at = ?, disk_pct = ? WHERE id = ?",
        (checked_at, disk_pct, machine_id),
    )
    if cursor.rowcount == 0:
        raise NotFound(f"machine {machine_id} not found")


def _reused_name(conn: sqlite3.Connection, row: sqlite3.Row) -> str:
    suffix = f"-{row['id']}"
    base = row["name"]
    candidate = base[: max(0, MACHINE_NAME_MAX_LEN - len(suffix))] + suffix
    extra = 1
    while conn.execute(
        "SELECT 1 FROM machines WHERE owner_id = ? AND name = ? AND id <> ?",
        (row["owner_id"], candidate, row["id"]),
    ).fetchone():
        extra += 1
        suffix = f"-{row['id']}-{extra}"
        candidate = base[: max(0, MACHINE_NAME_MAX_LEN - len(suffix))] + suffix
    return candidate


def reused_machine_name(conn: sqlite3.Connection, machine_id: int) -> str:
    row = get_machine(conn, machine_id)
    if row is None:
        raise NotFound(f"machine {machine_id} not found")
    return _reused_name(conn, row)


def rename_deleted_machine(conn: sqlite3.Connection, machine_id: int) -> str:
    row = get_machine(conn, machine_id)
    if row is None or row["state"] != "deleted":
        raise NotFound(f"deleted machine {machine_id} not found")
    name = _reused_name(conn, row)
    conn.execute("UPDATE machines SET name = ? WHERE id = ?", (name, machine_id))
    return name


def release_failed_name(conn: sqlite3.Connection, machine_id: int) -> str:
    row = get_machine(conn, machine_id)
    if row is None or row["state"] != "failed":
        raise NotFound(f"failed machine {machine_id} not found")
    original = row["name"]
    conn.execute(
        "UPDATE machines SET name = ? WHERE id = ?",
        (_reused_name(conn, row), machine_id),
    )
    return original


def claim_next_job(
    conn: sqlite3.Connection, now: int, lease_s: int = 300
) -> sqlite3.Row | None:
    return conn.execute(
        "UPDATE jobs SET state='running', locked_at=?, started_at=COALESCE(started_at, ?),"
        " attempts=attempts+1"
        " WHERE id = (SELECT id FROM jobs WHERE state='queued'"
        " AND (locked_at IS NULL OR locked_at <= ?) ORDER BY id LIMIT 1)"
        " RETURNING *",
        (now, now, now),
    ).fetchone()


def finish_job(
    conn: sqlite3.Connection,
    job_id: int,
    state: str,
    now: int,
    error: str | None = None,
) -> None:
    conn.execute(
        "UPDATE jobs SET state = ?, finished_at = ?, error = ?, locked_at = NULL WHERE id = ?",
        (state, now, error, job_id),
    )


def reclaim_stale_jobs(
    conn: sqlite3.Connection, now: int, lease_s: int = 300
) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM jobs WHERE state = 'running' AND locked_at IS NOT NULL"
        " AND locked_at < ? ORDER BY id",
        (now - lease_s,),
    ).fetchall()


def add_ssh_key(
    conn: sqlite3.Connection,
    *,
    user_id: int,
    name: str,
    pubkey: str,
    fingerprint: str,
    now: int | None = None,
) -> int:
    """Store a public key for a user and return its id. The caller commits."""
    try:
        cursor = conn.execute(
            "INSERT INTO ssh_keys (user_id, name, pubkey, fingerprint, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (user_id, name, pubkey, fingerprint, _now(now)),
        )
    except sqlite3.IntegrityError as exc:
        raise DuplicateKey("key already added") from exc
    return cursor.lastrowid


def list_ssh_keys(conn: sqlite3.Connection, user_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM ssh_keys WHERE user_id = ? ORDER BY id", (user_id,)
    ).fetchall()


def get_ssh_keys_by_ids(
    conn: sqlite3.Connection, user_id: int, key_ids: list[int]
) -> list[sqlite3.Row]:
    if not key_ids:
        return []
    marks = _placeholders(key_ids)
    return conn.execute(
        f"SELECT * FROM ssh_keys WHERE user_id = ? AND id IN ({marks}) ORDER BY id",
        (user_id, *key_ids),
    ).fetchall()


def delete_ssh_key(conn: sqlite3.Connection, *, user_id: int, key_id: int) -> None:
    cursor = conn.execute(
        "DELETE FROM ssh_keys WHERE id = ? AND user_id = ?", (key_id, user_id)
    )
    if cursor.rowcount == 0:
        raise NotFound(f"key {key_id} not found")


def list_audit(conn: sqlite3.Connection, limit: int = 200) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT a.id, a.user_id, u.username, a.action, a.machine_id,"
        " m.name AS machine_name, a.at, a.detail"
        " FROM audit a"
        " LEFT JOIN users u ON u.id = a.user_id"
        " LEFT JOIN machines m ON m.id = a.machine_id"
        " ORDER BY a.id DESC"
        " LIMIT ?",
        (limit,),
    ).fetchall()


def add_audit(
    conn: sqlite3.Connection,
    user_id: int | None,
    action: str,
    machine_id: int | None = None,
    now: int | None = None,
    detail: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO audit (user_id, action, machine_id, at, detail) VALUES (?, ?, ?, ?, ?)",
        (user_id, action, machine_id, _now(now), detail),
    )


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM app_meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else row["value"]


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO app_meta (key, value) VALUES (?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def heartbeat_age(conn: sqlite3.Connection, key: str, now: int) -> int | None:
    value = get_meta(conn, key)
    if value is None:
        return None
    try:
        then = int(value)
    except (TypeError, ValueError):
        return None
    return now - then


def console_token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_console_token(
    conn: sqlite3.Connection,
    *,
    machine_id: int,
    user_id: int,
    now: int,
    ttl_s: int = 60,
) -> str:
    """Store a single-use token hash and return the plaintext. The caller commits."""
    token = secrets.token_urlsafe(32)
    conn.execute("DELETE FROM console_tokens WHERE expires_at <= ?", (now,))
    conn.execute(
        "INSERT INTO console_tokens (token_hash, machine_id, user_id, created_at, expires_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (console_token_hash(token), machine_id, user_id, now, now + ttl_s),
    )
    return token


def consume_console_token(
    conn: sqlite3.Connection,
    token: str,
    machine_id: int,
    user_id: int,
    now: int,
) -> bool:
    row = conn.execute(
        "UPDATE console_tokens SET used_at = ?"
        " WHERE token_hash = ? AND machine_id = ? AND user_id = ?"
        " AND used_at IS NULL AND expires_at > ?"
        " RETURNING id",
        (now, console_token_hash(token), machine_id, user_id, now),
    ).fetchone()
    return row is not None
