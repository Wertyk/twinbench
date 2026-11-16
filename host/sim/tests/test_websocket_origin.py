"""Reject cross-origin browser control before accepting or capturing a snapshot."""

import asyncio
import json
import re
import sys
from unittest.mock import Mock

import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from twinbench.board import Board, create_app

from .test_board import running_board


async def exchange(origins, *, server=("127.0.0.1", 8123), scheme="ws", host_header="127.0.0.1:8123"):
    board = Board((), log=lambda _: None)
    snapshot = Mock(wraps=board.snapshot)
    board.snapshot = snapshot
    incoming = asyncio.Queue()
    incoming.put_nowait({"type": "websocket.connect"})
    sent = []

    async def send(message):
        sent.append(message)
        if message["type"] == "websocket.send":
            incoming.put_nowait({"type": "websocket.disconnect", "code": 1000})

    scope = {
        "type": "websocket",
        "asgi": {"version": "3.0"},
        "path": "/ws",
        "root_path": "",
        "query_string": b"",
        "scheme": scheme,
        "server": server,
        "client": ("127.0.0.1", 54321),
        "headers": [(b"host", host_header.encode())] + [(b"origin", value.encode()) for value in origins],
        "subprotocols": [],
    }
    async with asyncio.timeout(2):
        await create_app(board, manage_link=False)(scope, incoming.get, send)
    assert not board.clients
    return sent, snapshot.call_count


@pytest.mark.parametrize(
    "origins,host_header",
    [
        (["https://other.invalid"], "127.0.0.1:8123"),
        (["http://other.invalid:8123"], "other.invalid:8123"),
        (["http://127.0.0.1:8124"], "127.0.0.1:8124"),
        (["http://localhost:0"], "localhost:0"),
        (["https://127.0.0.1:8123"], "127.0.0.1:8123"),
        (["http://127.0.0.1:8123.other.invalid"], "127.0.0.1:8123"),
        (["http://127.0.0.1:8123/"], "127.0.0.1:8123"),
        (["null"], "127.0.0.1:8123"),
        ([""], "127.0.0.1:8123"),
        (["http://127.0.0.1:8123", "https://other.invalid"], "127.0.0.1:8123"),
    ],
)
def test_foreign_origin_is_closed_before_accept_and_snapshot(origins, host_header):
    sent, snapshots = asyncio.run(exchange(origins, host_header=host_header))
    assert [message["type"] for message in sent] == ["websocket.close"]
    assert sent[0]["code"] == 1008
    assert snapshots == 0


@pytest.mark.parametrize(
    "origin,server,scheme",
    [
        ("http://127.0.0.1:8123", ("127.0.0.1", 8123), "ws"),
        ("http://localhost:8123", ("127.0.0.1", 8123), "ws"),
        ("http://[::1]:8123", ("::1", 8123), "ws"),
        ("http://localhost:8123", ("::1", 8123), "ws"),
        ("http://192.0.2.1:8123", ("192.0.2.1", 8123), "ws"),
        ("http://127.0.0.1", ("127.0.0.1", 80), "ws"),
        ("https://localhost", ("127.0.0.1", 443), "wss"),
        (None, ("127.0.0.1", 8123), "ws"),
    ],
)
def test_own_or_missing_origin_receives_snapshot(origin, server, scheme):
    sent, snapshots = asyncio.run(exchange([] if origin is None else [origin], server=server, scheme=scheme))
    assert [message["type"] for message in sent] == ["websocket.accept", "websocket.send"]
    assert json.loads(sent[1]["text"])["type"] == "snapshot"
    assert snapshots == 1


@pytest.mark.parametrize("server", [("::1", 8123), ("192.0.2.1", 8123), None])
def test_loopback_origin_requires_a_matching_local_endpoint(server):
    sent, snapshots = asyncio.run(exchange(["http://127.0.0.1:8123"], server=server))
    assert [message["type"] for message in sent] == ["websocket.close"]
    assert snapshots == 0


def test_network_handshake_refuses_foreign_origin_before_snapshot(bench_path, monkeypatch):
    async def scenario():
        async with running_board(bench_path) as (board, port):
            snapshot = Mock(wraps=board.snapshot)
            monkeypatch.setattr(board, "snapshot", snapshot)
            with pytest.raises(InvalidStatus) as refused:
                async with connect(f"ws://127.0.0.1:{port}/ws", origin=f"http://other.invalid:{port}"):
                    pytest.fail("Foreign Origin completed the WebSocket handshake")
            assert refused.value.response.status_code == 403
            assert b"snapshot" not in refused.value.response.body
            snapshot.assert_not_called()
            assert not board.clients
            async with connect(f"ws://127.0.0.1:{port}/ws", origin=f"http://localhost:{port}") as ws:
                assert json.loads(await ws.recv())["type"] == "snapshot"

    asyncio.run(scenario())


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "0.0.0.0"])
def test_up_checks_the_actual_http_port_and_served_loopback_names(bench_path, host):
    async def scenario():
        async with asyncio.timeout(8):
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                "from twinbench.cli import main; main()",
                "up",
                "--bench",
                str(bench_path),
                "--host",
                host,
                "--port",
                "0",
                "--http-port",
                "0",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            errors = asyncio.create_task(process.stderr.read())
            try:
                await process.stdout.readline()
                line = await process.stdout.readline()
                match = re.search(rb"HTTP listening on http://[^:]+:(\d+);", line)
                assert match, line
                port = int(match[1])
                assert port > 0
                for name in ("127.0.0.1", "localhost", host, None):
                    origin = f"http://{name}:{port}" if name else None
                    async with connect(f"ws://127.0.0.1:{port}/ws", origin=origin) as ws:
                        assert json.loads(await ws.recv())["type"] == "snapshot"
                for origin in (f"http://other.invalid:{port}", "http://127.0.0.1:0"):
                    with pytest.raises(InvalidStatus) as refused:
                        async with connect(f"ws://127.0.0.1:{port}/ws", origin=origin):
                            pytest.fail("Foreign Origin completed the WebSocket handshake")
                    assert refused.value.response.status_code == 403
            finally:
                if process.returncode is None:
                    process.terminate()
                async with asyncio.timeout(2):
                    await process.wait()
                stderr = await errors
            assert process.returncode == 0 and not stderr, stderr.decode()
            assert b"SERVER_STOPPED" in await process.stdout.read()

    asyncio.run(scenario())
