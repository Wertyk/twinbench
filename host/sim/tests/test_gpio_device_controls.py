"""Bench, live CLI, WebSocket and HTTP with all four added GPIO devices."""

import asyncio
import json
import sys

import pytest
from websockets.asyncio.client import connect

from twinbench.bench import load_bench
from twinbench.run_targets import ROOT, stop_local

from .conftest import Cli
from .test_board import http_snapshot, ready, running_board, until
from .test_i2c_integration import target
from .test_scenario_run import bounded
from .test_web_page import get


def bench(tmp_path):
    # Separate GPIOs keep one bench valid across all four adapters.
    path = tmp_path / "gpio.toml"
    path.write_text(
        """[[devices]]
name="relay"
kind="relay"
pin=0
[[devices]]
name="digit"
kind="seven_segment"
a=1
b=2
c=3
d=4
e=5
f=6
g=7
dp=8
[[devices]]
name="rgb"
kind="rgb_led"
red=9
green=10
blue=11
"""
        + (ROOT / "scenarios/rotary-encoder.toml").read_text()
    )
    return path


@pytest.mark.parametrize("source", ["relay", "seven-segment", "rgb-led", "rotary-encoder"])
def test_bench_uses_same_strict_schema(source, tmp_path):
    path = tmp_path / "bench.toml"
    text = (ROOT / f"scenarios/{source}.toml").read_text()
    path.write_text(text)
    devices = load_bench(path)
    assert devices
    path.write_text(text.replace("kind=", "kind=", 1).replace("[[devices]]", "[[devices]]\nwrong=1", 1))
    with pytest.raises(ValueError, match=r"devices\[\d+\]\.wrong:"):
        load_bench(path)


def test_websocket_rotate_button_faults_snapshot_and_page(twin_binary, tmp_path):
    async def scenario():
        async with running_board(bench(tmp_path)) as (board, port), connect(f"ws://127.0.0.1:{port}/ws") as ws:
            await ws.recv()
            async with target(twin_binary, board.link.port) as twin:
                await ready(ws)
                for p in (17, 18, 27):
                    await twin.command(f"PUD {p} 2")
                for direction, steps, position in [("ccw", 2, -2), ("cw", 3, 1)]:
                    await ws.send(
                        json.dumps(
                            dict(
                                type="action",
                                id="turn",
                                session_id=1,
                                device="encoder",
                                action="rotate",
                                steps=steps,
                                direction=direction,
                            )
                        )
                    )
                    assert (await until(ws, lambda m: m["type"] == "action_result"))["code"] == "OK"
                    await until(
                        ws,
                        lambda m, position=position: (
                            m["type"] == "display" and m.get("device") == "encoder" and m.get("position") == position
                        ),
                    )
                for action in ("press", "release"):
                    await ws.send(
                        json.dumps(dict(type="action", id="button", session_id=1, device="encoder", action=action))
                    )
                    assert (await until(ws, lambda m: m["type"] == "action_result"))["code"] == "OK"
                for device in ("relay", "digit", "rgb", "encoder"):
                    await ws.send(
                        json.dumps(
                            dict(
                                type="action",
                                id="fault",
                                session_id=1,
                                device=device,
                                action="fault",
                                scope="model",
                                kind="bounce",
                                seed=0,
                            )
                        )
                    )
                    result = await until(ws, lambda m: m["type"] == "action_result")
                    assert result["code"] == "ACTION_FAILED" and "model faults are not modeled" in result["detail"]
                await ws.send(
                    json.dumps(
                        dict(
                            type="action",
                            id="stuck",
                            session_id=1,
                            device="relay",
                            action="fault",
                            scope="gpio",
                            kind="stuck_high",
                            seed=0,
                        )
                    )
                )
                assert (await until(ws, lambda m: m["type"] == "action_result"))["code"] == "OK"
                snapshot = await http_snapshot(port)
                assert len(snapshot["devices"]) == 4 and snapshot["session"]["ready"]
                assert next(d for d in snapshot["devices"] if d["name"] == "encoder")["display"]["position"] == 1
                response = await get(port, "/")
                assert response[0].startswith(b"HTTP/1.1 200")

    asyncio.run(scenario())


def test_sim_cli_rotate_count_and_direction_reach_model(twin_binary, tmp_path):
    async def scenario():
        path = ROOT / "scenarios/rotary-encoder.toml"
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "from twinbench.cli import main; main()",
            "sim",
            "--bench",
            str(path),
            "--port",
            "0",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        cli = Cli(process)
        try:
            port = await cli.listening()
            async with target(twin_binary, port) as twin:
                await cli.until("BENCH_READY")
                for p in (17, 18, 27):
                    await twin.command(f"PUD {p} 2")
                process.stdin.write(b"rotate encoder 2 ccw\n")
                await process.stdin.drain()
                await cli.until("position=-2 ")
                process.stdin.write(b"rotate encoder 3 cw\n")
                await process.stdin.drain()
                await cli.until("position=1 ")
                process.stdin.write(b"quit\n")
                await process.stdin.drain()
                await process.wait()
        finally:
            await stop_local(process)
            await cli.errors

    bounded(scenario())


def test_sim_three_fast_maximum_rotations_complete_without_target_overflow(twin_binary):
    async def scenario():
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "from twinbench.cli import main; main()",
            "sim",
            "--bench",
            str(ROOT / "scenarios/rotary-encoder.toml"),
            "--port",
            "0",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        cli = Cli(process)
        try:
            port = await cli.listening()
            async with target(twin_binary, port) as twin:
                await cli.until("BENCH_READY")
                for pin in (17, 18, 27):
                    await twin.command(f"PUD {pin} 2")
                process.stdin.write(b"rotate encoder 16 cw\n" * 3)
                await process.stdin.drain()
                while True:
                    line = (await process.stdout.readline()).decode()
                    assert line, f"CLI exited: {process.returncode}"
                    cli.logs.append(line)
                    if "verdict=INCONCLUSIVE" in line:
                        code = await twin.process.wait()
                        pytest.fail(f"Target exited {code} before position +48: {line}")
                    if "position=48 " in line:
                        break
                assert twin.process.returncode is None
                # The same live target still accepts commands after all 192 edges.
                assert await twin.command("READ 17") == 1
                assert twin.process.returncode is None  # No EXIT_IO during the run.
                process.stdin.write(b"quit\n")
                await process.stdin.drain()
                await cli.wait(0)
        finally:
            await stop_local(process)
            await cli.errors

    bounded(scenario(), timeout=20)


def test_real_up_cli_serves_four_new_devices_without_widgets(tmp_path):
    async def scenario():
        import re

        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "from twinbench.cli import main; main()",
            "up",
            "--bench",
            str(bench(tmp_path)),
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
            assert b"Link listening" in await process.stdout.readline()
            line = await process.stdout.readline()
            match = re.search(rb"http://127\.0\.0\.1:(\d+)", line)
            assert match is not None, line
            port = int(match[1])
            snapshot = await http_snapshot(port)
            assert [d["kind"] for d in snapshot["devices"]] == ["relay", "seven_segment", "rgb_led", "rotary_encoder"]
            response = await get(port, "/")
            assert response[0].startswith(b"HTTP/1.1 200")
        finally:
            await stop_local(process)
            assert await errors == b""

    bounded(scenario())


@pytest.mark.parametrize("steps,direction", [(0, "cw"), (True, "cw"), (1.5, "cw"), (17, "cw"), (1, "left")])
def test_websocket_rejects_invalid_rotation_fields(steps, direction):
    from pydantic import ValidationError

    from twinbench.board import CLIENT_ACTION

    with pytest.raises(ValidationError):
        CLIENT_ACTION.validate_python(
            dict(
                type="action",
                id="bad",
                session_id=1,
                device="encoder",
                action="rotate",
                steps=steps,
                direction=direction,
            )
        )


@pytest.mark.parametrize("reverse", [False, True])
def test_bench_conflict_path_in_both_device_orders(tmp_path, reverse):
    row = '[[devices]]\nname="other"\nkind="led"\npin=17\n'
    encoder = (ROOT / "scenarios/rotary-encoder.toml").read_text()
    path = tmp_path / "conflict.toml"
    path.write_text((encoder + row) if reverse else (row + encoder))
    with pytest.raises(ValueError) as error:
        load_bench(path)
    assert str(error.value).startswith("devices[1]." + ("pin:" if reverse else "a:"))


@pytest.mark.parametrize("source", ["relay", "seven-segment", "rgb-led", "rotary-encoder"])
def test_target_faults_accept_all_member_pins_and_reject_foreign_pins(source):
    from twinbench.fault_control import validate_fault

    for device in load_bench(ROOT / f"scenarios/{source}.toml"):
        for pin in device.pins:
            for kind, wire in [("stuck_low", 1), ("stuck_high", 2), ("disconnect", 3), ("clear", 0)]:
                change = validate_fault(device, "gpio", kind, 0, {"pin": pin})
                assert change.payload.resource == pin and change.payload.kind == wire
        foreign = next(pin for pin in range(28) if pin not in device.pins)
        with pytest.raises(ValueError, match="must belong"):
            validate_fault(device, "gpio", "stuck_high", 0, {"pin": foreign})
