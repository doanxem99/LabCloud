import json
import logging
import sys
from pathlib import Path

from conftest import write_config
from labcloud.config import load_settings
from labcloud.db import connect, init_db
from labcloud.log import JsonFormatter, configure_logging


PHASE1_USERS = """
CREATE TABLE users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('admin', 'user')),
    created_at INTEGER NOT NULL
)
"""


PHASE1_MACHINES = """
CREATE TABLE machines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id INTEGER NOT NULL REFERENCES users(id),
    name TEXT NOT NULL,
    state TEXT NOT NULL CHECK (
        state IN ('creating', 'running', 'stopped', 'failed', 'deleting', 'deleted')
    ),
    vcpu INTEGER NOT NULL,
    ram_mb INTEGER NOT NULL,
    disk_gb INTEGER NOT NULL,
    ssh_port INTEGER UNIQUE,
    ssh_user TEXT NOT NULL,
    pubkey TEXT NOT NULL,
    pubkey_fingerprint TEXT,
    extra_ports TEXT NOT NULL DEFAULT '[]',
    domain_uuid TEXT,
    volume_path TEXT,
    seed_path TEXT,
    autostart INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL,
    deleted_at INTEGER,
    last_error TEXT,
    UNIQUE (owner_id, name)
)
"""


def columns(conn, table):
    return {r["name"]: r for r in conn.execute(f"PRAGMA table_info({table})")}


def indexes(conn, table):
    return {r["name"] for r in conn.execute(f"PRAGMA index_list({table})")}


def insert_machine(conn, owner_id, name):
    conn.execute(
        "INSERT INTO machines (owner_id, name, state, vcpu, ram_mb, disk_gb, ssh_user,"
        " pubkey, created_at) VALUES (?, ?, 'running', 1, 512, 5, 'dev', 'k', 0)",
        (owner_id, name),
    )


def test_init_db_creates_all_tables(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    names = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"users", "machines", "jobs", "alerts", "audit"} <= names
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    cols = columns(conn, "machines")
    assert cols["image"]["dflt_value"] == "'base'"
    assert "vnc_port" in cols
    assert "vnc_password" in cols
    assert cols["restart_requested"]["dflt_value"] == "0"
    assert cols["restart_requested"]["notnull"] == 1
    assert "checked_at" in cols and "disk_pct" in cols
    ucols = columns(conn, "users")
    assert ucols["disabled"]["dflt_value"] == "0"
    assert ucols["disabled"]["notnull"] == 1
    assert "idx_console_tokens_expires" in indexes(conn, "console_tokens")


def test_machine_image_defaults_to_base(conn, user_id):
    insert_machine(conn, user_id, "fresh")
    row = conn.execute("SELECT image FROM machines WHERE name = 'fresh'").fetchone()
    assert row["image"] == "base"


def test_migration_adds_console_columns(tmp_path):
    conn = connect(tmp_path / "old.db")
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT)")
    conn.execute(PHASE1_MACHINES)
    conn.execute("INSERT INTO users (id) VALUES (1)")
    insert_machine(conn, 1, "old")
    init_db(conn)
    cols = columns(conn, "machines")
    assert {"image", "vnc_port", "vnc_password", "checked_at", "disk_pct",
            "restart_requested"} <= cols.keys()
    old = conn.execute(
        "SELECT image, vnc_port, vnc_password, checked_at, disk_pct,"
        " restart_requested FROM machines WHERE name = 'old'"
    ).fetchone()
    assert (
        old["image"],
        old["vnc_port"],
        old["vnc_password"],
        old["checked_at"],
        old["disk_pct"],
        old["restart_requested"],
    ) == ("base", None, None, None, None, 0)
    assert conn.execute("PRAGMA table_info(console_tokens)").fetchall()
    assert conn.execute("PRAGMA table_info(app_meta)").fetchall()
    assert "idx_console_tokens_expires" in indexes(conn, "console_tokens")
    insert_machine(conn, 1, "after-upgrade")
    row = conn.execute(
        "SELECT image, vnc_port FROM machines WHERE name = 'after-upgrade'"
    ).fetchone()
    assert (row["image"], row["vnc_port"]) == ("base", None)
    init_db(conn)
    assert {"image", "vnc_port", "vnc_password"} <= columns(conn, "machines").keys()


def test_desktop_base_default(tmp_path):
    s = load_settings(write_config(tmp_path))
    assert s.desktop_base == s.images_dir / "noble-desktop.qcow2"


def test_desktop_base_from_toml(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[web]\nsession_secret = "x"\n[images]\n'
        'dir = "/tmp/imgs"\ndesktop = "/tmp/desk.qcow2"\n',
        encoding="utf-8",
    )
    s = load_settings(cfg)
    assert s.desktop_base == Path("/tmp/desk.qcow2")


def test_load_settings_from_toml(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text('[db]\npath = "%s"\n[web]\nsession_secret = "x"\n' % (tmp_path / "l.db"))
    s = load_settings(cfg)
    assert s.db_path == tmp_path / "l.db"
    assert s.ssh_port_start == 2201 and s.guest_ram_budget_mb == 8192
    assert s.job_poll_interval_s == 2 and s.poll_interval_s == 60


def test_json_log_line_has_component_and_message():
    record = logging.LogRecord("labcloud", logging.INFO, __file__, 1, "job done", None, None)
    payload = json.loads(JsonFormatter("provisioner").format(record))
    assert payload == {"component": "provisioner", "level": "INFO", "message": "job done"}


def test_json_log_line_includes_traceback_for_exception():
    try:
        raise ValueError("boom")
    except ValueError:
        exc_info = sys.exc_info()
    record = logging.LogRecord("labcloud", logging.ERROR, __file__, 1, "job failed", None, exc_info)
    payload = json.loads(JsonFormatter("provisioner").format(record))
    assert payload["component"] == "provisioner" and payload["message"] == "job failed"
    assert "ValueError: boom" in payload["traceback"]


def test_configure_logging_silences_httpx_request_urls():
    configure_logging("test")
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING


def test_jobs_accept_cancelled_state(conn, machine_id):
    conn.execute("UPDATE jobs SET state = 'cancelled' WHERE machine_id = ?", (machine_id,))
    state = conn.execute(
        "SELECT state FROM jobs WHERE machine_id = ?", (machine_id,)
    ).fetchone()["state"]
    assert state == "cancelled"


def test_shared_fixtures_are_wired(conn, settings, user_id, machine_id):
    row = conn.execute("SELECT owner_id FROM machines WHERE id = ?", (machine_id,)).fetchone()
    assert row["owner_id"] == user_id
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    assert Path(db_file).samefile(settings.db_path)
    job = conn.execute(
        "SELECT kind, state FROM jobs WHERE machine_id = ?", (machine_id,)
    ).fetchone()
    assert (job["kind"], job["state"]) == ("create", "queued")


def test_migration_adds_phase2_users_machines_and_ssh_keys(tmp_path):
    conn = connect(tmp_path / "phase1.db")
    conn.execute(PHASE1_USERS)
    conn.execute(PHASE1_MACHINES)
    conn.execute(
        "INSERT INTO users (id, username, password_hash, role, created_at)"
        " VALUES (1, 'admin', 'h', 'admin', 0)"
    )
    insert_machine(conn, 1, "old-vm")

    init_db(conn)
    init_db(conn)  # idempotent on second run

    ucols = columns(conn, "users")
    assert {"must_change_password", "session_epoch", "disabled"} <= ucols.keys()
    user = conn.execute(
        "SELECT must_change_password, session_epoch, disabled FROM users WHERE id = 1"
    ).fetchone()
    assert (user["must_change_password"], user["session_epoch"], user["disabled"]) == (
        0,
        0,
        0,
    )

    mcols = columns(conn, "machines")
    assert "authorized_keys" in mcols
    old_vm = conn.execute(
        "SELECT authorized_keys, pubkey FROM machines WHERE name = 'old-vm'"
    ).fetchone()
    assert old_vm["authorized_keys"] is None and old_vm["pubkey"] == "k"

    kcols = columns(conn, "ssh_keys")
    assert {"id", "user_id", "name", "pubkey", "fingerprint", "created_at"} <= kcols.keys()
    assert "idx_ssh_keys_user" in indexes(conn, "ssh_keys")


def test_network_settings_defaults_and_toml(tmp_path):
    s_default = load_settings(write_config(tmp_path))
    assert s_default.ssh_host == ""
    assert s_default.cookie_secure is False

    cfg = tmp_path / "net.toml"
    cfg.write_text(
        '[web]\nsession_secret = "x"\n'
        '[network]\nssh_host = "labcloud-laptop.tailnet.ts.net"\ncookie_secure = true\n',
        encoding="utf-8",
    )
    s_net = load_settings(cfg)
    assert s_net.ssh_host == "labcloud-laptop.tailnet.ts.net"
    assert s_net.cookie_secure is True
