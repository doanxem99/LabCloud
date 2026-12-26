import re

from conftest import login


def test_owner_opens_console(client, seeded_user, running_machine, conn):
    login(client, "admin")
    r = client.get(f"/machines/{running_machine}/console")
    assert r.status_code == 200 and "noVNC" in r.text
    assert r.headers["cache-control"] == "no-store"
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


def test_detail_has_console_button(client, seeded_user, running_machine):
    login(client, "admin")
    html = client.get(f"/machines/{running_machine}").text
    assert "Open console" in html
    assert f'href="/machines/{running_machine}/console"' in html
    assert "<button type=\"button\" disabled>" not in html


def test_detail_disables_console_with_reason(client, seeded_user, stopped_machine, machine_without_vnc):
    login(client, "admin")
    stopped = client.get(f"/machines/{stopped_machine}").text
    assert "<button type=\"button\" disabled>Open console</button>" in stopped
    assert "Console needs a running machine" in stopped
    assert f'href="/machines/{stopped_machine}/console"' not in stopped

    no_vnc = client.get(f"/machines/{machine_without_vnc}").text
    assert "<button type=\"button\" disabled>Open console</button>" in no_vnc
    assert "Console needs a VNC port" in no_vnc
    assert "needs a running machine" not in no_vnc


def test_console_page_passes_vnc_password_to_rfb(client, seeded_user, running_machine, conn):
    conn.execute(
        "UPDATE machines SET vnc_password = ? WHERE id = ?",
        ("vnc-pass-1", running_machine),
    )
    login(client, "admin")
    html = client.get(f"/machines/{running_machine}/console").text
    assert 'credentials: { password: "vnc-pass-1" }' in html

    conn.execute("UPDATE machines SET vnc_password = NULL WHERE id = ?", (running_machine,))
    html = client.get(f"/machines/{running_machine}/console").text
    assert 'credentials: { password: "" }' in html


def test_console_page_points_at_websocket(client, seeded_user, running_machine):
    login(client, "admin")
    html = client.get(f"/machines/{running_machine}/console").text
    assert "RFB" in html
    assert f'data-ws="/machines/{running_machine}/console/ws"' in html
    assert "?token=" not in html
    assert "novnc/core/rfb.js" in html
    assert "labcloud-token." in html
    assert "<canvas" not in html
    assert (
        '<div id="console-canvas" class="console-frame" '
        f'data-ws="/machines/{running_machine}/console/ws" '
        'aria-label="Remote screen"></div>' in html
    )
    assert re.search(r'const token = "[A-Za-z0-9_-]+";', html)
    assert client.get("/static/novnc/core/rfb.js").status_code == 200
    assert client.get("/static/novnc/vendor/pako/lib/zlib/inflate.js").status_code == 200
