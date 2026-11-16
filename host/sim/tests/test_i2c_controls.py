"""Sensor configuration through the real interactive and redirected-stdin CLI."""

import asyncio
import sys
from dataclasses import replace

import pytest
from typer.testing import CliRunner

from twinbench.bench import Device
from twinbench.cli import app
from twinbench_core.link import Frame, I2cRequest
from twinbench_core.models import Bh1750, Bh1750State, Sht3x, Sht3xState
from twinbench_core.session import SessionError

from .conftest import Cli
from .test_i2c_runtime import connection_for
from .test_pwm_integration import hostsim


@pytest.mark.parametrize("mode", ["interactive", "file"])
def test_cli_sets_all_sensor_fields(mode, tmp_path, twin_binary):
    async def scenario():
        path = tmp_path / "sensors.toml"
        path.write_text(
            '[[devices]]\nname="climate"\nkind="sht3x"\nbus=1\naddress=68\n'
            '[[devices]]\nname="light"\nkind="bh1750"\nbus=1\naddress=35\n',
            encoding="utf-8",
        )
        actions = ["set climate temperature_c 22.5", "set climate humidity_pct 65", "set light illuminance_lux 450"]
        commands = tmp_path / "commands.txt"
        commands.write_text("wait target\n" + "\n".join(actions) + "\nquit\n", encoding="utf-8")
        with commands.open("rb") as source:
            async with asyncio.timeout(10):
                process = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-c",
                    "from twinbench.cli import main; main()",
                    "sim",
                    "--bench",
                    str(path),
                    "--port",
                    "0",
                    stdin=source if mode == "file" else asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                cli = Cli(process)
                try:
                    port = await cli.listening()
                    async with hostsim(twin_binary, port):
                        await cli.until("BENCH_READY")
                        for action in actions:
                            if mode == "interactive":
                                process.stdin.write((action + "\n").encode())
                                await process.stdin.drain()
                            line = await cli.until(" CONFIG ")
                            _, name, field, value = action.split()
                            assert f"CONFIG {name} {field}={float(value)}" in line
                            assert int(line.split()[0].split("=")[1]) > 0
                        if mode == "interactive":
                            process.stdin.write(b"quit\n")
                            await process.stdin.drain()
                        await cli.until("OBSERVATION_COMPLETE")
                        await cli.wait(0)
                finally:
                    if process.returncode is None:
                        process.terminate()
                    await process.wait()
                    await cli.errors

    asyncio.run(scenario())


@pytest.mark.parametrize("model", [Sht3x(), Bh1750()])
def test_sensor_configuration_preserves_latched_data_and_bus_mode(model, monkeypatch):
    async def scenario():
        connection, logs, _ = connection_for((Device("sensor", model),))
        binding = connection.bindings["sensor"]
        command = b"\x2c\x06" if isinstance(model, Sht3x) else b"\x10"
        binding.step(Frame(1, 100, I2cRequest(model.bus, model.address, 1, 0, command)), 100)
        state = binding.state
        connection.session = replace(connection.session, target_ns=101)

        async def ready():
            return None

        async def sync():
            return None

        monkeypatch.setattr(connection, "wait_ready", ready)
        monkeypatch.setattr(connection, "synchronize", sync)
        field = "temperature_c" if isinstance(model, Sht3x) else "illuminance_lux"
        value = 20 if isinstance(model, Sht3x) else 450
        await connection.configure("sensor", field, value)
        assert binding.state == replace(state, t_ns=101)
        assert binding.device.model == replace(model, **{field: float(value)})
        assert binding.adapter.accepts(I2cRequest(model.bus, model.address, 1, 2, b""))
        assert logs[-1] == f"t_ns=101 CONFIG sensor {field}={float(value)}"
        if isinstance(state, Sht3xState):
            assert state.pending and binding.state.pending == state.pending
        else:
            assert isinstance(state, Bh1750State) and binding.state.measuring

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "name,field,value",
    [
        ("missing", "temperature_c", 25),
        ("sensor", "bus", 2),
        ("sensor", "address", 20),
        ("sensor", "temperature_c", float("nan")),
        ("sensor", "humidity_pct", 101),
        ("sensor", "temperature_c", True),
    ],
)
def test_invalid_sensor_setting_is_rejected_without_waiting_for_target(name, field, value):
    async def scenario():
        connection, _, _ = connection_for((Device("sensor", Sht3x()),))
        before = connection.bindings["sensor"].state
        with pytest.raises(ValueError) as error:
            await connection.configure(name, field, value)
        assert not isinstance(error.value, SessionError)
        assert connection.bindings["sensor"].state is before and not connection.sent and connection.issue is None

    asyncio.run(scenario())


@pytest.mark.parametrize("command", ["sim", "up"])
def test_i2c_help_lists_devices(command):
    result = CliRunner().invoke(app, [command, "--help"], color=False)
    assert result.exit_code == 0
    assert all(name in result.output for name in ("sht3x", "bh1750", "lcd1602"))
    if command == "sim":
        assert all(field in result.output for field in ("temperature_c", "humidity_pct", "illuminance_lux"))
