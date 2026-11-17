"""Alert evaluation: condition mapping, dedupe, escalation and recovery."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from labcloud.guest import Probe

DISK_WARN_PCT = 85
DISK_CRIT_PCT = 92
AUTH_WARN_FAILURES = 5
REPEAT_S = 21600


@dataclass(frozen=True)
class AlertEvent:
    machine_id: int
    check: str
    severity: str
    detail: str
    kind: str


def _conditions(probe: Probe) -> tuple[dict[str, tuple[str, str]], set[str]]:
    """Return the active conditions and the checks the probe could actually read."""
    if not probe.reachable:
        return {"reachable": ("critical", probe.error or "host unreachable")}, {"reachable"}

    current: dict[str, tuple[str, str]] = {}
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

    if probe.failed_logins is not None:
        evaluated.add("auth")
        if probe.failed_logins >= AUTH_WARN_FAILURES:
            current["auth"] = (
                "warning",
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
    current, evaluated = _conditions(probe)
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
            same = [row for row in check_rows if row["severity"] == severity]
            for row in check_rows:
                if row["severity"] != severity:
                    conn.execute(
                        "UPDATE alerts SET state = 'resolved', resolved_at = ? WHERE id = ?",
                        (now, row["id"]),
                    )
                    events.append(
                        AlertEvent(
                            machine_id, check, row["severity"], row["detail"] or "", "resolve"
                        )
                    )

            if same:
                row = same[0]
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
            if check in by_check:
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
