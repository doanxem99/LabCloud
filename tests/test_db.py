import json
import logging
import sys
from pathlib import Path

from labcloud.config import load_settings
from labcloud.db import connect, init_db
from labcloud.log import JsonFormatter, configure_logging


def test_init_db_creates_all_tables(tmp_path):
    conn = connect(tmp_path / "t.db")
    init_db(conn)
    names = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"users", "machines", "jobs", "alerts", "audit"} <= names
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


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
