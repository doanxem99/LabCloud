from types import SimpleNamespace

import pytest
from conftest import login
from fastapi import HTTPException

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
    client.post("/logout")
    assert client.get("/machines", follow_redirects=False).status_code == 303


def test_bad_password_and_rate_limit(client, seeded_user):
    for _ in range(5):
        r = client.post("/login", data={"username": "admin", "password": "bad"})
        assert r.status_code == 401
    r = client.post("/login", data={"username": "admin", "password": "test-pass"})
    assert r.status_code == 429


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


def test_verify_csrf_rejects_mismatch():
    request = SimpleNamespace(state=SimpleNamespace(csrf="expected"))
    verify_csrf(request, "expected")
    with pytest.raises(HTTPException) as exc:
        verify_csrf(request, "wrong")
    assert exc.value.status_code == 400
