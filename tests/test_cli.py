import pytest

from labcloud.cli import SeedError, main, seed_admin, seed_fake_users
from labcloud.db import connect
from labcloud.repo import create_user, get_user, get_user_by_username
from labcloud.security import hash_password, verify_password


def test_seed_admin_has_admin_role(conn, monkeypatch):
    uid = seed_admin(conn, "admin", "correct-horse")
    row = get_user(conn, uid)
    assert row["role"] == "admin" and verify_password("correct-horse", row["password_hash"])


def test_seed_fake_users_are_distinct_and_verified(conn):
    ids = seed_fake_users(conn, 3)
    assert len(set(ids)) == 3
    assert all(verify_password("labcloud-test", get_user(conn, i)["password_hash"]) for i in ids)


def test_seed_admin_rejects_short_password(conn):
    with pytest.raises(ValueError):
        seed_admin(conn, "admin", "short")


def test_seed_admin_duplicate_keeps_single_user(conn):
    seed_admin(conn, "admin", "correct-horse")
    with pytest.raises(SeedError, match="admin"):
        seed_admin(conn, "admin", "another-horse")
    assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1


def test_seed_fake_users_duplicate_creates_nothing(conn):
    create_user(conn, "test1", hash_password("x"), role="user")
    with pytest.raises(SeedError, match="test1"):
        seed_fake_users(conn, 3)
    assert get_user_by_username(conn, "test2") is None
    assert get_user_by_username(conn, "test3") is None


def test_main_seed_admin_reads_env_password(conn, settings, monkeypatch, capsys):
    monkeypatch.setattr("labcloud.cli.load_settings", lambda: settings)
    monkeypatch.setenv("LABCLOUD_ADMIN_PASSWORD", "correct-horse")
    assert main(["seed-admin", "--username", "admin"]) == 0
    assert "admin" in capsys.readouterr().out
    row = get_user_by_username(conn, "admin")
    assert row["role"] == "admin"
    assert verify_password("correct-horse", row["password_hash"])


def test_main_seed_admin_prompts_without_env(conn, settings, monkeypatch):
    monkeypatch.setattr("labcloud.cli.load_settings", lambda: settings)
    monkeypatch.delenv("LABCLOUD_ADMIN_PASSWORD", raising=False)
    prompts = []

    def fake_getpass(prompt):
        prompts.append(prompt)
        return "correct-horse"

    monkeypatch.setattr("labcloud.cli.getpass.getpass", fake_getpass)
    assert main(["seed-admin", "--username", "admin"]) == 0
    assert prompts
    assert get_user_by_username(conn, "admin")["role"] == "admin"


@pytest.mark.parametrize("username", ["root", "labcloud", "Bad Name"])
def test_seed_admin_rejects_reserved_or_invalid_username(conn, username):
    with pytest.raises(ValueError):
        seed_admin(conn, username, "correct-horse")
    assert get_user_by_username(conn, username) is None


def test_main_seed_admin_short_password_fails(conn, settings, monkeypatch, capsys):
    monkeypatch.setattr("labcloud.cli.load_settings", lambda: settings)
    monkeypatch.setenv("LABCLOUD_ADMIN_PASSWORD", "short")
    assert main(["seed-admin"]) == 1
    assert "8" in capsys.readouterr().err
    assert get_user_by_username(conn, "admin") is None


def test_main_seed_users_prints_names_and_password(conn, settings, monkeypatch, capsys):
    monkeypatch.setattr("labcloud.cli.load_settings", lambda: settings)
    assert main(["seed-users", "--count", "3"]) == 0
    out = capsys.readouterr().out
    for name in ("test1", "test2", "test3"):
        assert name in out
    assert "labcloud-test" in out
    assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 3


def test_main_missing_config_reports_error(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("LABCLOUD_CONFIG", str(tmp_path / "missing.toml"))
    assert main(["init-db"]) == 1
    captured = capsys.readouterr()
    assert "error:" in captured.err
    assert captured.out == ""


def test_main_seed_admin_eof_reports_error(settings, monkeypatch, capsys):
    monkeypatch.setattr("labcloud.cli.load_settings", lambda: settings)
    monkeypatch.delenv("LABCLOUD_ADMIN_PASSWORD", raising=False)

    def eof(prompt):
        raise EOFError

    monkeypatch.setattr("labcloud.cli.getpass.getpass", eof)
    assert main(["seed-admin"]) == 1
    assert "error: admin password required" in capsys.readouterr().err


def test_main_init_db_creates_schema(settings, monkeypatch, capsys):
    monkeypatch.setattr("labcloud.cli.load_settings", lambda: settings)
    assert main(["init-db"]) == 0
    assert str(settings.db_path) in capsys.readouterr().out
    conn = connect(settings.db_path)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert "users" in tables and "machines" in tables
