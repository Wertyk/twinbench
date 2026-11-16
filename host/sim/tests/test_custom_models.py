"""Custom models through TOML, the live FIFO, commands and the pytest plugin."""

import asyncio
import json
import re
import sys
from dataclasses import replace

import pytest
from websockets.asyncio.client import connect

import twinbench.scenario_run as runner
from twinbench.bench import Device, load_bench
from twinbench.run_targets import ROOT
from twinbench.runtime import LinkServer
from twinbench.signals import ShutdownSignals
from twinbench_core.link import Frame, I2cRequest
from twinbench_core.models import CustomI2c, Led
from twinbench_core.scenario import parse_scenario
from twinbench_core.timeline import Verdict

from .conftest import Cli
from .test_board import http_snapshot, ready, running_board, until
from .test_i2c_integration import target
from .test_i2c_runtime import Writer, connection_for, route, settle
from .test_pytest_plugin import assert_outcome, child_pytest
from .test_scenario_run import assert_reaped, bounded, cli
from .test_web_page import get

EXAMPLE = ROOT / "scenarios/custom"


def example(tmp_path):
    for name in ("light.py", "bench.toml", "run.toml"):
        (tmp_path / name).write_text((EXAMPLE / name).read_text())
    return tmp_path / "bench.toml"


def test_example_is_short_and_local_module_precedes_sys_path_without_scanning(tmp_path, monkeypatch):
    path = example(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    (other / "light.py").write_text("raise AssertionError('sys.path won over bench directory')")
    (tmp_path / "unrelated.py").write_text("raise AssertionError('unrelated module was imported')")
    monkeypatch.syspath_prepend(str(other))
    before = sys.path[:]
    device = load_bench(path)[0]
    assert isinstance(device.model, CustomI2c) and type(device.model).__name__ == "LightSensor"
    assert sys.path == before and len((EXAMPLE / "light.py").read_text().splitlines()) <= 35
    # Loading the same module name from another directory uses its own source.
    second = tmp_path / "second"
    second.mkdir()
    example(second)
    (second / "light.py").write_text((EXAMPLE / "light.py").read_text().replace("= 100.0", "= 200.0"))
    (second / "bench.toml").write_text(
        (second / "bench.toml").read_text().replace("params = { illuminance_lux = 100.0 }", "")
    )
    assert load_bench(second / "bench.toml")[0].model.illuminance_lux == 200.0


def test_fallback_to_sys_path_and_omitted_params(tmp_path, monkeypatch):
    model_dir = tmp_path / "modules"
    model_dir.mkdir()
    (model_dir / "external_light.py").write_text((EXAMPLE / "light.py").read_text())
    monkeypatch.syspath_prepend(str(model_dir))
    bench = tmp_path / "stand.toml"
    bench.write_text(
        (EXAMPLE / "bench.toml")
        .read_text()
        .replace("light:LightSensor", "external_light:LightSensor")
        .replace("params = { illuminance_lux = 100.0 }", "")
    )
    assert load_bench(bench)[0].model.illuminance_lux == 100.0


@pytest.mark.parametrize(
    "old,new,location",
    [
        ('"light:LightSensor"', '"light.LightSensor"', "model"),
        ('"light:LightSensor"', '"missing:Sensor"', "model"),
        ('"light:LightSensor"', '"light:Missing"', "model"),
        ('"light:LightSensor"', '"light:I2cTransaction"', "model"),
        ("{ illuminance_lux = 100.0 }", '{ illuminance_lux = "100" }', "params.illuminance_lux"),
        ("{ illuminance_lux = 100.0 }", "{ illuminance_lux = true }", "params.illuminance_lux"),
        ("{ illuminance_lux = 100.0 }", "{ extra = 1 }", "params.extra"),
        ("{ illuminance_lux = 100.0 }", "{ address = 36 }", "params.address"),
        ("{ illuminance_lux = 100.0 }", "[]", "params"),
        ("address = 35", "address = 128", "address"),
    ],
)
def test_bad_bench_is_rejected_before_start_with_field_path(tmp_path, old, new, location):
    path = example(tmp_path)
    path.write_text(path.read_text().replace(old, new))
    with pytest.raises(ValueError) as error:
        load_bench(path)
    assert str(error.value).startswith(f"devices[0].{location}:")


def test_duplicate_binding_is_rejected_in_both_orders(tmp_path):
    path = example(tmp_path)
    custom = path.read_text()
    builtin = '[[devices]]\nname="other"\nkind="bh1750"\nbus=1\naddress=35\n'
    for text in (custom + builtin, builtin + custom):
        path.write_text(text)
        with pytest.raises(ValueError, match=r"devices\[1\].address: duplicate I2C"):
            load_bench(path)


def test_real_run_pass_and_changed_configuration_fails(tmp_path):
    example(tmp_path)
    path = tmp_path / "run.toml"
    result = cli(path, "--port", 0, "--timeout", 4)
    assert result.returncode == 0, result.stdout + result.stderr
    assert re.search(r"t_ns=\d+ CHECK verdict=PASS", result.stdout)
    assert_reaped(result.stdout)
    path.write_text(
        path.read_text().replace("params = { illuminance_lux = 450.0 }", "params = { illuminance_lux = 451.0 }", 1)
    )
    result = cli(path, "--port", 0, "--timeout", 4)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "CHECK verdict=FAIL" in result.stdout
    assert_reaped(result.stdout)


def test_real_trace_reading_uses_target_request_before_action_confirmation(tmp_path, monkeypatch):
    events = []
    emit = runner.Connection._emit

    def traced(connection, event):
        events.append(event)
        emit(connection, event)

    monkeypatch.setattr(runner.Connection, "_emit", traced)
    result = bounded(
        runner.run_scenario(
            parse_scenario(runner.read_scenario_data(EXAMPLE / "run.toml")),
            port=0,
            timeout=4,
            access=tmp_path / "unused",
            signals=ShutdownSignals(),
            log=lambda _: None,
        )
    )
    assert result.verdict == Verdict.PASS, result
    request = next(
        e.frame
        for e in events
        if e.kind == "frame" and isinstance(e.frame.payload, I2cRequest) and e.frame.payload.read_len == 2
    )
    reading = next(e.display for e in events if e.kind == "display")
    action = next(step for step in result.steps if step.name == "Read light")
    assert request.t_ns == reading.t_ns
    assert action.start_ns <= reading.t_ns <= action.result.t_ns
    print(
        "RECORDED_CUSTOM_POSIX_TRACE", request.seq, request.t_ns, reading.readings, action.start_ns, action.result.t_ns
    )


@pytest.mark.parametrize(
    "body,reason",
    [
        ("raise RuntimeError('calibration failed')", "calibration failed"),
        ("return I2cTransaction(b'broken', state, {})", "exactly"),
        ("return I2cTransaction(None, [], {})", "state must be immutable"),
        ("return I2cTransaction(None, state, {'illuminance_lux': 'wrong'})", "expected float"),
    ],
)
def test_model_errors_are_inconclusive_in_real_run_and_junit(tmp_path, body, reason):
    example(tmp_path)
    path = tmp_path / "light.py"
    text = path.read_text()
    path.write_text(text[: text.index("        if written")] + "        " + body + "\n")
    report = tmp_path / "result.xml"
    result = cli(tmp_path / "run.toml", "--port", 0, "--timeout", 4, "--junit", report)
    assert result.returncode == 2, result.stdout + result.stderr
    assert "MODEL_ERROR" in result.stdout and "LightSensor" in result.stdout and reason in result.stdout
    assert '<error type="INCONCLUSIVE"' in report.read_text()
    assert_reaped(result.stdout)


def test_plugin_accepts_model_instance_and_shared_readings(tmp_path):
    example(tmp_path)
    result, xml = child_pytest(
        tmp_path,
        """
from light import LightSensor
def test_sensor(bench, sample):
    stand = bench(devices=[dict(name="light", kind="custom", model=LightSensor(1, 35))], timeout=4)
    with stand.run(sample.twin()) as run:
        run.twin(name="Measure", command="I2C_SEND 1 35 1 1000000000 10")
        run.set(name="Light changes", device="light", field="illuminance_lux", value=450.0)
        run.twin(name="Read", command="I2C_RECV 1 35 1 1000000000 2")
        run.wait(name="Reading", deadline_ms=1000,
                 condition=dict(kind="i2c",bus=1,address=35,read_len=2,status="ok"))
        run.eventually(name="Measured", after="Read",
                       condition=dict(kind="display",device="light",field="illuminance_lux",op="eq",value=450.0))
    assert run.result.t_ns > 0
""",
    )
    assert_outcome(result, xml, "PASS")


def test_configuration_is_queued_after_transaction_and_binding_is_protected(tmp_path, monkeypatch):
    path = example(tmp_path)

    async def scenario():
        device = load_bench(path)[0]
        writer = Writer()
        connection, _, _ = connection_for((device,), writer=writer)
        blocked, release = asyncio.Event(), asyncio.Event()
        queued = asyncio.Queue()

        async def drain():
            blocked.set()
            await release.wait()

        async def no_wait():
            return None

        original = connection._step

        def step(*args, **kwargs):
            task = original(*args, **kwargs)
            queued.put_nowait(task)
            return task

        monkeypatch.setattr(writer, "drain", drain)
        monkeypatch.setattr(connection, "wait_ready", no_wait)
        monkeypatch.setattr(connection, "synchronize", no_wait)
        async with asyncio.timeout(3):
            try:
                route(connection, Frame(1, 100, I2cRequest(1, 35, 1, 0, b"\x10")))
                await blocked.wait()
                connection.session = replace(connection.session, target_ns=101)
                monkeypatch.setattr(connection, "_step", step)
                pending = asyncio.create_task(connection.configure("light", "illuminance_lux", 450.0))
                job = await queued.get()
                assert not job.done() and connection.bindings["light"].device.model == device.model
                for field, value in (("address", 36), ("bus", 2), ("illuminance_lux", "450")):
                    with pytest.raises(ValueError):
                        await connection.configure("light", field, value)
            finally:
                release.set()
            await pending
            await settle(connection)
        binding = connection.bindings["light"]
        assert binding.device.model.illuminance_lux == 450.0 and binding.state.user is True
        assert (binding.device.model.bus, binding.device.model.address) == (1, 35)

    bounded(scenario())


@pytest.mark.parametrize("fault", ["nak", "disconnect"])
def test_target_faults_work_model_faults_reject_and_other_devices_survive_model_error(
    tmp_path, twin_binary, monkeypatch, fault
):
    device = load_bench(example(tmp_path))[0]

    async def scenario():
        async with (
            LinkServer((device, Device("led", Led(16))), port=0, log=lambda _: None) as server,
            target(twin_binary, server.port) as twin,
        ):
            connection = await server.next_connection()
            await connection.wait_ready()
            with pytest.raises(ValueError, match="model faults are not modeled"):
                await connection.fault("light", "model", "nak", 1)
            await connection.fault("light", "i2c", fault, 1)
            _, reply = await twin.transaction("I2C_SEND 1 35 1 1000000000 10")
            assert reply.status == 1 and "light" not in connection.displays
            await connection.fault("light", "i2c", "clear", 1)

            def broken(*args):
                raise RuntimeError("calibration failed")

            monkeypatch.setattr(type(device.model), "transact", broken)
            _, reply = await twin.transaction("I2C_SEND 1 35 1 1000000000 10")
            assert reply.status == 1 and connection.issue is None
            assert "LightSensor" in connection.model_issue and "calibration failed" in connection.model_issue
            await twin.command("SELECT 16 1")
            await twin.command("WRITE 16 1")
            await connection.wait_for(lambda c: c.displays.get("led") and c.displays["led"].value)
            assert connection.timeline().issue == connection.model_issue

    bounded(scenario())


def test_websocket_custom_set_reading_and_http_page(tmp_path, twin_binary):
    path = example(tmp_path)

    async def scenario():
        async with running_board(path) as (board, port), connect(f"ws://127.0.0.1:{port}/ws") as ws:
            snapshot = json.loads(await ws.recv())
            assert snapshot["devices"][0]["kind"] == "custom"
            response = await get(port, "/")
            assert response[0].startswith(b"HTTP/1.1 200")
            async with target(twin_binary, board.link.port) as twin:
                await ready(ws)
                for field, value, code in (
                    ("illuminance_lux", 450.0, "OK"),
                    ("address", 36, "ACTION_FAILED"),
                    ("illuminance_lux", "450", "ACTION_FAILED"),
                ):
                    await ws.send(
                        json.dumps(
                            dict(
                                type="action",
                                id=field,
                                session_id=1,
                                device="light",
                                action="set",
                                field=field,
                                value=value,
                            )
                        )
                    )
                    assert (await until(ws, lambda m: m["type"] == "action_result"))["code"] == code
                await twin.transaction("I2C_SEND 1 35 1 1000000000 10")
                seq, reply = await twin.transaction("I2C_RECV 1 35 1 1000000000 2")
                assert reply.data == (540).to_bytes(2, "big")
                display = await until(ws, lambda m: m["type"] == "display")
                assert dict(display["readings"])["illuminance_lux"] == 450.0
                snapshot = await http_snapshot(port)
                assert snapshot["devices"][0]["config"]["address"] == 35
                assert dict(snapshot["devices"][0]["display"]["readings"])["illuminance_lux"] == 450.0
                request = next(f for f in board.connection.frames if f.seq == seq and isinstance(f.payload, I2cRequest))
                assert int(display["t_ns"]) == request.t_ns

    bounded(scenario())


def test_sim_command_sets_custom_configuration(tmp_path, twin_binary):
    path = example(tmp_path)

    async def scenario():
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
        client = Cli(process)
        try:
            port = await client.listening()
            async with target(twin_binary, port) as twin:
                await client.until("BENCH_READY")
                process.stdin.write(b"set light illuminance_lux 450.0\n")
                await process.stdin.drain()
                assert "illuminance_lux=450.0" in await client.until(" CONFIG ")
                await twin.transaction("I2C_SEND 1 35 1 1000000000 10")
                _, reply = await twin.transaction("I2C_RECV 1 35 1 1000000000 2")
                assert reply.data == (540).to_bytes(2, "big")
                process.stdin.write(b"quit\n")
                await process.stdin.drain()
                await client.wait(0)
        finally:
            if process.returncode is None:
                process.terminate()
            await process.wait()
            await client.errors

    bounded(scenario())


def test_actual_up_serves_custom_bench_page_and_snapshot(tmp_path):
    path = example(tmp_path)

    async def scenario():
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "from twinbench.cli import main; main()",
            "up",
            "--bench",
            str(path),
            "--port",
            "0",
            "--http-port",
            "0",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        errors = asyncio.create_task(process.stderr.read())
        try:
            link = await process.stdout.readline()
            assert link.startswith(b"Link listening on")
            http = await process.stdout.readline()
            port = int(re.search(rb"http://127.0.0.1:(\d+)", http)[1])
            header, _ = await get(port, "/")
            assert header.startswith(b"HTTP/1.1 200")
            snapshot = await http_snapshot(port)
            assert snapshot["devices"][0]["kind"] == "custom"
            assert snapshot["devices"][0]["config"] == dict(bus=1, address=35, illuminance_lux=100.0)
            process.terminate()
            assert await process.wait() == 0
            assert not await errors
        finally:
            if process.returncode is None:
                process.terminate()
            await process.wait()
            await errors

    bounded(scenario())
