import sys
from types import SimpleNamespace

import pytest

from conftest import FakeDriver, make_machine
from labcloud.driver import MachineSpec
from labcloud.libvirt_driver import LibvirtDriver
from labcloud.provisioner import Provisioner
from labcloud.repo import (
    get_machine,
    get_meta,
    request_delete,
    request_restart,
    request_stop,
    set_machine,
)
from labcloud.validate import SIZES


def _spec(tmp_path):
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


class _FakeLibvirtError(Exception):
    def get_error_code(self):
        return 1


class _FakeDomain:
    def __init__(self, state=1, fail_destroy=False):
        self._state = state
        self.fail_destroy = fail_destroy
        self.autostart = None
        self.destroyed = False
        self.undefined = False

    def state(self):
        return (self._state, 1)

    def setAutostart(self, value):
        self.autostart = value

    def destroy(self):
        if self.fail_destroy:
            raise _FakeLibvirtError("destroy failed")
        self.destroyed = True

    def undefineFlags(self, flags):
        self.undefined = True


class _FakeConn:
    def __init__(self, domain):
        self.domain = domain

    def getLibVersion(self):
        return 9000000

    def lookupByUUIDString(self, uuid):
        return self.domain


def _fake_libvirt(domain):
    return SimpleNamespace(
        libvirtError=_FakeLibvirtError,
        VIR_ERR_NO_DOMAIN=42,
        VIR_DOMAIN_RUNNING=1,
        VIR_DOMAIN_SHUTOFF=5,
        VIR_DOMAIN_CRASHED=6,
        VIR_DOMAIN_UNDEFINE_NVRAM=1,
        VIR_DOMAIN_UNDEFINE_MANAGED_SAVE=2,
        open=lambda uri: _FakeConn(domain),
    )


def test_libvirt_stop_destroys_domain_but_keeps_it_defined(monkeypatch, tmp_path):
    domain = _FakeDomain(state=1)
    monkeypatch.setitem(sys.modules, "libvirt", _fake_libvirt(domain))
    LibvirtDriver().stop(_spec(tmp_path))
    assert domain.autostart == 0
    assert domain.destroyed is True
    assert domain.undefined is False


def test_libvirt_stop_ignores_already_stopped_domain(monkeypatch, tmp_path):
    domain = _FakeDomain(state=5, fail_destroy=True)
    monkeypatch.setitem(sys.modules, "libvirt", _fake_libvirt(domain))
    LibvirtDriver().stop(_spec(tmp_path))
    assert domain.autostart == 0
    assert domain.undefined is False


def test_libvirt_stop_raises_when_domain_still_active(monkeypatch, tmp_path):
    domain = _FakeDomain(state=1, fail_destroy=True)
    monkeypatch.setitem(sys.modules, "libvirt", _fake_libvirt(domain))
    with pytest.raises(RuntimeError, match="cannot stop"):
        LibvirtDriver().stop(_spec(tmp_path))
    assert domain.autostart == 0
    assert domain.undefined is False


def test_reconcile_running_autostart_zero_stops_machine(conn, settings, user_id):
    machine_id, _ = make_machine(conn, user_id, "web-1")
    set_machine(conn, machine_id, "running", 1)
    request_stop(conn, machine_id)
    driver = FakeDriver()
    Provisioner(conn, driver, settings).reconcile()
    row = get_machine(conn, machine_id)
    assert driver.stop_calls == 1
    assert driver.started == 0
    assert row["state"] == "stopped"
    assert row["autostart"] == 0


def test_reconcile_restart_stops_then_starts_and_clears_flag(conn, settings, user_id):
    machine_id, _ = make_machine(conn, user_id, "web-1")
    set_machine(conn, machine_id, "running", 1, last_error="old error")
    request_restart(conn, machine_id)
    driver = FakeDriver(vnc_port=5911)
    Provisioner(conn, driver, settings).reconcile()
    row = get_machine(conn, machine_id)
    assert driver.stop_calls == 1
    assert driver.started == 1
    assert row["state"] == "running"
    assert row["restart_requested"] == 0
    assert row["last_error"] is None
    assert row["vnc_port"] == 5911


def test_reconcile_restart_start_failure_leaves_stopped_for_retry(
    conn, settings, user_id
):
    machine_id, _ = make_machine(conn, user_id, "web-1")
    set_machine(conn, machine_id, "running", 1)
    request_restart(conn, machine_id)
    clock = [100]
    driver = FakeDriver(state="stopped", fail_start=True)
    p = Provisioner(conn, driver, settings, now=lambda: clock[0])
    p.reconcile()
    row = get_machine(conn, machine_id)
    assert driver.stop_calls == 1
    assert driver.started == 1
    assert row["state"] == "stopped"
    assert row["restart_requested"] == 0
    assert "start boom" in row["last_error"]

    clock[0] = 129
    driver.fail_start = False
    p.reconcile()
    assert driver.started == 1
    clock[0] = 130
    p.reconcile()
    assert driver.started == 2
    assert get_machine(conn, machine_id)["state"] == "running"


def test_reconcile_stopped_autostart_zero_does_nothing(conn, settings, user_id):
    machine_id, _ = make_machine(conn, user_id, "web-1")
    set_machine(conn, machine_id, "stopped", 1, autostart=0, last_error="kept")
    driver = FakeDriver(state="stopped")
    clock = [100]
    p = Provisioner(conn, driver, settings, now=lambda: clock[0])
    p.reconcile()
    clock[0] = 1000
    p.reconcile()
    row = get_machine(conn, machine_id)
    assert driver.started == 0
    assert driver.stop_calls == 0
    assert row["state"] == "stopped"
    assert row["last_error"] == "kept"


def test_reconcile_stopped_checks_ram_budget_with_backoff(
    conn, settings, user_id, fake_storage
):
    small, _ = make_machine(conn, user_id, "small1", bypass=True)
    set_machine(conn, small, "stopped", 1)
    make_machine(conn, user_id, "large1", size=SIZES["large"], bypass=True)
    make_machine(conn, user_id, "large2", size=SIZES["large"], bypass=True)
    clock = [100]
    driver = FakeDriver(state="stopped")
    p = Provisioner(conn, driver, settings, now=lambda: clock[0])
    p.reconcile()
    row = get_machine(conn, small)
    assert driver.started == 0
    assert row["state"] == "stopped"
    assert "RAM budget" in row["last_error"]

    large1 = conn.execute("SELECT id FROM machines WHERE name = 'large1'").fetchone()["id"]
    set_machine(conn, large1, "failed", 101)
    clock[0] = 129
    p.reconcile()
    assert driver.started == 0
    clock[0] = 130
    p.reconcile()
    assert driver.started == 1
    row = get_machine(conn, small)
    assert row["state"] == "running"
    assert row["last_error"] is None


def test_reconcile_running_clears_last_error(conn, settings, user_id):
    machine_id, _ = make_machine(conn, user_id, "web-1")
    set_machine(conn, machine_id, "running", 1, last_error="old error")
    Provisioner(conn, FakeDriver(state="running"), settings).reconcile()
    assert get_machine(conn, machine_id)["last_error"] is None


def test_reconcile_writes_provisioner_heartbeat(conn, settings):
    Provisioner(conn, FakeDriver(), settings, now=lambda: 1234).reconcile()
    assert get_meta(conn, "provisioner_heartbeat") == "1234"


def test_delete_renames_machine_so_name_can_be_reused(
    conn, settings, user_id, fake_storage
):
    machine_id, create_job = make_machine(conn, user_id, "web")
    conn.execute("UPDATE jobs SET state = 'done' WHERE id = ?", (create_job,))
    set_machine(conn, machine_id, "running", 1)
    request_delete(conn, machine_id, user_id, False, now=2)
    driver = FakeDriver()
    assert Provisioner(conn, driver, settings, wait_ready=lambda **kw: True).run_once()
    row = get_machine(conn, machine_id)
    assert row["state"] == "deleted"
    assert row["name"] == f"web-{machine_id}"

    again, _ = make_machine(conn, user_id, "web")
    assert again != machine_id
    assert get_machine(conn, again)["name"] == "web"


def test_delete_truncates_renamed_long_name_to_32_chars(
    conn, settings, user_id, fake_storage
):
    name = "a" * 32
    machine_id, create_job = make_machine(conn, user_id, name)
    conn.execute("UPDATE jobs SET state = 'done' WHERE id = ?", (create_job,))
    set_machine(conn, machine_id, "running", 1)
    request_delete(conn, machine_id, user_id, False, now=2)
    Provisioner(
        conn, FakeDriver(), settings, wait_ready=lambda **kw: True
    ).run_once()
    renamed = get_machine(conn, machine_id)["name"]
    suffix = f"-{machine_id}"
    assert len(renamed) == 32
    assert renamed.endswith(suffix)
    assert renamed == f"{name[: 32 - len(suffix)]}{suffix}"


def test_delete_allowed_for_stopped_and_failed(
    conn, settings, user_id, fake_storage
):
    for state in ("stopped", "failed"):
        machine_id, create_job = make_machine(conn, user_id, f"m-{state}")
        conn.execute("UPDATE jobs SET state = 'done' WHERE id = ?", (create_job,))
        set_machine(conn, machine_id, state, 1)
        request_delete(conn, machine_id, user_id, False, now=2)
        assert Provisioner(
            conn, FakeDriver(), settings, wait_ready=lambda **kw: True
        ).run_once()
        assert get_machine(conn, machine_id)["state"] == "deleted"
