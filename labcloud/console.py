"""Bridge one WebSocket to a machine's loopback VNC port."""

from __future__ import annotations

import asyncio

CHUNK_BYTES = 65536


async def bridge(ws, host: str, port: int, *, connect=asyncio.open_connection) -> None:
    """Copy binary frames in both directions until either side stops.

    ``connect`` is injectable so tests stay off a real VNC server.
    """
    reader, writer = await connect(host, port)
    try:
        await _pump(ws, reader, writer)
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass


async def _pump(ws, reader, writer) -> None:
    async def tcp_to_ws() -> None:
        while chunk := await reader.read(CHUNK_BYTES):
            await ws.send_bytes(chunk)

    async def ws_to_tcp() -> None:
        while True:
            message = await ws.receive()
            if message["type"] == "websocket.disconnect":
                return
            data = message.get("bytes")
            if data:
                writer.write(data)
                await writer.drain()

    tasks = [asyncio.create_task(tcp_to_ws()), asyncio.create_task(ws_to_tcp())]
    done: set[asyncio.Task] = set()
    try:
        done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    for task in done:
        task.result()
