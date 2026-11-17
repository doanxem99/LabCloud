import logging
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
