"""WebSocket to VNC bridge: the frame pump and the handshake route."""

import asyncio
import socketserver
import threading
import time

import pytest
from starlette.websockets import WebSocketDisconnect

from conftest import login, make_machine
from labcloud import repo
from labcloud.console import TOKEN_SUBPROTOCOL, bridge
from labcloud.repo import set_machine
from labcloud.security import encode_session
from labcloud.web.app import create_app


class FakeWS:
    """Queued inbound frames; records outbound frames.

    The fake disconnects only after ``expected`` frames went back out, so a
    cancelled pump cannot race the echo round trip.
    """

    def __init__(self, incoming, expected=1):
        self.sent = []
        self._incoming = list(incoming)
        self._expected = expected
        self._enough = asyncio.Event()

    async def send_bytes(self, data):
        self.sent.append(data)
        if len(self.sent) >= self._expected:
            self._enough.set()

    async def receive(self):
        if self._incoming:
            return {"type": "websocket.receive", "bytes": self._incoming.pop(0)}
        await self._enough.wait()
        return {"type": "websocket.disconnect", "code": 1000}


async def _echo(reader, writer):
    try:
        while data := await reader.read(1024):
            writer.write(data)
            await writer.drain()
    finally:
        writer.close()


def test_bridge_pumps_both_ways():
    async def scenario():
        server = await asyncio.start_server(_echo, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            ws = FakeWS([b"hello"])
            await asyncio.wait_for(bridge(ws, "127.0.0.1", port), timeout=5)
        finally:
            server.close()
            await server.wait_closed()
        leftover = asyncio.all_tasks() - {asyncio.current_task()}
        return ws, leftover

    ws, leftover = asyncio.run(scenario())
    assert ws.sent[0] == b"hello"
    assert not leftover, "bridge leaked a pump task"


class _EchoHandler(socketserver.BaseRequestHandler):
    def handle(self):
        while data := self.request.recv(4096):
            self.request.sendall(data)


@pytest.fixture
def echo_port():
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _EchoHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def console_machine(conn, owner_id, port, name="ws-1", state="running"):
    machine_id = make_machine(conn, owner_id, name)[0]
    set_machine(conn, machine_id, state, 0, vnc_port=port)
    return machine_id


def mint(conn, machine_id, user_id):
    return repo.create_console_token(
        conn, machine_id=machine_id, user_id=user_id, now=int(time.time())
    )


def ws_url(machine_id):
    return f"/machines/{machine_id}/console/ws"


def token_protocol(token):
    return f"{TOKEN_SUBPROTOCOL}{token}"


def assert_close(client, machine_id, subprotocols, code):
    """The server accepts first, then closes, so the code is observable."""
    with client.websocket_connect(ws_url(machine_id), subprotocols=subprotocols) as ws:
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_bytes()
    assert exc.value.code == code


def test_bad_token_closes_4401(client, conn, seeded_user, running_machine):
    login(client, "admin")
    assert_close(
        client,
        running_machine,
        ["binary", token_protocol("bad")],
        4401,
    )


def test_missing_token_subprotocol_closes_4401(
    client, conn, seeded_user, running_machine
):
    login(client, "admin")
    assert_close(client, running_machine, ["binary"], 4401)


def test_reused_token_closes_4401(client, conn, normal_user, echo_port):
    machine_id = console_machine(conn, normal_user, echo_port)
    login(client, "alice")
    token = mint(conn, machine_id, normal_user)
    subprotocols = ["binary", token_protocol(token)]
    with client.websocket_connect(ws_url(machine_id), subprotocols=subprotocols) as ws:
        ws.send_bytes(b"hi")
        assert ws.receive_bytes() == b"hi"
    assert_close(client, machine_id, subprotocols, 4401)


def test_forced_password_change_blocks_console_4401(
    client, conn, normal_user, echo_port
):
    machine_id = console_machine(conn, normal_user, echo_port)
    token = mint(conn, machine_id, normal_user)
    conn.execute(
        "UPDATE users SET must_change_password = 1 WHERE id = ?", (normal_user,)
    )
    login(client, "alice")
    assert_close(client, machine_id, ["binary", token_protocol(token)], 4401)
    used_at = conn.execute(
        "SELECT used_at FROM console_tokens WHERE token_hash = ?",
        (repo.console_token_hash(token),),
    ).fetchone()["used_at"]
    assert used_at is None


def test_disabled_user_console_closes_4401(client, conn, normal_user, echo_port):
    machine_id = console_machine(conn, normal_user, echo_port)
    token = mint(conn, machine_id, normal_user)
    login(client, "alice")
    conn.execute("UPDATE users SET disabled = 1 WHERE id = ?", (normal_user,))
    assert_close(client, machine_id, ["binary", token_protocol(token)], 4401)
    used_at = conn.execute(
        "SELECT used_at FROM console_tokens WHERE token_hash = ?",
        (repo.console_token_hash(token),),
    ).fetchone()["used_at"]
    assert used_at is None


def test_missing_machine_closes_4404(client, conn, seeded_user):
    login(client, "admin")
    assert_close(client, 99999, ["binary", token_protocol("bad")], 4404)


def test_not_running_closes_4409(client, conn, seeded_user, stopped_machine):
    token = mint(conn, stopped_machine, seeded_user)
    login(client, "admin")
    assert_close(
        client,
        stopped_machine,
        ["binary", token_protocol(token)],
        4409,
    )


def test_other_users_token_closes_4401(
    client, conn, normal_user, seeded_user, running_machine
):
    token = mint(conn, running_machine, seeded_user)
    login(client, "alice")
    assert_close(
        client,
        running_machine,
        ["binary", token_protocol(token)],
        4401,
    )


def test_owner_relays_binary_frames(client, conn, normal_user, echo_port):
    machine_id = console_machine(conn, normal_user, echo_port)
    login(client, "alice")
    token = mint(conn, machine_id, normal_user)
    with client.websocket_connect(
        ws_url(machine_id), subprotocols=["binary", token_protocol(token)]
    ) as ws:
        assert ws.accepted_subprotocol == "binary"
        ws.send_bytes(b"hello vnc")
        assert ws.receive_bytes() == b"hello vnc"


def test_admin_relays_frames_for_another_owner(
    client, conn, normal_user, seeded_user, echo_port
):
    machine_id = console_machine(conn, normal_user, echo_port)
    login(client, "admin")
    token = mint(conn, machine_id, seeded_user)
    with client.websocket_connect(
        ws_url(machine_id), subprotocols=["binary", token_protocol(token)]
    ) as ws:
        ws.send_bytes(b"pixels")
        assert ws.receive_bytes() == b"pixels"


def test_binary_subprotocol_only_when_offered(client, conn, normal_user, echo_port):
    machine_id = console_machine(conn, normal_user, echo_port)
    login(client, "alice")
    token = mint(conn, machine_id, normal_user)
    with client.websocket_connect(
        ws_url(machine_id), subprotocols=[token_protocol(token)]
    ) as ws:
        assert ws.accepted_subprotocol is None
        ws.send_bytes(b"raw")
        assert ws.receive_bytes() == b"raw"


def test_admin_with_foreign_token_closes_4401_and_keeps_it_unused(
    client, conn, normal_user, seeded_user, echo_port
):
    machine_id = console_machine(conn, normal_user, echo_port)
    foreign = mint(conn, machine_id, normal_user)
    login(client, "admin")
    assert_close(client, machine_id, ["binary", token_protocol(foreign)], 4401)
    row = conn.execute(
        "SELECT used_at FROM console_tokens WHERE token_hash = ?",
        (repo.console_token_hash(foreign),),
    ).fetchone()
    assert row["used_at"] is None

    own = mint(conn, machine_id, seeded_user)
    with client.websocket_connect(
        ws_url(machine_id), subprotocols=["binary", token_protocol(own)]
    ) as ws:
        ws.send_bytes(b"after mismatch")
        assert ws.receive_bytes() == b"after mismatch"


def test_bridge_runtime_error_exits_cleanly(
    client, conn, normal_user, echo_port, monkeypatch
):
    async def boom(*args, **kwargs):
        raise RuntimeError("send after disconnect")

    monkeypatch.setattr("labcloud.web.app.bridge", boom)
    machine_id = console_machine(conn, normal_user, echo_port)
    login(client, "alice")
    token = mint(conn, machine_id, normal_user)
    with client.websocket_connect(
        ws_url(machine_id), subprotocols=["binary", token_protocol(token)]
    ):
        pass


def test_oserror_while_connected_closes_1011(
    client, conn, normal_user, echo_port, monkeypatch
):
    async def boom(*args, **kwargs):
        raise OSError("VNC socket is gone")

    monkeypatch.setattr("labcloud.web.app.bridge", boom)
    machine_id = console_machine(conn, normal_user, echo_port)
    login(client, "alice")
    token = mint(conn, machine_id, normal_user)
    assert_close(client, machine_id, ["binary", token_protocol(token)], 1011)


def test_oserror_after_client_disconnect_sends_no_close(
    settings, conn, normal_user, echo_port, monkeypatch
):
    """The bridge can fail after the peer left; a second close frame is invalid."""
    machine_id = console_machine(conn, normal_user, echo_port)
    token = mint(conn, machine_id, normal_user)

    async def bridge_then_disconnect(websocket, host, port):
        await websocket.receive()
        raise OSError("VNC socket is gone")

    monkeypatch.setattr("labcloud.web.app.bridge", bridge_then_disconnect)
    session = encode_session(settings.session_secret, normal_user, "csrf")
    scope = {
        "type": "websocket",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "scheme": "ws",
        "path": ws_url(machine_id),
        "raw_path": ws_url(machine_id).encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"cookie", f"labcloud_session={session}".encode()),
            (b"sec-websocket-protocol", token_protocol(token).encode()),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
        "subprotocols": ["binary", token_protocol(token)],
        "state": {},
    }
    messages = [
        {"type": "websocket.connect"},
        {"type": "websocket.disconnect", "code": 1000},
    ]
    sent = []

    async def receive():
        if messages:
            return messages.pop(0)
        return {"type": "websocket.disconnect", "code": 1000}

    async def send(message):
        sent.append(message)

    asyncio.run(create_app(settings)(scope, receive, send))

    assert sent[0]["type"] == "websocket.accept"
    assert [m for m in sent if m["type"] == "websocket.close"] == []


def test_client_disconnect_gets_no_extra_close(settings, conn, normal_user, echo_port):
    """TestClient tolerates a close after disconnect; uvicorn raises, so drive ASGI."""
    machine_id = console_machine(conn, normal_user, echo_port)
    token = mint(conn, machine_id, normal_user)
    session = encode_session(settings.session_secret, normal_user, "csrf")
    scope = {
        "type": "websocket",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "scheme": "ws",
        "path": ws_url(machine_id),
        "raw_path": ws_url(machine_id).encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"cookie", f"labcloud_session={session}".encode()),
            (b"sec-websocket-protocol", token_protocol(token).encode()),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
        "subprotocols": ["binary", token_protocol(token)],
        "state": {},
    }
    messages = [
        {"type": "websocket.connect"},
        {"type": "websocket.disconnect", "code": 1000},
    ]
    sent = []

    async def receive():
        if messages:
            return messages.pop(0)
        return {"type": "websocket.disconnect", "code": 1000}

    async def send(message):
        sent.append(message)

    asyncio.run(create_app(settings)(scope, receive, send))

    assert sent[0]["type"] == "websocket.accept"
    assert sent[0]["subprotocol"] == "binary"
    assert [m for m in sent if m["type"] == "websocket.close"] == []

