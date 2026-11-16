"""Regression coverage for scenario readiness and private model state in up."""

import asyncio
import json
import re
import sys
import tomllib
from dataclasses import dataclass

import pytest
from websockets.asyncio.client import connect

from twinbench.board import _encode
from twinbench.run_targets import ROOT

from .test_board import http_snapshot, ready, until
from .test_i2c_integration import target
from .test_scenario_run import assert_reaped, bounded, cli
from .test_web_page import get

EXAMPLE = ROOT / "scenarios/custom"


@pytest.mark.parametrize("source", ["run.toml", "qemu.toml"])
def test_only_changed_model_param_fails_with_target_stamp(tmp_path, source):
    text = (EXAMPLE / source).read_text()
    (tmp_path / "light.py").write_text((EXAMPLE / "light.py").read_text())
    if source == "qemu.toml":
        text = re.sub(r"\[program\].*?(?=\[\[devices\]\])", "", text, flags=re.DOTALL)
        text = text.replace('target = "qemu"', 'target = "twin"')
        program = """[[steps]]
name = "Begin measurement"
kind = "twin"
command = "I2C_SEND 1 35 1 1000000000 10"

[[steps]]
name = "Read light"
kind = "twin"
command = "I2C_RECV 1 35 1 1000000000 2"

"""
        text = text.replace("[[steps]]", program + "[[steps]]", 1)
    path = tmp_path / "scenario.toml"
    path.write_text(text)
    passed = cli(path, "--port", 0, "--timeout", 4)
    assert passed.returncode == 0, passed.stdout + passed.stderr
    assert_reaped(passed.stdout)
    changed = re.sub(r"params = \{ illuminance_lux = [0-9.]+ \}", "params = { illuminance_lux = 451.0 }", text, count=1)
    assert changed != text
    before, after = tomllib.loads(text), tomllib.loads(changed)
    assert before["steps"] == after["steps"] and before["checks"] == after["checks"]
    path.write_text(changed)
    failed = cli(path, "--port", 0, "--timeout", 4)
    assert failed.returncode == 1, failed.stdout + failed.stderr
    assert re.search(r"t_ns=\d+ CHECK verdict=FAIL.*reason=", failed.stdout)
    assert "Step has not completed" not in failed.stdout and "Wait deadline expired" not in failed.stdout
    assert_reaped(failed.stdout)


@pytest.mark.parametrize("state", ["frozenset({Datum(7)})", "((Datum(7), (b'\\x00\\xff',)),)", "b'\\x00\\xff'"])
def test_actual_up_keeps_private_immutable_state_and_other_devices_alive(tmp_path, twin_binary, state):
    (tmp_path / "sensor.py").write_text(
        """from dataclasses import dataclass
from typing import ClassVar
from twinbench_core.models import CustomI2c, I2cTransaction, ReadingType
@dataclass(slots=True, frozen=True)
class Datum:
    number: int
@dataclass(slots=True, frozen=True)
class Sensor(CustomI2c):
    initial_state: ClassVar[object] = """
        + state
        + """
    reading_types: ClassVar[tuple[tuple[str, ReadingType], ...]] = (("sample", int),)
    def transact(self, written, read_len, t_ns, state):
        return I2cTransaction(bytes([42]) * read_len, state, {"sample": 42})
"""
    )
    bench = tmp_path / "bench.toml"
    bench.write_text("""[[devices]]
name = "sensor"
kind = "custom"
model = "sensor:Sensor"
bus = 1
address = 35
[[devices]]
name = "led"
kind = "led"
pin = 16
""")

    async def scenario():
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "from twinbench.cli import main; main()",
            "up",
            "--bench",
            str(bench),
            "--port",
            "0",
            "--http-port",
            "0",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        errors = asyncio.create_task(process.stderr.read())
        logs = None
        try:
            link = await process.stdout.readline()
            link_port = int(re.search(rb"127.0.0.1:(\d+)", link)[1])
            http = await process.stdout.readline()
            http_port = int(re.search(rb"http://127.0.0.1:(\d+)", http)[1])
            logs = asyncio.create_task(process.stdout.read())
            async with connect(f"ws://127.0.0.1:{http_port}/ws") as ws:
                await ws.recv()
                async with target(twin_binary, link_port) as twin:
                    await ready(ws)
                    _, reply = await twin.transaction("I2C_RECV 1 35 1 1000000000 1")
                    assert reply.data == b"\x2a"
                    display = await until(ws, lambda m: m["type"] == "display" and m["device"] == "sensor")
                    assert dict(display["readings"]) == {"sample": 42}
                    header, body = await get(http_port, "/api/snapshot")
                    assert header.startswith(b"HTTP/1.1 200")
                    snapshot = json.loads(body)
                    assert snapshot["session"]["ready"] and snapshot["session"]["issue"] is None
                    assert snapshot["devices"][0]["state"]["user"] == "[not exposed: custom model state]"
                    assert snapshot["devices"][0]["config"] == dict(bus=1, address=35)
                    # A late subscriber uses the same safe snapshot as HTTP.
                    async with connect(f"ws://127.0.0.1:{http_port}/ws") as late:
                        assert json.loads(await late.recv())["session"]["ready"]
                    await twin.command("SELECT 16 1")
                    await twin.command("WRITE 16 1")
                    led = await until(ws, lambda m: m["type"] == "display" and m["device"] == "led" and m["value"])
                    assert int(led["t_ns"]) > 0
                    await ws.send(
                        json.dumps(
                            dict(
                                type="action",
                                id="still-live",
                                session_id=1,
                                device="sensor",
                                action="set",
                                field="address",
                                value=36,
                            )
                        )
                    )
                    assert (await until(ws, lambda m: m["type"] == "action_result"))["code"] == "ACTION_FAILED"
                    snapshot = await http_snapshot(http_port)
                    assert snapshot["session"]["ready"] and snapshot["session"]["issue"] is None
            process.terminate()
            assert await process.wait() == 0
            assert not await errors
        finally:
            if process.returncode is None:
                process.terminate()
            await process.wait()
            await errors
            if logs is not None:
                await logs

    bounded(scenario())


def test_wire_marks_unrepresentable_values_at_any_device_boundary():
    @dataclass(slots=True, frozen=True)
    class Datum:
        number: int

    cyclic = []
    cyclic.append(cyclic)
    result = json.loads(
        _encode(dict(values=[object(), frozenset({Datum(7)}), ((b"\x00\xff",),), float("nan"), 10**5000, cyclic]))
    )
    assert "unavailable" in result["values"][0]
    assert result["values"][1] == [{"number": 7}]
    assert result["values"][2] == [["00ff"]]
    for index in (3, 4):
        assert "unavailable" in result["values"][index]
    assert "unavailable" in result["values"][5][0]
