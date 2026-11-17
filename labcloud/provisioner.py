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
from labcloud.config import Settings
from labcloud.driver import MachineSpec, ProvisionerDriver
from labcloud.guest import wait_ready as guest_wait_ready
from labcloud.storage import create_overlay, remove_files

log = logging.getLogger(__name__)

JOB_LEASE_S = 300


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
                continue  # delete jobs are handled elsewhere
            # The stalled claim still counts as one attempt; never retry it.
            self.conn.execute(
                "UPDATE jobs SET attempts = MAX(attempts, 1) WHERE id = ?", (job["id"],)
            )
            row = repo.get_machine(self.conn, job["machine_id"])
            if row is None:
                self._fail_orphan_job(job["id"], f"machine {job['machine_id']} is gone")
                continue
            self._safe_compensate(
                job, row, spec_from_row(row, self.settings), "stale create job"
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
        row = repo.get_machine(self.conn, job["machine_id"])
        if row is None:
            self._fail_orphan_job(job["id"], f"machine {job['machine_id']} is gone")
            return
        spec = spec_from_row(row, self.settings)
        if job["kind"] != "create":
            # Delete jobs belong to their own handler; failing one must not touch the machine.
            self._fail_orphan_job(job["id"], f"unsupported job kind: {job['kind']}")
            return
        try:
            self._create(job, row, spec)
        except Exception as error:  # a job error never escapes run_once
            self._safe_compensate(job, row, spec, str(error))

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
