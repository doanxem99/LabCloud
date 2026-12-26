from conftest import TEST_PUBKEY, csrf, login
from labcloud.repo import get_machine, set_machine, set_meta


def _create(client, **overrides):
    data = {"name": "lab-01", "size": "small", "pubkey": TEST_PUBKEY, "csrf": csrf(client)}
    data.update(overrides)
    return client.post("/machines", data=data, follow_redirects=False)


def test_create_machine_from_form(client, seeded_user, conn):
    login(client, "admin")
    r = _create(client)
    assert r.status_code == 303 and r.headers["location"].startswith("/machines/")
    page = client.get(r.headers["location"])
    assert "creating" in page.text and "2201" in page.text
    assert conn.execute("SELECT action FROM audit ORDER BY id DESC").fetchone()[0] == "create"


def test_other_user_cannot_see_machine(client, seeded_user, normal_user, machine_id):
    login(client, "alice")
    assert client.get(f"/machines/{machine_id}").status_code == 404


def test_list_shows_only_own_machines(client, seeded_user, normal_user, machine_id, conn):
    from conftest import make_machine

    make_machine(conn, normal_user, "alice-01")
    login(client, "alice")
    page = client.get("/machines").text
    assert "alice-01" in page and "m1" not in page


def test_admin_sees_all_machines(client, seeded_user, machine_id):
    login(client, "admin")
    page = client.get("/machines").text
    assert "m1" in page and "user" in page


def test_dev_mode_rejects_oversized_ram(client, seeded_user):
    login(client, "admin")
    r = client.post(
        "/machines",
        data={
            "name": "big",
            "dev_mode": "1",
            "vcpu": "9",
            "ram_mb": "1024",
            "disk_gb": "10",
            "pubkey": TEST_PUBKEY,
            "csrf": csrf(client),
        },
    )
    assert r.status_code == 400 and "vCPU" in r.text


def test_create_rejects_bad_name_and_duplicate(client, seeded_user, conn):
    from conftest import make_machine

    login(client, "admin")
    bad = _create(client, name="Nope!")
    assert bad.status_code == 400 and "name must match" in bad.text

    make_machine(conn, seeded_user, "taken")
    dup = _create(client, name="taken")
    assert dup.status_code == 400 and "already used by one of your machines" in dup.text


def test_create_requires_csrf(client, seeded_user):
    login(client, "admin")
    r = client.post(
        "/machines", data={"name": "lab-01", "size": "small", "pubkey": TEST_PUBKEY}
    )
    assert r.status_code == 400


def test_new_form_hides_desktop_until_image_ready(client, seeded_user, conn):
    login(client, "admin")
    assert "Desktop" not in client.get("/machines/new").text
    set_meta(conn, "desktop_image_ready", "1")
    page = client.get("/machines/new").text
    assert "Desktop" in page
    assert "Boots to an XFCE desktop; console opens in the browser." in page


def test_desktop_create_stores_image(client, seeded_user, conn):
    set_meta(conn, "desktop_image_ready", "1")
    login(client, "admin")
    r = _create(client, size="desktop")
    assert r.status_code == 303
    machine_id = int(r.headers["location"].rsplit("/", 1)[1])
    machine = get_machine(conn, machine_id)
    assert machine["image"] == "desktop"
    assert (machine["ram_mb"], machine["disk_gb"]) == (4096, 20)


def test_desktop_create_rejected_when_image_not_ready(client, seeded_user, conn):
    login(client, "admin")
    r = _create(client, size="desktop")
    assert r.status_code == 400
    assert "desktop size is not available" in r.text
    assert conn.execute("SELECT COUNT(*) FROM machines").fetchone()[0] == 0


def test_delete_requires_csrf_and_queues_job(client, seeded_user, machine_id, conn):
    login(client, "admin")
    assert client.post(f"/machines/{machine_id}/delete").status_code == 400
    r = client.post(
        f"/machines/{machine_id}/delete",
        data={"csrf": csrf(client)},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/machines"
    assert get_machine(conn, machine_id)["state"] == "deleting"
    assert conn.execute("SELECT action FROM audit ORDER BY id DESC").fetchone()[0] == "delete"


def test_other_user_cannot_delete(client, seeded_user, normal_user, machine_id, conn):
    login(client, "alice")
    r = client.post(f"/machines/{machine_id}/delete", data={"csrf": csrf(client)})
    assert r.status_code == 404
    assert get_machine(conn, machine_id)["state"] == "creating"


def test_key_preview(client, seeded_user):
    login(client, "admin")
    r = client.post("/keys/preview", data={"pubkey": TEST_PUBKEY, "csrf": csrf(client)})
    assert r.status_code == 200 and "SHA256:" in r.text


def test_key_preview_strips_newline_and_reports_errors(client, seeded_user):
    login(client, "admin")
    ok = client.post(
        "/keys/preview",
        data={"pubkey": TEST_PUBKEY + "\n", "csrf": csrf(client)},
    )
    assert ok.status_code == 200 and "SHA256:" in ok.text
    bad = client.post("/keys/preview", data={"pubkey": "nope", "csrf": csrf(client)})
    assert bad.status_code == 200 and "error" in bad.text
    assert client.post("/keys/preview", data={"pubkey": TEST_PUBKEY}).status_code == 400


def test_status_fragment_polls_while_creating(client, seeded_user, machine_id):
    login(client, "admin")
    r = client.get(f"/machines/{machine_id}/status")
    assert r.status_code == 200
    assert "hx-trigger=\"every 2s\"" in r.text and "creating" in r.text


def test_status_fragment_shows_failure_reason(client, seeded_user, machine_id, conn):
    set_machine(
        conn,
        machine_id,
        "failed",
        0,
        last_error="cloud-init never reported ready: timeout after 120 s",
    )
    login(client, "admin")
    r = client.get(f"/machines/{machine_id}/status")
    assert r.status_code == 200
    assert "cloud-init never reported ready: timeout after 120 s" in r.text
    assert "hx-trigger" not in r.text


def test_deleted_machine_status_is_terminal(client, seeded_user, machine_id, conn):
    set_machine(conn, machine_id, "deleted", 0)
    login(client, "admin")
    assert client.get(f"/machines/{machine_id}").status_code == 404
    r = client.get(f"/machines/{machine_id}/status")
    assert r.status_code == 200
    assert "deleted" in r.text
    assert "hx-trigger" not in r.text


def test_deleted_name_collision_explains_reserved_name(client, seeded_user, conn):
    from conftest import make_machine

    machine_id = make_machine(conn, seeded_user, "gone")[0]
    set_machine(conn, machine_id, "deleted", 0)
    login(client, "admin")
    r = _create(client, name="gone")
    assert r.status_code == 400
    assert "already used by one of your machines" in r.text
    assert "deleted" in r.text


def test_admin_users_page_lists_counts(client, seeded_user, machine_id):
    login(client, "admin")
    page = client.get("/admin/users").text
    assert "user" in page and "admin" in page and "role" in page.lower()


def test_create_machine_with_selected_keys_snapshots_authorized_keys(
    client, normal_user, conn
):
    import json

    from labcloud.keys import normalize_pubkey
    from labcloud.repo import add_ssh_key, delete_ssh_key

    k2_raw = (
        "ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAIbmlzdHAyNTYAAABBBJFm"
        "On5f27S5peHzAfxaeHqxPWfizOFw1ipwEge9bzwsSt5dZ0VVFK9KLJtouAuqSRSqZIIUAT9kympW"
        "kUTKcg8= carol@pc"
    )
    l1, fp1 = normalize_pubkey(TEST_PUBKEY)
    l2, fp2 = normalize_pubkey(k2_raw)
    id1 = add_ssh_key(conn, user_id=normal_user, name="Key1", pubkey=l1, fingerprint=fp1)
    id2 = add_ssh_key(conn, user_id=normal_user, name="Key2", pubkey=l2, fingerprint=fp2)

    login(client, "alice")
    form_html = client.get("/machines/new").text
    assert "Key1" in form_html and fp1 in form_html

    r = client.post(
        "/machines",
        data={
            "name": "alice-box",
            "size": "small",
            "key_ids": [str(id1), str(id2)],
            "csrf": csrf(client),
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    mid = int(r.headers["location"].rsplit("/", 1)[1])

    delete_ssh_key(conn, user_id=normal_user, key_id=id1)
    row = get_machine(conn, mid)
    assert json.loads(row["authorized_keys"]) == [l1, l2]
    assert row["pubkey"] == l1


def test_create_requires_at_least_one_key_and_forbids_other_users_key(
    client, seeded_user, normal_user, conn
):
    from labcloud.keys import normalize_pubkey
    from labcloud.repo import add_ssh_key

    l1, fp1 = normalize_pubkey(TEST_PUBKEY)
    admin_key_id = add_ssh_key(
        conn, user_id=seeded_user, name="AdminKey", pubkey=l1, fingerprint=fp1
    )

    login(client, "alice")
    no_key = client.post(
        "/machines",
        data={"name": "alice-box", "size": "small", "csrf": csrf(client)},
    )
    assert no_key.status_code == 400 and "at least one ssh key" in no_key.text.lower()

    foreign_key = client.post(
        "/machines",
        data={
            "name": "alice-box",
            "size": "small",
            "key_ids": [str(admin_key_id)],
            "csrf": csrf(client),
        },
    )
    assert foreign_key.status_code == 400


def test_user_quota_two_machines_and_global_8gb_ram_enforced(
    client, seeded_user, normal_user, conn
):
    set_meta(conn, "desktop_image_ready", "1")
    login(client, "alice")
    assert _create(client, name="alice-1", size="small").status_code == 303
    assert _create(client, name="alice-2", size="small").status_code == 303
    third = _create(client, name="alice-3", size="small")
    assert third.status_code == 400 and "Quota reached" in third.text
    client.post("/logout", data={"csrf": csrf(client)})

    login(client, "admin")
    assert _create(client, name="desk-1", size="desktop").status_code == 303
    over_ram = _create(client, name="desk-2", size="desktop")
    assert over_ram.status_code == 400 and "Quota reached" in over_ram.text


def test_machine_detail_ssh_command_uses_ssh_host_or_localhost_warning(
    settings, conn, seeded_user, machine_id
):
    from fastapi.testclient import TestClient

    from labcloud.web.app import create_app

    with TestClient(create_app(settings)) as c:
        login(c, "admin")
        html = c.get(f"/machines/{machine_id}").text
        command = (
            f"ssh -p 2201 -o HostKeyAlias=labcloud-{machine_id} dev@localhost"
        )
        assert command in html
        assert "-i &lt;your-key&gt;" not in html and "-i <your-key>" not in html
        assert "only works on the host" in html
        assert ">Copy</button>" in html
        assert 'data-copy-target="ssh-command"' in html

    settings.ssh_host = "labcloud-laptop.tailnet.ts.net"
    with TestClient(create_app(settings)) as c:
        login(c, "admin")
        html = c.get(f"/machines/{machine_id}").text
        command = (
            f"ssh -p 2201 -o HostKeyAlias=labcloud-{machine_id}"
            " dev@labcloud-laptop.tailnet.ts.net"
        )
        assert command in html
        assert "only works on the host" not in html


def test_audit_records_login_password_key_machine_and_console_events(
    client, seeded_user, normal_user, conn
):
    from labcloud.repo import set_machine

    login(client, "alice")
    client.post(
        "/account/password",
        data={
            "current_password": "test-pass",
            "new_password": "alice-new-password-123",
            "confirm_password": "alice-new-password-123",
            "csrf": csrf(client),
        },
    )
    client.post(
        "/account/keys",
        data={"name": "k1", "pubkey": TEST_PUBKEY, "csrf": csrf(client)},
    )
    key_id = conn.execute(
        "SELECT id FROM ssh_keys WHERE user_id = ?", (normal_user,)
    ).fetchone()["id"]
    r = client.post(
        "/machines",
        data={
            "name": "alice-vm",
            "size": "small",
            "key_ids": [str(key_id)],
            "csrf": csrf(client),
        },
        follow_redirects=False,
    )
    mid = int(r.headers["location"].rsplit("/", 1)[1])
    set_machine(conn, mid, "running", 0, vnc_port=5907)
    assert client.get(f"/machines/{mid}/console").status_code == 200
    client.post(f"/account/keys/{key_id}/delete", data={"csrf": csrf(client)})
    client.post(f"/machines/{mid}/delete", data={"csrf": csrf(client)})

    actions = [
        row["action"]
        for row in conn.execute(
            "SELECT action FROM audit WHERE user_id = ? ORDER BY id", (normal_user,)
        ).fetchall()
    ]
    assert actions == [
        "login",
        "password_change",
        "key_add",
        "create",
        "console_open",
        "key_delete",
        "delete",
    ]
