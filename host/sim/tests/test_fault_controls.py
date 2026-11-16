"""CLI and WebSocket fault commands use the same live runtime and deadlines."""

import asyncio
import json

import pytest
from websockets.asyncio.client import connect

from twinbench.bench import Device
from twinbench.board import Board, FaultAction
from twinbench.runtime import LinkServer
from twinbench_core.link import GpioIn, I2cResponse
from twinbench_core.models import Button, Sht3x

from .test_board import ready, running_board, until
from .test_i2c_integration import DEADLINE_NS, target


def action(**changes):
    return {
        "type": "action",
        "id": "f",
        "session_id": 1,
        "device": "sensor",
        "action": "fault",
        "scope": "model",
        "kind": "silence",
        "seed": 42,
        "parameters": {},
        **changes,
    }


def test_websocket_fault_set_clear_events_validation_and_reconnect(twin_binary, bench_path):
    async def scenario():
        async with (
            running_board(bench_path, devices=(Device("sensor", Sht3x()),)) as (board, port),
            connect(f"ws://127.0.0.1:{port}/ws") as ws,
        ):
            async with target(twin_binary, board.link.port) as twin:
                await ready(ws)
                invalid = (
                    {"device": "missing"},
                    {"kind": "invalid"},
                    {"parameters": {"extra": 1}},
                    {"kind": "stretch", "parameters": {"delay_ns": -1}},
                    {"kind": "stuck", "parameters": {"field": "temperature_c", "value": 200}},
                )
                for changes in invalid:
                    await ws.send(json.dumps(action(**changes)))
                    result = await until(ws, lambda m: m["type"] == "action_result")
                    assert result["code"] == "ACTION_FAILED"
                    assert board.connection.issue is None
                for changes in ({"seed": True}, {"seed": -1}, {"seed": 2**64}, {"parameters": []}):
                    await ws.send(json.dumps(action(**changes)))
                    assert (await until(ws, lambda m: m["type"] == "error"))["code"] == "BAD_ACTION"

                await ws.send(json.dumps(action(kind="stretch", parameters={"delay_ns": 1000000})))
                fault = await until(ws, lambda m: m["type"] == "fault")
                result = await until(ws, lambda m: m["type"] == "action_result")
                assert result["code"] == "OK"
                assert fault["device"] == "sensor" and fault["scope"] == "model"
                assert fault["kind"] == "stretch" and fault["seed"] == "42"
                assert fault["parameters"] == {"delay_ns": "1000000"}
                assert fault["lower_ns"] == fault["upper_ns"] == fault["t_ns"]
                _, reply = await twin.transaction(f"I2C_SENDRECV 1 68 1 {DEADLINE_NS} 6 2c06")
                assert reply.status == 0
                await ws.send(json.dumps(action(kind="clear")))
                await until(ws, lambda m: m["type"] == "action_result" and m["code"] == "OK")

                await ws.send(json.dumps(action(scope="i2c", kind="disconnect")))
                fault = await until(ws, lambda m: m["type"] == "fault")
                assert fault["resource"] == 1 and fault["address"] == 68
                assert int(fault["lower_ns"]) <= int(fault["upper_ns"])
                await until(ws, lambda m: m["type"] == "action_result" and m["code"] == "OK")
                _, reply = await twin.transaction(f"I2C_SENDRECV 1 68 1 {DEADLINE_NS} 6 2c06")
                assert reply == I2cResponse(1, b"")
            await board.connection.closed.wait()
            async with target(twin_binary, board.link.port) as twin:
                reset = await until(ws, lambda m: m["type"] == "fault_reset" and m["session_id"] == 2)
                assert reset["target"] == reset["model"] == "cleared"
                await ready(ws, 2)
                await ws.send(json.dumps(action()))
                assert (await until(ws, lambda m: m["type"] == "action_result"))["code"] == "STALE_SESSION"
                _, reply = await twin.transaction(f"I2C_SENDRECV 1 68 1 {DEADLINE_NS} 6 2c06")
                assert reply.status == 0

    asyncio.run(scenario())


def test_fault_action_has_a_deadline(monkeypatch):
    async def scenario():
        called, cancelled = asyncio.Event(), asyncio.Event()
        board = Board((), timeout=0.01, log=lambda _: None)

        class Stalled:
            issue = None

            async def fault(self, *args):
                called.set()
                try:
                    await asyncio.get_running_loop().create_future()
                finally:
                    cancelled.set()

        monkeypatch.setattr(board, "connection", Stalled())
        board.session_id, board.status = 1, "ready"
        result = await board.action(FaultAction.model_validate(action()))
        assert result["code"] == "ACTION_TIMEOUT" and called.is_set() and cancelled.is_set()

    asyncio.run(scenario())


def test_cli_gpio_fault_and_bounce_set_clear(twin_binary, cli_process):
    async def scenario():
        async with cli_process() as cli:
            port = await cli.listening()
            async with target(twin_binary, port) as twin:
                await cli.until("BENCH_READY")
                for command, expected in (
                    ("fault missing model silence 1", "ERROR Unknown device"),
                    ("fault button model bounce 42 offsets_ns=[1]", "ERROR fault:"),
                    ("fault button gpio stuck_high 42", "kind=stuck_high"),
                    ("fault button gpio clear 42", "kind=clear"),
                    ("fault button model bounce 42 offsets_ns=[1000000,2000000]", "kind=bounce"),
                    ("fault button model clear 42", "kind=clear"),
                ):
                    cli.process.stdin.write((command + "\n").encode())
                    await cli.process.stdin.drain()
                    await cli.until(expected)
                    if "stuck_high" in command:
                        assert await twin.command("READ 20") == 1
                    if "gpio clear" in command:
                        assert await twin.command("READ 20") == 0
                cli.process.stdin.write(b"quit\n")
                await cli.process.stdin.drain()
                await cli.wait(0)

    asyncio.run(scenario())


@pytest.mark.parametrize("clear", [False, True])
def test_button_bounce_wrapper_uses_core_offsets_and_clear(twin_binary, clear):
    async def scenario():
        async with (
            asyncio.timeout(5),
            LinkServer((Device("button", Button()),), port=0, log=lambda _: None) as server,
            target(twin_binary, server.port),
        ):
            connection = await server.next_connection()
            await connection.wait_ready()
            await connection.fault("button", "model", "bounce", 42, {"offsets_ns": [1000000, 2000000]})
            if clear:
                await connection.fault("button", "model", "clear", 42)
            await connection.action("button", "press")
            count = 1 if clear else 3
            await connection.wait_for(lambda c: len([f for f in c.sent if isinstance(f.payload, GpioIn)]) == count)
            assert [f.payload.level for f in connection.sent if isinstance(f.payload, GpioIn)] == (
                [0] if clear else [0, 2, 0]
            )

    asyncio.run(scenario())
