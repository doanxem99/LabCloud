import logging
import re
from types import SimpleNamespace

import pytest
from conftest import csrf, login
from fastapi import HTTPException

from labcloud.web import app as web_app
from labcloud.web.app import create_app, verify_csrf


def test_root_redirects_to_login(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_login_sets_cookie_and_logout_clears(client, seeded_user, conn):
    r = client.post(
        "/login",
        data={"username": "admin", "password": "test-pass"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and "labcloud_session" in r.cookies
    set_cookie = r.headers["set-cookie"].lower()
    assert "httponly" in set_cookie
    assert "samesite=lax" in set_cookie
    assert "secure" not in set_cookie
    audit = conn.execute(
        "SELECT action FROM audit WHERE user_id = ?", (seeded_user,)
    ).fetchone()
    assert audit["action"] == "login"
    assert client.get("/machines").status_code == 200
    r = client.post("/logout", data={"csrf": csrf(client)}, follow_redirects=False)
    assert r.status_code == 303
    assert client.get("/machines", follow_redirects=False).status_code == 303


def test_logout_requires_csrf(client, seeded_user):
    login(client, "admin")
    r = client.post("/logout")
    assert r.status_code == 400
    assert client.get("/machines").status_code == 200


def test_bad_password_and_rate_limit(client, seeded_user):
    for _ in range(5):
        r = client.post("/login", data={"username": "admin", "password": "bad"})
        assert r.status_code == 401
    r = client.post("/login", data={"username": "admin", "password": "test-pass"})
    assert r.status_code == 429


def test_unknown_user_matches_bad_password_response(client, seeded_user):
    bad = client.post("/login", data={"username": "admin", "password": "bad"})
    unknown = client.post("/login", data={"username": "ghost", "password": "bad"})
    assert bad.status_code == unknown.status_code == 401
    assert bad.text == unknown.text


def test_unknown_user_still_verifies_password(client, monkeypatch):
    seen = []
    real_verify = web_app.verify_password

    def spy(password, password_hash):
        seen.append(password_hash)
        return real_verify(password, password_hash)

    monkeypatch.setattr(web_app, "verify_password", spy)
    client.post("/login", data={"username": "ghost", "password": "bad"})
    assert seen == [web_app.DUMMY_PASSWORD_HASH]


def test_admin_page_forbidden_for_user(client, seeded_user, normal_user):
    login(client, "alice")
    assert client.get("/admin/users").status_code == 403


def test_admin_page_allows_admin(client, seeded_user):
    login(client, "admin")
    assert client.get("/admin/users").status_code == 200


def test_create_app_loads_settings_from_env(monkeypatch, tmp_path):
    config = tmp_path / "config.toml"
    config.write_text('[web]\nsession_secret = "from-env"\n', encoding="utf-8")
    monkeypatch.setenv("LABCLOUD_CONFIG", str(config))
    app = create_app()
    assert app.state.settings.session_secret == "from-env"


def test_request_log_has_structured_fields(client, seeded_user, caplog):
    login(client, "admin")
    with caplog.at_level(logging.INFO, logger="labcloud.web.app"):
        client.get("/machines")
        client.get("/admin/users")

    records = [
        r
        for r in caplog.records
        if r.getMessage() == "request"
        and r.fields["path"] in ("/machines", "/admin/users")
    ]
    assert len(records) == 2
    first, second = (r.fields for r in records)
    assert first["method"] == "GET"
    assert first["path"] == "/machines"
    assert first["status"] == 200
    assert first["user_id"] == seeded_user
    assert first["request_id"] and first["request_id"] != second["request_id"]


def test_verify_csrf_rejects_mismatch():
    request = SimpleNamespace(state=SimpleNamespace(csrf="expected"))
    verify_csrf(request, "expected")
    with pytest.raises(HTTPException) as exc:
        verify_csrf(request, "wrong")
    assert exc.value.status_code == 400


def test_forced_password_change_gate_and_first_change(client, conn):
    from labcloud.repo import create_user, get_user
    from labcloud.security import hash_password

    uid = create_user(conn, "invitee", hash_password("onetime-pass-1234"), role="user")
    conn.execute("UPDATE users SET must_change_password = 1 WHERE id = ?", (uid,))

    r = login(client, "invitee", "onetime-pass-1234")
    assert r.status_code == 303 and r.headers["location"] == "/account/password"

    assert client.get("/machines", follow_redirects=False).headers["location"] == "/account/password"
    page = client.get("/account/password")
    assert page.status_code == 200
    token = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)

    short = client.post(
        "/account/password",
        data={"new_password": "short", "confirm_password": "short", "csrf": token},
    )
    assert short.status_code == 400 and "12 characters" in short.text

    same = client.post(
        "/account/password",
        data={
            "new_password": "onetime-pass-1234",
            "confirm_password": "onetime-pass-1234",
            "csrf": token,
        },
    )
    assert same.status_code == 400 and "differ" in same.text

    ok = client.post(
        "/account/password",
        data={
            "new_password": "fresh-long-password-99",
            "confirm_password": "fresh-long-password-99",
            "csrf": token,
        },
        follow_redirects=False,
    )
    assert ok.status_code == 303
    assert ok.headers["location"].startswith("/machines?flash=")
    updated = get_user(conn, uid)
    assert updated["must_change_password"] == 0
    assert updated["session_epoch"] == 1
    assert client.get("/machines").status_code == 200


def test_voluntary_password_change_requires_current_password(client, normal_user, conn):
    login(client, "alice")
    token = csrf(client)
    bad = client.post(
        "/account/password",
        data={
            "current_password": "wrong-current",
            "new_password": "another-valid-password-12",
            "confirm_password": "another-valid-password-12",
            "csrf": token,
        },
    )
    assert bad.status_code == 400 and "Current password is incorrect" in bad.text

    ok = client.post(
        "/account/password",
        data={
            "current_password": "test-pass",
            "new_password": "another-valid-password-12",
            "confirm_password": "another-valid-password-12",
            "csrf": token,
        },
        follow_redirects=False,
    )
    assert ok.status_code == 303
    assert ok.headers["location"].startswith("/machines?flash=")


def test_cookie_secure_follows_settings(settings, conn, seeded_user):
    from fastapi.testclient import TestClient

    settings.cookie_secure = True
    with TestClient(create_app(settings), base_url="https://labcloud.tailnet.ts.net") as c:
        r = login(c, "admin")
        assert "secure" in r.headers["set-cookie"].lower()


def test_old_session_cookie_rejected_after_epoch_bump(settings, conn, normal_user):
    from fastapi.testclient import TestClient

    with TestClient(create_app(settings)) as client_a, TestClient(
        create_app(settings)
    ) as client_b:
        login(client_a, "alice")
        login(client_b, "alice")
        assert client_a.get("/machines").status_code == 200
        assert client_b.get("/machines").status_code == 200

        token_a = csrf(client_a)
        r = client_a.post(
            "/account/password",
            data={
                "current_password": "test-pass",
                "new_password": "brand-new-password-123",
                "confirm_password": "brand-new-password-123",
                "csrf": token_a,
            },
            follow_redirects=False,
        )
        assert r.status_code == 303
        assert client_a.get("/machines").status_code == 200
        r_b = client_b.get("/machines", follow_redirects=False)
        assert r_b.status_code == 303 and r_b.headers["location"] == "/login"


def test_admin_creates_user_with_20_char_otp_and_resets_password(
    settings, conn, seeded_user
):
    from fastapi.testclient import TestClient
    from labcloud.repo import get_user_by_username

    with TestClient(create_app(settings)) as admin_client, TestClient(
        create_app(settings)
    ) as user_client:
        login(admin_client, "admin")
        r = admin_client.post(
            "/admin/users",
            data={"username": "bob", "csrf": csrf(admin_client)},
        )
        assert r.status_code == 200
        assert r.headers["cache-control"] == "no-store"
        match = re.search(r'data-one-time-password="([A-Za-z0-9]{20})"', r.text)
        assert match is not None
        otp1 = match.group(1)

        bob = get_user_by_username(conn, "bob")
        assert bob["must_change_password"] == 1 and bob["session_epoch"] == 0

        login_r = login(user_client, "bob", otp1)
        assert login_r.headers["location"] == "/account/password"
        pw_page = user_client.get("/account/password").text
        bob_csrf = re.search(r'name="csrf" value="([^"]+)"', pw_page).group(1)
        user_client.post(
            "/account/password",
            data={
                "new_password": "bobs-chosen-password-1",
                "confirm_password": "bobs-chosen-password-1",
                "csrf": bob_csrf,
            },
        )
        assert user_client.get("/machines").status_code == 200

        reset_r = admin_client.post(
            f"/admin/users/{bob['id']}/reset-password",
            data={"csrf": csrf(admin_client)},
        )
        assert reset_r.status_code == 200
        assert reset_r.headers["cache-control"] == "no-store"
        match2 = re.search(r'data-one-time-password="([A-Za-z0-9]{20})"', reset_r.text)
        assert match2 is not None
        otp2 = match2.group(1)
        assert otp2 != otp1

        bob_after = get_user_by_username(conn, "bob")
        assert bob_after["must_change_password"] == 1
        assert bob_after["session_epoch"] == 2

        assert (
            user_client.get("/machines", follow_redirects=False).headers["location"]
            == "/login"
        )


def test_normal_user_cannot_create_or_reset_users(client, seeded_user, normal_user):
    login(client, "alice")
    token = csrf(client)
    assert (
        client.post("/admin/users", data={"username": "eve", "csrf": token}).status_code
        == 403
    )
    assert (
        client.post(
            f"/admin/users/{seeded_user}/reset-password", data={"csrf": token}
        ).status_code
        == 403
    )


def test_admin_users_shows_must_change_flag_and_audit_tail_200(
    client, seeded_user, normal_user, conn
):
    from labcloud.repo import add_audit

    conn.execute("UPDATE users SET must_change_password = 1 WHERE id = ?", (normal_user,))
    for i in range(210):
        add_audit(conn, seeded_user, f"evt-{i}", now=1000 + i)

    login(client, "admin")
    users_html = client.get("/admin/users").text
    assert "alice" in users_html and "Must change" in users_html

    audit_page = client.get("/admin/audit")
    assert audit_page.status_code == 200
    assert ">evt-209<" in audit_page.text
    assert ">evt-10<" not in audit_page.text
    assert audit_page.text.count(">evt-") == 199


def test_user_cannot_reach_admin_audit(client, normal_user):
    login(client, "alice")
    assert client.get("/admin/audit").status_code == 403


def test_disabled_user_cookie_is_ignored(client, normal_user, conn):
    login(client, "alice")
    assert client.get("/machines").status_code == 200
    conn.execute("UPDATE users SET disabled = 1 WHERE id = ?", (normal_user,))
    r = client.get("/machines", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_disabled_user_login_uses_generic_401(client, normal_user, conn):
    conn.execute("UPDATE users SET disabled = 1 WHERE id = ?", (normal_user,))
    r = client.post("/login", data={"username": "alice", "password": "test-pass"})
    assert r.status_code == 401
    assert "Invalid username or password." in r.text
    ghost = client.post("/login", data={"username": "ghost", "password": "bad"})
    assert ghost.status_code == 401 and ghost.text == r.text
    failed = conn.execute(
        "SELECT user_id FROM audit WHERE action = 'login_failed'"
        " AND user_id IS NOT NULL ORDER BY id DESC"
    ).fetchone()
    assert failed["user_id"] == normal_user


def test_disabled_user_login_still_verifies_password(
    client, normal_user, conn, monkeypatch
):
    conn.execute("UPDATE users SET disabled = 1 WHERE id = ?", (normal_user,))
    seen = []
    real_verify = web_app.verify_password

    def spy(password, password_hash):
        seen.append(password_hash)
        return real_verify(password, password_hash)

    monkeypatch.setattr(web_app, "verify_password", spy)
    r = client.post("/login", data={"username": "alice", "password": "test-pass"})
    assert r.status_code == 401
    row = conn.execute(
        "SELECT password_hash FROM users WHERE id = ?", (normal_user,)
    ).fetchone()
    assert seen == [row["password_hash"]]


def test_disabled_user_login_counts_toward_rate_limit(client, normal_user, conn):
    conn.execute("UPDATE users SET disabled = 1 WHERE id = ?", (normal_user,))
    for _ in range(5):
        r = client.post("/login", data={"username": "alice", "password": "test-pass"})
        assert r.status_code == 401
    blocked = client.post(
        "/login", data={"username": "alice", "password": "test-pass"}
    )
    assert blocked.status_code == 429


def test_admin_cannot_reset_own_password(client, seeded_user, conn):
    from labcloud.repo import get_user

    before = get_user(conn, seeded_user)
    login(client, "admin")
    page = client.get("/admin/users").text
    assert f'/admin/users/{seeded_user}/reset-password' not in page
    r = client.post(
        f"/admin/users/{seeded_user}/reset-password",
        data={"csrf": csrf(client)},
    )
    assert r.status_code == 400
    after = get_user(conn, seeded_user)
    assert after["password_hash"] == before["password_hash"]
    assert after["session_epoch"] == before["session_epoch"]
    assert after["must_change_password"] == before["must_change_password"]
