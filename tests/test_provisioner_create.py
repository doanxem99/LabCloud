import logging
from pathlib import Path

import pytest

from conftest import FakeDriver, TEST_PUBKEY, make_machine
from labcloud import provisioner
from labcloud.provisioner import Provisioner, spec_from_row
from labcloud.repo import get_machine, get_meta, request_delete


def _job(conn, job_id):
    return conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()


def test_create_job_provisions_and_marks_running(conn, settings, user_id, fake_storage):
    machine_id, _ = make_machine(conn, user_id, "web-1")
    driver = FakeDriver()
    p = Provisioner(conn, driver, settings, wait_ready=lambda **kw: True)

    assert p.run_once() is True

    row = get_machine(conn, machine_id)
    assert row["state"] == "creating"
    assert driver.created[0].ssh_port == 2201
    assert conn.execute("SELECT state FROM jobs").fetchone()[0] == "done"
    assert fake_storage["removed"] == []  # success removes nothing

    p.reconcile()
    assert get_machine(conn, machine_id)["state"] == "running"


def test_create_failure_cleans_up_and_marks_failed(conn, settings, user_id, fake_storage):
    machine_id, job_id = make_machine(conn, user_id, "web-1")
    driver = FakeDriver(fail_create=True)
    p = Provisioner(conn, driver, settings, wait_ready=lambda **kw: True)

    assert p.run_once() is True

    row = get_machine(conn, machine_id)
    job = _job(conn, job_id)
    assert row["state"] == "failed" and "boom" in row["last_error"]
    assert job["state"] == "failed" and job["error"]
    assert row["ssh_port"] is None
    assert driver.destroyed == driver.created
    overlay = settings.images_dir / f"{row['domain_uuid']}.qcow2"
    seed = settings.images_dir / f"{row['domain_uuid']}-seed.iso"
    assert sorted(fake_storage["removed"]) == sorted([overlay, seed])


def test_create_returns_before_guest_is_ready(conn, settings, user_id, fake_storage):
    machine_id, job_id = make_machine(conn, user_id, "web-1")
    p = Provisioner(conn, FakeDriver(), settings, wait_ready=lambda **kw: False)
    assert p.run_once() is True
    assert get_machine(conn, machine_id)["state"] == "creating"
    assert _job(conn, job_id)["state"] == "done"
    p.reconcile()
    assert get_machine(conn, machine_id)["state"] == "creating"


def test_stale_create_job_is_compensated_not_retried(conn, settings, user_id, fake_storage):
    machine_id, job_id = make_machine(conn, user_id, "web-1")
    conn.execute("UPDATE jobs SET state='running', locked_at=0 WHERE id=?", (job_id,))
    driver = FakeDriver(state="missing")
    p = Provisioner(conn, driver, settings, now=lambda: 1000)
    p.reconcile()
    row = get_machine(conn, machine_id)
    assert row["state"] == "failed"
    assert row["ssh_port"] is None
    assert conn.execute("SELECT attempts FROM jobs WHERE id=?", (job_id,)).fetchone()[0] == 1
    assert driver.created == []  # never retried
    assert len(driver.destroyed) == 1
    assert _job(conn, job_id)["state"] == "failed"


def test_run_once_returns_false_without_jobs(conn, settings, fake_storage):
    p = Provisioner(conn, FakeDriver(), settings, wait_ready=lambda **kw: True)
    assert p.run_once() is False


def test_spec_from_row_builds_paths(conn, settings, user_id, fake_storage):
    machine_id, _ = make_machine(conn, user_id, "web-1")
    row = get_machine(conn, machine_id)
    spec = spec_from_row(row, settings)
    assert spec.uuid == row["domain_uuid"]
    assert spec.name == "web-1"
    assert (spec.vcpu, spec.ram_mb, spec.disk_gb) == (1, 1024, 10)
    assert spec.ssh_port == 2201
    assert spec.overlay_path == settings.images_dir / f"{row['domain_uuid']}.qcow2"
    assert spec.seed_path == settings.images_dir / f"{row['domain_uuid']}-seed.iso"


def test_spec_from_row_uses_desktop_base(conn, settings, user_id, fake_storage):
    mid, _ = make_machine(conn, user_id, "web-1", image="desktop")
    spec = spec_from_row(get_machine(conn, mid), settings)
    assert spec.base_image == settings.desktop_base
    assert spec.overlay_path != settings.base_image


def test_spec_from_row_uses_base_image_by_default(conn, settings, user_id, fake_storage):
    mid, _ = make_machine(conn, user_id, "web-1")
    spec = spec_from_row(get_machine(conn, mid), settings)
    assert spec.base_image == settings.base_image


def test_missing_desktop_image_fails_cleanly(conn, settings, user_id, fake_storage):
    settings.desktop_base = Path("/nonexistent/desk.qcow2")
    mid, job_id = make_machine(conn, user_id, "desk-1", image="desktop")
    driver = FakeDriver()
    Provisioner(conn, driver, settings, wait_ready=lambda **kw: True).run_once()
    row = get_machine(conn, mid)
    assert row["state"] == "failed"
    assert "desktop image not found" in row["last_error"]
    assert str(settings.desktop_base) in row["last_error"]
    assert driver.created == []
    assert _job(conn, job_id)["state"] == "failed"


def test_desktop_image_directory_fails_cleanly(conn, settings, user_id, fake_storage):
    settings.desktop_base = settings.images_dir / "desk-dir"
    settings.desktop_base.mkdir(parents=True)
    mid, job_id = make_machine(conn, user_id, "desk-1", image="desktop")
    driver = FakeDriver()
    Provisioner(conn, driver, settings, wait_ready=lambda **kw: True).run_once()
    row = get_machine(conn, mid)
    assert row["state"] == "failed"
    assert "desktop image not found" in row["last_error"]
    assert driver.created == []
    assert _job(conn, job_id)["state"] == "failed"


def test_create_authorizes_management_key(conn, settings, user_id, fake_storage):
    make_machine(conn, user_id, "web-1")
    p = Provisioner(conn, FakeDriver(), settings, wait_ready=lambda **kw: True)
    p.run_once()
    assert fake_storage["user_data"][0].count(TEST_PUBKEY) == 2


def test_delete_job_is_not_compensated(conn, settings, user_id, fake_storage):
    machine_id, _ = make_machine(conn, user_id, "web-1")
    conn.execute("UPDATE jobs SET state='cancelled'")
    job_id = conn.execute(
        "INSERT INTO jobs (machine_id, kind, state, created_at)"
        " VALUES (?, 'delete', 'queued', 0)",
        (machine_id,),
    ).lastrowid
    driver = FakeDriver()
    p = Provisioner(conn, driver, settings, wait_ready=lambda **kw: True)
    assert p.run_once() is True
    assert _job(conn, job_id)["state"] == "failed"
    assert get_machine(conn, machine_id)["ssh_port"] == 2201
    assert driver.created == [] and driver.destroyed == []


class _Stop(Exception):
    pass


def test_run_forever_sleeps_when_idle(monkeypatch, conn, settings, fake_storage):
    def _sleep(seconds):
        raise _Stop(seconds)

    monkeypatch.setattr(provisioner.time, "sleep", _sleep)
    p = Provisioner(conn, FakeDriver(), settings, wait_ready=lambda **kw: True)
    with pytest.raises(_Stop) as exc:
        p.run_forever()
    assert exc.value.args[0] == settings.job_poll_interval_s


def test_destroy_failure_keeps_files_and_port(
    conn, settings, user_id, fake_storage, caplog
):
    machine_id, job_id = make_machine(conn, user_id, "web-1")
    driver = FakeDriver(fail_create=True, fail_destroy=True)
    p = Provisioner(conn, driver, settings, wait_ready=lambda **kw: True)

    with caplog.at_level(logging.INFO, logger="labcloud.provisioner"):
        assert p.run_once() is True

    failed = next(r for r in caplog.records if r.getMessage() == "job failed")
    assert failed.fields["job_id"] == job_id
    assert "destroy boom" in failed.fields["error"]

    row = get_machine(conn, machine_id)
    job = _job(conn, job_id)
    assert row["state"] == "failed"
    assert row["ssh_port"] == 2201
    assert "boom" in row["last_error"]
    assert "destroy boom" in row["last_error"]
    assert job["state"] == "failed" and "destroy boom" in job["error"]
    assert fake_storage["removed"] == []

    # A later delete job retries the cleanup that compensation could not finish.
    request_delete(conn, machine_id, user_id, False, now=3)
    retry = Provisioner(conn, FakeDriver(), settings, wait_ready=lambda **kw: True)
    assert retry.run_once() is True
    row = get_machine(conn, machine_id)
    assert row["state"] == "deleted" and row["ssh_port"] is None
    assert fake_storage["removed"]


def test_job_claim_done_and_failure_are_logged(
    conn, settings, user_id, fake_storage, caplog
):
    machine_id, job_id = make_machine(conn, user_id, "web-1")
    p = Provisioner(conn, FakeDriver(), settings, wait_ready=lambda **kw: True)
    with caplog.at_level(logging.INFO, logger="labcloud.provisioner"):
        assert p.run_once() is True

    claimed = next(r for r in caplog.records if r.getMessage() == "job claimed")
    assert claimed.fields == {
        "job_id": job_id,
        "kind": "create",
        "machine_id": machine_id,
    }
    done = next(r for r in caplog.records if r.getMessage() == "job done")
    assert done.fields["job_id"] == job_id
    assert done.fields["machine_id"] == machine_id


def test_compensation_repo_error_does_not_escape(
    monkeypatch, conn, settings, user_id, fake_storage
):
    make_machine(conn, user_id, "web-1")

    def _explode(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(provisioner.repo, "set_machine", _explode)
    p = Provisioner(conn, FakeDriver(fail_create=True), settings, wait_ready=lambda **kw: True)
    assert p.run_once() is True


def test_run_forever_survives_a_failed_iteration(
    monkeypatch, conn, settings, fake_storage
):
    def _explode():
        raise RuntimeError("boom")

    monkeypatch.setattr(provisioner.time, "sleep", lambda s: (_ for _ in ()).throw(_Stop(s)))
    p = Provisioner(conn, FakeDriver(), settings, wait_ready=lambda **kw: True)
    p.reconcile = _explode
    with pytest.raises(_Stop):
        p.run_forever()


def test_create_records_vnc_port(conn, settings, user_id, fake_storage):
    machine_id, _ = make_machine(conn, user_id, "web-1")
    driver = FakeDriver(vnc_port=5907)
    p = Provisioner(conn, driver, settings, wait_ready=lambda **kw: True)
    p.run_once()
    p.reconcile()
    assert get_machine(conn, machine_id)["vnc_port"] == 5907


def test_create_without_vnc_port_stores_null(conn, settings, user_id, fake_storage):
    machine_id, _ = make_machine(conn, user_id, "web-1")
    driver = FakeDriver(vnc_port=None)
    p = Provisioner(conn, driver, settings, wait_ready=lambda **kw: True)
    p.run_once()
    p.reconcile()
    assert get_machine(conn, machine_id)["vnc_port"] is None


def test_reconcile_sets_desktop_ready(conn, settings, tmp_path):
    settings.desktop_base = tmp_path / "desk.qcow2"
    settings.desktop_base.write_bytes(b"x")
    Provisioner(conn, FakeDriver(), settings).reconcile()
    assert get_meta(conn, "desktop_image_ready") == "1"
    settings.desktop_base.unlink()
    Provisioner(conn, FakeDriver(), settings).reconcile()
    assert get_meta(conn, "desktop_image_ready") == "0"
    settings.desktop_base.mkdir()
    Provisioner(conn, FakeDriver(), settings).reconcile()
    assert get_meta(conn, "desktop_image_ready") == "0"


def test_reconcile_records_vnc_port_of_running_machine(conn, settings, user_id, fake_storage):
    machine_id, _ = make_machine(conn, user_id, "web-1")
    p = Provisioner(
        conn, FakeDriver(vnc_port=5907), settings, wait_ready=lambda **kw: True
    )
    p.run_once()
    p.reconcile()
    conn.execute("UPDATE machines SET vnc_port = NULL WHERE id = ?", (machine_id,))
    Provisioner(conn, FakeDriver(vnc_port=5908), settings).reconcile()
    assert get_machine(conn, machine_id)["vnc_port"] == 5908


def test_reconcile_restarted_domain_records_new_vnc_port(
    conn, settings, user_id, fake_storage
):
    machine_id, _ = make_machine(conn, user_id, "web-1")
    p = Provisioner(
        conn, FakeDriver(vnc_port=5907), settings, wait_ready=lambda **kw: True
    )
    p.run_once()
    p.reconcile()
    driver = FakeDriver(state="stopped", vnc_port=5909)
    Provisioner(conn, driver, settings).reconcile()
    row = get_machine(conn, machine_id)
    assert driver.started == 1
    assert row["state"] == "running" and row["vnc_port"] == 5909


def test_create_uses_authorized_keys_list_and_falls_back_to_legacy_pubkey(
    conn, settings, user_id, fake_storage
):
    import json

    k2 = (
        "ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBBJFm"
        "On5f27S5peHzAfxaeHqxPWfizOFw1ipwEge9bzwsSt5dZ0VVFK9KLJtouAuqSRSqZIIUAT9kympW"
        "kUTKcg8= k2"
    )
    mid, _ = make_machine(conn, user_id, "multi-key")
    conn.execute(
        "UPDATE machines SET authorized_keys = ? WHERE id = ?",
        (json.dumps([TEST_PUBKEY, k2]), mid),
    )
    Provisioner(conn, FakeDriver(), settings, wait_ready=lambda **kw: True).run_once()
    assert TEST_PUBKEY in fake_storage["user_data"][0]
    assert k2 in fake_storage["user_data"][0]

    mid2, _ = make_machine(conn, user_id, "legacy-key")
    conn.execute("UPDATE machines SET authorized_keys = NULL WHERE id = ?", (mid2,))
    Provisioner(conn, FakeDriver(), settings, wait_ready=lambda **kw: True).run_once()
    assert TEST_PUBKEY in fake_storage["user_data"][1]

