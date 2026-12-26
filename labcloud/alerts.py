"""Alert evaluation: condition mapping, dedupe, escalation and recovery."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from labcloud.guest import Probe

DISK_WARN_PCT = 85
DISK_CRIT_PCT = 92
DISK_CLEAR_PCT = 80
AUTH_WARN_FAILURES = 5
AUTH_CLEAR_FAILURES = 2
REPEAT_S = 21600


@dataclass(frozen=True)
class AlertEvent:
    machine_id: int
    check: str
    severity: str
    detail: str
    kind: str


def _conditions(
    probe: Probe, firing: set[str] = frozenset()
) -> tuple[dict[str, tuple[str | None, str]], set[str]]:
    """Return the active conditions and the checks the probe could actually read."""
    if not probe.reachable:
        return {"reachable": ("critical", probe.error or "host unreachable")}, {"reachable"}

    current: dict[str, tuple[str | None, str]] = {}
    evaluated = {"reachable"}

    if probe.sshd_active is not None:
        evaluated.add("sshd")
        if probe.sshd_active is False:
            current["sshd"] = ("critical", "sshd is not active")

    if probe.disk_pct is not None:
        evaluated.add("disk")
        pct = probe.disk_pct
        if pct >= DISK_CRIT_PCT:
            current["disk"] = ("critical", f"disk {pct}% used")
        elif pct >= DISK_WARN_PCT:
            current["disk"] = ("warning", f"disk {pct}% used")
        elif pct >= DISK_CLEAR_PCT and "disk" in firing:
            current["disk"] = (None, f"disk {pct}% used")

    if probe.failed_logins is not None:
        evaluated.add("auth")
        if probe.failed_logins >= AUTH_WARN_FAILURES:
            current["auth"] = (
                "warning",
                f"{probe.failed_logins} failed logins in the last 10 minutes",
            )
        elif probe.failed_logins >= AUTH_CLEAR_FAILURES and "auth" in firing:
            current["auth"] = (
                None,
                f"{probe.failed_logins} failed logins in the last 10 minutes",
            )

    return current, evaluated


def _fire(
    conn: sqlite3.Connection,
    machine_id: int,
    check: str,
    severity: str,
    detail: str,
    now: int,
) -> None:
    conn.execute(
        'INSERT INTO alerts (machine_id, "check", severity, state, first_seen, last_sent,'
        " resolved_at, detail) VALUES (?, ?, ?, 'firing', ?, ?, NULL, ?)"
        ' ON CONFLICT (machine_id, "check", severity) DO UPDATE SET'
        " state = 'firing', first_seen = excluded.first_seen,"
        " last_sent = excluded.last_sent, resolved_at = NULL, detail = excluded.detail",
        (machine_id, check, severity, now, now, detail),
    )


def evaluate(
    conn: sqlite3.Connection,
    machine_id: int,
    probe: Probe,
    now: int,
    repeat_s: int = REPEAT_S,
) -> list[AlertEvent]:
    """Compare the probe to firing alerts and return the events to send."""
    events: list[AlertEvent] = []

    conn.execute("BEGIN IMMEDIATE")
    try:
        rows = conn.execute(
            'SELECT id, "check", severity, detail, last_sent FROM alerts'
            " WHERE machine_id = ? AND state = 'firing'",
            (machine_id,),
        ).fetchall()

        by_check: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            by_check.setdefault(row["check"], []).append(row)

        current, evaluated = _conditions(probe, set(by_check))

        for check, check_rows in by_check.items():
            if check not in evaluated:
                continue
            wanted = current.get(check)
            if wanted is None:
                for row in check_rows:
                    conn.execute(
                        "UPDATE alerts SET state = 'resolved', resolved_at = ? WHERE id = ?",
                        (now, row["id"]),
                    )
                    events.append(
                        AlertEvent(
                            machine_id, check, row["severity"], row["detail"] or "", "resolve"
                        )
                    )
                continue

            severity, detail = wanted
            if severity is None:
                severity = check_rows[0]["severity"]
            same = [row for row in check_rows if row["severity"] == severity]
            for row in check_rows:
                if row["severity"] != severity:
                    # Escalation or downgrade: retire the old row silently. The new
                    # severity fires below; only a cleared condition sends resolve.
                    conn.execute(
                        "UPDATE alerts SET state = 'resolved', resolved_at = ? WHERE id = ?",
                        (now, row["id"]),
                    )

            if same:
                row = same[0]
                if row["detail"] != detail:
                    conn.execute(
                        "UPDATE alerts SET detail = ? WHERE id = ?",
                        (detail, row["id"]),
                    )
                if row["last_sent"] is None or now - row["last_sent"] >= repeat_s:
                    conn.execute(
                        "UPDATE alerts SET last_sent = ?, detail = ? WHERE id = ?",
                        (now, detail, row["id"]),
                    )
                    events.append(AlertEvent(machine_id, check, severity, detail, "fire"))
            else:
                _fire(conn, machine_id, check, severity, detail, now)
                events.append(AlertEvent(machine_id, check, severity, detail, "fire"))

        for check, (severity, detail) in current.items():
            if check in by_check or severity is None:
                continue
            _fire(conn, machine_id, check, severity, detail, now)
            events.append(AlertEvent(machine_id, check, severity, detail, "fire"))

        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise

    return events
