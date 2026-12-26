from conftest import FakeDriver, make_machine
from labcloud.provisioner import Provisioner
from labcloud.repo import get_machine, request_delete, set_machine


def _jobs(conn, machine_id):
    return conn.execute(
        "SELECT * FROM jobs WHERE machine_id=? ORDER BY id", (machine_id,)
    ).fetchall()


def test_delete_removes_domain_files_port_and_row(conn, settings, user_id, fake_storage):
    machine_id, job_id = make_machine(conn, user_id, "web-1")
    conn.execute("UPDATE jobs SET state='done' WHERE id=?", (job_id,))
    set_machine(conn, machine_id, "running", now=1)
    request_delete(conn, machine_id, user_id, False, now=2)
    driver = FakeDriver()
    p = Provisioner(conn, driver, settings, wait_ready=lambda **kw: True)
    p.run_once()
    row = get_machine(conn, machine_id)
    assert row["state"] == "deleted" and row["deleted_at"] is not None
    assert row["ssh_port"] is None
    assert driver.destroyed and fake_storage["removed"]


def test_delete_cancels_queued_create(conn, settings, user_id, fake_storage):
    machine_id, create_job = make_machine(conn, user_id, "web-1")
    request_delete(conn, machine_id, user_id, False, now=1)
    driver = FakeDriver()
    Provisioner(conn, driver, settings, wait_ready=lambda **kw: True).run_once()  # cancels create
    assert get_machine(conn, machine_id)["state"] == "deleting"
    Provisioner(conn, driver, settings, wait_ready=lambda **kw: True).run_once()  # delete runs
    assert get_machine(conn, machine_id)["state"] == "deleted"
    assert driver.created == []
    states = {(job["id"], job["state"]) for job in _jobs(conn, machine_id)}
    assert states == {(create_job, "cancelled"), (create_job + 1, "done")}


def test_delete_during_running_create_finishes_create_then_deletes(
    conn, settings, user_id, fake_storage
):
    machine_id, create_job = make_machine(conn, user_id, "web-1")
    driver = FakeDriver()

    p = Provisioner(conn, driver, settings, wait_ready=lambda **kw: True)
    assert p.run_once() is True

    create = conn.execute("SELECT * FROM jobs WHERE id=?", (create_job,)).fetchone()
    assert create["state"] == "done"
    assert driver.created  # the create was allowed to finish
    assert get_machine(conn, machine_id)["state"] == "creating"

    def delete_then_ready(**kwargs):
        request_delete(conn, machine_id, user_id, False, now=5)
        return True

    p2 = Provisioner(conn, driver, settings, wait_ready=delete_then_ready)
    p2.reconcile()
    row = get_machine(conn, machine_id)
    assert row["state"] == "deleting"

    assert p2.run_once() is True
    row = get_machine(conn, machine_id)
    assert row["state"] == "deleted" and row["ssh_port"] is None
    assert fake_storage["removed"] and driver.destroyed


def test_delete_during_failing_create_leaves_cleanup_to_delete(
    conn, settings, user_id, fake_storage
):
    machine_id, create_job = make_machine(conn, user_id, "web-1")
    conn.execute("UPDATE jobs SET state='done' WHERE id=?", (create_job,))
    set_machine(conn, machine_id, "failed", now=1, last_error="create boom")
    request_delete(conn, machine_id, user_id, False, now=5)
    driver = FakeDriver()
    p = Provisioner(conn, driver, settings, wait_ready=lambda **kw: True)
    assert p.run_once() is True
    row = get_machine(conn, machine_id)
    assert row["state"] == "deleted" and row["ssh_port"] is None
    assert fake_storage["removed"] and driver.destroyed


def test_reconcile_keeps_running_on_unknown_domain_state(conn, settings, user_id):
    machine_id, _ = make_machine(conn, user_id, "web-1")
    set_machine(conn, machine_id, "running", now=1)
    Provisioner(conn, FakeDriver(state="unknown"), settings).reconcile()
    assert get_machine(conn, machine_id)["state"] == "running"


def test_reconcile_keeps_running_when_driver_raises(conn, settings, user_id):
    machine_id, _ = make_machine(conn, user_id, "web-1")
    set_machine(conn, machine_id, "running", now=1)
    Provisioner(conn, FakeDriver(fail_state=True), settings).reconcile()
    assert get_machine(conn, machine_id)["state"] == "running"


def test_reconcile_starts_stopped_domain_after_reboot(conn, settings, user_id):
    machine_id, _ = make_machine(conn, user_id, "web-1")
    set_machine(conn, machine_id, "running", now=1)
    driver = FakeDriver(state="stopped")
    Provisioner(conn, driver, settings).reconcile()
    assert driver.started == 1
    assert get_machine(conn, machine_id)["state"] == "running"


def test_reconcile_marks_stopped_when_start_fails(conn, settings, user_id):
    machine_id, _ = make_machine(conn, user_id, "web-1")
    set_machine(conn, machine_id, "running", now=1)
    driver = FakeDriver(state="stopped", fail_start=True)
    Provisioner(conn, driver, settings).reconcile()
    row = get_machine(conn, machine_id)
    assert row["state"] == "stopped"
    assert "start boom" in row["last_error"]


def test_reconcile_marks_missing_domain_failed(conn, settings, user_id):
    machine_id, _ = make_machine(conn, user_id, "web-1")
    set_machine(conn, machine_id, "running", now=1)
    Provisioner(conn, FakeDriver(state="missing"), settings).reconcile()
    row = get_machine(conn, machine_id)
    assert row["state"] == "failed"
    assert "missing" in row["last_error"]


def test_reconcile_leaves_non_running_machines_alone(conn, settings, user_id):
    machine_id, _ = make_machine(conn, user_id, "web-1")
    driver = FakeDriver(state="missing")
    Provisioner(conn, driver, settings).reconcile()
    assert get_machine(conn, machine_id)["state"] == "creating"
    assert driver.started == 0


def test_delete_failure_keeps_deleting_and_retries(conn, settings, user_id, fake_storage):
    machine_id, job_id = make_machine(conn, user_id, "web-1")
    conn.execute("UPDATE jobs SET state='done' WHERE id=?", (job_id,))
    set_machine(conn, machine_id, "running", now=1)
    request_delete(conn, machine_id, user_id, False, now=2)
    driver = FakeDriver(fail_destroy=True)
    p = Provisioner(conn, driver, settings, wait_ready=lambda **kw: True)

    p.run_once()

    row = get_machine(conn, machine_id)
    assert row["state"] == "deleting"
    assert row["ssh_port"] == 2201
    assert "destroy boom" in row["last_error"]
    job = _jobs(conn, machine_id)[-1]
    assert job["state"] == "queued" and job["attempts"] == 1
    assert fake_storage["removed"] == []


def test_delete_retry_waits_for_backoff(conn, settings, user_id, fake_storage):
    machine_id, job_id = make_machine(conn, user_id, "web-1")
    conn.execute("UPDATE jobs SET state='done' WHERE id=?", (job_id,))
    set_machine(conn, machine_id, "running", now=1)
    request_delete(conn, machine_id, user_id, False, now=2)
    clock = [100]
    driver = FakeDriver(fail_destroy=True)
    p = Provisioner(conn, driver, settings, now=lambda: clock[0], wait_ready=lambda **kw: True)

    assert p.run_once() is True
    job = _jobs(conn, machine_id)[-1]
    assert job["state"] == "queued" and job["locked_at"] == 130

    driver.fail_destroy = False
    clock[0] = 129
    assert p.run_once() is False
    clock[0] = 130
    assert p.run_once() is True
    assert get_machine(conn, machine_id)["state"] == "deleted"


def test_delete_fails_after_three_attempts(conn, settings, user_id, fake_storage):
    machine_id, job_id = make_machine(conn, user_id, "web-1")
    conn.execute("UPDATE jobs SET state='done' WHERE id=?", (job_id,))
    set_machine(conn, machine_id, "running", now=1)
    request_delete(conn, machine_id, user_id, False, now=2)
    driver = FakeDriver(fail_destroy=True)
    clock = [100]
    p = Provisioner(conn, driver, settings, now=lambda: clock[0], wait_ready=lambda **kw: True)

    for _ in range(3):
        assert p.run_once() is True
        clock[0] += 200

    row = get_machine(conn, machine_id)
    job = _jobs(conn, machine_id)[-1]
    assert row["state"] == "failed"
    assert row["ssh_port"] == 2201  # domain is still there: port must stay
    assert job["state"] == "failed" and job["attempts"] == 3


def _stale_delete(conn, settings, user_id, attempts):
    machine_id, create_job = make_machine(conn, user_id, "web-1")
    conn.execute("UPDATE jobs SET state='done' WHERE id=?", (create_job,))
    set_machine(conn, machine_id, "running", now=1)
    delete_job = request_delete(conn, machine_id, user_id, False, now=2)
    conn.execute(
        "UPDATE jobs SET state='running', locked_at=0, attempts=? WHERE id=?",
        (attempts, delete_job),
    )
    return machine_id, delete_job


def test_stale_delete_job_is_requeued(conn, settings, user_id, fake_storage):
    machine_id, delete_job = _stale_delete(conn, settings, user_id, attempts=1)
    Provisioner(conn, FakeDriver(), settings, now=lambda: 1000).reconcile()
    job = conn.execute("SELECT * FROM jobs WHERE id=?", (delete_job,)).fetchone()
    assert job["state"] == "queued" and job["locked_at"] == 1030
    assert job["attempts"] == 1  # retained, not reset
    assert get_machine(conn, machine_id)["state"] == "deleting"


def test_stale_delete_job_fails_after_three_attempts(conn, settings, user_id, fake_storage):
    machine_id, delete_job = _stale_delete(conn, settings, user_id, attempts=3)
    Provisioner(conn, FakeDriver(), settings, now=lambda: 1000).reconcile()
    row = get_machine(conn, machine_id)
    job = conn.execute("SELECT * FROM jobs WHERE id=?", (delete_job,)).fetchone()
    assert row["state"] == "failed"
    assert row["last_error"] == "delete job lost its lease"
    assert job["state"] == "failed"


def test_stale_create_yields_to_pending_delete(conn, settings, user_id, fake_storage):
    machine_id, create_job = make_machine(conn, user_id, "web-1")
    conn.execute(
        "UPDATE jobs SET state='running', locked_at=0, attempts=1 WHERE id=?", (create_job,)
    )
    request_delete(conn, machine_id, user_id, False, now=1)
    driver = FakeDriver()
    p = Provisioner(conn, driver, settings, now=lambda: 1000, wait_ready=lambda **kw: True)

    p.reconcile()

    create = conn.execute("SELECT * FROM jobs WHERE id=?", (create_job,)).fetchone()
    assert create["state"] == "cancelled"

    p.run_once()

    row = get_machine(conn, machine_id)
    assert row["state"] == "deleted" and row["ssh_port"] is None
    assert fake_storage["removed"]
