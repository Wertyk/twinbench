"""Additive JSON/display contract tests at the shared runtime observation boundary."""

import asyncio
import json

from twinbench.bench import Device
from twinbench.board import Board
from twinbench.runtime import RuntimeEvent
from twinbench_core.link import Frame, I2cRequest
from twinbench_core.models import Bh1750, Lcd1602, Sht3x

from .test_i2c_runtime import connection_for, route, settle


def lcd_ports(byte, *, data=False):
    # QNX sample wire: zero register byte, then PCF port; RS=1, E=4, backlight=8.
    mode = 8 | int(data)
    high, low = (byte & 0xF0) | mode, ((byte << 4) & 0xF0) | mode
    return bytes(value for port in (high, high | 4, high, low, low | 4, low) for value in (0, port))


def lcd_message():
    return (
        b"".join(lcd_ports(byte) for byte in (0x33, 0x32, 0x06, 0x0C, 0x28, 0x01, 0x80))
        + b"".join(lcd_ports(byte, data=True) for byte in b"Hello")
        + lcd_ports(0xC0)
        + b"".join(lcd_ports(byte, data=True) for byte in b"TwinBench")
    )


def test_i2c_subclass_displays_and_replies_survive_json_and_late_snapshot():
    async def scenario():
        devices = (Device("climate", Sht3x()), Device("light", Bh1750()), Device("lcd", Lcd1602()))
        board = Board(devices, log=lambda _: None)
        client = board.subscribe()
        initial = json.loads(client.queue.get_nowait())
        assert [d["kind"] for d in initial["devices"]] == ["sht3x", "bh1750", "lcd1602"]
        assert all("pin" not in d["config"] and d["state"] is None for d in initial["devices"])
        connection, logs, _ = connection_for(devices, base=49)
        connection.observe = board.observe
        board.observe(connection, RuntimeEvent("connected"))
        cases = (
            ("climate", I2cRequest(1, 68, 1, 6, b"\x2c\x06")),
            ("light", I2cRequest(1, 35, 1, 2, b"\x10")),
            ("lcd", I2cRequest(1, 39, 1, 0, lcd_message())),
            (None, I2cRequest(2, 68, 1, 6, b"\x2c\x06")),
        )
        for seq, (_name, request) in enumerate(cases, 50):
            frame = Frame(seq, 2**63 + seq, request)
            board.observe(connection, RuntimeEvent("frame", frame=frame))
            route(connection, frame)
            await settle(connection)
        messages = []
        while not client.queue.empty():
            messages.append(json.loads(client.queue.get_nowait()))
        assert [m["cursor"] for m in messages] == sorted({m["cursor"] for m in messages})
        frames = [m for m in messages if m["type"] == "frame"]
        replies = [m for m in messages if m["type"] == "i2c_reply"]
        assert len(frames) == len(replies) == 4
        for request, reply in zip(frames, replies, strict=True):
            assert request["seq"] == reply["seq"] and request["t_ns"] == reply["t_ns"]
            assert reply["session_id"] == 1 and isinstance(reply["t_ns"], str)
        assert frames[0]["payload"]["data"] == "2c06"
        assert replies[-1]["device"] is None and replies[-1]["payload"] == {"status": 1, "data": ""}
        displays = {m["device"]: m for m in messages if m["type"] == "display"}
        assert set(displays) == {"climate", "light", "lcd"}
        assert {"temperature_c", "humidity_pct"} <= displays["climate"].keys()
        assert displays["light"]["illuminance_lux"] == 100
        lcd = displays["lcd"]
        assert lcd["lines"] == ["Hello".ljust(16), "TwinBench".ljust(16)]
        assert lcd["backlight"] is True and lcd["value"] is True
        assert any(f"t_ns={lcd['t_ns']} DISPLAY lcd" in line and "TwinBench" in line for line in logs)
        late = json.loads(board.subscribe().queue.get_nowait())
        for device in late["devices"]:
            display = displays[device["name"]]
            assert device["display"] == {
                k: v for k, v in display.items() if k not in ("type", "device", "cursor", "session_id")
            }
            assert "pin" not in display and isinstance(device["state"]["t_ns"], str)
        assert connection.issue is None

    asyncio.run(scenario())
