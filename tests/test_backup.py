import os
import subprocess
import sys
import tarfile
import time
from pathlib import Path

from labcloud.db import connect, init_db
from labcloud.repo import create_user


def test_backup_script_uses_sqlite_backup_and_trims_old_archives(tmp_path):
    db_path = tmp_path / "labcloud.db"
    cfg_path = tmp_path / "config.toml"
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()

    cfg_path.write_text('[web]\nsession_secret = "s"\n', encoding="utf-8")
    conn = connect(db_path)
    init_db(conn)
    create_user(conn, "backup-alice", "hash-123")
    conn.close()

    stale = backup_dir / "labcloud-backup-20200101T000000Z.tar.gz"
    stale.write_bytes(b"old")
    eight_days_ago = time.time() - (8 * 86400)
    os.utime(stale, (eight_days_ago, eight_days_ago))

    script = Path(__file__).resolve().parents[1] / "scripts" / "backup.sh"
    env = {
        **os.environ,
        "LABCLOUD_DB_PATH": str(db_path),
        "LABCLOUD_CONFIG": str(cfg_path),
        "LABCLOUD_BACKUP_DIR": str(backup_dir),
        "LABCLOUD_BACKUP_RETENTION_DAYS": "7",
        "LABCLOUD_PYTHON": sys.executable,
    }
    res = subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True, check=False
    )
    assert res.returncode == 0, res.stderr
    assert not stale.exists()

    archives = list(backup_dir.glob("labcloud-backup-*.tar.gz"))
    assert len(archives) == 1

    extract_dir = tmp_path / "restored"
    extract_dir.mkdir()
    with tarfile.open(archives[0], "r:gz") as tar:
        tar.extractall(extract_dir, filter="data")

    restored_db = extract_dir / "labcloud.db"
    assert (extract_dir / "config.toml").read_text(encoding="utf-8") == cfg_path.read_text(
        encoding="utf-8"
    )
    rconn = connect(restored_db)
    try:
        row = rconn.execute(
            "SELECT username FROM users WHERE username = 'backup-alice'"
        ).fetchone()
        assert row is not None and row["username"] == "backup-alice"
    finally:
        rconn.close()


def test_backup_script_reads_db_path_from_config_when_env_unset(tmp_path):
    db_path = tmp_path / "custom" / "labcloud.db"
    db_path.parent.mkdir()
    cfg_path = tmp_path / "config.toml"
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()

    cfg_path.write_text(
        f'[db]\npath = "{db_path.as_posix()}"\n\n[web]\nsession_secret = "s"\n',
        encoding="utf-8",
    )
    conn = connect(db_path)
    init_db(conn)
    create_user(conn, "backup-config-bob", "hash-456")
    conn.close()

    script = Path(__file__).resolve().parents[1] / "scripts" / "backup.sh"
    env = {
        key: value
        for key, value in os.environ.items()
        if key != "LABCLOUD_DB_PATH"
    }
    env.update(
        {
            "LABCLOUD_CONFIG": str(cfg_path),
            "LABCLOUD_BACKUP_DIR": str(backup_dir),
            "LABCLOUD_BACKUP_RETENTION_DAYS": "7",
            "LABCLOUD_PYTHON": sys.executable,
        }
    )
    res = subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True, check=False
    )
    assert res.returncode == 0, res.stderr

    archives = list(backup_dir.glob("labcloud-backup-*.tar.gz"))
    assert len(archives) == 1

    extract_dir = tmp_path / "restored"
    extract_dir.mkdir()
    with tarfile.open(archives[0], "r:gz") as tar:
        tar.extractall(extract_dir, filter="data")

    rconn = connect(extract_dir / "labcloud.db")
    try:
        row = rconn.execute(
            "SELECT username FROM users WHERE username = 'backup-config-bob'"
        ).fetchone()
        assert row is not None and row["username"] == "backup-config-bob"
    finally:
        rconn.close()


def test_backup_script_falls_back_to_default_db_path(tmp_path):
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text('[web]\nsession_secret = "s"\n', encoding="utf-8")
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()

    script = Path(__file__).resolve().parents[1] / "scripts" / "backup.sh"
    env = {
        key: value
        for key, value in os.environ.items()
        if key != "LABCLOUD_DB_PATH"
    }
    env.update(
        {
            "LABCLOUD_CONFIG": str(cfg_path),
            "LABCLOUD_BACKUP_DIR": str(backup_dir),
            "LABCLOUD_PYTHON": sys.executable,
        }
    )
    res = subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True, check=False
    )
    try:
        default_exists = Path("/var/lib/labcloud/labcloud.db").exists()
    except PermissionError:
        default_exists = False
    if default_exists:
        assert res.returncode == 0, res.stderr
    else:
        assert res.returncode != 0
        assert "database not found: /var/lib/labcloud/labcloud.db" in res.stderr
