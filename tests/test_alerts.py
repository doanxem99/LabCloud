from labcloud.alerts import evaluate
from labcloud.guest import Probe


def test_first_firing_emits_once_then_dedupes(conn, user_id, machine_id):
    p = Probe(True, 90, True, 0, None)
    assert [e.kind for e in evaluate(conn, machine_id, p, now=100)] == ["fire"]
    assert evaluate(conn, machine_id, p, now=200) == []
    assert [e.kind for e in evaluate(conn, machine_id, p, now=100 + 21601)] == ["fire"]


def test_escalation_fires_immediately(conn, machine_id):
    evaluate(conn, machine_id, Probe(True, 90, True, 0, None), now=100)
    events = evaluate(conn, machine_id, Probe(True, 95, True, 0, None), now=101)
    assert sorted((e.kind, e.severity) for e in events) == [
        ("fire", "critical"),
        ("resolve", "warning"),
    ]


def test_recovery_sends_once(conn, machine_id):
    evaluate(conn, machine_id, Probe(True, 95, True, 0, None), now=100)
    events = evaluate(conn, machine_id, Probe(True, 20, True, 0, None), now=101)
    assert [(e.kind, e.severity) for e in events] == [("resolve", "critical")]


def test_unreachable_only_reports_reachable(conn, machine_id):
    events = evaluate(conn, machine_id, Probe(False, None, None, None, "refused"), now=100)
    assert [(e.check, e.kind) for e in events] == [("reachable", "fire")]


def test_unknown_failed_logins_neither_fires_nor_resolves(conn, machine_id):
    evaluate(conn, machine_id, Probe(True, 90, True, 5, None), now=100)
    assert evaluate(conn, machine_id, Probe(True, 90, True, None, None), now=200) == []


def test_unreachable_does_not_resolve_other_checks(conn, machine_id):
    evaluate(conn, machine_id, Probe(True, 90, True, 5, None), now=100)
    events = evaluate(conn, machine_id, Probe(False, None, None, None, "refused"), now=101)
    assert [(e.check, e.kind) for e in events] == [("reachable", "fire")]
