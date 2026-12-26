import base64
import logging
import socket
import struct
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import TEST_PUBKEY, FakeDriver, csrf, login, make_machine
from labcloud import guest, security
from labcloud.alerts import AlertEvent, evaluate
from labcloud.db import connect
from labcloud.guest import Probe
from labcloud.keys import normalize_pubkey
from labcloud.libvirt_driver import LibvirtDriver
from labcloud.poller import Poller, format_event
from labcloud.provisioner import Provisioner, spec_from_row
from labcloud.repo import (
    Limits,
    add_audit,
    create_console_token,
    create_machine,
    get_machine,
    request_delete,
    set_machine,
)
from labcloud.validate import SIZES, validate_username


def _spec(tmp_path):
    from labcloud.driver import MachineSpec

    return MachineSpec(
        uuid="uuid-1",
        name="web-1",
        vcpu=1,
        ram_mb=1024,
        disk_gb=10,
        ssh_port=2201,
        overlay_path=tmp_path / "o.qcow2",
        seed_path=tmp_path / "s.iso",
        base_image=tmp_path / "b.qcow2",
    )


def test_db_connection_is_usable_across_threads(tmp_path):
    import threading

    conn = connect(tmp_path / "t.db")
    try:
        result = []

        def worker():
            result.append(conn.execute("SELECT 1").fetchone()[0])

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join()
        assert result == [1]
    finally:
        conn.close()


def test_security_uses_bounded_hash_semaphore():
    assert isinstance(security._hash_slots, type(security.threading.BoundedSemaphore(1)))
    assert security._hash_slots._value == 4


def test_login_records_fail_before_verify(settings, seeded_user, monkeypatch):
    from fastapi.testclient import TestClient

    from labcloud.web import app as web_app

    def explode(*args, **kwargs):
        raise RuntimeError("verify failed")

    monkeypatch.setattr(web_app, "verify_password", explode)
    with TestClient(create_app(settings), raise_server_exceptions=False) as client:
        for _ in range(5):
            assert (
                client.post(
                    "/login", data={"username": "admin", "password": "bad"}
                ).status_code
                == 500
            )
        blocked = client.post("/login", data={"username": "admin", "password": "bad"})
        assert blocked.status_code == 429


def create_app(settings):
    from labcloud.web.app import create_app as factory

    return factory(settings)


class _FakeLibvirtError(Exception):
    def get_error_code(self):
        return 1


class _FakeDomain:
    def __init__(self, state, fail_destroy=False):
        self._state = state
        self.fail_destroy = fail_destroy
        self.undefined = False

    def state(self):
        return (self._state, 1)

    def destroy(self):
        if self.fail_destroy:
            raise _FakeLibvirtError("destroy failed")

    def undefineFlags(self, flags):
        self.undefined = True


class _FakeConn:
    def __init__(self, domain=None, fail_version=False):
        self.domain = domain
        self.fail_version = fail_version
        self.version_calls = 0

    def getLibVersion(self):
        self.version_calls += 1
        if self.fail_version:
            raise _FakeLibvirtError("dead connection")
        return 9000000

    def lookupByUUIDString(self, uuid):
        return self.domain


def _fake_libvirt(open_func=None):
    return SimpleNamespace(
        libvirtError=_FakeLibvirtError,
        VIR_ERR_NO_DOMAIN=42,
        VIR_DOMAIN_RUNNING=1,
        VIR_DOMAIN_BLOCKED=2,
        VIR_DOMAIN_PAUSED=3,
        VIR_DOMAIN_SHUTDOWN=4,
        VIR_DOMAIN_SHUTOFF=5,
        VIR_DOMAIN_CRASHED=6,
        VIR_DOMAIN_PMSUSPENDED=7,
        VIR_DOMAIN_UNDEFINE_NVRAM=1,
        VIR_DOMAIN_UNDEFINE_MANAGED_SAVE=2,
        open=open_func or (lambda uri: _FakeConn()),
    )


def test_libvirt_reopens_connection_when_dead(monkeypatch, tmp_path):
    old = _FakeConn(fail_version=True)
    new = _FakeConn(_FakeDomain(5))
    calls = []
    lib = _fake_libvirt(lambda uri: calls.append(uri) or new)
    monkeypatch.setitem(sys.modules, "libvirt", lib)
    driver = LibvirtDriver()
    calls.clear()
    driver._conn = old
    driver._conn._fail = True
    assert driver._conn_live() is new
    assert calls == ["qemu:///system"]
    assert driver.state(_spec(tmp_path)) == "stopped"


@pytest.mark.parametrize(
    "state_const",
    [
        "VIR_DOMAIN_BLOCKED",
        "VIR_DOMAIN_PAUSED",
        "VIR_DOMAIN_SHUTDOWN",
        "VIR_DOMAIN_PMSUSPENDED",
    ],
)
def test_libvirt_active_non_running_states_are_unknown(
    monkeypatch, tmp_path, state_const
):
    lib = _fake_libvirt()
    lib.VIR_DOMAIN_BLOCKED = 2
    lib.VIR_DOMAIN_PAUSED = 3
    lib.VIR_DOMAIN_SHUTDOWN = 4
    lib.VIR_DOMAIN_PMSUSPENDED = 7
    lib.open = lambda uri: _FakeConn(_FakeDomain(getattr(lib, state_const)))
    monkeypatch.setitem(sys.modules, "libvirt", lib)
    assert LibvirtDriver().state(_spec(tmp_path)) == "unknown"


def test_libvirt_destroy_raises_when_domain_still_active(monkeypatch, tmp_path):
    domain = _FakeDomain(1, fail_destroy=True)
    lib = _fake_libvirt(lambda uri: _FakeConn(domain))
    monkeypatch.setitem(sys.modules, "libvirt", lib)
    driver = LibvirtDriver()
    with pytest.raises(RuntimeError, match="cannot destroy"):
        driver.destroy(_spec(tmp_path))
    assert domain.undefined is False


def test_libvirt_destroy_undefines_already_stopped_domain(monkeypatch, tmp_path):
    domain = _FakeDomain(5, fail_destroy=True)
    lib = _fake_libvirt(lambda uri: _FakeConn(domain))
    monkeypatch.setitem(sys.modules, "libvirt", lib)
    LibvirtDriver().destroy(_spec(tmp_path))
    assert domain.undefined is True


def test_ssh_run_adds_log_level_and_bounds_output(monkeypatch):
    seen = {}

    def fake_run(args, **kwargs):
        seen.update(args=args, **kwargs)
        kwargs["stdout"].write(b"A" * 70000)
        kwargs["stderr"].write(b"\xff\xfe")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(guest.subprocess, "run", fake_run)
    rc, out, err = guest.ssh_run(Path("/k"), "alice", 2201, "true")
    assert rc == 0
    assert "LogLevel=ERROR" in seen["args"]
    assert len(out) == guest.MAX_OUTPUT_BYTES
    assert err == "\ufffd\ufffd"
    assert callable(seen["preexec_fn"])
    assert seen["stdout"] is not None and "capture_output" not in seen


def test_guest_script_counts_new_auth_failure_lines(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "id").write_text("#!/bin/sh\necho 'alice systemd-journal'\n")
    (bin_dir / "journalctl").write_text(
        "#!/bin/sh\n"
        "echo 'Disconnected from authenticating user root 1.2.3.4'\n"
        "echo 'Disconnecting authenticating user root 1.2.3.4'\n"
        "echo 'Connection reset by authenticating user root 1.2.3.4'\n"
    )
    for tool in ("id", "journalctl"):
        (bin_dir / tool).chmod(0o755)
    out = subprocess.run(
        ["sh", "-c", guest.PROBE_SCRIPT],
        capture_output=True,
        text=True,
        env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
    ).stdout
    assert "FAILS=3" in out


def test_key_with_trailing_bytes_rejected():
    body = TEST_PUBKEY.split()[1]
    blob = base64.b64decode(body)
    for extra in (b"junk", b"\x00\x00\x00\x00"):
        bad = f"ssh-ed25519 {base64.b64encode(blob + extra).decode()}"
        with pytest.raises(ValueError):
            normalize_pubkey(bad)


@pytest.mark.parametrize(
    "name",
    [
        "daemon",
        "bin",
        "sys",
        "sync",
        "games",
        "man",
        "mail",
        "news",
        "uucp",
        "proxy",
        "www-data",
        "backup",
        "list",
        "irc",
        "nobody",
    ],
)
def test_system_usernames_are_reserved(name):
    with pytest.raises(ValueError):
        validate_username(name)


def test_telegram_logs_api_description(settings, monkeypatch, caplog):
    from labcloud.telegram import send_telegram

    settings.telegram_bot_token = "tok"
    settings.telegram_chat_id = "42"
    response = SimpleNamespace(
        json=lambda: {"ok": False, "description": "Bad Request: chat not found"}
    )
    monkeypatch.setattr("labcloud.telegram.httpx.post", lambda *a, **k: response)
    with caplog.at_level(logging.ERROR, logger="labcloud.telegram"):
        assert send_telegram(settings, "hello") is False
    assert "Bad Request: chat not found" in caplog.text


def test_systemd_units_set_pythonnousersite():
    root = Path(__file__).resolve().parents[1] / "systemd"
    for unit in root.glob("*.service"):
        assert "Environment=PYTHONNOUSERSITE=1" in unit.read_text(encoding="utf-8")


def test_create_machine_stores_paths_and_delete_uses_them(
    conn, settings, user_id, fake_storage, tmp_path
):
    old_dir = tmp_path / "old-images"
    new_dir = tmp_path / "new-images"
    machine_id, job_id = create_machine(
        conn,
        owner_id=user_id,
        name="path-vm",
        size=SIZES["small"],
        pubkey=TEST_PUBKEY,
        fingerprint="SHA256:test",
        ports=[],
        ssh_user="dev",
        now=0,
        images_dir=old_dir,
    )
    row = get_machine(conn, machine_id)
    expected_overlay = old_dir / f"{row['domain_uuid']}.qcow2"
    expected_seed = old_dir / f"{row['domain_uuid']}-seed.iso"
    assert Path(row["volume_path"]) == expected_overlay
    assert Path(row["seed_path"]) == expected_seed

    settings.images_dir = new_dir
    spec = spec_from_row(row, settings)
    assert spec.overlay_path == expected_overlay
    assert spec.seed_path == expected_seed

    conn.execute("UPDATE jobs SET state='done' WHERE id=?", (job_id,))
    set_machine(conn, machine_id, "running", now=1)
    request_delete(conn, machine_id, user_id, False, now=2)
    Provisioner(
        conn, FakeDriver(), settings, wait_ready=lambda **kw: True
    ).run_once()
    assert sorted(fake_storage["removed"]) == sorted([expected_overlay, expected_seed])


def test_spec_from_row_prefers_stored_paths(conn, settings, user_id, fake_storage):
    mid, _ = make_machine(conn, user_id, "stored")
    row = get_machine(conn, mid)
    conn.execute(
        "UPDATE machines SET volume_path = ?, seed_path = ? WHERE id = ?",
        ("/custom/disk.qcow2", "/custom/seed.iso", mid),
    )
    spec = spec_from_row(get_machine(conn, mid), settings)
    assert spec.overlay_path == Path("/custom/disk.qcow2")
    assert spec.seed_path == Path("/custom/seed.iso")


def test_find_free_port_skips_port_bound_on_wildcard(conn, user_id):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("0.0.0.0", 0))
    sock.listen(1)
    port = sock.getsockname()[1]
    try:
        limits = Limits(
            per_user_limit=5,
            ram_budget_mb=8192,
            port_start=port,
            port_end=port + 1,
        )
        mid, _ = make_machine(conn, user_id, "bound-port", limits=limits)
        assert get_machine(conn, mid)["ssh_port"] == port + 1
    finally:
        sock.close()


def test_reconcile_lease_parameter_reclaims_fresh_job(conn, settings, user_id, fake_storage):
    machine_id, create_job = make_machine(conn, user_id, "web-1")
    conn.execute("UPDATE jobs SET state='done' WHERE id=?", (create_job,))
    set_machine(conn, machine_id, "running", now=1)
    delete_job = request_delete(conn, machine_id, user_id, False, now=1000)
    conn.execute(
        "UPDATE jobs SET state='running', locked_at=1000, attempts=1 WHERE id=?",
        (delete_job,),
    )
    p = Provisioner(conn, FakeDriver(), settings, now=lambda: 1000)
    p.reconcile()
    job = conn.execute("SELECT * FROM jobs WHERE id=?", (delete_job,)).fetchone()
    assert job["state"] == "running"
    p.reconcile(lease_s=-1)
    job = conn.execute("SELECT * FROM jobs WHERE id=?", (delete_job,)).fetchone()
    assert job["state"] == "queued" and job["locked_at"] == 1030


def test_stale_create_with_running_domain_awaits_guest(conn, settings, user_id, fake_storage):
    machine_id, job_id = make_machine(conn, user_id, "web-1")
    conn.execute(
        "UPDATE jobs SET state='running', locked_at=0 WHERE id=?", (job_id,)
    )
    driver = FakeDriver(state="running")
    p = Provisioner(
        conn, driver, settings, now=lambda: 1000, wait_ready=lambda **kw: True
    )
    p.reconcile()
    row = get_machine(conn, machine_id)
    assert row["state"] == "running"
    assert conn.execute("SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()[0] == "done"
    assert driver.destroyed == []


def test_stale_create_compensates_when_guest_never_ready(
    conn, settings, user_id, fake_storage
):
    machine_id, job_id = make_machine(conn, user_id, "web-1")
    conn.execute(
        "UPDATE jobs SET state='running', locked_at=0 WHERE id=?", (job_id,)
    )
    driver = FakeDriver(state="running")
    p = Provisioner(
        conn, driver, settings, now=lambda: 1000, wait_ready=lambda **kw: False
    )
    p.reconcile()
    row = get_machine(conn, machine_id)
    assert row["state"] == "failed"
    assert "ready" in row["last_error"]
    assert driver.destroyed
    assert conn.execute("SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()[0] == "failed"


def test_reconcile_stopped_machine_retries_with_backoff_and_clears_error(
    conn, settings, user_id, fake_storage
):
    machine_id, _ = make_machine(conn, user_id, "web-1")
    set_machine(conn, machine_id, "stopped", now=1, last_error="start boom")
    clock = [100]
    driver = FakeDriver(state="stopped", fail_start=True)
    p = Provisioner(conn, driver, settings, now=lambda: clock[0])
    p.reconcile()
    assert driver.started == 1
    row = get_machine(conn, machine_id)
    assert row["state"] == "stopped" and row["last_error"] == "start boom"

    clock[0] = 129
    driver.fail_start = False
    p.reconcile()
    assert driver.started == 1

    clock[0] = 130
    p.reconcile()
    assert driver.started == 2
    row = get_machine(conn, machine_id)
    assert row["state"] == "running" and row["last_error"] is None


def test_delete_job_accepts_stopped_machine(conn, settings, user_id, fake_storage):
    machine_id, create_job = make_machine(conn, user_id, "web-1")
    conn.execute("UPDATE jobs SET state='done' WHERE id=?", (create_job,))
    set_machine(conn, machine_id, "stopped", now=1, last_error="start boom")
    request_delete(conn, machine_id, user_id, False, now=2)
    driver = FakeDriver()
    assert Provisioner(conn, driver, settings).run_once() is True
    assert get_machine(conn, machine_id)["state"] == "deleted"
    assert driver.destroyed and fake_storage["removed"]


def test_worker_returns_after_create_and_reconcile_checks_ready(
    conn, settings, user_id, fake_storage
):
    machine_id, job_id = make_machine(conn, user_id, "web-1")
    calls = []

    def wait_ready(**kwargs):
        calls.append(kwargs)
        return False

    p = Provisioner(conn, FakeDriver(), settings, wait_ready=wait_ready)
    assert p.run_once() is True
    assert calls == []
    assert get_machine(conn, machine_id)["state"] == "creating"
    assert conn.execute("SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()[0] == "done"

    p.reconcile()
    assert len(calls) == 1
    assert get_machine(conn, machine_id)["state"] == "creating"

    p2 = Provisioner(conn, FakeDriver(), settings, wait_ready=lambda **kw: True)
    p2.reconcile()
    assert get_machine(conn, machine_id)["state"] == "running"


def test_alert_disk_hysteresis_and_detail_update(conn, machine_id):
    assert [e.kind for e in evaluate(conn, machine_id, Probe(True, 90, True, 0, None), now=100)] == ["fire"]
    row = conn.execute(
        'SELECT * FROM alerts WHERE machine_id = ? AND "check" = \'disk\'', (machine_id,)
    ).fetchone()
    assert row["severity"] == "warning" and row["last_sent"] == 100

    events = evaluate(conn, machine_id, Probe(True, 84, True, 0, None), now=200)
    assert events == []
    row = conn.execute(
        'SELECT * FROM alerts WHERE machine_id = ? AND "check" = \'disk\'', (machine_id,)
    ).fetchone()
    assert row["state"] == "firing" and row["severity"] == "warning"
    assert row["detail"] == "disk 84% used" and row["last_sent"] == 100

    events = evaluate(conn, machine_id, Probe(True, 79, True, 0, None), now=300)
    assert [(e.kind, e.severity) for e in events] == [("resolve", "warning")]


def test_alert_auth_hysteresis(conn, machine_id):
    assert [e.kind for e in evaluate(conn, machine_id, Probe(True, 20, True, 5, None), now=100)] == ["fire"]
    assert evaluate(conn, machine_id, Probe(True, 20, True, 3, None), now=200) == []
    row = conn.execute(
        'SELECT * FROM alerts WHERE machine_id = ? AND "check" = \'auth\'', (machine_id,)
    ).fetchone()
    assert row["state"] == "firing" and row["last_sent"] == 100
    assert "3 failed logins" in row["detail"]
    events = evaluate(conn, machine_id, Probe(True, 20, True, 1, None), now=300)
    assert [(e.kind, e.severity) for e in events] == [("resolve", "warning")]


def test_alert_detail_updates_even_when_deduped(conn, machine_id):
    evaluate(conn, machine_id, Probe(True, 90, True, 0, None), now=100)
    assert evaluate(conn, machine_id, Probe(True, 91, True, 0, None), now=200) == []
    row = conn.execute(
        'SELECT * FROM alerts WHERE machine_id = ? AND "check" = \'disk\'', (machine_id,)
    ).fetchone()
    assert row["detail"] == "disk 91% used" and row["last_sent"] == 100


def test_poller_requires_two_unreachable_probes(conn, settings, user_id):
    mid, _ = make_machine(conn, user_id, "a")
    set_machine(conn, mid, "running", now=1)
    sent = []
    clock = [100]
    p = Poller(
        conn,
        settings,
        probe=lambda *a, **k: Probe(False, None, None, None, "refused"),
        notifier=lambda s, text: sent.append(text) or True,
        now=lambda: clock[0],
    )
    assert p.run_once() == 1
    assert sent == []
    clock[0] = 160
    p.run_once()
    assert sent == ["[LabCloud] CRITICAL dev/a unreachable: refused"]

    healthy = Poller(
        conn,
        settings,
        probe=lambda *a, **k: Probe(True, 20, True, 0, None),
        notifier=lambda s, text: sent.append(text) or True,
        now=lambda: 220,
    )
    healthy.run_once()
    assert sent[-1] == "[LabCloud] dev/a unreachable: recovered"


def test_poller_probes_stopped_failed_rows_with_open_port(conn, settings, user_id):
    mid, _ = make_machine(conn, user_id, "a")
    set_machine(conn, mid, "stopped", now=1, last_error="start boom")
    sent = []
    probed = []
    clock = [100]
    p = Poller(
        conn,
        settings,
        probe=lambda *a, **k: probed.append(a) or Probe(True, 20, True, 0, None),
        notifier=lambda s, text: sent.append(text) or True,
        now=lambda: clock[0],
    )
    p.run_once()
    assert sent == [] and probed == []
    clock[0] = 160
    p.run_once()
    assert probed == []
    assert sent == ["[LabCloud] CRITICAL dev/a unreachable: machine is stopped: start boom"]


def test_poller_retries_failed_send_next_poll(conn, settings, user_id):
    mid, _ = make_machine(conn, user_id, "a")
    set_machine(conn, mid, "running", now=1)
    attempts = []

    def notifier(settings_arg, text):
        attempts.append(text)
        return len(attempts) == 2

    p = Poller(
        conn,
        settings,
        probe=lambda *a, **k: Probe(True, 95, True, 0, None),
        notifier=notifier,
        now=lambda: 100,
    )
    p.run_once()
    assert attempts == ["[LabCloud] CRITICAL dev/a disk: disk 95% used"]
    p.run_once()
    assert len(attempts) == 2
    assert attempts[0] == attempts[1]


def test_format_event_owner_and_severity():
    event = AlertEvent(1, "reachable", "critical", "refused", "fire")
    assert format_event("a", event, "dev") == "[LabCloud] CRITICAL dev/a unreachable: refused"
    resolved = AlertEvent(1, "reachable", "critical", "refused", "resolve")
    assert format_event("a", resolved, "dev") == "[LabCloud] dev/a unreachable: recovered"


def test_audit_detail_recorded(conn, user_id):
    add_audit(conn, user_id, "user_create", detail="bob", now=5)
    row = conn.execute("SELECT detail FROM audit ORDER BY id DESC").fetchone()
    assert row["detail"] == "bob"


def test_console_token_prunes_expired_rows(conn, user_id, machine_id):
    create_console_token(conn, machine_id=machine_id, user_id=user_id, now=100)
    create_console_token(conn, machine_id=machine_id, user_id=user_id, now=160)
    rows = conn.execute("SELECT expires_at FROM console_tokens").fetchall()
    assert len(rows) == 1 and rows[0]["expires_at"] == 220


def test_web_audit_details_and_login_failed(client, seeded_user, normal_user, conn):
    login(client, "admin")
    token = csrf(client)
    client.post("/admin/users", data={"username": "bob", "csrf": token})
    bob = conn.execute("SELECT id FROM users WHERE username='bob'").fetchone()["id"]
    client.post(f"/admin/users/{bob}/reset-password", data={"csrf": token})
    actions = {
        row["action"]: row["detail"]
        for row in conn.execute("SELECT action, detail FROM audit WHERE action IN ('user_create','password_reset')")
    }
    assert actions == {"user_create": "bob", "password_reset": "bob"}

    client.post("/logout", data={"csrf": token})
    login(client, "alice")
    token = csrf(client)
    _, fingerprint = normalize_pubkey(TEST_PUBKEY)
    client.post("/account/keys", data={"name": "k", "pubkey": TEST_PUBKEY, "csrf": token})
    key_id = conn.execute("SELECT id FROM ssh_keys WHERE user_id = ?", (normal_user,)).fetchone()["id"]
    client.post(f"/account/keys/{key_id}/delete", data={"csrf": token})
    key_actions = {
        row["action"]: row["detail"]
        for row in conn.execute("SELECT action, detail FROM audit WHERE action LIKE 'key_%'")
    }
    assert key_actions == {"key_add": fingerprint, "key_delete": fingerprint}

    client.post("/login", data={"username": "ghost", "password": "bad"})
    failed = conn.execute(
        "SELECT detail FROM audit WHERE action = 'login_failed' ORDER BY id DESC"
    ).fetchone()
    assert failed["detail"]
