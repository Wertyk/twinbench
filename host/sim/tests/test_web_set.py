"""Additive sensor actions use the existing session, FIFO and target clock."""

import asyncio
import json

import pytest
from websockets.asyncio.client import connect

from twinbench.bench import Device
from twinbench.board import Board, SetAction
from twinbench_core.models import Bh1750, Led, Sht3x

from .test_board import http_snapshot, ready, running_board, until
from .test_i2c_integration import DEADLINE_NS, target, verify_sht

DEVICES = (Device("climate", Sht3x()), Device("light", Bh1750()), Device("led", Led(16)))


def setting(**overrides):
    return {
        "type": "action",
        "id": "set-1",
        "session_id": 1,
        "device": "climate",
        "action": "set",
        "field": "temperature_c",
        "value": 22.5,
        **overrides,
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"session_id": None},
        {"session_id": True},
        {"session_id": "1"},
        {"value": True},
        {"value": "22.5"},
        {"value": None},
        {"value": float("inf")},
        {"value": float("nan")},
        {"field": "address"},
        {"extra": 1},
    ],
)
def test_set_schema_rejects_coercion_and_invalid_fields(bench_path, changes):
    async def scenario():
        async with running_board(bench_path) as (_, port), connect(f"ws://127.0.0.1:{port}/ws") as ws:
            await ws.recv()
            await ws.send(json.dumps(setting(**changes)))
            assert json.loads(await ws.recv()) == {
                "type": "error",
                "code": "BAD_ACTION",
                "detail": "Invalid action message.",
            }

    asyncio.run(scenario())


def test_set_requires_session_id(bench_path):
    async def scenario():
        async with running_board(bench_path) as (_, port), connect(f"ws://127.0.0.1:{port}/ws") as ws:
            await ws.recv()
            message = setting()
            del message["session_id"]
            await ws.send(json.dumps(message))
            assert json.loads(await ws.recv())["code"] == "BAD_ACTION"

    asyncio.run(scenario())


def test_set_changes_next_measurement_and_new_session_restores_bench(bench_path, twin_binary):
    async def scenario():
        async with (
            running_board(bench_path, devices=DEVICES) as (board, port),
            connect(f"ws://127.0.0.1:{port}/ws") as ws,
        ):
            await ws.recv()
            async with target(twin_binary, board.link.port) as twin:
                await ready(ws)
                for index, (device, field, value) in enumerate(
                    (
                        ("climate", "temperature_c", 22.5),
                        ("climate", "humidity_pct", 65),
                        ("light", "illuminance_lux", 450),
                    )
                ):
                    await ws.send(json.dumps(setting(id=str(index), device=device, field=field, value=value)))
                    result = await until(ws, lambda m: m["type"] == "action_result")
                    assert result == {
                        "type": "action_result",
                        "id": str(index),
                        "session_id": 1,
                        "code": "OK",
                        "detail": "Sensor setting updated; applies to the next measurement.",
                    }
                    latest = await http_snapshot(port)
                    config = next(d["config"] for d in latest["devices"] if d["name"] == device)
                    assert config[field] == value
                _, reply = await twin.transaction(f"I2C_SENDRECV 1 68 1 {DEADLINE_NS} 6 2c06")
                verify_sht(reply.data, 22.5, 65)
                await twin.transaction(f"I2C_SEND 1 35 1 {DEADLINE_NS} 10")
                _, light = await twin.transaction(f"I2C_RECV 1 35 1 {DEADLINE_NS} 2")
                assert int.from_bytes(light.data, "big") / 1.2 == 450
                assert board.connection.issue is None
                for overrides in (
                    {"value": 131},
                    {"device": "light"},
                    {"device": "led"},
                    {"device": "missing"},
                ):
                    await ws.send(json.dumps(setting(**overrides)))
                    assert (await until(ws, lambda m: m["type"] == "action_result"))["code"] == "ACTION_FAILED"
                assert board.connection.bindings["climate"].device.model.temperature_c == 22.5
            await until(ws, lambda m: m["type"] == "session" and m["session"]["status"] == "disconnected")
            await ws.send(json.dumps(setting()))
            assert (await until(ws, lambda m: m["type"] == "action_result"))["code"] == "NO_TARGET"
            async with target(twin_binary, board.link.port):
                latest = await ready(ws, session_id=2)
                climate = next(d for d in latest["devices"] if d["name"] == "climate")
                assert climate["config"]["temperature_c"] == Sht3x().temperature_c
                await ws.send(json.dumps(setting()))
                assert (await until(ws, lambda m: m["type"] == "action_result"))["code"] == "STALE_SESSION"

    asyncio.run(scenario())


def test_set_uses_configure_and_original_action_deadline(monkeypatch):
    async def scenario():
        board = Board(DEVICES, timeout=0.01)
        called = asyncio.Event()
        cancelled = asyncio.Event()

        class Stalled:
            issue = None

            async def configure(self, name, field, value):
                assert (name, field, value) == ("climate", "temperature_c", 22.5)
                called.set()
                try:
                    await asyncio.get_running_loop().create_future()
                finally:
                    cancelled.set()

        monkeypatch.setattr(board, "connection", Stalled())
        board.session_id, board.status = 1, "ready"
        async with asyncio.timeout(0.5):
            result = await board.action(SetAction.model_validate(setting()))
        assert result["code"] == "ACTION_TIMEOUT"
        assert called.is_set() and cancelled.is_set()

    asyncio.run(scenario())
