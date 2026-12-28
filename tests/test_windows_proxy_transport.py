from __future__ import annotations

import asyncio
import json
import logging
import socket
import sys
from collections import defaultdict
from pathlib import Path

import pytest
from telethon.network.connection import ConnectionTcpFull

from tg_scout.config import load_config


@pytest.mark.skipif(sys.platform != "win32", reason="Exercises Windows Proactor proxy routing")
def test_configured_proxy_receives_connect_on_windows(tmp_path: Path) -> None:
    async def run() -> None:
        requests: list[bytes] = []

        async def proxy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                requests.append(await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2))
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
                await reader.read()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(proxy, "127.0.0.1", 0)
        with socket.socket() as destination:
            destination.bind(("127.0.0.1", 0))
            target_port = destination.getsockname()[1]
            config_path = tmp_path / "config.json"
            config_path.write_text(json.dumps({
                "api_id": 123,
                "api_hash": "synthetic",
                "proxy_config": {
                    "protocol": "http",
                    "host": "127.0.0.1",
                    "port": server.sockets[0].getsockname()[1],
                },
            }), encoding="utf-8")
            connection = ConnectionTcpFull(
                "127.0.0.1", target_port, 5,
                loggers=defaultdict(lambda: logging.getLogger(__name__)),
                proxy=load_config(config_path).proxy,
            )
            try:
                await asyncio.wait_for(connection.connect(timeout=2), 3)
                assert requests[0].startswith(
                    f"CONNECT 127.0.0.1:{target_port} HTTP/1.1\r\n".encode()
                )
            finally:
                await connection.disconnect()
                server.close()
                await server.wait_closed()

    asyncio.run(run())
