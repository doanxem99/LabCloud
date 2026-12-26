import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import TEST_PUBKEY, csrf, login, make_machine
from fastapi import HTTPException
from fastapi.testclient import TestClient

from labcloud.keys import normalize_pubkey
from labcloud.repo import (
    add_ssh_key,
    get_machine,
    get_user,
    set_machine,
    set_meta,
)
from labcloud.web.app import create_app, verify_csrf

SECOND_PUBKEY = (
    "ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBBJFm"
    "On5f27S5peHzAfxaeHqxPWfizOFw1ipwEge9bzwsSt5dZ0VVFK9KLJtouAuqSRSqZIIUAT9kympW"
    "kUTKcg8= carol@pc"
)


def _add_alert(conn, machine_id, check, severity="critical", detail="detail"):
    conn.execute(
        "INSERT INTO alerts (machine_id, \"check\", severity, state, first_seen, detail)"
        " VALUES (?, ?, ?, 'firing', 0, ?)",
        (machine_id, check, severity, detail),
    )


def _checked_key_ids(html):
    return set(re.findall(r'name="key_ids" value="(\d+)"[^>]*\bchecked\b', html))


def test_css_polish_rules_present():
    css = (
        Path(__file__).resolve().parents[1]
        / "labcloud"
        / "web"
        / "static"
        / "app.css"
    ).read_text(encoding="utf-8")
    for token in (
        ".credential-once",
        ".inline-form",
        ".key-options",
        "--border-strong: #8c959f;",
        "main > .hint",
        "main > h1",
        "1.25rem",
        "overflow-wrap: anywhere",
    ):
        assert token in css


def test_unused_novnc_app_directory_removed():
    root = (
        Path(__file__).resolve().parents[1] / "labcloud" / "web" / "static" / "novnc"
    )
    assert not (root / "app").exists()
    assert (root / "LICENSE.txt").exists()
    assert (root / "VERSION").exists()


def test_flash_after_password_and_key_changes(client, normal_user, conn):
    login(client, "alice")
    r = client.post(
        "/account/password",
        data={
            "current_password": "test-pass",
            "new_password": "another-valid-password-12",
            "confirm_password": "another-valid-password-12",
            "csrf": csrf(client),
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"].startswith("/machines?flash=")
    assert "Password changed." in client.get(r.headers["location"]).text

    r = client.post(
        "/account/keys",
        data={"name": "k1", "pubkey": TEST_PUBKEY, "csrf": csrf(client)},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"].startswith("/account/keys?flash=")
    assert "SSH key added." in client.get(r.headers["location"]).text

    key_id = conn.execute("SELECT id FROM ssh_keys").fetchone()["id"]
    r = client.post(
        f"/account/keys/{key_id}/delete",
        data={"csrf": csrf(client)},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "SSH key removed." in client.get(r.headers["location"]).text


def test_flash_query_is_escaped(client, seeded_user):
    login(client, "admin")
    html = client.get("/machines?flash=%3Cb%3Ehello%3C%2Fb%3E").text
    assert "&lt;b&gt;hello&lt;/b&gt;" in html
    assert "<b>hello</b>" not in html


def test_form_errors_use_alert_markup(client, seeded_user, normal_user):
    bad_login = client.post("/login", data={"username": "admin", "password": "bad"})
    assert '<p class="form-error" role="alert">Invalid username or password.</p>' in (
        bad_login.text
    )

    login(client, "alice")
    bad_password = client.post(
        "/account/password",
        data={
            "current_password": "wrong",
            "new_password": "another-valid-password-12",
            "confirm_password": "another-valid-password-12",
            "csrf": csrf(client),
        },
    )
    assert '<p class="form-error" role="alert">Current password is incorrect.</p>' in (
        bad_password.text
    )

    client.post(
        "/account/keys",
        data={"name": "k1", "pubkey": TEST_PUBKEY, "csrf": csrf(client)},
    )
    dup = client.post(
        "/account/keys",
        data={"name": "k2", "pubkey": TEST_PUBKEY, "csrf": csrf(client)},
    )
    assert '<p class="form-error" role="alert">key already added</p>' in dup.text

    client.post("/logout", data={"csrf": csrf(client)})
    login(client, "admin")
    admin_dup = client.post(
        "/admin/users",
        data={"username": "alice", "csrf": csrf(client)},
    )
    assert '<p class="form-error" role="alert">User alice already exists.</p>' in (
        admin_dup.text
    )


def test_confirm_dialogs_and_create_button_disable(client, seeded_user, machine_id):
    login(client, "admin")
    detail = client.get(f"/machines/{machine_id}").text
    assert (
        "onsubmit=\"return confirm('Delete this machine and its disk? "
        "This cannot be undone.')\"" in detail
    )

    users = client.get("/admin/users").text
    assert (
        "onsubmit=\"return confirm('Reset the password for user? "
        "Their current password and sessions will stop working.')\"" in users
    )
    assert (
        "onsubmit=\"this.querySelector('button[type=submit]').disabled = true\""
        in users
    )


def test_machines_list_polls_while_busy_and_shows_alerts(
    client, seeded_user, user_id, conn
):
    machine_id = make_machine(conn, user_id, "poll-me")[0]
    login(client, "admin")
    page = client.get("/machines").text
    assert 'id="machine-list"' in page
    assert 'hx-get="/machines"' in page
    assert 'hx-trigger="every 5s"' in page
    assert 'hx-select="#machine-list"' in page
    assert 'hx-swap="outerHTML"' in page

    set_machine(conn, machine_id, "running", 0, vnc_port=5907)
    page = client.get("/machines").text
    assert 'id="machine-list"' in page
    assert 'hx-trigger="every 5s"' not in page

    _add_alert(conn, machine_id, "disk", "warning", "disk is 86% full")
    _add_alert(conn, machine_id, "reachable", "critical", "ssh timeout")
    page = client.get("/machines").text
    assert 'severity-warning' in page and ">disk<" in page
    assert 'severity-critical' in page and ">reachable<" in page
    assert "disk is 86% full" in page
    assert "Running, but SSH does not answer." in page


def test_machine_detail_status_uses_reachable_alert(
    client, seeded_user, running_machine, conn
):
    login(client, "admin")
    page = client.get(f"/machines/{running_machine}").text
    assert "Running and ready for SSH." in page
    _add_alert(conn, running_machine, "reachable", "critical", "ssh timeout")
    page = client.get(f"/machines/{running_machine}").text
    assert "Running, but SSH does not answer." in page
    assert "Running and ready for SSH." not in page


def test_create_merges_saved_and_pasted_keys_by_fingerprint(
    client, normal_user, conn
):
    import json

    l1, fp1 = normalize_pubkey(TEST_PUBKEY)
    l2, fp2 = normalize_pubkey(SECOND_PUBKEY)
    key_id = add_ssh_key(
        conn, user_id=normal_user, name="Saved", pubkey=l1, fingerprint=fp1
    )
    login(client, "alice")
    r = client.post(
        "/machines",
        data={
            "name": "merged-keys",
            "size": "small",
            "key_ids": [str(key_id)],
            "pubkey": SECOND_PUBKEY,
            "csrf": csrf(client),
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    mid = int(r.headers["location"].rsplit("/", 1)[1])
    row = get_machine(conn, mid)
    assert json.loads(row["authorized_keys"]) == [l1, l2]
    assert row["pubkey"] == l1
    assert row["pubkey_fingerprint"] == f"{fp1}, {fp2}"

    same = client.post(
        "/machines",
        data={
            "name": "deduped-key",
            "size": "small",
            "key_ids": [str(key_id)],
            "pubkey": TEST_PUBKEY,
            "csrf": csrf(client),
        },
        follow_redirects=False,
    )
    assert same.status_code == 303
    mid2 = int(same.headers["location"].rsplit("/", 1)[1])
    row2 = get_machine(conn, mid2)
    assert json.loads(row2["authorized_keys"]) == [l1]
    assert row2["pubkey_fingerprint"] == fp1

    bad = client.post(
        "/machines",
        data={
            "name": "bad-pasted",
            "size": "small",
            "key_ids": [str(key_id)],
            "pubkey": "not-a-key",
            "csrf": csrf(client),
        },
    )
    assert bad.status_code == 400 and "public key" in bad.text.lower()
    assert conn.execute(
        "SELECT COUNT(*) FROM machines WHERE name = 'bad-pasted'"
    ).fetchone()[0] == 0


def test_desktop_dev_mode_keeps_desktop_image(client, seeded_user, conn):
    set_meta(conn, "desktop_image_ready", "1")
    login(client, "admin")
    r = client.post(
        "/machines",
        data={
            "name": "desk-dev",
            "size": "desktop",
            "dev_mode": "1",
            "vcpu": "2",
            "ram_mb": "2048",
            "disk_gb": "20",
            "pubkey": TEST_PUBKEY,
            "csrf": csrf(client),
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    mid = int(r.headers["location"].rsplit("/", 1)[1])
    machine = get_machine(conn, mid)
    assert machine["image"] == "desktop"
    assert (machine["vcpu"], machine["ram_mb"], machine["disk_gb"]) == (2, 2048, 20)


def test_new_form_ticks_keys_and_preserves_selection_on_error(
    client, normal_user, conn
):
    l1, fp1 = normalize_pubkey(TEST_PUBKEY)
    l2, fp2 = normalize_pubkey(SECOND_PUBKEY)
    id1 = add_ssh_key(
        conn, user_id=normal_user, name="Key1", pubkey=l1, fingerprint=fp1
    )
    id2 = add_ssh_key(
        conn, user_id=normal_user, name="Key2", pubkey=l2, fingerprint=fp2
    )
    login(client, "alice")
    page = client.get("/machines/new").text
    assert _checked_key_ids(page) == {str(id1), str(id2)}

    r = client.post(
        "/machines",
        data={
            "name": "Bad Name!",
            "size": "small",
            "key_ids": [str(id1)],
            "csrf": csrf(client),
        },
    )
    assert r.status_code == 400
    assert _checked_key_ids(r.text) == {str(id1)}


def test_new_form_dev_fields_disable_and_preview_trigger(client, seeded_user):
    login(client, "admin")
    page = client.get("/machines/new").text
    assert re.search(r'id="dev-fields"[^>]*\bhidden\b', page)
    assert re.search(r'id="dev-fields"[^>]*\bdisabled\b', page)
    assert "panel.disabled = panel.hidden = !toggle.checked" in page
    assert 'hx-trigger="input changed delay:400ms"' in page


def test_form_defaults_survive_empty_submitted_fields(client, seeded_user):
    login(client, "admin")
    r = client.post(
        "/machines",
        data={
            "name": "Bad Name!",
            "size": "",
            "vcpu": "",
            "ram_mb": "",
            "disk_gb": "",
            "pubkey": TEST_PUBKEY,
            "csrf": csrf(client),
        },
    )
    assert r.status_code == 400 and "name must match" in r.text
    assert 'value="1024"' in r.text
    assert 'value="10"' in r.text
    assert 'value="1"' in r.text


def test_error_pages_and_security_headers(client, seeded_user):
    r = client.get("/login")
    assert r.headers["x-frame-options"] == "DENY"

    r = client.get("/machines", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["x-frame-options"] == "DENY"

    r = client.get("/static/app.css")
    assert r.status_code == 200
    assert r.headers["x-frame-options"] == "DENY"

    r = client.get("/no-such-page")
    assert r.status_code == 404
    assert '<p class="form-error" role="alert">Not Found</p>' in r.text
    assert 'href="/machines"' in r.text
    assert r.headers["x-frame-options"] == "DENY"

    for path in ("/docs", "/redoc", "/openapi.json"):
        r = client.get(path)
        assert r.status_code == 404
        assert r.headers["x-frame-options"] == "DENY"

    login(client, "admin")
    r = client.get("/machines/" + "9" * 30)
    assert r.status_code == 400
    assert 'href="/machines"' in r.text
    assert r.headers["x-frame-options"] == "DENY"


def test_validation_errors_render_400_page(client):
    r = client.post("/login", data={"username": "admin"})
    assert r.status_code == 400
    assert "application/json" not in r.headers.get("content-type", "")
    assert '<p class="form-error" role="alert">' in r.text
    assert 'href="/machines"' in r.text


def test_htmx_unauthenticated_gets_401_and_redirect_header(client):
    r = client.get("/machines", headers={"HX-Request": "true"}, follow_redirects=False)
    assert r.status_code == 401
    assert r.headers["hx-redirect"] == "/login"
    assert r.headers["x-frame-options"] == "DENY"


def test_rate_limit_message_tells_user_to_wait(client, seeded_user):
    for _ in range(5):
        assert (
            client.post("/login", data={"username": "admin", "password": "bad"})
            .status_code
            == 401
        )
    r = client.post("/login", data={"username": "admin", "password": "test-pass"})
    assert r.status_code == 429
    assert "Too many login attempts. Wait 5 minutes, then try again." in r.text


def test_verify_csrf_handles_non_ascii_input():
    request = SimpleNamespace(state=SimpleNamespace(csrf="expected"))
    with pytest.raises(HTTPException) as exc:
        verify_csrf(request, "expected-\u00e9")
    assert exc.value.status_code == 400


def test_logout_bumps_epoch_and_kills_copied_cookie(
    settings, conn, normal_user
):
    with TestClient(create_app(settings)) as a, TestClient(
        create_app(settings)
    ) as b:
        login(a, "alice")
        login(b, "alice")
        r = a.post("/logout", data={"csrf": csrf(a)}, follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["x-frame-options"] == "DENY"
        assert get_user(conn, normal_user)["session_epoch"] == 1
        assert b.get("/machines", follow_redirects=False).status_code == 303


def test_logout_without_csrf_does_not_bump_epoch(client, normal_user, conn):
    login(client, "alice")
    assert client.post("/logout").status_code == 400
    assert get_user(conn, normal_user)["session_epoch"] == 0


def test_machine_status_sets_htmx_terminal_headers(
    client, seeded_user, machine_id, conn
):
    login(client, "admin")

    r = client.get(f"/machines/{machine_id}/status")
    assert "hx-refresh" not in r.headers and "hx-redirect" not in r.headers

    for state in ("running", "failed", "stopped"):
        set_machine(conn, machine_id, state, 0)
        r = client.get(f"/machines/{machine_id}/status")
        assert r.headers["hx-refresh"] == "true"
        assert "hx-redirect" not in r.headers

    set_machine(conn, machine_id, "deleted", 0)
    r = client.get(f"/machines/{machine_id}/status")
    assert r.headers["hx-redirect"] == "/machines"
    assert "hx-refresh" not in r.headers
