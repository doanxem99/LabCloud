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


def format_event(machine: str, event: AlertEvent) -> str:
    if event.kind == "resolve":
        return f"[LabCloud] {machine} {event.check}: recovered"
    detail = event.detail
    if len(detail) > DETAIL_LIMIT:
        detail = detail[:DETAIL_LIMIT] + "..."
    return f"[LabCloud] {machine} {event.check}: {detail}"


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

    def run_once(self) -> int:
        """Check every running machine. One bad machine never stops the rest."""
        checked = 0
        for row in repo.list_machines(self.conn, None):
            if row["state"] != "running":
                continue
            checked += 1
            try:
                probe = self._probe(
                    self.settings.management_key, row["ssh_user"], row["ssh_port"]
                )
                events = alerts.evaluate(
                    self.conn,
                    row["id"],
                    probe,
                    self._now(),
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
                try:
                    # shortcut: failed sends are not retried until alert_repeat_s, revisit when delivery guarantees matter
                    delivered = self._notify(
                        self.settings, format_event(row["name"], event)
                    )
                except Exception:
                    log.exception("notifier failed for machine %s", row["id"])
                    continue
                if not delivered:
                    log.warning(
                        "alert not delivered: machine %s %s", row["name"], event.check
                    )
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
