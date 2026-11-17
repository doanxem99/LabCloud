from importlib.util import find_spec

import pytest

from labcloud.config import Settings
from labcloud.db import connect, init_db

TEST_PUBKEY = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIJc1gIc1k8m0lF0bT7rN0mC1sQ7pQ8m7k9m0sQ7pQ8m7 test"
)


def _size_fields(size):
    if size is None:
        return 1, 1024, 10
    if isinstance(size, dict):
        return size["vcpu"], size["ram_mb"], size["disk_gb"]
    return size.vcpu, size.ram_mb, size.disk_gb


def make_machine(conn, owner_id, name, size=None, bypass=False):
    create_machine = None
    if find_spec("labcloud.repo") and find_spec("labcloud.validate"):
        from labcloud.repo import create_machine
        from labcloud.validate import SIZES

    if create_machine is not None:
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

    # shortcut: direct insert until Task 4 adds labcloud.repo.create_machine
    vcpu, ram_mb, disk_gb = _size_fields(size)
    used = {
        r[0] for r in conn.execute("SELECT ssh_port FROM machines WHERE ssh_port IS NOT NULL")
    }
    ssh_port = next(p for p in range(2201, 2300) if p not in used)
    machine_id = conn.execute(
        "INSERT INTO machines (owner_id, name, state, vcpu, ram_mb, disk_gb, ssh_port,"
        " ssh_user, pubkey, extra_ports, created_at)"
        " VALUES (?, ?, 'creating', ?, ?, ?, ?, 'dev', ?, '[]', 0)",
        (owner_id, name, vcpu, ram_mb, disk_gb, ssh_port, TEST_PUBKEY),
    ).lastrowid
    job_id = conn.execute(
        "INSERT INTO jobs (machine_id, kind, state, created_at) VALUES (?, 'create', 'queued', 0)",
        (machine_id,),
    ).lastrowid
    return machine_id, job_id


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
