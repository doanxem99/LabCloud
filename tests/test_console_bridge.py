"""WebSocket to VNC bridge: the frame pump and the handshake route."""

import asyncio
import re
import socketserver
import threading
import time

import pytest
from starlette.websockets import WebSocketDisconnect

from conftest import login, make_machine
from labcloud import repo
from labcloud.console import bridge
from labcloud.repo import set_machine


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


def console_token(client, machine_id):
    page = client.get(f"/machines/{machine_id}/console").text
    match = re.search(r'console/ws\?token=([^"]+)', page)
    assert match is not None, "console page has no websocket token"
    return match.group(1)


def assert_close(client, url, code):
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(url):
            pass
    assert exc.value.code == code


def test_bad_token_closes_4401(client, conn, seeded_user, running_machine):
    login(client, "admin")
    assert_close(
        client, f"/machines/{running_machine}/console/ws?token=bad", 4401
    )


def test_reused_token_closes_4401(client, conn, normal_user, echo_port):
    machine_id = console_machine(conn, normal_user, echo_port)
    login(client, "alice")
    token = console_token(client, machine_id)
    url = f"/machines/{machine_id}/console/ws?token={token}"
    with client.websocket_connect(url) as ws:
        ws.send_bytes(b"hi")
        assert ws.receive_bytes() == b"hi"
    assert_close(client, url, 4401)


def test_missing_machine_closes_4404(client, conn, seeded_user):
    login(client, "admin")
    assert_close(client, "/machines/99999/console/ws?token=bad", 4404)


def test_not_running_closes_4409(client, conn, seeded_user, stopped_machine):
    token = repo.create_console_token(
        conn, machine_id=stopped_machine, user_id=seeded_user, now=int(time.time())
    )
    login(client, "admin")
    assert_close(
        client, f"/machines/{stopped_machine}/console/ws?token={token}", 4409
    )


def test_other_users_token_closes_4401(
    client, conn, normal_user, seeded_user, running_machine
):
    token = repo.create_console_token(
        conn, machine_id=running_machine, user_id=seeded_user, now=int(time.time())
    )
    login(client, "alice")
    assert_close(
        client, f"/machines/{running_machine}/console/ws?token={token}", 4401
    )


def test_owner_relays_binary_frames(client, conn, normal_user, echo_port):
    machine_id = console_machine(conn, normal_user, echo_port)
    login(client, "alice")
    token = console_token(client, machine_id)
    with client.websocket_connect(
        f"/machines/{machine_id}/console/ws?token={token}", subprotocols=["binary"]
    ) as ws:
        assert ws.accepted_subprotocol == "binary"
        ws.send_bytes(b"hello vnc")
        assert ws.receive_bytes() == b"hello vnc"


def test_admin_relays_frames_for_another_owner(
    client, conn, normal_user, seeded_user, echo_port
):
    machine_id = console_machine(conn, normal_user, echo_port)
    login(client, "admin")
    token = console_token(client, machine_id)
    with client.websocket_connect(
        f"/machines/{machine_id}/console/ws?token={token}", subprotocols=["binary"]
    ) as ws:
        ws.send_bytes(b"pixels")
        assert ws.receive_bytes() == b"pixels"
