import re
import time
from types import SimpleNamespace

from conftest import TEST_PUBKEY, csrf, login, make_machine
from labcloud.repo import get_machine, get_user, set_machine, set_meta
from labcloud.validate import SIZES
from labcloud.web import app as web_app


def _freeze_app_time(monkeypatch, now):
    monkeypatch.setattr(
        web_app,
        "time",
        SimpleNamespace(
            time=lambda: now,
            strftime=time.strftime,
            gmtime=time.gmtime,
        ),
    )


def _radio_tag(html, value):
    match = re.search(rf'<input[^>]*value="{value}"[^>]*>', html)
    assert match is not None, f"no radio for {value}"
    return match.group(0)


def test_detail_buttons_follow_machine_state(client, conn, normal_user):
    machine_id, _ = make_machine(conn, normal_user, "buttons-1")
    login(client, "alice")

    set_machine(conn, machine_id, "running", 0)
    running = client.get(f"/machines/{machine_id}").text
    assert f'action="/machines/{machine_id}/stop"' in running
    assert f'action="/machines/{machine_id}/restart"' in running
    assert ">Stop</button>" in running and ">Restart</button>" in running

    set_machine(conn, machine_id, "stopped", 0, autostart=0)
    stopped = client.get(f"/machines/{machine_id}").text
    assert f'action="/machines/{machine_id}/start"' in stopped
    assert ">Start</button>" in stopped
    assert f'action="/machines/{machine_id}/restart"' not in stopped
    assert f'action="/machines/{machine_id}/delete"' in stopped

    set_machine(conn, machine_id, "failed", 0)
    failed = client.get(f"/machines/{machine_id}").text
    assert f'action="/machines/{machine_id}/create-again"' in failed
    assert ">Create again</button>" in failed
    assert f'action="/machines/{machine_id}/stop"' not in failed
    assert f'action="/machines/{machine_id}/start"' not in failed

    listed = client.get("/machines").text
    assert f'action="/machines/{machine_id}/stop"' not in listed
    assert f'action="/machines/{machine_id}/start"' not in listed


def test_lifecycle_routes_authz_csrf_and_flash(
    client, conn, normal_user, user_id
):
    machine_id, _ = make_machine(conn, normal_user, "life-1")
    set_machine(conn, machine_id, "running", 0)

    login(client, "user")
    forbidden = client.post(
        f"/machines/{machine_id}/stop",
        data={"csrf": csrf(client)},
    )
    assert forbidden.status_code == 404

    login(client, "alice")
    assert client.post(f"/machines/{machine_id}/stop").status_code == 400
    stopped = client.post(
        f"/machines/{machine_id}/stop",
        data={"csrf": csrf(client)},
        follow_redirects=False,
    )
    assert stopped.status_code == 303
    assert stopped.headers["location"].startswith(f"/machines/{machine_id}?flash=")
    assert "Stop requested." in client.get(stopped.headers["location"]).text
    row = get_machine(conn, machine_id)
    assert row["state"] == "running" and row["autostart"] == 0

    set_machine(conn, machine_id, "stopped", 0, autostart=0)
    started = client.post(
        f"/machines/{machine_id}/start",
        data={"csrf": csrf(client)},
        follow_redirects=False,
    )
    assert started.status_code == 303
    assert "Start requested." in client.get(started.headers["location"]).text
    assert get_machine(conn, machine_id)["autostart"] == 1

    set_machine(conn, machine_id, "running", 0, autostart=1)
    restarted = client.post(
        f"/machines/{machine_id}/restart",
        data={"csrf": csrf(client)},
        follow_redirects=False,
    )
    assert restarted.status_code == 303
    assert "Restart requested." in client.get(restarted.headers["location"]).text
    row = get_machine(conn, machine_id)
    assert row["autostart"] == 1 and row["restart_requested"] == 1

    set_machine(conn, machine_id, "stopped", 0, autostart=0)
    assert (
        client.post(
            f"/machines/{machine_id}/stop",
            data={"csrf": csrf(client)},
        ).status_code
        == 409
    )


def test_admin_can_stop_any_machine_and_start_quota_exceeded_is_400(
    client, conn, seeded_user, normal_user
):
    other, _ = make_machine(conn, normal_user, "alice-small")
    set_machine(conn, other, "stopped", 0, autostart=0)
    stopped_large, _ = make_machine(
        conn, seeded_user, "rescue-large", size=SIZES["large"], bypass=True
    )
    set_machine(conn, stopped_large, "stopped", 0, autostart=0)
    running_one, _ = make_machine(
        conn, seeded_user, "run-large-1", size=SIZES["large"], bypass=True
    )
    set_machine(conn, running_one, "running", 0)
    running_two, _ = make_machine(
        conn, seeded_user, "run-large-2", size=SIZES["large"], bypass=True
    )
    set_machine(conn, running_two, "running", 0)

    login(client, "admin")
    quota = client.post(
        f"/machines/{stopped_large}/start",
        data={"csrf": csrf(client)},
    )
    assert quota.status_code == 400
    assert "Quota reached" in quota.text and "RAM" in quota.text
    assert get_machine(conn, stopped_large)["autostart"] == 0

    set_machine(conn, other, "running", 0)
    stopped_by_admin = client.post(
        f"/machines/{other}/stop",
        data={"csrf": csrf(client)},
        follow_redirects=False,
    )
    assert stopped_by_admin.status_code == 303
    assert get_machine(conn, other)["autostart"] == 0


def test_quota_line_disables_too_big_sizes_and_server_still_enforces_quota(
    client, conn, normal_user
):
    set_meta(conn, "desktop_image_ready", "1")
    make_machine(conn, normal_user, "quota-small", size=SIZES["small"])
    make_machine(conn, normal_user, "quota-large", size=SIZES["large"])

    login(client, "alice")
    expected = "You use 2 of 2 machines. 3 of 8 GB RAM is free."
    assert expected in client.get("/machines").text
    form = client.get("/machines/new").text
    assert expected in form
    assert "Sizes that need more RAM than is free are disabled." in form
    assert "disabled" in _radio_tag(form, "large")
    assert "disabled" in _radio_tag(form, "desktop")
    assert "disabled" not in _radio_tag(form, "medium")
    assert "disabled" not in _radio_tag(form, "small")
    assert 'id="dev-fields"' in form

    rejected = client.post(
        "/machines",
        data={
            "name": "too-big",
            "size": "large",
            "pubkey": TEST_PUBKEY,
            "csrf": csrf(client),
        },
    )
    assert rejected.status_code == 400
    assert "Quota reached" in rejected.text


def test_health_text_is_relative_and_blank_when_missing(
    client, conn, normal_user, monkeypatch
):
    machine_id, _ = make_machine(conn, normal_user, "health-1")
    login(client, "alice")
    _freeze_app_time(monkeypatch, 10000)

    set_machine(conn, machine_id, "running", 0)
    set_machine(conn, machine_id, "running", 0, checked_at=9960, disk_pct=43)
    page = client.get("/machines").text
    assert "Checked 40 s ago, disk 43 %" in page

    set_machine(conn, machine_id, "running", 0, checked_at=9880, disk_pct=55)
    assert "Checked 2 min ago, disk 55 %" in client.get("/machines").text

    set_machine(conn, machine_id, "running", 0, checked_at=2800, disk_pct=70)
    assert "Checked 2 h ago, disk 70 %" in client.get("/machines").text

    set_machine(conn, machine_id, "running", 0, checked_at=None, disk_pct=None)
    blank = client.get("/machines").text
    assert "Checked" not in blank


def test_key_help_on_new_machine_and_account_keys(client, normal_user):
    login(client, "alice")
    for path in ("/machines/new", "/account/keys"):
        page = client.get(path).text
        assert 'ssh-keygen -t ed25519 -C "you@laptop"' in page
        assert "type $env:USERPROFILE\\.ssh\\id_ed25519.pub" in page
        assert "cat ~/.ssh/id_ed25519.pub" in page
        assert "Windows PowerShell" in page
        assert "macOS" in page


def test_tunnel_commands_for_extra_ports(client, conn, normal_user):
    machine_id, _ = make_machine(conn, normal_user, "tunnels-1")
    set_machine(
        conn,
        machine_id,
        "running",
        0,
        vnc_port=5907,
        extra_ports="[8080, 443]",
    )
    row = get_machine(conn, machine_id)
    login(client, "alice")
    page = client.get(f"/machines/{machine_id}").text
    ssh_port = row["ssh_port"]
    assert (
        f"ssh -N -L 8080:localhost:8080 -p {ssh_port} {row['ssh_user']}@localhost"
        in page
    )
    assert (
        f"ssh -N -L 443:localhost:443 -p {ssh_port} {row['ssh_user']}@localhost"
        in page
    )


def test_heartbeat_banner_missing_old_and_fresh(
    client, conn, normal_user, monkeypatch
):
    login(client, "alice")
    _freeze_app_time(monkeypatch, 10000)

    missing = client.get("/machines").text
    assert "Provisioner not running." in missing
    assert "Poller not running." in missing

    set_meta(conn, "provisioner_heartbeat", "9640")
    set_meta(conn, "poller_heartbeat", "9400")
    old = client.get("/machines").text
    assert "Provisioner last seen 6 min ago." in old
    assert "Poller last seen 10 min ago." in old

    set_meta(conn, "provisioner_heartbeat", "9700")
    set_meta(conn, "poller_heartbeat", "9700")
    fresh = client.get("/machines").text
    assert "last seen" not in fresh
    assert "not running." not in fresh


def test_admin_disable_enable_user_and_disabled_login(
    client, conn, seeded_user, normal_user
):
    login(client, "admin")
    page = client.get("/admin/users").text
    assert f"/admin/users/{normal_user}/disable" in page
    assert ">Disable</button>" in page
    assert f"/admin/users/{seeded_user}/disable" not in page
    assert f"/admin/users/{seeded_user}/enable" not in page

    assert (
        client.post(f"/admin/users/{normal_user}/disable").status_code == 400
    )
    token = csrf(client)
    disabled = client.post(
        f"/admin/users/{normal_user}/disable",
        data={"csrf": token},
        follow_redirects=False,
    )
    assert disabled.status_code == 303
    assert disabled.headers["location"].startswith("/admin/users?flash=")
    assert get_user(conn, normal_user)["disabled"] == 1
    after = client.get(disabled.headers["location"]).text
    assert "User disabled." in after
    assert "Disabled" in after
    assert f"/admin/users/{normal_user}/enable" in after
    assert ">Enable</button>" in after

    own = client.post(
        f"/admin/users/{seeded_user}/disable",
        data={"csrf": csrf(client)},
    )
    assert own.status_code == 400

    client.post("/logout", data={"csrf": csrf(client)})
    blocked = client.post(
        "/login", data={"username": "alice", "password": "test-pass"}
    )
    assert blocked.status_code == 401
    assert "Invalid username or password." in blocked.text

    login(client, "admin")
    enabled = client.post(
        f"/admin/users/{normal_user}/enable",
        data={"csrf": csrf(client)},
        follow_redirects=False,
    )
    assert enabled.status_code == 303
    assert get_user(conn, normal_user)["disabled"] == 0
    after_enable = client.get(enabled.headers["location"]).text
    assert "User enabled." in after_enable
    assert f"/admin/users/{normal_user}/disable" in after_enable

    login(client, "alice")
    assert client.get("/machines").status_code == 200
    non_admin = client.post(
        f"/admin/users/{seeded_user}/disable",
        data={"csrf": csrf(client)},
    )
    assert non_admin.status_code == 403


def test_create_again_releases_failed_name_and_prefills_new_form(
    client, conn, normal_user
):
    machine_id, _ = make_machine(
        conn, normal_user, "old-box", size=SIZES["medium"]
    )
    set_machine(conn, machine_id, "failed", 0)

    login(client, "alice")
    assert client.post(f"/machines/{machine_id}/create-again").status_code == 400
    again = client.post(
        f"/machines/{machine_id}/create-again",
        data={"csrf": csrf(client)},
        follow_redirects=False,
    )
    assert again.status_code == 303
    assert (
        again.headers["location"]
        == "/machines/new?name=old-box&size=medium"
    )
    row = get_machine(conn, machine_id)
    assert row["name"] == f"old-box-{machine_id}"

    form = client.get(again.headers["location"]).text
    assert 'value="old-box"' in form
    medium = _radio_tag(form, "medium")
    assert "checked" in medium and "disabled" not in medium

    recreated = client.post(
        "/machines",
        data={
            "name": "old-box",
            "size": "medium",
            "pubkey": TEST_PUBKEY,
            "csrf": csrf(client),
        },
        follow_redirects=False,
    )
    assert recreated.status_code == 303


def test_create_again_rejects_non_failed_machine(client, conn, normal_user):
    machine_id, _ = make_machine(conn, normal_user, "not-failed")
    set_machine(conn, machine_id, "running", 0)
    login(client, "alice")
    r = client.post(
        f"/machines/{machine_id}/create-again",
        data={"csrf": csrf(client)},
    )
    assert r.status_code == 409
