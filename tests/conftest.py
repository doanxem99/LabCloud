import re

import pytest
from fastapi.testclient import TestClient

from labcloud.config import Settings
from labcloud.db import connect, init_db
from labcloud.repo import create_machine, set_machine
from labcloud.security import hash_password
from labcloud.validate import SIZES
from labcloud.web.app import create_app

TEST_PASSWORD = "test-pass"
TEST_PASSWORD_HASH = hash_password(TEST_PASSWORD)

TEST_PUBKEY = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIJc1gIc1k8m0lF0bT7rN0mC1sQ7pQ8m7k9m0sQ7pQ8m7 test"
)


class FakeDriver:
    """In-memory ProvisionerDriver that records specs instead of touching libvirt."""

    def __init__(
        self,
        fail_create: bool = False,
        fail_destroy: bool = False,
        fail_start: bool = False,
        fail_stop: bool = False,
        state: str = "running",
        fail_state: bool = False,
        vnc_port: int | None = 5907,
    ) -> None:
        self.fail_create = fail_create
        self.fail_destroy = fail_destroy
        self.fail_start = fail_start
        self.fail_stop = fail_stop
        self.fail_state = fail_state
        self.domain_state = state
        self.vnc = vnc_port
        self.created = []
        self.destroyed = []
        self.started = 0
        self.stop_calls = 0

    def create(self, spec):
        self.created.append(spec)
        if self.fail_create:
            raise RuntimeError("boom")

    def destroy(self, spec):
        self.destroyed.append(spec)
        if self.fail_destroy:
            raise RuntimeError("destroy boom")

    def start(self, spec):
        self.started += 1
        if self.fail_start:
            raise RuntimeError("start boom")

    def stop(self, spec):
        self.stop_calls += 1
        if self.fail_stop:
            raise RuntimeError("stop boom")

    def state(self, spec):
        if self.fail_state:
            raise RuntimeError("state boom")
        return self.domain_state

    def vnc_port(self, spec):
        return self.vnc


@pytest.fixture
def fake_storage(monkeypatch):
    calls = {"created": [], "removed": [], "user_data": []}

    def create_overlay(base_image, overlay, disk_gb):
        calls["created"].append(overlay)

    def build_seed_iso(user_data, meta_data, out_path):
        calls["created"].append(out_path)
        calls["user_data"].append(user_data)

    def remove_files(*paths):
        calls["removed"].extend(paths)

    monkeypatch.setattr("labcloud.provisioner.create_overlay", create_overlay)
    monkeypatch.setattr("labcloud.provisioner.build_seed_iso", build_seed_iso)
    monkeypatch.setattr("labcloud.provisioner.remove_files", remove_files)
    return calls


def make_machine(conn, owner_id, name, size=None, bypass=False, limits=None, image="base"):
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
        image=image,
        bypass_user_limit=bypass,
        limits=limits,
    )


def write_config(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text('[web]\nsession_secret = "x"\n', encoding="utf-8")
    return cfg


@pytest.fixture
def settings(tmp_path):
    images = tmp_path / "images"
    management_key = tmp_path / "management_ed25519"
    management_key.with_name(management_key.name + ".pub").write_text(
        TEST_PUBKEY + "\n", encoding="utf-8"
    )
    return Settings(
        db_path=tmp_path / "labcloud.db",
        images_dir=images,
        base_image=images / "noble-server-cloudimg-amd64.img",
        desktop_base=images / "noble-desktop.qcow2",
        management_key=management_key,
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
        "INSERT INTO users (username, password_hash, role, created_at) VALUES (?, ?, ?, 0)",
        (username, TEST_PASSWORD_HASH, role),
    ).lastrowid


@pytest.fixture
def user_id(conn):
    return _add_user(conn, "user", "user")


@pytest.fixture
def admin_id(conn):
    return _add_user(conn, "admin", "admin")


@pytest.fixture
def seeded_user(conn):
    return _add_user(conn, "admin", "admin")


@pytest.fixture
def normal_user(conn):
    return _add_user(conn, "alice", "user")


@pytest.fixture
def client(settings, conn):
    with TestClient(create_app(settings)) as test_client:
        yield test_client


def login(client, username, password=TEST_PASSWORD):
    return client.post(
        "/login",
        data={"username": username, "password": password},
        follow_redirects=False,
    )


def csrf(client):
    html = client.get("/machines").text
    match = re.search(r'name="csrf" value="([^"]+)"', html)
    assert match is not None, "no CSRF token on the page"
    return match.group(1)


@pytest.fixture
def machine_id(conn, user_id):
    return make_machine(conn, user_id, "m1")[0]


@pytest.fixture
def running_machine(conn, seeded_user):
    machine_id = make_machine(conn, seeded_user, "console-1")[0]
    set_machine(conn, machine_id, "running", 0, vnc_port=5907)
    return machine_id


@pytest.fixture
def stopped_machine(conn, seeded_user):
    machine_id = make_machine(conn, seeded_user, "console-2")[0]
    set_machine(conn, machine_id, "stopped", 0, vnc_port=5908)
    return machine_id


@pytest.fixture
def machine_without_vnc(conn, seeded_user):
    machine_id = make_machine(conn, seeded_user, "console-3")[0]
    set_machine(conn, machine_id, "running", 0, vnc_port=None)
    return machine_id
