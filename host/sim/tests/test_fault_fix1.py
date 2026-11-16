"""Review regressions for robust fault controls, snapshots and core boundaries."""

import asyncio
import json
import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest
from websockets.asyncio.client import connect

from twinbench import cli as cli_module
from twinbench.bench import Device
from twinbench.runtime import LinkServer
from twinbench_core.faults import SensorFaults, SetSensorFault
from twinbench_core.link import Fault, Frame, GpioIn, I2cRequest, I2cResponse, TimeSync
from twinbench_core.models import Button, I2cReply, Led, Sht3x
from twinbench_core.session import Session, SessionError

from .conftest import Cli
from .test_board import http_snapshot, ready, running_board, until
from .test_fault_controls import action
from .test_i2c_integration import DEADLINE_NS, target
from .test_i2c_runtime import connection_for, route


def test_cli_file_rejects_huge_and_deep_parameters_and_keeps_session(tmp_path, twin_binary):
    async def scenario():
        bench = tmp_path / "sensor.toml"
        bench.write_text('[[devices]]\nname="climate"\nkind="sht3x"\nbus=1\naddress=68\n')
        commands = tmp_path / "commands.txt"
        commands.write_text(
            'wait\nfault climate model stuck 1 field="temperature_c" value=1' + "0" * 400 + "\n"
            'fault climate model stuck 1 field="temperature_c" value=' + "[" * 200_000 + "0" + "]" * 200_000 + "\n"
            'fault climate model stuck invalid field="temperature_c" value=20\n'
            'fault climate model stuck 1 field="temperature_c" value=oops\n'
            'fault climate model stuck 1 field="temperature_c" value=20\n'
            'fault climate model clear 1 field="temperature_c"\nquit\n'
        )
        with commands.open("rb") as source:
            async with asyncio.timeout(10):
                process = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-c",
                    "from twinbench.cli import main; main()",
                    "sim",
                    "--bench",
                    str(bench),
                    "--port",
                    "0",
                    stdin=source,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                cli = Cli(process)
                try:
                    port = await cli.listening()
                    async with target(twin_binary, port):
                        for expected in (
                            "ERROR fault: value",
                            "ERROR fault: invalid JSON for parameter 'value'",
                            "ERROR fault: seed",
                            "ERROR fault: invalid JSON for parameter 'value'",
                            "kind=stuck",
                            "kind=clear",
                            "OBSERVATION_COMPLETE",
                        ):
                            await cli.until(expected)
                        await cli.wait(0)
                    assert not any("invalid literal" in line or "Expecting value:" in line for line in cli.logs)
                    assert not await cli.errors
                finally:
                    if process.returncode is None:
                        process.terminate()
                    await process.wait()
                    await cli.errors

    asyncio.run(scenario())


def test_websocket_rejects_huge_and_deep_input_without_closing(twin_binary, bench_path):
    async def scenario():
        async with (
            running_board(bench_path, devices=(Device("sensor", Sht3x()),)) as (board, port),
            connect(f"ws://127.0.0.1:{port}/ws") as ws,
            target(twin_binary, board.link.port) as twin,
        ):
            await ready(ws)
            await ws.send(json.dumps(action(kind="stuck", parameters={"field": "temperature_c", "value": 10**400})))
            failed = json.loads(await ws.recv())
            assert failed["type"] == "action_result" and failed["code"] == "ACTION_FAILED"
            assert "value" in failed["detail"]
            raw = json.dumps(action(kind="stuck", parameters={"field": "temperature_c", "value": "DEEP"}))
            await ws.send(raw.replace('"DEEP"', "[" * 200_000 + "0" + "]" * 200_000))
            failed = json.loads(await ws.recv())
            assert failed["type"] == "error" and failed["code"] == "BAD_ACTION"
            await ws.send(json.dumps(action(kind="clear")))
            changed = await until(ws, lambda message: message["type"] == "fault")
            result = await until(ws, lambda message: message["type"] == "action_result")
            assert changed["type"] == "fault" and result["code"] == "OK"
            _, reply = await twin.transaction(f"I2C_SENDRECV 1 68 1 {DEADLINE_NS} 6 2c06")
            assert reply.status == 0 and board.connection.issue is None

    asyncio.run(scenario())


@pytest.mark.parametrize("scope", ["gpio", "i2c"])
def test_fault_bounds_correlate_to_sync_seq_before_and_after_wire_fault(twin_binary, scope):
    async def scenario():
        events = []
        device = Device("device", Led(16) if scope == "gpio" else Sht3x())
        async with (
            asyncio.timeout(5),
            LinkServer((device,), port=0, log=lambda _: None, observe=lambda c, e: events.append(e)) as server,
            target(twin_binary, server.port),
        ):
            connection = await server.next_connection()
            await connection.wait_ready()
            await connection.fault("device", scope, "stuck_high" if scope == "gpio" else "nak", 42)
            record = next(event.fault for event in events if event.kind == "fault")
            fault_index = next(i for i, frame in enumerate(connection.sent) if isinstance(frame.payload, Fault))
            before = connection.sent[fault_index - 1]
            after = connection.sent[fault_index + 1]
            assert isinstance(before.payload, TimeSync) and isinstance(after.payload, TimeSync)
            replies = [frame for frame in connection.frames if isinstance(frame.payload, TimeSync)]
            lower = next(frame for frame in replies if frame.seq == before.seq)
            upper = next(frame for frame in replies if frame.seq == after.seq)
            assert lower.payload.host_ns == before.payload.host_ns and upper.payload.host_ns == after.payload.host_ns
            assert record.lower_ns == lower.t_ns and record.upper_ns == upper.t_ns
            assert record.upper_ns > record.lower_ns
            assert record in connection.active_faults

    asyncio.run(scenario())


def test_late_client_snapshot_contains_five_faults_and_drops_cleared_ones(twin_binary, bench_path):
    async def scenario():
        devices = (Device("sensor", Sht3x()), Device("button", Button()))
        async with (
            running_board(bench_path, devices=devices) as (board, port),
            target(twin_binary, board.link.port),
        ):
            # The ready snapshot is the same readiness barrier used by browsers.
            async with connect(f"ws://127.0.0.1:{port}/ws") as watcher:
                await ready(watcher)
            connection = board.connection
            changes = (
                ("sensor", "model", "noise", 42, {"field": "temperature_c", "value": 2}),
                ("sensor", "model", "stuck", 77, {"field": "humidity_pct", "value": 65}),
                ("sensor", "model", "silence", 4, {}),
                ("sensor", "i2c", "disconnect", 5, {}),
                ("button", "gpio", "stuck_high", 6, {}),
            )
            for change in changes:
                await connection.fault(*change)
            async with connect(f"ws://127.0.0.1:{port}/ws") as late:
                first = json.loads(await late.recv())
                assert first == await http_snapshot(port)
                faults = first["faults"]
                assert len(faults) == 5
                for (device, scope, kind, seed, parameters), record in zip(changes, faults, strict=True):
                    assert (record["device"], record["scope"], record["kind"], record["seed"]) == (
                        device,
                        scope,
                        kind,
                        str(seed),
                    )
                    assert record["parameters"] == parameters
                    assert int(record["lower_ns"]) <= int(record["upper_ns"])
            for device, scope, _, seed, parameters in changes:
                clear = {"field": parameters["field"]} if "field" in parameters else {}
                await connection.fault(device, scope, "clear", seed, clear)
            async with connect(f"ws://127.0.0.1:{port}/ws") as late:
                assert not json.loads(await late.recv()).get("faults", [])
            assert not (await http_snapshot(port)).get("faults", [])

    asyncio.run(scenario())


def test_runtime_uses_core_target_completion_and_suppresses_late_reply(monkeypatch):
    async def scenario():
        connection, _, _ = connection_for((Device("sensor", Sht3x()),))
        request = Frame(1, 100, I2cRequest(1, 68, 1, 6, b"\x2c\x06"))
        connection.session = connection.session.receive(request, 1000)
        connection._requests[request.seq] = request
        calls = []
        original = Session.target_completed_i2c

        def completed(self, seq):
            calls.append(seq)
            return original(self, seq)

        monkeypatch.setattr(Session, "target_completed_i2c", completed)
        connection._target_completed(request, "sensor")
        await connection._reply_i2c(request, I2cReply(101, request.seq, I2cResponse(0, b"123456")), "sensor")
        assert not connection.sent and calls == [request.seq]
        assert not connection.session.pending_i2c and connection.issue is None

    asyncio.run(scenario())


@pytest.mark.parametrize("kind,value", [("stuck", 65), ("drift", 1)])
def test_runtime_nonrandom_seed_does_not_restart_another_fields_noise(twin_binary, kind, value):
    async def scenario():
        events = []
        async with (
            asyncio.timeout(5),
            LinkServer(
                (Device("sensor", Sht3x()),), port=0, log=lambda _: None, observe=lambda c, e: events.append(e)
            ) as server,
            target(twin_binary, server.port) as twin,
        ):
            connection = await server.next_connection()
            await connection.wait_ready()
            core = SensorFaults(Sht3x())
            reference, _ = core.step(core.initial_state(), SetSensorFault("temperature_c", "noise", 5, seed=42), 0)
            await connection.fault("sensor", "model", "noise", 42, {"field": "temperature_c", "value": 5})
            for index in range(3):
                if index == 1:
                    await connection.fault("sensor", "model", kind, 77, {"field": "humidity_pct", "value": value})
                    activated = [event.fault for event in events if event.kind == "fault"][-1].t_ns
                    reference, _ = core.step(reference, SetSensorFault("humidity_pct", kind, value), activated)
                seq, actual = await twin.transaction(f"I2C_SENDRECV 1 68 1 {DEADLINE_NS} 6 2c06")
                request = next(
                    frame for frame in connection.frames if frame.seq == seq and isinstance(frame.payload, I2cRequest)
                )
                reference, effects = core.step(reference, request, request.t_ns)
                expected = next(effect.payload for effect in effects if isinstance(effect, I2cReply))
                assert actual == expected
            assert connection.issue is None

    asyncio.run(scenario())


@pytest.mark.parametrize("with_faults", [False, True])
def test_reset_is_absent_initially_and_names_previous_faults_on_reconnect(twin_binary, with_faults):
    async def scenario():
        logs, events = [], []
        devices = (Device("sensor", Sht3x()), Device("button", Button()))
        async with (
            asyncio.timeout(5),
            LinkServer(devices, port=0, log=logs.append, observe=lambda c, e: events.append(e)) as server,
        ):
            async with target(twin_binary, server.port):
                first = await server.next_connection()
                await first.wait_ready()
                assert not any(event.kind == "fault_reset" for event in events)
                assert not any("FAULT_RESET" in line for line in logs)
                if with_faults:
                    await first.fault("sensor", "model", "silence", 42)
                    await first.fault("button", "gpio", "stuck_high", 77)
                previous = first.active_faults
            await first.closed.wait()
            async with target(twin_binary, server.port):
                second = await server.next_connection()
                await second.wait_ready()
                reset = [event for event in events if event.kind == "fault_reset"]
                assert len(reset) == 1 and reset[0].cleared_faults == previous
                assert not second.active_faults and not second.target_faults
                lines = [line for line in logs if "FAULT_RESET" in line]
                assert len(lines) == 1
                removed = json.loads(lines[0].split("faults=", 1)[1])
                assert {record["device"] for record in removed} == ({"sensor", "button"} if with_faults else set())

    asyncio.run(scenario())


@pytest.mark.parametrize("count", [0, 2])
def test_wrapped_model_without_silence_requires_exactly_one_reply(count, monkeypatch):
    async def scenario():
        connection, _, _ = connection_for((Device("sensor", Sht3x()),))

        async def barrier():
            return None

        monkeypatch.setattr(connection, "wait_ready", barrier)
        monkeypatch.setattr(connection, "synchronize", barrier)
        await connection.fault("sensor", "model", "noise", 42, {"field": "temperature_c", "value": 1})

        def missing(self, state, event, t_ns):
            return state, (I2cReply(t_ns, event.seq, I2cResponse(0, b"123456")),) * count

        monkeypatch.setattr(Sht3x, "step", missing)
        route(connection, Frame(1, 100, I2cRequest(1, 68, 1, 6, b"\x2c\x06")))
        with pytest.raises(SessionError, match="MODEL_ERROR"):
            await connection.bindings["sensor"].pending
        assert connection.issue.startswith("MODEL_ERROR")
        assert connection.sent[-1].payload == I2cResponse(1, b"")

    asyncio.run(scenario())


def test_cli_action_timeout_is_reported_and_quit_still_works(tmp_path, monkeypatch, capsys):
    async def scenario():
        called, cancelled = asyncio.Event(), asyncio.Event()

        class Active:
            session = SimpleNamespace(ready=True)
            timeout = 0.001
            issue = None
            closed = asyncio.Event()

            async def wait_ready(self):
                return None

            async def fault(self, *args):
                called.set()
                try:
                    await asyncio.get_running_loop().create_future()
                finally:
                    cancelled.set()

            async def finish(self):
                return SimpleNamespace(end_ns=100)

        class Server:
            def __init__(self, *args, **kwargs):
                self.port = 0

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def next_connection(self):
                return Active()

        path = tmp_path / "commands.txt"
        path.write_text("fault sensor model silence 42\nquit\n")
        monkeypatch.setattr(cli_module, "LinkServer", Server)
        with path.open() as source:
            monkeypatch.setattr(sys, "stdin", source)
            assert await cli_module._run_sim((), "127.0.0.1", 0, 1) is None
        assert called.is_set() and cancelled.is_set()

    asyncio.run(scenario())
    output = capsys.readouterr().out
    assert "ERROR ACTION_TIMEOUT verdict=INCONCLUSIVE" in output and "OBSERVATION_COMPLETE" in output


def test_fault_set_and_press_reserve_fifo_before_any_change(monkeypatch):
    async def scenario():
        model = Sht3x()
        connection, _, _ = connection_for((Device("sensor", model), Device("button", Button())))
        gate = asyncio.get_running_loop().create_future()
        queued = asyncio.Queue()
        original = connection._step

        def step(*args, **kwargs):
            task = original(*args, **kwargs)
            queued.put_nowait((args[0], task))
            return task

        async def barrier():
            return None

        for binding in connection.bindings.values():
            binding.pending = gate
        monkeypatch.setattr(connection, "wait_ready", barrier)
        monkeypatch.setattr(connection, "synchronize", barrier)
        monkeypatch.setattr(connection, "_step", step)
        connection.session = replace(connection.session, target_ns=100)
        jobs = []
        async with asyncio.timeout(3):
            try:
                for operation in (
                    lambda: connection.fault("sensor", "model", "noise", 42, {"field": "temperature_c", "value": 2}),
                    lambda: connection.configure("sensor", "temperature_c", 22.5),
                    lambda: connection.fault("button", "model", "bounce", 42, {"offsets_ns": [10**18, 2 * 10**18]}),
                    lambda: connection.action("button", "press"),
                    lambda: connection.configure("sensor", "humidity_pct", 65),
                ):
                    job = asyncio.create_task(operation())
                    jobs.append(job)
                    reserved = asyncio.create_task(queued.get())
                    done, _ = await asyncio.wait((job, reserved), return_when=asyncio.FIRST_COMPLETED)
                    assert reserved in done and not reserved.result()[1].done()
                assert connection.bindings["sensor"].device.model == model
                assert not connection.bindings["button"].state.pressed
                assert not connection.active_faults and not connection.sent
                request = Frame(1, 101, I2cRequest(1, 68, 1, 6, b"\x2c\x06"))
                route(connection, request)
            finally:
                gate.set_result(None)
            await asyncio.gather(*jobs)
            await connection.bindings["sensor"].pending
        core = SensorFaults(replace(model, temperature_c=22.5, humidity_pct=65))
        state, _ = core.step(core.initial_state(), SetSensorFault("temperature_c", "noise", 2, seed=42), 100)
        _, effects = core.step(state, request, request.t_ns)
        expected = next(effect.payload for effect in effects if isinstance(effect, I2cReply))
        assert any(frame.payload == expected for frame in connection.sent)
        assert connection.bindings["button"].state.pressed
        assert [frame.payload for frame in connection.sent if isinstance(frame.payload, GpioIn)] == [GpioIn(20, 0)]
        assert len(connection.active_faults) == 2 and connection.issue is None
        for handle in connection._wakes.values():
            handle.cancel()

    asyncio.run(scenario())
