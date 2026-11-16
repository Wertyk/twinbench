"""HC-SR04 TOML, sim commands, WebSocket actions and up HTTP snapshots."""

import asyncio
import json
import re
import sys
from contextlib import asynccontextmanager

import pytest
from websockets.asyncio.client import connect

from twinbench.bench import load_bench
from twinbench.run_targets import ROOT, TwinTarget, stop_local

from .conftest import Cli
from .test_board import http_snapshot, ready, running_board, until
from .test_hcsr04_runtime import DEVICES, measurement
from .test_web_page import get

BENCH = ROOT / "scenarios/hcsr04.toml"


@pytest.mark.parametrize(
    "row",
    [
        "trigger=13\necho=13",
        "trigger=28\necho=25",
        "trigger=true\necho=25",
        "trigger=13",
        "trigger=13\necho=25.0",
        "pin=13",
        "trigger=13\necho=25\ndistance_mm=19",
        "trigger=13\necho=25\ndistance_mm=4001",
        "trigger=13\necho=25\ndistance_mm=1000.0",
        "trigger=13\necho=25\ndistance_mm=true",
        "trigger=13\necho=25\nunexpected=1",
    ],
)
def test_bench_rejects_invalid_binding_distance_or_unknown_field(tmp_path, row):
    path = tmp_path / "bench.toml"
    path.write_text('[[devices]]\nname="range"\nkind="hcsr04"\n' + row)
    with pytest.raises(ValueError):
        load_bench(path)


@pytest.mark.parametrize("pin", [13, 25])
def test_both_sensor_pins_are_reserved_in_bench(tmp_path, pin):
    path = tmp_path / "bench.toml"
    path.write_text(BENCH.read_text() + f'\n[[devices]]\nname="led"\nkind="led"\npin={pin}\n')
    with pytest.raises(ValueError, match="duplicate device name or pin"):
        load_bench(path)


def distance_action(value, **kwargs):
    return {
        "type": "action",
        "id": "range",
        "session_id": 1,
        "device": "range",
        "action": "set",
        "field": "distance_mm",
        "value": value,
        **kwargs,
    }


def test_websocket_integer_set_changes_real_echo_http_snapshot_and_reconnect():
    async def scenario():
        async with running_board(BENCH, devices=DEVICES) as (board, port), connect(f"ws://127.0.0.1:{port}/ws") as ws:
            await ws.recv()
            target = TwinTarget(lambda _: None, hcsr04=((13, 25),))
            try:
                await target.start(board.link.port)
                snapshot = await ready(ws)
                sensor = snapshot["devices"][0]
                assert sensor["kind"] == "hcsr04" and sensor["config"]["trigger"] == 13
                assert sensor["config"]["echo"] == 25 and sensor["display"]["distance_mm"] == 1000
                assert sensor["display"]["echo_us"] is None
                await ws.send(json.dumps(distance_action(3500)))
                assert (await until(ws, lambda m: m["type"] == "action_result"))["code"] == "OK"
                measured = await measurement(board.connection, target)
                snapshot = await http_snapshot(port)
                display = snapshot["devices"][0]["display"]
                assert snapshot["devices"][0]["config"]["distance_mm"] == 3500
                assert display["distance_mm"] == 3500
                assert display["echo_us"] == measured.echo_us and display["t_ns"] == str(measured.t_ns)
                for value, expected in (
                    (4001, "ACTION_FAILED"),
                    (19, "ACTION_FAILED"),
                    (True, "BAD_ACTION"),
                    (3500.0, "BAD_ACTION"),
                    ("3500", "BAD_ACTION"),
                ):
                    await ws.send(json.dumps(distance_action(value)))
                    message = await until(ws, lambda m: m["type"] in ("action_result", "error"))
                    assert message["code"] == expected
                await ws.send(
                    json.dumps(
                        {
                            "type": "action",
                            "id": "fault",
                            "session_id": 1,
                            "device": "range",
                            "action": "fault",
                            "scope": "model",
                            "kind": "noise",
                            "seed": 0,
                        }
                    )
                )
                message = await until(ws, lambda m: m["type"] == "action_result")
                assert message["code"] == "ACTION_FAILED" and "not modeled" in message["detail"]
                assert board.connection.issue is None
                for path in ("/", "/board.js", "/devices.js", "/board.css"):
                    headers, body = await get(port, path)
                    assert headers.startswith(b"HTTP/1.1 200") and body
            finally:
                await target.close()
            await until(ws, lambda m: m["type"] == "session" and m["session"]["status"] == "disconnected")
            target = TwinTarget(lambda _: None, hcsr04=((13, 25),))
            try:
                await target.start(board.link.port)
                snapshot = await ready(ws, session_id=2)
                assert snapshot["devices"][0]["display"]["distance_mm"] == 1000
                assert snapshot["devices"][0]["display"]["echo_us"] is None
            finally:
                await target.close()

    asyncio.run(scenario())


def test_websocket_legacy_target_rejects_phys_without_breaking_session(fake_handshake):
    async def scenario():
        async with running_board(BENCH, devices=DEVICES) as (board, port), connect(f"ws://127.0.0.1:{port}/ws") as ws:
            await ws.recv()
            reader, writer = await asyncio.open_connection("127.0.0.1", board.link.port)
            try:
                await fake_handshake(reader, writer)
                await ready(ws)
                await ws.send(json.dumps(distance_action(3500)))
                message = await until(ws, lambda m: m["type"] == "action_result")
                assert message["code"] == "ACTION_FAILED" and "PHYS_NOT_NEGOTIATED" in message["detail"]
                assert board.connection.issue is None and board.status == "ready"
                assert not board.connection.closed.is_set()
                assert (await http_snapshot(port))["session"]["ready"]
            finally:
                writer.close()
                await writer.wait_closed()

    asyncio.run(scenario())


@asynccontextmanager
async def sensor_cli(command):
    async with asyncio.timeout(7):
        args = [
            sys.executable,
            "-c",
            "from twinbench.cli import main; main()",
            command,
            "--bench",
            str(BENCH),
            "--port",
            "0",
        ]
        if command == "up":
            args += ["--http-port", "0"]
        process = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        client = Cli(process)
        try:
            yield client
        finally:
            await stop_local(process)
            assert b"Traceback" not in await client.errors


def test_sim_integer_set_reaches_target_and_bad_commands_keep_session_alive():
    async def scenario():
        async with sensor_cli("sim") as client:
            port = await client.listening()
            target = TwinTarget(lambda _: None, hcsr04=((13, 25),))
            try:
                await target.start(port)
                await client.until("BENCH_READY")
                for value, expected in (
                    ("4001", "ERROR hcsr04"),
                    ("20.0", "ERROR invalid literal"),
                    ("3500", "CONFIG range distance_mm=3500"),
                ):
                    client.process.stdin.write(f"set range distance_mm {value}\n".encode())
                    await client.process.stdin.drain()
                    await client.until(expected)
                await target.command("SELECT 13 1")
                await target.command("SELECT 25 0")
                await target.command("WRITE 13 1")
                await target.command("NOW")
                await target.command("WRITE 13 0")
                line = await client.until("DISPLAY range value=1")
                assert "distance_mm=3500" in line
                fronts = [
                    int(re.search(r"t_ns=(\d+)", item)[1])
                    for item in client.logs
                    if "RX NOTICE" in item and "pin=25" in item
                ]
                assert len(fronts) == 2
                width = float(re.search(r"echo_us=([\d.]+)", line)[1])
                assert width == (fronts[1] - fronts[0]) / 1000
                assert abs(width - (3500 * 2_000_000 + 171) // 343 / 1000) <= 5000
                client.process.stdin.write(b"quit\n")
                await client.process.stdin.drain()
                await client.wait(0)
            finally:
                await target.close()

    asyncio.run(scenario())


def test_actual_up_serves_static_and_snapshot_with_live_hcsr04():
    async def scenario():
        async with sensor_cli("up") as client:
            link = await client.until("Link listening on")
            http = await client.until("HTTP listening on")
            port = int(re.search(r"127\.0\.0\.1:(\d+)", link)[1])
            http_port = int(re.search(r"127\.0\.0\.1:(\d+)", http)[1])
            target = TwinTarget(lambda _: None, hcsr04=((13, 25),))
            try:
                async with connect(f"ws://127.0.0.1:{http_port}/ws") as ws:
                    await ws.recv()
                    await target.start(port)
                    snapshot = await ready(ws)
                    assert snapshot["devices"][0]["kind"] == "hcsr04"
                    assert snapshot["devices"][0]["display"]["distance_mm"] == 1000
                    assert (await http_snapshot(http_port))["devices"][0] == snapshot["devices"][0]
                    headers, body = await get(http_port, "/")
                    assert headers.startswith(b"HTTP/1.1 200") and b"TwinBench" in body
                    headers, body = await get(http_port, "/devices.js")
                    assert headers.startswith(b"HTTP/1.1 200") and body
            finally:
                await target.close()

    asyncio.run(scenario())
