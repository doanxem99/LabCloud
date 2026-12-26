import logging

import pytest

from conftest import make_machine

from labcloud.alerts import AlertEvent
from labcloud.guest import Probe
from labcloud.poller import Poller, format_event
from labcloud.repo import get_machine, get_meta, set_machine
from labcloud.telegram import send_telegram

HEALTHY = Probe(True, 10, True, 0, None)
LIMIT = 4096


def test_format_event_bounds_long_detail():
    event = AlertEvent(1, "reachable", "critical", "x" * 5000, "fire")
    text = format_event("a", event)
    assert text.startswith("[LabCloud] CRITICAL a unreachable: ")
    assert len(text) <= LIMIT
    assert text.endswith("...")
    assert len(text) == len("[LabCloud] CRITICAL a unreachable: ") + 503


def test_format_event_keeps_short_detail():
    event = AlertEvent(1, "disk", "warning", "disk 90% used", "fire")
    assert format_event("a", event) == "[LabCloud] WARNING a disk: disk 90% used"


class FakeResponse:
    def __init__(self, ok):
        self.ok = ok

    def json(self):
        return {"ok": self.ok}


def test_poller_probes_only_running_and_notifies(conn, settings, user_id):
    running, _ = make_machine(conn, user_id, "a")
    set_machine(conn, running, "running", now=1)
    stopped, _ = make_machine(conn, user_id, "b")
    set_machine(conn, stopped, "stopped", now=1)
    sent = []
    p = Poller(
        conn,
        settings,
        probe=lambda *a, **k: Probe(True, 95, True, 0, None),
        notifier=lambda s, text: sent.append(text) or True,
        now=lambda: 100,
    )
    assert p.run_once() == 2
    assert sent == ["[LabCloud] CRITICAL dev/a disk: disk 95% used"]


def test_resolve_message_format(conn, settings, user_id):
    mid, _ = make_machine(conn, user_id, "a")
    set_machine(conn, mid, "running", now=1)
    sent = []
    p = Poller(
        conn,
        settings,
        probe=lambda *a, **k: Probe(True, 95, True, 0, None),
        notifier=lambda s, text: sent.append(text) or True,
        now=lambda: 100,
    )
    p.run_once()
    healthy = Poller(
        conn,
        settings,
        probe=lambda *a, **k: HEALTHY,
        notifier=lambda s, text: sent.append(text) or True,
        now=lambda: 200,
    )
    healthy.run_once()
    assert sent[-1] == "[LabCloud] dev/a disk: recovered"


def test_alert_transitions_are_logged(conn, settings, user_id, caplog):
    mid, _ = make_machine(conn, user_id, "a")
    set_machine(conn, mid, "running", now=1)
    firing = Poller(
        conn,
        settings,
        probe=lambda *a, **k: Probe(True, 95, True, 0, None),
        notifier=lambda s, text: True,
        now=lambda: 100,
    )
    healthy = Poller(
        conn,
        settings,
        probe=lambda *a, **k: HEALTHY,
        notifier=lambda s, text: True,
        now=lambda: 200,
    )
    with caplog.at_level(logging.INFO, logger="labcloud.poller"):
        firing.run_once()
        healthy.run_once()

    messages = [r.getMessage() for r in caplog.records]
    assert "alert fire" in messages and "alert resolve" in messages
    fire = next(r for r in caplog.records if r.getMessage() == "alert fire")
    resolve = next(r for r in caplog.records if r.getMessage() == "alert resolve")
    assert fire.fields["machine_id"] == mid and fire.fields["check"] == "disk"
    assert resolve.fields["machine_id"] == mid and resolve.fields["kind"] == "resolve"


def test_poller_uses_key_and_ssh_fields(conn, settings, user_id):
    mid, _ = make_machine(conn, user_id, "a")
    set_machine(conn, mid, "running", now=1)
    row = conn.execute("SELECT ssh_port FROM machines WHERE id = ?", (mid,)).fetchone()
    calls = []
    p = Poller(
        conn,
        settings,
        probe=lambda *a, **k: calls.append(a) or HEALTHY,
        notifier=lambda s, text: True,
        now=lambda: 100,
    )
    p.run_once()
    assert calls == [(settings.management_key, "dev", row["ssh_port"])]


def test_poller_passes_alert_repeat(conn, settings, user_id):
    settings.alert_repeat_s = 0
    mid, _ = make_machine(conn, user_id, "a")
    set_machine(conn, mid, "running", now=1)
    sent = []
    p = Poller(
        conn,
        settings,
        probe=lambda *a, **k: Probe(True, 95, True, 0, None),
        notifier=lambda s, text: sent.append(text) or True,
        now=lambda: 100,
    )
    p.run_once()
    p.run_once()
    assert sent == ["[LabCloud] CRITICAL dev/a disk: disk 95% used"] * 2


def test_poller_keeps_going_when_probe_fails(conn, settings, user_id):
    first, _ = make_machine(conn, user_id, "a")
    set_machine(conn, first, "running", now=1)
    second, _ = make_machine(conn, user_id, "b")
    set_machine(conn, second, "running", now=1)
    probed = []

    def probe(user, ssh_user, port, **kwargs):
        probed.append(user)
        if len(probed) == 1:
            raise RuntimeError("ssh exploded")
        return Probe(False, None, None, None, "host unreachable")

    sent = []
    p = Poller(
        conn,
        settings,
        probe=probe,
        notifier=lambda s, text: sent.append(text) or True,
        now=lambda: 100,
    )
    assert p.run_once() == 2
    assert len(probed) == 2
    assert sent == []


def test_notifier_failure_does_not_crash(conn, settings, user_id):
    mid, _ = make_machine(conn, user_id, "a")
    set_machine(conn, mid, "running", now=1)

    def boom(*a, **k):
        raise RuntimeError("telegram down")

    assert (
        Poller(
            conn,
            settings,
            probe=lambda *a, **k: Probe(False, None, None, None, "x"),
            notifier=boom,
            now=lambda: 100,
        ).run_once()
        == 1
    )


def test_notifier_false_logs_not_delivered(conn, settings, user_id, caplog):
    mid, _ = make_machine(conn, user_id, "a")
    set_machine(conn, mid, "running", now=1)
    p = Poller(
        conn,
        settings,
        probe=lambda *a, **k: Probe(True, 95, True, 0, None),
        notifier=lambda s, text: False,
        now=lambda: 100,
    )
    with caplog.at_level(logging.WARNING, logger="labcloud.poller"):
        assert p.run_once() == 1
    assert "alert not delivered" in caplog.text
    assert "a" in caplog.text and "disk" in caplog.text
    row = conn.execute(
        'SELECT state, last_sent FROM alerts WHERE machine_id = ? AND "check" = ?',
        (mid, "disk"),
    ).fetchone()
    assert row["state"] == "firing"
    assert row["last_sent"] == 100


def test_run_forever_survives_iteration_errors(conn, settings, monkeypatch):
    settings.poll_interval_s = 7
    p = Poller(conn, settings, now=lambda: 100)
    calls = []

    def run_once():
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("db hiccup")
        return 0

    sleeps = []

    def stop(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 3:
            raise SystemExit

    monkeypatch.setattr(p, "run_once", run_once)
    monkeypatch.setattr("labcloud.poller.time.sleep", stop)
    with pytest.raises(SystemExit):
        p.run_forever()
    assert calls == [1, 1, 1]
    assert sleeps == [7, 7, 7]


def test_poller_records_health_and_heartbeat(conn, settings, user_id):
    mid, _ = make_machine(conn, user_id, "health")
    set_machine(conn, mid, "running", now=1)
    p = Poller(
        conn,
        settings,
        probe=lambda *a, **k: Probe(True, 43, True, 0, None),
        notifier=lambda s, text: True,
        now=lambda: 100,
    )
    p.run_once()
    row = get_machine(conn, mid)
    assert (row["checked_at"], row["disk_pct"]) == (100, 43)
    assert get_meta(conn, "poller_heartbeat") == "100"


def test_poller_records_health_on_unreachable_probe(conn, settings, user_id):
    mid, _ = make_machine(conn, user_id, "health")
    set_machine(conn, mid, "running", now=1)
    clock = [100]
    p = Poller(
        conn,
        settings,
        probe=lambda *a, **k: Probe(False, None, None, None, "refused"),
        notifier=lambda s, text: True,
        now=lambda: clock[0],
    )
    p.run_once()
    row = get_machine(conn, mid)
    assert (row["checked_at"], row["disk_pct"]) == (100, None)
    clock[0] = 160
    p.run_once()
    row = get_machine(conn, mid)
    assert (row["checked_at"], row["disk_pct"]) == (160, None)


def test_poller_records_health_on_probe_exception(conn, settings, user_id):
    mid, _ = make_machine(conn, user_id, "health")
    set_machine(conn, mid, "running", now=1)

    def boom(*a, **k):
        raise RuntimeError("ssh exploded")

    p = Poller(
        conn,
        settings,
        probe=boom,
        notifier=lambda s, text: True,
        now=lambda: 100,
    )
    p.run_once()
    row = get_machine(conn, mid)
    assert (row["checked_at"], row["disk_pct"]) == (100, None)


def test_poller_skips_intentionally_stopped_and_keeps_health(
    conn, settings, user_id
):
    mid, _ = make_machine(conn, user_id, "stopped")
    set_machine(
        conn,
        mid,
        "stopped",
        now=1,
        autostart=0,
        checked_at=50,
        disk_pct=12,
    )
    probed = []
    sent = []
    p = Poller(
        conn,
        settings,
        probe=lambda *a, **k: probed.append(a) or HEALTHY,
        notifier=lambda s, text: sent.append(text) or True,
        now=lambda: 100,
    )
    assert p.run_once() == 0
    p.run_once()
    assert probed == [] and sent == []
    row = get_machine(conn, mid)
    assert (row["checked_at"], row["disk_pct"]) == (50, 12)
    assert get_meta(conn, "poller_heartbeat") == "100"


def test_send_telegram_posts_and_logs_sent(settings, monkeypatch, caplog):
    settings.telegram_bot_token = "tok"
    settings.telegram_chat_id = "42"
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        return FakeResponse(True)

    monkeypatch.setattr("labcloud.telegram.httpx.post", post)
    with caplog.at_level(logging.INFO, logger="labcloud.telegram"):
        assert send_telegram(settings, "hello") is True
    assert calls == [
        (
            "https://api.telegram.org/bottok/sendMessage",
            {"json": {"chat_id": "42", "text": "hello"}, "timeout": 10},
        )
    ]
    assert "telegram sent" in caplog.text


@pytest.mark.parametrize(
    "token,chat_id",
    [(None, "42"), ("tok", None), (None, None)],
)
def test_send_telegram_disabled_without_config(settings, monkeypatch, caplog, token, chat_id):
    settings.telegram_bot_token = token
    settings.telegram_chat_id = chat_id
    monkeypatch.setattr(
        "labcloud.telegram.httpx.post", lambda *a, **k: pytest.fail("must not post")
    )
    with caplog.at_level(logging.WARNING, logger="labcloud.telegram"):
        assert send_telegram(settings, "hello") is False
    assert "telegram disabled" in caplog.text


def test_send_telegram_rejected_message_logs_failed(settings, monkeypatch, caplog):
    settings.telegram_bot_token = "tok"
    settings.telegram_chat_id = "42"
    monkeypatch.setattr(
        "labcloud.telegram.httpx.post", lambda *a, **k: FakeResponse(False)
    )
    with caplog.at_level(logging.INFO, logger="labcloud.telegram"):
        assert send_telegram(settings, "hello") is False
    assert "telegram failed" in caplog.text
    assert "api rejected the message" in caplog.text


def test_send_telegram_swallows_exceptions(settings, monkeypatch, caplog):
    settings.telegram_bot_token = "tok"
    settings.telegram_chat_id = "42"

    def post(*a, **k):
        raise RuntimeError("network down")

    monkeypatch.setattr("labcloud.telegram.httpx.post", post)
    with caplog.at_level(logging.INFO, logger="labcloud.telegram"):
        assert send_telegram(settings, "hello") is False
    assert "telegram failed" in caplog.text
