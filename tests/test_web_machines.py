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
