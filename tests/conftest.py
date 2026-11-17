import pytest

from labcloud.config import Settings
from labcloud.db import connect, init_db
from labcloud.repo import create_machine
from labcloud.validate import SIZES

TEST_PUBKEY = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIJc1gIc1k8m0lF0bT7rN0mC1sQ7pQ8m7k9m0sQ7pQ8m7 test"
)


def make_machine(conn, owner_id, name, size=None, bypass=False):
    return create_machine(
        conn,
        owner_id=owner_id,
        name=name,
        size=size or SIZES["small"],
        pubkey=TEST_PUBKEY,
        fingerprint="SHA256:test",
        ports=[],
        ssh_user="dev",
        now=0,
        bypass_user_limit=bypass,
    )


@pytest.fixture
def settings(tmp_path):
    images = tmp_path / "images"
    return Settings(
        db_path=tmp_path / "labcloud.db",
        images_dir=images,
        base_image=images / "noble-server-cloudimg-amd64.img",
        management_key=tmp_path / "management_ed25519",
        session_secret="test-secret",
    )


@pytest.fixture
def conn(settings):
    connection = connect(settings.db_path)
    init_db(connection)
    yield connection
    connection.close()


def _add_user(conn, username, role):
    return conn.execute(
        "INSERT INTO users (username, password_hash, role, created_at) VALUES (?, 'x', ?, 0)",
        (username, role),
    ).lastrowid


@pytest.fixture
def user_id(conn):
    return _add_user(conn, "user", "user")


@pytest.fixture
def admin_id(conn):
    return _add_user(conn, "admin", "admin")


@pytest.fixture
def normal_user(conn):
    return _add_user(conn, "alice", "user")


@pytest.fixture
def machine_id(conn, user_id):
    return make_machine(conn, user_id, "m1")[0]
