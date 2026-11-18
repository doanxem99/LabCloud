from conftest import login


def test_owner_opens_console(client, seeded_user, running_machine, conn):
    login(client, "admin")
    r = client.get(f"/machines/{running_machine}/console")
    assert r.status_code == 200 and "noVNC" in r.text
    assert conn.execute("SELECT COUNT(*) FROM console_tokens").fetchone()[0] == 1
    assert conn.execute("SELECT action FROM audit ORDER BY id DESC").fetchone()[0] == "console_open"


def test_non_owner_and_stopped(client, seeded_user, normal_user, running_machine, stopped_machine):
    login(client, "alice")
    assert client.get(f"/machines/{running_machine}/console").status_code == 404
    login(client, "admin")
    assert client.get(f"/machines/{stopped_machine}/console").status_code == 409


def test_missing_vnc_port_is_409(client, seeded_user, machine_without_vnc):
    login(client, "admin")
    assert client.get(f"/machines/{machine_without_vnc}/console").status_code == 409
