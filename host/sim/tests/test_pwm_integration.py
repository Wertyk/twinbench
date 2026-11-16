"""Official PWM command replay through the CLI, tb_core and WebSocket adapters."""

import asyncio
import importlib
import json
import sys
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path

import pytest
from typer.testing import CliRunner
from websockets.asyncio.client import connect

from twinbench.bench import Device
from twinbench.cli import app
from twinbench.runtime import Binding
from twinbench_core.link import PWM_RANGE, GpioOut, Notice, Pwm
from twinbench_core.models import (
    INPUT_APPLIED,
    OUTPUT,
    PWM_MS,
    Button,
    ButtonState,
    Drv8833,
    Drv8833State,
    Led,
    LedState,
    Pir,
    PirState,
    Sg90,
    Sg90State,
)

from .conftest import Cli, Twin
from .test_board import http_snapshot, ready, running_board, until


@pytest.fixture
def pwm_runner(monkeypatch):
    # The on-target runner is a repository tool, not an installed package.
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3]))
    return importlib.import_module("target.tests.ontarget.run_pwm_checks")


@asynccontextmanager
async def hostsim(binary, port):
    process = await asyncio.create_subprocess_exec(
        str(binary),
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    diagnostics = asyncio.create_task(process.stderr.read())
    try:
        yield Twin(process)
    finally:
        if process.returncode is None:
            process.terminate()
        async with asyncio.timeout(3):
            await process.wait()
            stderr = (await diagnostics).decode()
        assert "AddressSanitizer" not in stderr and "runtime error:" not in stderr, stderr


@asynccontextmanager
async def pwm_cli(kind, binary):
    bench = Path(__file__).resolve().parents[3] / "scenarios" / f"{kind}.toml"
    async with asyncio.timeout(15):
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "from twinbench.cli import main; main()",
            "sim",
            "--bench",
            str(bench),
            "--port",
            "0",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        cli = Cli(process)
        try:
            port = await cli.listening()
            async with hostsim(binary, port) as twin:
                await cli.until("BENCH_READY")
                yield cli, twin
                process.stdin.write(b"quit\n")
                await process.stdin.drain()
                await cli.until("OBSERVATION_COMPLETE")
                await cli.wait(0)
        finally:
            if process.returncode is None:
                process.terminate()
            await process.wait()
            await cli.errors


@pytest.mark.parametrize("kind", ["servo", "motor"])
def test_cli_hostsim_complete_official_pwm_samples(kind, twin_binary, pwm_runner):
    servo_commands, motor_commands = pwm_runner.servo_commands, pwm_runner.motor_commands
    sim_row, validate_sample = pwm_runner.sim_row, pwm_runner.validate_sample

    async def scenario():
        async with pwm_cli(kind, twin_binary) as (cli, twin):
            model = Sg90() if kind == "servo" else Drv8833()
            frequency = pwm_runner.sample_pwm(kind).frequency_hz
            if kind == "motor":
                await twin.command(f"SELECT {model.pin} {OUTPUT}")
            await twin.command(f"PWM_SETUP {model.pin} {PWM_RANGE} {frequency} {PWM_MS}")
            setup = sim_row((await cli.until(" RX PWM ")).strip())
            assert setup["fields"] == {
                "pin": model.pin,
                "range": PWM_RANGE,
                "duty": 0,
                "frequency_hz": frequency,
                "mode": PWM_MS,
            }
            await cli.until(f"DISPLAY {kind} ")
            previous = 0

            async def duty(value):
                nonlocal previous
                await twin.command(f"PWM_DUTY {model.pin} {value}")
                frame = sim_row((await cli.until(" RX PWM ")).strip())
                assert frame["fields"] == {**setup["fields"], "duty": value}
                if value != previous:
                    while True:
                        display = sim_row((await cli.until(f"DISPLAY {kind} ")).strip())
                        if display["t_ns"] == frame["t_ns"]:
                            break
                    if kind == "servo":
                        state = Sg90State(pwm=Pwm(model.pin, PWM_RANGE, value, frequency, PWM_MS))
                        assert float(display["fields"]["angle_deg"]) == state.angle_deg
                        assert float(display["fields"]["pulse_us"]) == state.pulse_us
                    else:
                        assert float(display["fields"]["right_speed"]) == value / PWM_RANGE
                        assert float(display["fields"]["left_speed"]) == value / PWM_RANGE
                previous = value

            if kind == "servo":
                for _, value in servo_commands():
                    await duty(value)
            else:
                await duty(motor_commands()[0][0])  # setup_pwm_pin initializes zero before direction setup.
                pins = (*model.right_pins, *model.left_pins)
                for pin in pins:
                    await twin.command(f"SELECT {pin} {OUTPUT}")
                    await twin.command(f"WRITE {pin} 0")

                async def direction(levels):
                    for pin, level in zip(pins, levels, strict=True):
                        await twin.command(f"WRITE {pin} {level}")

                ramp = pwm_runner.motor_ramp_commands()
                _, right, left = next(command for command in ramp if command[0])
                await direction(pwm_runner.motor_levels(right, left, model))
                for value, _, _ in ramp:
                    await duty(value)
                for value, right, left in pwm_runner.motor_tail_commands():
                    await direction(pwm_runner.motor_levels(right, left, model))
                    await duty(value)
        # Exercise the reviewer's live validator on actual CLI output as well.
        records = []
        validate_sample([sim_row(line.strip()) for line in cli.logs], kind, records.append)
        assert "complete" in records[-1]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "model,state,pins",
    [
        (Led(16), LedState, {16}),
        (Button(20), ButtonState, {20}),
        (Pir(21), PirState, {21}),
        (Sg90(), Sg90State, {18}),
        (Drv8833(pin=12, right_pins=(1, 2), left_pins=(3, 4)), Drv8833State, {1, 2, 3, 4, 12}),
    ],
)
def test_model_registration_constructs_fresh_state_and_declares_all_pins(model, state, pins):
    device = Device("device", model)
    first, second = Binding.create(device), Binding.create(device)
    assert type(first.state) is state and first.state == second.state and first.state is not second.state
    assert device.pins == pins
    for pin in range(28):
        for payload in (
            GpioOut(pin, 0, OUTPUT, 0),
            Pwm(pin, PWM_RANGE, 0, 50, PWM_MS),
            Notice(INPUT_APPLIED, pin, 0, 1),
        ):
            assert first.model.accepts(payload) == (pin in pins)


def test_pwm_fans_out_to_every_bound_device(running_twin, pwm_runner):
    async def scenario():
        async with running_twin((Device("one", Sg90()), Device("two", Sg90()))) as (connection, twin):
            await twin.command(f"PWM_SETUP 18 {PWM_RANGE} 50 {PWM_MS}")
            await twin.command(f"PWM_DUTY 18 {pwm_runner.servo_commands()[9][1]}")
            await connection.wait_for(lambda c: all(c.displays.get(n) and c.displays[n].value for n in ("one", "two")))
            assert connection.displays["one"] == connection.displays["two"]
            assert connection.issue is None

    asyncio.run(scenario())


def test_pwm_websocket_numeric_display_and_late_snapshot_contract(bench_path, twin_binary, pwm_runner):
    servo_commands = pwm_runner.servo_commands

    async def scenario():
        servo, motor = Sg90(), Drv8833(pin=12, right_pins=(1, 2), left_pins=(3, 4))
        devices = (Device("servo", servo), Device("motor", motor))
        async with (
            running_board(bench_path, devices=devices) as (board, port),
            connect(f"ws://127.0.0.1:{port}/ws") as ws,
        ):
            initial = json.loads(await ws.recv())
            assert [d["kind"] for d in initial["devices"]] == ["sg90", "drv8833"]
            async with hostsim(twin_binary, board.link.port) as twin:
                await ready(ws)
                await twin.command(
                    f"PWM_SETUP {servo.pin} {PWM_RANGE} {pwm_runner.sample_pwm('servo').frequency_hz} {PWM_MS}"
                )
                await until(ws, lambda m: m["type"] == "display" and m["device"] == "servo")
                await twin.command(f"PWM_DUTY {servo.pin} {servo_commands()[9][1]}")
                messages = []
                message = await until(ws, lambda m: m["type"] == "display" and m["device"] == "servo", messages)
                pwm = next(m for m in messages if m["type"] == "frame" and m["frame_type"] == "PWM")
                assert pwm["payload"]["duty"] == servo_commands()[9][1]
                assert message["t_ns"] == pwm["t_ns"]
                expected = board.connection.displays["servo"]
                assert message == {
                    "type": "display",
                    "device": "servo",
                    "cursor": message["cursor"],
                    "session_id": 1,
                    **asdict(expected),
                    "t_ns": str(expected.t_ns),
                }
                assert {"angle_deg", "pulse_us"} <= message.keys()
                assert isinstance(message["angle_deg"], float) and isinstance(message["pulse_us"], float)

                for pin in (*motor.right_pins, *motor.left_pins):
                    await twin.command(f"SELECT {pin} {OUTPUT}")
                await twin.command(
                    f"PWM_SETUP {motor.pin} {PWM_RANGE} {pwm_runner.sample_pwm('motor').frequency_hz} {PWM_MS}"
                )
                # Exercise GPIO-only direction changes while PWM remains nonzero.
                forward = next(command for command in pwm_runner.motor_ramp_commands() if command[0])
                reverse, stop = pwm_runner.motor_tail_commands()[:2]
                await twin.command(f"PWM_DUTY {motor.pin} {reverse[0]}")
                for _, right, left in (forward, reverse, stop):
                    directions = (right, left)
                    levels = pwm_runner.motor_levels(right, left, motor)
                    for pin, level in zip((*motor.right_pins, *motor.left_pins), levels, strict=True):
                        await twin.command(f"WRITE {pin} {level}")
                    result = await until(
                        ws,
                        lambda m, directions=directions: (
                            m["type"] == "display"
                            and m["device"] == "motor"
                            and (m["right"]["direction"], m["left"]["direction"]) == directions
                        ),
                    )
                    speed = reverse[0] / PWM_RANGE if directions[0] != stop[1] else stop[0] / PWM_RANGE
                    assert result["right"] == {"direction": directions[0], "speed": speed}
                    assert result["left"] == {"direction": directions[1], "speed": speed}
                async with connect(f"ws://127.0.0.1:{port}/ws") as late:
                    snapshot = json.loads(await late.recv())
                    assert snapshot == await http_snapshot(port)
                    assert snapshot["devices"][0]["display"]["angle_deg"] == message["angle_deg"]
                    assert snapshot["devices"][0]["display"]["pulse_us"] == message["pulse_us"]
                    for side in ("right", "left"):
                        assert snapshot["devices"][1]["display"][side] == result[side]
                await twin.command(f"PWM_DUTY {servo.pin} 0")
                unknown = await until(ws, lambda m: m["type"] == "display" and m["device"] == "servo")
                assert unknown["angle_deg"] is None and unknown["pulse_us"] is None and unknown["value"] is False

    asyncio.run(scenario())


@pytest.mark.parametrize("command", ["sim", "up"])
def test_pwm_help_lists_supported_devices(command):
    result = CliRunner().invoke(app, [command, "--help"], color=False)
    assert result.exit_code == 0
    assert "sg90" in result.output and "drv8833" in result.output
