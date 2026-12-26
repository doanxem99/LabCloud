"""Poller: probe running machines, evaluate alerts and notify."""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable

from labcloud import alerts, repo
from labcloud.alerts import AlertEvent
from labcloud.config import Settings, load_settings
from labcloud.db import connect
from labcloud.guest import Probe, probe_machine
from labcloud.log import configure_logging
from labcloud.telegram import send_telegram

log = logging.getLogger(__name__)

DETAIL_LIMIT = 500


def format_event(machine: str, event: AlertEvent, owner: str = "") -> str:
    label = f"{owner}/{machine}" if owner else machine
    check = "unreachable" if event.check == "reachable" else event.check
    if event.kind == "resolve":
        return f"[LabCloud] {label} {check}: recovered"
    detail = event.detail
    if len(detail) > DETAIL_LIMIT:
        detail = detail[:DETAIL_LIMIT] + "..."
    return f"[LabCloud] {event.severity.upper()} {label} {check}: {detail}"


class Poller:
    def __init__(
        self,
        conn: sqlite3.Connection,
        settings: Settings,
        probe: Callable[..., Probe] = probe_machine,
        notifier: Callable[[Settings, str], object] = send_telegram,
        now: Callable[[], int] | None = None,
    ) -> None:
        self.conn = conn
        self.settings = settings
        self._probe = probe
        self._notify = notifier
        self._now = now or (lambda: int(time.time()))
        self._missing: set[int] = set()
        self._pending: list[tuple[str, AlertEvent, str]] = []

    def _deliver(self, machine: str, event: AlertEvent, owner: str) -> bool:
        try:
            delivered = self._notify(
                self.settings, format_event(machine, event, owner)
            )
        except Exception:
            log.exception("notifier failed for %s", machine)
            return False
        if not delivered:
            log.warning("alert not delivered: machine %s %s", machine, event.check)
            return False
        return True

    def _retry_pending(self) -> None:
        if not self._pending:
            return
        pending, self._pending = self._pending, []
        for item in pending:
            if not self._deliver(*item):
                self._pending.append(item)

    def run_once(self) -> int:
        """Check every running machine. One bad machine never stops the rest."""
        checked = 0
        now = self._now()
        repo.set_meta(self.conn, "poller_heartbeat", str(now))
        self._retry_pending()
        for row in repo.list_machines(self.conn, None):
            state = row["state"]
            if state == "stopped" and not row["autostart"]:
                continue
            if state == "running":
                probe = None
            elif state in ("stopped", "failed") and row["ssh_port"] is not None:
                probe = Probe(
                    reachable=False,
                    error=f"machine is {state}: {row['last_error'] or ''}",
                )
            else:
                continue
            checked += 1
            if probe is None:
                try:
                    probe = self._probe(
                        self.settings.management_key, row["ssh_user"], row["ssh_port"]
                    )
                except Exception:
                    log.exception("alert check failed for machine %s", row["id"])
                    self._missing.add(row["id"])
                    try:
                        repo.record_health(self.conn, row["id"], now, None)
                    except Exception:
                        log.exception("health record failed for machine %s", row["id"])
                    continue
                try:
                    repo.record_health(
                        self.conn,
                        row["id"],
                        now,
                        probe.disk_pct if probe.reachable else None,
                    )
                except Exception:
                    log.exception("health record failed for machine %s", row["id"])
            if not probe.reachable:
                if row["id"] not in self._missing:
                    self._missing.add(row["id"])
                    continue
            else:
                self._missing.discard(row["id"])
            try:
                events = alerts.evaluate(
                    self.conn,
                    row["id"],
                    probe,
                    now,
                    self.settings.alert_repeat_s,
                )
            except Exception:
                log.exception("alert check failed for machine %s", row["id"])
                continue
            for event in events:
                log.info(
                    f"alert {event.kind}",
                    extra={
                        "fields": {
                            "machine_id": row["id"],
                            "machine": row["name"],
                            "check": event.check,
                            "severity": event.severity,
                            "kind": event.kind,
                        }
                    },
                )
                item = (row["name"], event, row["ssh_user"])
                if not self._deliver(*item):
                    self._pending.append(item)
        return checked

    def run_forever(self) -> None:
        while True:
            try:
                self.run_once()
            except Exception:  # a DB hiccup must not kill the poller
                log.exception("poller iteration failed")
            time.sleep(self.settings.poll_interval_s)


def main() -> None:
    configure_logging("poller")
    settings = load_settings()
    conn = connect(settings.db_path)
    Poller(conn, settings).run_forever()


if __name__ == "__main__":
    main()
