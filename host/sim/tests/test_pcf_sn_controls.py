"""Real FIFO, CLI, WebSocket and HTTP paths for the new I2C devices."""

import asyncio
import json
import re
import sys
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest
from websockets.asyncio.client import connect

from twinbench.bench import Device, load_bench
from twinbench.run_targets import ROOT, stop_local
from twinbench_core.link import Frame, I2cRequest
from twinbench_core.models import Pcf8591

from .conftest import Cli
from .test_board import http_snapshot, ready, running_board, until
from .test_configuration_fifo import Writer, connection_for, route, settle
from .test_i2c_integration import target
from .test_web_page import get


def bench(tmp_path):
    path = tmp_path / "devices.toml"
    path.write_text((ROOT / "scenarios/pcf8591.toml").read_text() + (ROOT / "scenarios/sn3218a.toml").read_text())
    return path


@pytest.mark.parametrize(
    "kind,address,extra,path",
    [
        ("pcf8591", 71, "", "address"),
        ("sn3218a", 85, "", "address"),
        ("pcf8591", 72, "ain0=256", "ain0"),
        ("pcf8591", 72, "ain1=1.0", "ain1"),
        ("pcf8591", 72, "ain2=true", "ain2"),
        ("pcf8591", 72, "ain3=-1", "ain3"),
        ("sn3218a", 84, "ain0=1", "ain0"),
        ("pcf8591", 72, "extra=1", "extra"),
    ],
)
def test_bench_errors_name_field(tmp_path, kind, address, extra, path):
    source = tmp_path / "bad.toml"
    source.write_text(f'[[devices]]\nname="device"\nkind="{kind}"\nbus=1\naddress={address}\n' + extra)
    with pytest.raises(ValueError) as error:
        load_bench(source)
    assert str(error.value).startswith(f"devices[0].{path}:")


def test_configuration_merges_independent_channels_in_device_fifo(monkeypatch):
    async def scenario():
        initial = Pcf8591(ain0=17, ain1=63)
        writer = Writer()
        connection, _logs, _ = connection_for((Device("adc", initial),), writer=writer)
        binding = connection.bindings["adc"]
        blocked = asyncio.Event()
        release = asyncio.Event()
        queued = asyncio.Queue()

        async def drain():
            blocked.set()
            await release.wait()

        async def no_wait():
            return None

        original_step = connection._step

        def step(*args, **kwargs):
            job = original_step(*args, **kwargs)
            queued.put_nowait(job)
            return job

        monkeypatch.setattr(writer, "drain", drain)
        monkeypatch.setattr(connection, "wait_ready", no_wait)
        monkeypatch.setattr(connection, "synchronize", no_wait)
        async with asyncio.timeout(3):
            try:
                route(connection, Frame(1, 100, I2cRequest(1, 72, 1, 1, b"\x40")))
                await blocked.wait()
                connection.session = replace(connection.session, target_ns=101)
                monkeypatch.setattr(connection, "_step", step)
                first = asyncio.create_task(connection.configure("adc", "ain0", 222))
                await queued.get()
                second = asyncio.create_task(connection.configure("adc", "ain1", 88))
                await queued.get()
                assert binding.device.model == initial
            finally:
                release.set()
            await asyncio.gather(first, second)
            await settle(connection)
        assert binding.device.model == replace(initial, ain0=222, ain1=88)
        assert binding.state.previous == 17 and connection.issue is None

    asyncio.run(scenario())


def test_websocket_set_model_faults_target_faults_and_http(twin_binary, tmp_path):
    async def scenario():
        async with running_board(bench(tmp_path)) as (board, port), connect(f"ws://127.0.0.1:{port}/ws") as ws:
            await ws.recv()
            async with target(twin_binary, board.link.port) as twin:
                await ready(ws)
                for field, value in [("ain0", 222), ("ain1", 88), ("ain2", 144), ("ain3", 233)]:
                    await ws.send(
                        json.dumps(
                            dict(
                                type="action",
                                id="set",
                                session_id=1,
                                device="adc",
                                action="set",
                                field=field,
                                value=value,
                            )
                        )
                    )
                    assert (await until(ws, lambda m: m["type"] == "action_result"))["code"] == "OK"
                _, response = await twin.transaction("I2C_SENDRECV 1 72 1 1000000000 5 44")
                assert response.data == bytes([128, 222, 88, 144, 233])
                for command in ["0001", "133f3f3f", "01ff0000", "1600"]:
                    _, response = await twin.transaction("I2C_SEND 1 84 1 1000000000 " + command)
                    assert response.status == 0
                for device in ["adc", "rgb"]:
                    await ws.send(
                        json.dumps(
                            dict(
                                type="action",
                                id="fault",
                                session_id=1,
                                device=device,
                                action="fault",
                                scope="model",
                                kind="noise",
                                seed=0,
                            )
                        )
                    )
                    message = await until(ws, lambda m: m["type"] == "action_result")
                    assert message["code"] == "ACTION_FAILED" and "not modeled" in message["detail"]
                for value, code in [(256, "ACTION_FAILED"), (1.0, "BAD_ACTION"), (True, "BAD_ACTION")]:
                    await ws.send(
                        json.dumps(
                            dict(
                                type="action",
                                id="bad",
                                session_id=1,
                                device="adc",
                                action="set",
                                field="ain0",
                                value=value,
                            )
                        )
                    )
                    message = await until(ws, lambda m: m["type"] in ("action_result", "error"))
                    assert message["code"] == code
                snapshot = await http_snapshot(port)
                adc, rgb = snapshot["devices"]
                assert adc["kind"] == "pcf8591" and adc["config"]["ain0"] == 222 and adc["display"]["adc"] == 233
                assert rgb["kind"] == "sn3218a" and rgb["display"]["channels"] == [255, 0, 0] + [0] * 15
                assert int(adc["display"]["t_ns"]) > 0 and not rgb["display"]["shutdown"]
                for path in ["/", "/board.js", "/devices.js", "/board.css"]:
                    headers, body = await get(port, path)
                    assert headers.startswith(b"HTTP/1.1 200") and body
                for device, address in [("adc", 72), ("rgb", 84)]:
                    for fault in ["nak", "clear", "disconnect", "clear"]:
                        await ws.send(
                            json.dumps(
                                dict(
                                    type="action",
                                    id="target",
                                    session_id=1,
                                    device=device,
                                    action="fault",
                                    scope="i2c",
                                    kind=fault,
                                    seed=0,
                                )
                            )
                        )
                        assert (await until(ws, lambda m: m["type"] == "action_result"))["code"] == "OK"
                        command = (
                            "I2C_SENDRECV 1 72 1 1000000000 1 40"
                            if address == 72
                            else "I2C_SEND 1 84 1 1000000000 1600"
                        )
                        _, response = await twin.transaction(command)
                        assert response.status == (0 if fault == "clear" else 1)
                assert board.connection.issue is None

    asyncio.run(scenario())


@asynccontextmanager
async def process_cli(command, path):
    async with asyncio.timeout(10):
        args = [
            sys.executable,
            "-c",
            "from twinbench.cli import main; main()",
            command,
            "--bench",
            str(path),
            "--port",
            "0",
        ]
        if command == "up":
            args += ["--http-port", "0"]
        process = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        client = Cli(process)
        try:
            yield client
        finally:
            await stop_local(process)
            assert b"Traceback" not in await client.errors


def test_sim_set_reads_host_value_and_rejects_fractional_channel(twin_binary, tmp_path):
    async def scenario():
        async with process_cli("sim", bench(tmp_path)) as client:
            port = await client.listening()
            async with target(twin_binary, port) as twin:
                await client.until("BENCH_READY")
                for value, expected in [
                    ("1.0", "ERROR invalid literal"),
                    ("256", "ERROR pcf8591"),
                    ("222", "CONFIG adc ain0=222"),
                ]:
                    client.process.stdin.write(f"set adc ain0 {value}\n".encode())
                    await client.process.stdin.drain()
                    await client.until(expected)
                _, response = await twin.transaction("I2C_SENDRECV 1 72 1 1000000000 2 40")
                assert response.data == bytes([128, 222])
                client.process.stdin.write(b"quit\n")
                await client.process.stdin.drain()
                await client.wait(0)

    asyncio.run(scenario())


def test_actual_up_serves_new_devices_over_http(twin_binary, tmp_path):
    async def scenario():
        async with process_cli("up", bench(tmp_path)) as client:
            link = await client.until("Link listening on")
            http = await client.until("HTTP listening on")
            port = int(re.search(r"127\.0\.0\.1:(\d+)", link)[1])
            http_port = int(re.search(r"127\.0\.0\.1:(\d+)", http)[1])
            async with connect(f"ws://127.0.0.1:{http_port}/ws") as ws:
                await ws.recv()
                async with target(twin_binary, port) as twin:
                    await ready(ws)
                    await twin.transaction("I2C_SENDRECV 1 72 1 1000000000 2 40")
                    await twin.transaction("I2C_SEND 1 84 1 1000000000 0001")
                    snapshot = await http_snapshot(http_port)
                    assert [d["kind"] for d in snapshot["devices"]] == ["pcf8591", "sn3218a"]
                    assert snapshot["devices"][0]["display"]["adc"] == 17
                    headers, body = await get(http_port, "/")
                    assert headers.startswith(b"HTTP/1.1 200") and b"TwinBench" in body

    asyncio.run(scenario())
