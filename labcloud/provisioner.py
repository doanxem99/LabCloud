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


def spec_from_row(row: sqlite3.Row, settings: Settings) -> MachineSpec:
    domain_uuid = row["domain_uuid"]
    return MachineSpec(
        uuid=domain_uuid,
        name=row["name"],
        vcpu=row["vcpu"],
        ram_mb=row["ram_mb"],
        disk_gb=row["disk_gb"],
        ssh_port=row["ssh_port"],
        overlay_path=settings.images_dir / f"{domain_uuid}.qcow2",
        seed_path=settings.images_dir / f"{domain_uuid}-seed.iso",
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

    def run_once(self) -> bool:
        job = repo.claim_next_job(self.conn, self._now(), JOB_LEASE_S)
        if job is None:
            return False
        self._run_job(job)
        return True

    def reconcile(self) -> None:
        now = self._now()
        for job in repo.reclaim_stale_jobs(self.conn, now, JOB_LEASE_S):
            if job["kind"] != "create":
                self._requeue_stale_delete(job, now)
                continue
            # The stalled claim still counts as one attempt; never retry it.
            self.conn.execute(
                "UPDATE jobs SET attempts = MAX(attempts, 1) WHERE id = ?", (job["id"],)
            )
            row = repo.get_machine(self.conn, job["machine_id"])
            if row is None:
                self._fail_orphan_job(job["id"], f"machine {job['machine_id']} is gone")
                continue
            if row["state"] == "deleting":
                # A delete requested during the stalled create owns the cleanup.
                repo.finish_job(self.conn, job["id"], "cancelled", now)
                continue
            self._safe_compensate(
                job, row, spec_from_row(row, self.settings), "stale create job"
            )
        for row in repo.list_machines(self.conn, None):
            if row["state"] == "running":
                self._reconcile_running(row, now)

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
            repo.finish_job(
                self.conn, job["id"], "failed", now, error="delete job lost its lease"
            )
            return
        self.conn.execute(
            "UPDATE jobs SET state = 'queued', locked_at = NULL WHERE id = ?", (job["id"],)
        )

    def _reconcile_running(self, row: sqlite3.Row, now: int) -> None:
        spec = spec_from_row(row, self.settings)
        try:
            state = self.driver.state(spec)
        except Exception:
            # A transient driver error must not fail a machine that may still run.
            log.warning("cannot read domain state for machine %s", row["id"], exc_info=True)
            return
        if state == "running":
            return
        if state == "stopped":
            try:
                self.driver.start(spec)
            except Exception as error:
                repo.set_machine(self.conn, row["id"], "stopped", now, last_error=str(error))
            return
        repo.set_machine(
            self.conn, row["id"], "failed", now, last_error=f"domain is {state}"
        )

    def run_forever(self) -> None:
        while True:
            try:
                self.reconcile()
                while self.run_once():
                    pass
            except Exception:  # a bad job or DB hiccup must not kill the worker
                log.exception("provisioner iteration failed")
            time.sleep(self.settings.poll_interval_s)

    def _fail_orphan_job(self, job_id: int, error: str) -> None:
        try:
            repo.finish_job(self.conn, job_id, "failed", self._now(), error=error)
        except Exception:
            log.exception("cannot fail job %s", job_id)

    def _run_job(self, job: sqlite3.Row) -> None:
        if job["kind"] == "delete":
            self._delete_job(job, self._now())
            return
        row = repo.get_machine(self.conn, job["machine_id"])
        if row is None:
            self._fail_orphan_job(job["id"], f"machine {job['machine_id']} is gone")
            return
        if job["kind"] != "create":
            # An unknown kind must not touch the machine.
            self._fail_orphan_job(job["id"], f"unsupported job kind: {job['kind']}")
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
            self._fail_orphan_job(job["id"], f"machine {job['machine_id']} is gone")
            return
        if row["state"] != "deleting":
            # Only request_delete puts a machine in 'deleting'; anything else is bogus.
            self._fail_orphan_job(
                job["id"], f"machine {row['id']} is {row['state']}, not deleting"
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
        repo.set_machine(self.conn, row["id"], "deleted", now)
        repo.finish_job(self.conn, job["id"], "done", now)

    def _delete_failed(
        self, job: sqlite3.Row, row: sqlite3.Row, error: Exception, now: int
    ) -> None:
        message = str(error)
        log.warning("delete job %s failed: %s", job["id"], message)
        if job["attempts"] >= DELETE_ATTEMPTS:
            repo.set_machine(self.conn, row["id"], "failed", now, last_error=message)
            repo.finish_job(self.conn, job["id"], "failed", now, error=message)
            return
        # Keep the machine closing and the port held: the domain may still exist.
        repo.set_machine(self.conn, row["id"], "deleting", now, last_error=message)
        self.conn.execute(
            "UPDATE jobs SET state = 'queued', locked_at = NULL WHERE id = ?", (job["id"],)
        )

    def _safe_compensate(
        self, job: sqlite3.Row, row: sqlite3.Row, spec: MachineSpec, error: str
    ) -> None:
        try:
            self._compensate(job, row, spec, error)
        except Exception:
            log.exception("compensation failed for job %s", job["id"])

    def _create(self, job: sqlite3.Row, row: sqlite3.Row, spec: MachineSpec) -> None:
        create_overlay(self.settings.base_image, spec.overlay_path, spec.disk_gb)
        user_data = render_user_data(
            hostname=row["name"],
            ssh_user=row["ssh_user"],
            pubkey=row["pubkey"],
            management_pubkey=_management_pubkey(self.settings),
            ports=json.loads(row["extra_ports"]),
        )
        meta_data = render_meta_data(instance_id=spec.uuid, hostname=row["name"])
        build_seed_iso(user_data, meta_data, spec.seed_path)
        self.driver.create(spec)
        if not self._wait_ready(
            key_path=self.settings.management_key,
            user=row["ssh_user"],
            port=row["ssh_port"],
            timeout_s=self.settings.create_timeout_s,
        ):
            raise TimeoutError(
                f"guest was not ready after {self.settings.create_timeout_s}s"
            )
        repo.set_machine(self.conn, row["id"], "running", self._now())
        repo.finish_job(self.conn, job["id"], "done", self._now())

    def _compensate(
        self, job: sqlite3.Row, row: sqlite3.Row, spec: MachineSpec, error: str
    ) -> None:
        log.warning("job %s failed: %s", job["id"], error)
        try:
            self.driver.destroy(spec)
        except Exception:
            log.exception("destroy failed for machine %s", row["id"])
        try:
            remove_files(spec.overlay_path, spec.seed_path)
        except Exception:
            log.exception("file cleanup failed for machine %s", row["id"])
        try:
            repo.free_port(self.conn, row["id"])
        except Exception:
            log.exception("port cleanup failed for machine %s", row["id"])
        repo.set_machine(self.conn, row["id"], "failed", self._now(), last_error=error)
        repo.finish_job(self.conn, job["id"], "failed", self._now(), error=error)


def main() -> None:
    from labcloud.libvirt_driver import LibvirtDriver
    from labcloud.log import configure_logging

    configure_logging("provisioner")
    settings = load_settings()
    conn = connect(settings.db_path)
    provisioner = Provisioner(conn, LibvirtDriver(), settings)
    provisioner.reconcile()
    provisioner.run_forever()


if __name__ == "__main__":
    main()
