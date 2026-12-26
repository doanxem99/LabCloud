"""Provisioner: turns queued jobs into running guests, compensating every failure."""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path

from labcloud import repo
from labcloud.cloudinit import build_seed_iso, render_meta_data, render_user_data
from labcloud.config import Settings, load_settings
from labcloud.db import connect
from labcloud.driver import MachineSpec, ProvisionerDriver
from labcloud.guest import wait_ready as guest_wait_ready
from labcloud.storage import create_overlay, remove_files

log = logging.getLogger(__name__)

JOB_LEASE_S = 300
DELETE_ATTEMPTS = 3
RETRY_BACKOFF_S = 30
READY_CHECK_TIMEOUT_S = 1


def spec_from_row(row: sqlite3.Row, settings: Settings) -> MachineSpec:
    domain_uuid = row["domain_uuid"]
    volume_path = row["volume_path"]
    seed_path = row["seed_path"]
    return MachineSpec(
        uuid=domain_uuid,
        name=row["name"],
        vcpu=row["vcpu"],
        ram_mb=row["ram_mb"],
        disk_gb=row["disk_gb"],
        ssh_port=row["ssh_port"],
        overlay_path=(
            Path(volume_path)
            if volume_path
            else settings.images_dir / f"{domain_uuid}.qcow2"
        ),
        seed_path=(
            Path(seed_path)
            if seed_path
            else settings.images_dir / f"{domain_uuid}-seed.iso"
        ),
        base_image=(
            settings.desktop_base if row["image"] == "desktop" else settings.base_image
        ),
        vnc_password=row["vnc_password"] or "",
    )


def _management_pubkey(settings: Settings) -> str:
    # ssh-keygen writes the public half next to the private key.
    return Path(f"{settings.management_key}.pub").read_text(encoding="utf-8").strip()


class Provisioner:
    def __init__(
        self,
        conn: sqlite3.Connection,
        driver: ProvisionerDriver,
        settings: Settings,
        now: Callable[[], int] | None = None,
        wait_ready: Callable[..., bool] | None = None,
    ) -> None:
        self.conn = conn
        self.driver = driver
        self.settings = settings
        self._now = now or (lambda: int(time.time()))
        self._wait_ready = wait_ready or guest_wait_ready
        self._stopped_retry_at: dict[int, int] = {}

    def run_once(self) -> bool:
        job = repo.claim_next_job(self.conn, self._now(), JOB_LEASE_S)
        if job is None:
            return False
        log.info(
            "job claimed",
            extra={
                "fields": {
                    "job_id": job["id"],
                    "kind": job["kind"],
                    "machine_id": job["machine_id"],
                }
            },
        )
        self._run_job(job)
        return True

    def reconcile(self, lease_s: int = JOB_LEASE_S) -> None:
        now = self._now()
        repo.set_meta(self.conn, "provisioner_heartbeat", str(now))
        repo.set_meta(
            self.conn,
            "desktop_image_ready",
            "1" if self.settings.desktop_base.is_file() else "0",
        )
        for job in repo.reclaim_stale_jobs(self.conn, now, lease_s):
            if job["kind"] != "create":
                self._requeue_stale_delete(job, now)
                continue
            # The stalled claim still counts as one attempt; never retry it.
            self.conn.execute(
                "UPDATE jobs SET attempts = MAX(attempts, 1) WHERE id = ?", (job["id"],)
            )
            row = repo.get_machine(self.conn, job["machine_id"])
            if row is None:
                self._fail_orphan_job(job, f"machine {job['machine_id']} is gone")
                continue
            if row["state"] == "deleting":
                # A delete requested during the stalled create owns the cleanup.
                repo.finish_job(self.conn, job["id"], "cancelled", now)
                continue
            spec = spec_from_row(row, self.settings)
            try:
                state = self.driver.state(spec)
            except Exception:
                log.warning("cannot read domain state for stale job %s", job["id"])
                state = None
            if state == "running":
                try:
                    self._await_guest(job, row, spec)
                except Exception as error:
                    self._safe_compensate(job, row, spec, str(error))
                continue
            self._safe_compensate(job, row, spec, "stale create job")
        for row in repo.list_machines(self.conn, None):
            if row["state"] == "running":
                self._reconcile_running(row, now)
            elif row["state"] == "stopped":
                self._reconcile_stopped(row, now)
            elif row["state"] == "creating":
                self._reconcile_creating(row, now)

    def _requeue_stale_delete(self, job: sqlite3.Row, now: int) -> None:
        if job["attempts"] >= DELETE_ATTEMPTS:
            row = repo.get_machine(self.conn, job["machine_id"])
            if row is not None:
                repo.set_machine(
                    self.conn,
                    row["id"],
                    "failed",
                    now,
                    last_error="delete job lost its lease",
                )
            self._finish(job, "failed", "delete job lost its lease", now)
            return
        self.conn.execute(
            "UPDATE jobs SET state = 'queued', locked_at = ? WHERE id = ?",
            (now + RETRY_BACKOFF_S * max(job["attempts"], 1), job["id"]),
        )

    def _reconcile_running(self, row: sqlite3.Row, now: int) -> None:
        spec = spec_from_row(row, self.settings)
        if not row["autostart"]:
            try:
                self.driver.stop(spec)
            except Exception as error:
                log.warning(
                    "cannot stop machine %s", row["id"], exc_info=True
                )
                repo.set_machine(
                    self.conn, row["id"], "running", now, last_error=str(error)
                )
                return
            self._stopped_retry_at.pop(row["id"], None)
            repo.set_machine(
                self.conn, row["id"], "stopped", now, last_error=None, restart_requested=0
            )
            return
        if row["restart_requested"]:
            try:
                self.driver.stop(spec)
            except Exception as error:
                log.warning(
                    "cannot stop machine %s for restart", row["id"], exc_info=True
                )
                repo.set_machine(
                    self.conn, row["id"], "running", now, last_error=str(error)
                )
                return
            try:
                self.driver.start(spec)
            except Exception as error:
                repo.set_machine(
                    self.conn,
                    row["id"],
                    "stopped",
                    now,
                    last_error=str(error),
                    restart_requested=0,
                )
                self._stopped_retry_at[row["id"]] = now + RETRY_BACKOFF_S
                return
            self._record_vnc_port(row, spec, now)
            return
        try:
            state = self.driver.state(spec)
        except Exception:
            # A transient driver error must not fail a machine that may still run.
            log.warning("cannot read domain state for machine %s", row["id"], exc_info=True)
            return
        if state in ("running", "unknown"):
            if state == "unknown":
                log.warning(
                    "domain state unknown for machine %s; leaving it running", row["id"]
                )
            self._record_vnc_port(row, spec, now)
            return
        if state == "stopped":
            try:
                self.driver.start(spec)
            except Exception as error:
                repo.set_machine(self.conn, row["id"], "stopped", now, last_error=str(error))
                self._stopped_retry_at[row["id"]] = now + RETRY_BACKOFF_S
                return
            self._record_vnc_port(row, spec, now)
            return
        repo.set_machine(
            self.conn, row["id"], "failed", now, last_error=f"domain is {state}"
        )

    def _reconcile_stopped(self, row: sqlite3.Row, now: int) -> None:
        if not row["autostart"]:
            self._stopped_retry_at.pop(row["id"], None)
            return
        retry_at = self._stopped_retry_at.get(row["id"])
        if retry_at is not None and now < retry_at:
            return
        spec = spec_from_row(row, self.settings)
        try:
            state = self.driver.state(spec)
        except Exception:
            log.warning(
                "cannot read domain state for stopped machine %s", row["id"], exc_info=True
            )
            return
        if state == "running":
            self._record_vnc_port(row, spec, now)
            return
        if state == "stopped":
            ram_mb = repo.reserved_ram_mb(self.conn) + row["ram_mb"]
            if ram_mb > self.settings.guest_ram_budget_mb:
                error = (
                    f"RAM budget exceeded: {ram_mb} MB >"
                    f" {self.settings.guest_ram_budget_mb} MB"
                )
                repo.set_machine(
                    self.conn, row["id"], "stopped", now, last_error=error
                )
                self._stopped_retry_at[row["id"]] = now + RETRY_BACKOFF_S
                return
            try:
                self.driver.start(spec)
            except Exception as error:
                repo.set_machine(self.conn, row["id"], "stopped", now, last_error=str(error))
                self._stopped_retry_at[row["id"]] = now + RETRY_BACKOFF_S
                return
            self._record_vnc_port(row, spec, now)
            return
        if state == "missing":
            repo.set_machine(
                self.conn, row["id"], "failed", now, last_error=f"domain is {state}"
            )
            return
        log.warning("domain state %s for stopped machine %s; leaving it", state, row["id"])

    def _reconcile_creating(self, row: sqlite3.Row, now: int) -> None:
        spec = spec_from_row(row, self.settings)
        try:
            state = self.driver.state(spec)
        except Exception:
            log.warning(
                "cannot read domain state for creating machine %s",
                row["id"],
                exc_info=True,
            )
            return
        if state != "running":
            return
        try:
            ready = self._wait_ready(
                key_path=self.settings.management_key,
                user=row["ssh_user"],
                port=row["ssh_port"],
                timeout_s=READY_CHECK_TIMEOUT_S,
            )
        except Exception:
            log.warning(
                "ready check failed for creating machine %s", row["id"], exc_info=True
            )
            return
        if not ready:
            return
        current = repo.get_machine(self.conn, row["id"])
        if current is None or current["state"] != "creating":
            return
        self._record_vnc_port(row, spec, now)

    def _record_vnc_port(
        self, row: sqlite3.Row, spec: MachineSpec, now: int
    ) -> None:
        self._stopped_retry_at.pop(row["id"], None)
        repo.set_machine(
            self.conn,
            row["id"],
            "running",
            now,
            vnc_port=self._vnc_port(spec),
            last_error=None,
            restart_requested=0,
        )

    def _vnc_port(self, spec: MachineSpec) -> int | None:
        """Never guess a port, and never fail a job because libvirt did not say."""
        try:
            return self.driver.vnc_port(spec)
        except Exception:
            log.warning("cannot read VNC port for %s", spec.name, exc_info=True)
            return None

    def run_forever(self) -> None:
        while True:
            try:
                self.reconcile()
                while self.run_once():
                    pass
            except Exception:  # a bad job or DB hiccup must not kill the worker
                log.exception("provisioner iteration failed")
            time.sleep(self.settings.job_poll_interval_s)

    def _fail_orphan_job(self, job: sqlite3.Row, error: str) -> None:
        try:
            self._finish(job, "failed", error)
        except Exception:
            log.exception("cannot fail job %s", job["id"])

    def _finish(
        self,
        job: sqlite3.Row,
        state: str,
        error: str | None = None,
        now: int | None = None,
    ) -> None:
        """Finish a job and emit the matching one-line JSON transition."""
        repo.finish_job(
            self.conn, job["id"], state, self._now() if now is None else now, error=error
        )
        if state not in ("done", "failed"):
            return
        fields = {
            "job_id": job["id"],
            "kind": job["kind"],
            "machine_id": job["machine_id"],
        }
        if state == "failed":
            fields["error"] = error
        log.info(f"job {state}", extra={"fields": fields})

    def _run_job(self, job: sqlite3.Row) -> None:
        if job["kind"] == "delete":
            self._delete_job(job, self._now())
            return
        row = repo.get_machine(self.conn, job["machine_id"])
        if row is None:
            self._fail_orphan_job(job, f"machine {job['machine_id']} is gone")
            return
        if job["kind"] != "create":
            # An unknown kind must not touch the machine.
            self._fail_orphan_job(job, f"unsupported job kind: {job['kind']}")
            return
        if row["state"] in ("deleting", "deleted"):
            # Deletion won: the queued create is obsolete.
            repo.finish_job(self.conn, job["id"], "cancelled", self._now())
            return
        spec = spec_from_row(row, self.settings)
        try:
            self._create(job, row, spec)
        except Exception as error:  # a job error never escapes run_once
            self._safe_compensate(job, row, spec, str(error))

    def _delete_job(self, job: sqlite3.Row, now: int) -> None:
        row = repo.get_machine(self.conn, job["machine_id"])
        if row is None:
            self._fail_orphan_job(job, f"machine {job['machine_id']} is gone")
            return
        if row["state"] not in ("deleting", "running", "stopped", "failed"):
            # Only request_delete queues delete jobs; anything else is bogus.
            self._fail_orphan_job(
                job, f"machine {row['id']} is {row['state']}, not deleting"
            )
            return
        self.conn.execute(
            "UPDATE jobs SET state = 'cancelled', finished_at = ?, locked_at = NULL"
            " WHERE machine_id = ? AND kind = 'create' AND state = 'queued'",
            (now, row["id"]),
        )
        spec = spec_from_row(row, self.settings)
        try:
            # The domain goes first: unlinking a disk under a live domain loses writes.
            self.driver.destroy(spec)
            remove_files(spec.overlay_path, spec.seed_path)
        except Exception as error:
            self._delete_failed(job, row, error, now)
            return
        repo.free_port(self.conn, row["id"])
        repo.set_machine(
            self.conn,
            row["id"],
            "deleted",
            now,
            name=repo.reused_machine_name(self.conn, row["id"]),
        )
        self._finish(job, "done", now=now)

    def _delete_failed(
        self, job: sqlite3.Row, row: sqlite3.Row, error: Exception, now: int
    ) -> None:
        message = str(error)
        log.warning("delete job %s failed: %s", job["id"], message)
        if job["attempts"] >= DELETE_ATTEMPTS:
            repo.set_machine(self.conn, row["id"], "failed", now, last_error=message)
            self._finish(job, "failed", message, now)
            return
        # Keep the machine closing and the port held: the domain may still exist.
        # A short backoff stops the drain loop from burning every attempt at once.
        repo.set_machine(self.conn, row["id"], "deleting", now, last_error=message)
        self.conn.execute(
            "UPDATE jobs SET state = 'queued', locked_at = ? WHERE id = ?",
            (now + RETRY_BACKOFF_S * job["attempts"], job["id"]),
        )

    def _safe_compensate(
        self, job: sqlite3.Row, row: sqlite3.Row, spec: MachineSpec, error: str
    ) -> None:
        try:
            self._compensate(job, row, spec, error)
        except Exception:
            log.exception("compensation failed for job %s", job["id"])

    def _create(self, job: sqlite3.Row, row: sqlite3.Row, spec: MachineSpec) -> None:
        if row["image"] == "desktop" and not spec.base_image.is_file():
            raise FileNotFoundError(f"desktop image not found: {spec.base_image}")
        create_overlay(spec.base_image, spec.overlay_path, spec.disk_gb)
        pubkeys = (
            json.loads(row["authorized_keys"])
            if row["authorized_keys"]
            else [row["pubkey"]]
        )
        user_data = render_user_data(
            hostname=row["name"],
            ssh_user=row["ssh_user"],
            pubkeys=pubkeys,
            management_pubkey=_management_pubkey(self.settings),
            ports=json.loads(row["extra_ports"]),
        )
        meta_data = render_meta_data(instance_id=spec.uuid, hostname=row["name"])
        build_seed_iso(user_data, meta_data, spec.seed_path)
        self.driver.create(spec)
        self._finish(job, "done")

    def _await_guest(
        self, job: sqlite3.Row, row: sqlite3.Row, spec: MachineSpec
    ) -> None:
        if not self._wait_ready(
            key_path=self.settings.management_key,
            user=row["ssh_user"],
            port=row["ssh_port"],
            timeout_s=self.settings.create_timeout_s,
        ):
            raise TimeoutError(
                f"guest was not ready after {self.settings.create_timeout_s}s"
            )
        current = repo.get_machine(self.conn, row["id"])
        if current is not None and current["state"] == "deleting":
            # A delete arrived while the create ran: finish the create first so the
            # queued delete owns the machine and its cleanup.
            self._finish(job, "done")
            return
        repo.set_machine(
            self.conn,
            row["id"],
            "running",
            self._now(),
            vnc_port=self._vnc_port(spec),
            last_error=None,
        )
        self._finish(job, "done")

    def _compensate(
        self, job: sqlite3.Row, row: sqlite3.Row, spec: MachineSpec, error: str
    ) -> None:
        log.warning("job %s failed: %s", job["id"], error)
        current = repo.get_machine(self.conn, row["id"])
        if current is not None and current["state"] == "deleting":
            # The delete job owns the machine now; leave its state and cleanup alone.
            self._finish(job, "failed", error)
            return
        try:
            self.driver.destroy(spec)
        except Exception as destroy_error:
            log.exception("destroy failed for machine %s", row["id"])
            # The domain may still exist: keep the files and the port for a retry.
            message = f"{error}; cleanup failed: {destroy_error}"
            repo.set_machine(
                self.conn, row["id"], "failed", self._now(), last_error=message
            )
            self._finish(job, "failed", message)
            return
        try:
            remove_files(spec.overlay_path, spec.seed_path)
        except Exception:
            log.exception("file cleanup failed for machine %s", row["id"])
        try:
            repo.free_port(self.conn, row["id"])
        except Exception:
            log.exception("port cleanup failed for machine %s", row["id"])
        repo.set_machine(self.conn, row["id"], "failed", self._now(), last_error=error)
        self._finish(job, "failed", error)


def main() -> None:
    from labcloud.libvirt_driver import LibvirtDriver
    from labcloud.log import configure_logging

    configure_logging("provisioner")
    settings = load_settings()
    conn = connect(settings.db_path)
    provisioner = Provisioner(conn, LibvirtDriver(), settings)
    provisioner.reconcile(lease_s=-1)
    provisioner.run_forever()


if __name__ == "__main__":
    main()
