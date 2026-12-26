import json
import sqlite3

import pytest

from conftest import TEST_PUBKEY, make_machine
from labcloud.db import connect
from labcloud.repo import (
    DuplicateMachineName,
    Forbidden,
    Limits,
    NoFreePort,
    NotFound,
    QuotaExceeded,
    add_audit,
    claim_next_job,
    create_machine,
    create_user,
    finish_job,
    free_port,
    get_machine,
    get_meta,
    get_user,
    get_user_by_username,
    heartbeat_age,
    list_machines,
    list_users,
    machine_count_for_user,
    reclaim_stale_jobs,
    record_health,
    release_failed_name,
    request_delete,
    request_restart,
    request_start,
    request_stop,
    reserved_ram_mb,
    set_machine,
    set_meta,
    set_user_disabled,
)
from labcloud.validate import SIZES


def _row(conn, machine_id):
    return get_machine(conn, machine_id)


def _count(conn, table):
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_create_machine_stores_fields(conn, user_id):
    machine_id, job_id = create_machine(
        conn,
        owner_id=user_id,
        name="web-1",
        size=SIZES["small"],
        pubkey=TEST_PUBKEY,
        fingerprint="SHA256:fp",
        ports=[8080, 9090],
        ssh_user="dev",
        now=111,
    )
    row = _row(conn, machine_id)
    assert row["state"] == "creating"
    assert (row["vcpu"], row["ram_mb"], row["disk_gb"]) == (1, 1024, 10)
    assert row["ssh_port"] == 2201
    assert row["ssh_user"] == "dev"
    assert row["pubkey"] == TEST_PUBKEY
    assert row["pubkey_fingerprint"] == "SHA256:fp"
    assert json.loads(row["extra_ports"]) == [8080, 9090]
    assert row["domain_uuid"] and row["autostart"] == 1
    assert (row["created_at"], row["deleted_at"]) == (111, None)
    job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    assert (job["kind"], job["state"], job["machine_id"]) == ("create", "queued", machine_id)


def test_machine_image_defaults_to_base(conn, user_id):
    mid, _ = make_machine(conn, user_id, "web-1")
    assert get_machine(conn, mid)["image"] == "base"


def test_machine_image_desktop_is_stored(conn, user_id):
    mid, _ = make_machine(conn, user_id, "web-1", image="desktop")
    assert get_machine(conn, mid)["image"] == "desktop"


def test_meta_roundtrip_and_missing_key(conn):
    assert get_meta(conn, "desktop_ready") is None
    set_meta(conn, "desktop_ready", "1")
    assert get_meta(conn, "desktop_ready") == "1"
    set_meta(conn, "desktop_ready", "0")
    assert get_meta(conn, "desktop_ready") == "0"


def test_quota_counts_only_active_states(conn, user_id):
    m1, _ = make_machine(conn, user_id, "alpha")
    make_machine(conn, user_id, "bravo")
    set_machine(conn, m1, "failed", now=1)
    make_machine(conn, user_id, "charlie")
    with pytest.raises(QuotaExceeded):
        make_machine(conn, user_id, "delta")


def test_stopped_machine_frees_ram_but_keeps_user_slot(conn, user_id):
    m1, _ = make_machine(conn, user_id, "alpha")
    m2, _ = make_machine(conn, user_id, "bravo")
    set_machine(conn, m1, "stopped", now=1)
    set_machine(conn, m2, "stopped", now=1)
    assert reserved_ram_mb(conn) == 0
    assert machine_count_for_user(conn, user_id) == 2
    with pytest.raises(QuotaExceeded):
        make_machine(conn, user_id, "charlie")


def test_global_ram_budget_ignores_user_bypass(conn, admin_id):
    make_machine(conn, admin_id, "alpha", size=SIZES["large"], bypass=True)
    make_machine(conn, admin_id, "bravo", size=SIZES["large"], bypass=True)
    with pytest.raises(QuotaExceeded):
        make_machine(conn, admin_id, "charlie", size=SIZES["small"], bypass=True)


def test_lowest_free_port(conn, user_id):
    a, _ = make_machine(conn, user_id, "alpha")
    b, _ = make_machine(conn, user_id, "bravo")
    assert (_row(conn, a)["ssh_port"], _row(conn, b)["ssh_port"]) == (2201, 2202)


def _free_port_pair():
    import socket

    for base in range(30000, 50000):
        sockets = []
        try:
            for port in (base, base + 1):
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.bind(("0.0.0.0", port))
                sockets.append(sock)
            return base, base + 1
        except OSError:
            pass
        finally:
            for sock in sockets:
                sock.close()
    raise AssertionError("no free port pair")


def test_custom_limits_control_quota_and_port_range(conn, user_id):
    port_a, port_b = _free_port_pair()
    limits = Limits(
        per_user_limit=10, ram_budget_mb=8192, port_start=port_a, port_end=port_b
    )
    first, _ = make_machine(conn, user_id, "alpha", limits=limits)
    second, _ = make_machine(conn, user_id, "bravo", limits=limits)
    assert (_row(conn, first)["ssh_port"], _row(conn, second)["ssh_port"]) == (
        port_a,
        port_b,
    )
    with pytest.raises(NoFreePort):
        make_machine(conn, user_id, "charlie", limits=limits)

    tight = Limits(
        per_user_limit=1, ram_budget_mb=8192, port_start=port_a, port_end=port_b
    )
    with pytest.raises(QuotaExceeded):
        make_machine(conn, user_id, "delta", limits=tight)

    roomy = Limits(
        per_user_limit=10, ram_budget_mb=1024, port_start=port_a, port_end=port_b
    )
    with pytest.raises(QuotaExceeded):
        make_machine(conn, user_id, "echo", limits=roomy)


def test_duplicate_machine_name(conn, user_id):
    make_machine(conn, user_id, "alpha")
    with pytest.raises(DuplicateMachineName):
        make_machine(conn, user_id, "alpha")


def test_failed_insert_leaves_no_machine_or_job(conn, user_id):
    make_machine(conn, user_id, "alpha", size=SIZES["large"])
    make_machine(conn, user_id, "bravo", size=SIZES["large"])
    with pytest.raises(QuotaExceeded):
        make_machine(conn, user_id, "charlie", size=SIZES["small"])
    assert _count(conn, "machines") == 2
    assert _count(conn, "jobs") == 2


def test_job_insert_failure_rolls_back_machine(conn, user_id):
    conn.execute(
        "CREATE TRIGGER boom BEFORE INSERT ON jobs BEGIN SELECT RAISE(ABORT, 'boom'); END"
    )
    with pytest.raises(sqlite3.IntegrityError):
        make_machine(conn, user_id, "alpha")
    assert _count(conn, "machines") == 0
    assert _count(conn, "jobs") == 0
    assert not conn.in_transaction


def test_no_free_port(conn, user_id):
    for port in range(2201, 2300):
        conn.execute(
            "INSERT INTO machines (owner_id, name, state, vcpu, ram_mb, disk_gb, ssh_port,"
            " ssh_user, pubkey, extra_ports, created_at)"
            " VALUES (?, ?, 'failed', 1, 1024, 10, ?, 'dev', 'k', '[]', 0)",
            (user_id, f"m-{port}", port),
        )
    with pytest.raises(NoFreePort):
        make_machine(conn, user_id, "wanted", bypass=True)


def test_free_port_reuses_lowest_port(conn, user_id):
    a, _ = make_machine(conn, user_id, "alpha")
    make_machine(conn, user_id, "bravo")
    free_port(conn, a)
    assert _row(conn, a)["ssh_port"] is None
    c, _ = make_machine(conn, user_id, "charlie", bypass=True)
    assert _row(conn, c)["ssh_port"] == 2201


def test_request_delete_by_owner(conn, user_id):
    machine_id, _ = make_machine(conn, user_id, "alpha")
    job_id = request_delete(conn, machine_id, user_id, False, now=50)
    job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    assert (job["kind"], job["state"], job["machine_id"]) == ("delete", "queued", machine_id)
    assert job["created_at"] == 50
    assert _row(conn, machine_id)["state"] == "deleting"


def test_request_delete_rolls_back_state_on_job_failure(conn, user_id):
    machine_id, _ = make_machine(conn, user_id, "alpha")
    conn.execute(
        "CREATE TRIGGER boom BEFORE INSERT ON jobs BEGIN SELECT RAISE(ABORT, 'boom'); END"
    )
    with pytest.raises(sqlite3.IntegrityError):
        request_delete(conn, machine_id, user_id, False, now=5)
    assert _row(conn, machine_id)["state"] == "creating"
    assert _count(conn, "jobs") == 1
    assert not conn.in_transaction


def test_request_delete_by_admin(conn, user_id, admin_id):
    machine_id, _ = make_machine(conn, user_id, "alpha")
    request_delete(conn, machine_id, admin_id, True, now=50)
    assert _row(conn, machine_id)["state"] == "deleting"


def test_request_delete_forbidden_for_other_user(conn, user_id, admin_id):
    machine_id, _ = make_machine(conn, user_id, "alpha")
    with pytest.raises(Forbidden):
        request_delete(conn, machine_id, admin_id, False, now=50)
    assert _row(conn, machine_id)["state"] == "creating"


def test_request_delete_missing_or_already_deleting(conn, user_id):
    with pytest.raises(NotFound):
        request_delete(conn, 999, user_id, False, now=50)
    machine_id, _ = make_machine(conn, user_id, "alpha")
    request_delete(conn, machine_id, user_id, False, now=50)
    with pytest.raises(NotFound):
        request_delete(conn, machine_id, user_id, False, now=51)
    assert _count(conn, "jobs") == 2


def test_set_machine_fields_and_deleted_at(conn, user_id):
    machine_id, _ = make_machine(conn, user_id, "alpha")
    set_machine(conn, machine_id, "running", now=10, last_error="boom")
    row = _row(conn, machine_id)
    assert (row["state"], row["last_error"]) == ("running", "boom")
    set_machine(conn, machine_id, "deleted", now=20)
    row = _row(conn, machine_id)
    assert (row["state"], row["deleted_at"]) == ("deleted", 20)


def test_set_machine_rejects_unknown_field(conn, user_id):
    machine_id, _ = make_machine(conn, user_id, "alpha")
    with pytest.raises(ValueError):
        set_machine(conn, machine_id, "running", now=1, bogus=3)


def test_list_machines_filters_owner_and_deleted(conn, user_id, admin_id):
    mine, _ = make_machine(conn, user_id, "alpha")
    make_machine(conn, admin_id, "bravo")
    assert len(list_machines(conn, user_id)) == 1
    assert len(list_machines(conn, None)) == 2
    set_machine(conn, mine, "deleted", now=5)
    assert list_machines(conn, user_id) == []
    assert len(list_machines(conn, user_id, include_deleted=True)) == 1
    assert len(list_machines(conn, None)) == 1
    assert len(list_machines(conn, None, include_deleted=True)) == 2


def test_add_audit(conn, user_id, machine_id):
    add_audit(conn, user_id, "create", machine_id=machine_id, now=7)
    row = conn.execute("SELECT * FROM audit").fetchone()
    assert (row["user_id"], row["action"], row["machine_id"], row["at"]) == (
        user_id,
        "create",
        machine_id,
        7,
    )


def test_add_audit_defaults_now(conn, user_id):
    add_audit(conn, user_id, "login")
    row = conn.execute("SELECT * FROM audit").fetchone()
    assert row["machine_id"] is None and row["at"] > 0


def test_claim_next_job_in_order(conn, user_id):
    _, job1 = make_machine(conn, user_id, "alpha")
    _, job2 = make_machine(conn, user_id, "bravo")
    first = claim_next_job(conn, now=100)
    assert first["id"] == job1
    assert (first["state"], first["locked_at"], first["started_at"], first["attempts"]) == (
        "running",
        100,
        100,
        1,
    )
    second = claim_next_job(conn, now=200)
    assert (second["id"], second["started_at"]) == (job2, 200)
    assert claim_next_job(conn, now=300) is None


def test_claim_next_job_is_atomic_across_connections(conn, settings, user_id):
    make_machine(conn, user_id, "alpha")
    other = connect(settings.db_path)
    try:
        mine = claim_next_job(conn, now=100)
        theirs = claim_next_job(other, now=100)
    finally:
        other.close()
    assert (mine is None) != (theirs is None)
    claimed = mine or theirs
    assert claimed["state"] == "running"
    assert claimed["attempts"] == 1
    assert _count(conn, "jobs") == 1


def test_finish_job(conn, user_id):
    _, job_id = make_machine(conn, user_id, "alpha")
    claim_next_job(conn, now=100)
    finish_job(conn, job_id, "failed", now=150, error="boom")
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    assert (row["state"], row["finished_at"], row["error"], row["locked_at"]) == (
        "failed",
        150,
        "boom",
        None,
    )


def test_reclaim_stale_jobs(conn, user_id):
    _, job_id = make_machine(conn, user_id, "alpha")
    claim_next_job(conn, now=1000)
    assert reclaim_stale_jobs(conn, now=1250) == []
    stale = reclaim_stale_jobs(conn, now=1301)
    assert [row["id"] for row in stale] == [job_id]
    assert _count(conn, "jobs") == 1
    assert conn.execute("SELECT state FROM jobs WHERE id = ?", (job_id,)).fetchone()[0] == "running"


def test_create_and_lookup_users(conn):
    user_id = create_user(conn, "bob", "hash", now=42)
    assert isinstance(user_id, int)
    row = get_user_by_username(conn, "bob")
    assert (row["id"], row["role"], row["created_at"]) == (user_id, "user", 42)
    assert get_user(conn, user_id)["username"] == "bob"
    assert [r["username"] for r in list_users(conn)] == ["bob"]
    assert get_user(conn, 999) is None
    assert get_user_by_username(conn, "nobody") is None


def test_get_machine_missing(conn):
    assert get_machine(conn, 999) is None


def test_heartbeat_age(conn):
    assert heartbeat_age(conn, "provisioner_heartbeat", 100) is None
    set_meta(conn, "provisioner_heartbeat", "70")
    assert heartbeat_age(conn, "provisioner_heartbeat", 100) == 30
    set_meta(conn, "provisioner_heartbeat", "not-a-number")
    assert heartbeat_age(conn, "provisioner_heartbeat", 100) is None


def test_record_health_updates_checked_at_and_disk(conn, user_id):
    machine_id, _ = make_machine(conn, user_id, "alpha")
    record_health(conn, machine_id, 100, 43)
    row = _row(conn, machine_id)
    assert (row["checked_at"], row["disk_pct"]) == (100, 43)
    record_health(conn, machine_id, 160, None)
    row = _row(conn, machine_id)
    assert (row["checked_at"], row["disk_pct"]) == (160, None)
    with pytest.raises(NotFound):
        record_health(conn, 999, 100, 1)


def test_request_stop_sets_autostart_zero(conn, user_id):
    machine_id, _ = make_machine(conn, user_id, "alpha")
    set_machine(conn, machine_id, "running", now=1)
    request_stop(conn, machine_id)
    row = _row(conn, machine_id)
    assert row["state"] == "running" and row["autostart"] == 0
    with pytest.raises(NotFound):
        request_stop(conn, 999)
    set_machine(conn, machine_id, "stopped", now=2)
    with pytest.raises(NotFound):
        request_stop(conn, machine_id)


def test_request_start_sets_autostart_one(conn, user_id):
    machine_id, _ = make_machine(conn, user_id, "alpha")
    set_machine(conn, machine_id, "stopped", now=1, autostart=0)
    limits = Limits(ram_budget_mb=8192)
    request_start(conn, machine_id, limits)
    row = _row(conn, machine_id)
    assert row["state"] == "stopped" and row["autostart"] == 1
    with pytest.raises(NotFound):
        request_start(conn, 999, limits)
    set_machine(conn, machine_id, "running", now=2)
    with pytest.raises(NotFound):
        request_start(conn, machine_id, limits)


def test_request_start_quota_exceeded_leaves_autostart_untouched(conn, user_id):
    stopped, _ = make_machine(conn, user_id, "alpha", bypass=True)
    set_machine(conn, stopped, "stopped", now=1, autostart=0)
    make_machine(conn, user_id, "bravo", size=SIZES["large"], bypass=True)
    make_machine(conn, user_id, "charlie", size=SIZES["large"], bypass=True)
    with pytest.raises(QuotaExceeded):
        request_start(conn, stopped, Limits(ram_budget_mb=8192))
    assert _row(conn, stopped)["autostart"] == 0


def test_request_start_accepts_machine_after_ram_is_freed(conn, user_id):
    stopped, _ = make_machine(conn, user_id, "alpha", bypass=True)
    set_machine(conn, stopped, "stopped", now=1, autostart=0)
    make_machine(conn, user_id, "bravo", size=SIZES["large"], bypass=True)
    make_machine(conn, user_id, "charlie", size=SIZES["large"], bypass=True)
    running = conn.execute("SELECT id FROM machines WHERE name = 'bravo'").fetchone()["id"]
    set_machine(conn, running, "stopped", now=2)
    request_start(conn, stopped, Limits(ram_budget_mb=8192))
    assert _row(conn, stopped)["autostart"] == 1


def test_request_restart_sets_flags(conn, user_id):
    machine_id, _ = make_machine(conn, user_id, "alpha")
    set_machine(conn, machine_id, "running", now=1, autostart=0)
    request_restart(conn, machine_id)
    row = _row(conn, machine_id)
    assert (row["autostart"], row["restart_requested"]) == (1, 1)
    with pytest.raises(NotFound):
        request_restart(conn, 999)
    set_machine(conn, machine_id, "stopped", now=2)
    with pytest.raises(NotFound):
        request_restart(conn, machine_id)


def test_set_user_disabled_and_admin_self_guard(conn, user_id, admin_id):
    set_user_disabled(conn, user_id, True)
    assert get_user(conn, user_id)["disabled"] == 1
    set_user_disabled(conn, user_id, False)
    assert get_user(conn, user_id)["disabled"] == 0
    with pytest.raises(Forbidden):
        set_user_disabled(conn, admin_id, True)
    assert get_user(conn, admin_id)["disabled"] == 0
    with pytest.raises(Forbidden):
        set_user_disabled(conn, user_id, True, actor_id=user_id)
    with pytest.raises(NotFound):
        set_user_disabled(conn, 999, True)


def test_release_failed_name_renames_and_returns_original(conn, user_id):
    machine_id, _ = make_machine(conn, user_id, "alpha")
    set_machine(conn, machine_id, "failed", now=1)
    assert release_failed_name(conn, machine_id) == "alpha"
    row = _row(conn, machine_id)
    assert row["state"] == "failed"
    assert row["name"] == f"alpha-{machine_id}"
    new_id, _ = make_machine(conn, user_id, "alpha")
    assert _row(conn, new_id)["name"] == "alpha"
    with pytest.raises(NotFound):
        release_failed_name(conn, 999)
    set_machine(conn, new_id, "running", now=2)
    with pytest.raises(NotFound):
        release_failed_name(conn, new_id)


def test_release_failed_name_truncates_long_name(conn, user_id):
    name = "b" * 32
    machine_id, _ = make_machine(conn, user_id, name)
    set_machine(conn, machine_id, "failed", now=1)
    assert release_failed_name(conn, machine_id) == name
    renamed = _row(conn, machine_id)["name"]
    suffix = f"-{machine_id}"
    assert len(renamed) == 32
    assert renamed.endswith(suffix)
    assert renamed == f"{name[: 32 - len(suffix)]}{suffix}"
