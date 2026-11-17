import sqlite3

import pytest

from labcloud.alerts import evaluate
from labcloud.guest import Probe

DISK_ALERT = 'SELECT * FROM alerts WHERE machine_id = ? AND "check" = ? AND severity = ?'


def alert_row(conn, machine_id, check, severity):
    return conn.execute(DISK_ALERT, (machine_id, check, severity)).fetchone()


def test_first_firing_emits_once_then_dedupes(conn, user_id, machine_id):
    p = Probe(True, 90, True, 0, None)
    assert [e.kind for e in evaluate(conn, machine_id, p, now=100)] == ["fire"]
    assert evaluate(conn, machine_id, p, now=200) == []
    assert [e.kind for e in evaluate(conn, machine_id, p, now=100 + 21601)] == ["fire"]


def test_deduped_repeat_keeps_last_sent(conn, machine_id):
    p = Probe(True, 90, True, 0, None)
    evaluate(conn, machine_id, p, now=100)
    assert evaluate(conn, machine_id, p, now=200) == []
    row = alert_row(conn, machine_id, "disk", "warning")
    assert row["state"] == "firing"
    assert row["first_seen"] == 100
    assert row["last_sent"] == 100


def test_repeat_fires_at_exact_boundary(conn, machine_id):
    p = Probe(True, 90, True, 0, None)
    evaluate(conn, machine_id, p, now=100)
    assert evaluate(conn, machine_id, p, now=100 + 21600 - 1) == []
    assert [e.kind for e in evaluate(conn, machine_id, p, now=100 + 21600)] == ["fire"]


def test_escalation_fires_without_a_false_recovery(conn, machine_id):
    evaluate(conn, machine_id, Probe(True, 90, True, 0, None), now=100)
    events = evaluate(conn, machine_id, Probe(True, 95, True, 0, None), now=101)
    assert [(e.kind, e.severity) for e in events] == [("fire", "critical")]


def test_downgrade_fires_without_a_false_recovery(conn, machine_id):
    evaluate(conn, machine_id, Probe(True, 95, True, 0, None), now=100)
    events = evaluate(conn, machine_id, Probe(True, 90, True, 0, None), now=101)
    assert [(e.kind, e.severity) for e in events] == [("fire", "warning")]


def test_escalation_resolves_old_row_and_fires_new(conn, machine_id):
    evaluate(conn, machine_id, Probe(True, 90, True, 0, None), now=100)
    evaluate(conn, machine_id, Probe(True, 95, True, 0, None), now=101)

    warning = alert_row(conn, machine_id, "disk", "warning")
    assert warning["state"] == "resolved"
    assert warning["resolved_at"] == 101

    critical = alert_row(conn, machine_id, "disk", "critical")
    assert critical["state"] == "firing"
    assert critical["first_seen"] == 101
    assert critical["last_sent"] == 101
    assert critical["resolved_at"] is None


@pytest.mark.parametrize(
    ("disk_pct", "expected"),
    [(84, []), (85, ["warning"]), (91, ["warning"]), (92, ["critical"])],
)
def test_disk_severity_boundaries(conn, machine_id, disk_pct, expected):
    events = evaluate(conn, machine_id, Probe(True, disk_pct, True, 0, None), now=100)
    assert [e.severity for e in events] == expected


@pytest.mark.parametrize(("fails", "expected"), [(4, []), (5, ["warning"])])
def test_auth_severity_boundary(conn, machine_id, fails, expected):
    events = evaluate(conn, machine_id, Probe(True, 20, True, fails, None), now=100)
    assert [e.severity for e in events] == expected


def test_recovery_sends_once(conn, machine_id):
    evaluate(conn, machine_id, Probe(True, 95, True, 0, None), now=100)
    events = evaluate(conn, machine_id, Probe(True, 20, True, 0, None), now=101)
    assert [(e.kind, e.severity) for e in events] == [("resolve", "critical")]
    assert evaluate(conn, machine_id, Probe(True, 20, True, 0, None), now=102) == []


def test_refire_after_recovery_restarts_first_seen(conn, machine_id):
    bad = Probe(True, 95, True, 0, None)
    good = Probe(True, 20, True, 0, None)
    assert [e.kind for e in evaluate(conn, machine_id, bad, now=100)] == ["fire"]
    assert [e.kind for e in evaluate(conn, machine_id, good, now=101)] == ["resolve"]
    assert [e.kind for e in evaluate(conn, machine_id, bad, now=500)] == ["fire"]

    row = alert_row(conn, machine_id, "disk", "critical")
    assert row["state"] == "firing"
    assert row["first_seen"] == 500
    assert row["last_sent"] == 500
    assert row["resolved_at"] is None


def test_unreachable_only_reports_reachable(conn, machine_id):
    events = evaluate(conn, machine_id, Probe(False, None, None, None, "refused"), now=100)
    assert [(e.check, e.kind) for e in events] == [("reachable", "fire")]


def test_unknown_failed_logins_neither_fires_nor_resolves(conn, machine_id):
    evaluate(conn, machine_id, Probe(True, 90, True, 5, None), now=100)
    assert evaluate(conn, machine_id, Probe(True, 90, True, None, None), now=200) == []
    assert alert_row(conn, machine_id, "auth", "warning")["state"] == "firing"


def test_unknown_sshd_neither_fires_nor_resolves(conn, machine_id):
    evaluate(conn, machine_id, Probe(True, 20, False, 0, None), now=100)
    assert evaluate(conn, machine_id, Probe(True, 20, None, 0, None), now=200) == []
    assert alert_row(conn, machine_id, "sshd", "critical")["state"] == "firing"


def test_unreachable_does_not_resolve_other_checks(conn, machine_id):
    evaluate(conn, machine_id, Probe(True, 90, True, 5, None), now=100)
    events = evaluate(conn, machine_id, Probe(False, None, None, None, "refused"), now=101)
    assert [(e.check, e.kind) for e in events] == [("reachable", "fire")]


class _BrokenRollback:
    """Fail the SELECT, and fail ROLLBACK too."""

    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, params=()):
        text = sql.strip().upper()
        if text == "ROLLBACK":
            raise sqlite3.OperationalError("rollback failed")
        if text.startswith("SELECT"):
            raise RuntimeError("select boom")
        return self._conn.execute(sql, params)


def test_rollback_failure_does_not_mask_original_error(conn, machine_id):
    with pytest.raises(RuntimeError, match="select boom"):
        evaluate(_BrokenRollback(conn), machine_id, Probe(True, 20, True, 0, None), now=100)
