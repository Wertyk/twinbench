"""Live fault behavior using only the standard CMake-built POSIX target."""

import asyncio

import pytest

from twinbench.bench import Device
from twinbench.runtime import LinkServer
from twinbench_core.faults import SensorFaults, SetSensorFault
from twinbench_core.link import Fault, Frame, GpioIn, GpioOut, I2cRequest, I2cResponse, Notice, TimeSync
from twinbench_core.models import Button, I2cReply, Led, Sht3x
from twinbench_core.session import I2C_HISTORY_LIMIT, I2C_PENDING_LIMIT

from .test_i2c_integration import DEADLINE_NS, target, verify_sht


@pytest.mark.parametrize("kind,level", [("stuck_low", 0), ("stuck_high", 1), ("disconnect", 0)])
def test_gpio_fault_read_effective_output_and_time_bounds(twin_binary, kind, level):
    async def scenario():
        events, logs = [], []
        async with (
            asyncio.timeout(5),
            LinkServer(
                (Device("led", Led(16)),), port=0, log=logs.append, observe=lambda c, e: events.append(e)
            ) as server,
            target(twin_binary, server.port) as twin,
        ):
            connection = await server.next_connection()
            await connection.wait_ready()
            await twin.command("SELECT 16 1")
            await twin.command(f"WRITE 16 {1 - level}")
            await connection.fault("led", "gpio", kind, 42)
            # DISCONNECT reads the local output latch, but reports no bench signal.
            assert await twin.command("READ 16") == (1 - level if kind == "disconnect" else level)
            before = len(connection.frames)
            for _ in range(2):
                await twin.command(f"WRITE 16 {1 - level}")
            await connection.synchronize()
            outputs = [f for f in connection.frames[before:] if isinstance(f.payload, GpioOut)]
            assert len(outputs) == 2 and {f.payload.level for f in outputs} == {level}
            await connection.wait_for(lambda c: c.displays["led"].value == bool(level))
            record = next(event.fault for event in events if event.kind == "fault")
            sent = next(index for index, frame in enumerate(connection.sent) if isinstance(frame.payload, Fault))
            assert isinstance(connection.sent[sent - 1].payload, TimeSync)
            assert isinstance(connection.sent[sent + 1].payload, TimeSync)
            replies = [f for f in connection.frames if isinstance(f.payload, TimeSync)]
            lower = next(frame for frame in replies if frame.seq == connection.sent[sent - 1].seq)
            upper = next(frame for frame in replies if frame.seq == connection.sent[sent + 1].seq)
            assert lower.t_ns == record.lower_ns
            assert upper.t_ns == record.upper_ns
            assert record.lower_ns <= record.upper_ns and record.t_ns == record.lower_ns
            assert record.seed == 42 and record.resource == 16
            assert any(f"upper_ns={record.upper_ns}" in line and "seed=42" in line for line in logs)
            await connection.fault("led", "gpio", "clear", 42)
            assert await twin.command("READ 16") == 1 - level
            assert not connection.target_faults and connection.issue is None

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["stuck_low", "stuck_high", "disconnect"])
def test_button_input_has_no_application_evidence_until_clear(twin_binary, kind):
    async def scenario():
        async with (
            asyncio.timeout(5),
            LinkServer((Device("button", Button()),), port=0, log=lambda _: None) as server,
            target(twin_binary, server.port) as twin,
        ):
            connection = await server.next_connection()
            await connection.wait_ready()
            await twin.command("PUD 20 2")
            await connection.wait_for(lambda c: c.bindings["button"].state.applied is not None)
            await connection.fault("button", "gpio", kind, 1)
            baseline = connection.bindings["button"].state.applied
            begin = len(connection.frames)
            await connection.action("button", "press")
            await connection.action("button", "release")
            await connection.action("button", "press")
            await connection.synchronize()
            pending = [f for f in connection.sent if isinstance(f.payload, GpioIn)]
            assert len(pending) == 3
            assert connection.bindings["button"].state.applied == baseline
            assert not any(isinstance(f.payload, Notice) and f.payload.kind == 1 for f in connection.frames[begin:])
            await connection.fault("button", "gpio", "clear", 1)
            await connection.wait_for(lambda c: c.bindings["button"].state.applied != baseline)
            applied = connection.applied[20]
            assert applied.payload.related_seq == pending[-1].seq and applied.payload.level == 0
            assert applied.t_ns >= pending[-1].t_ns and await twin.command("READ 20") == 0
            assert (
                len([f for f in connection.frames[begin:] if isinstance(f.payload, Notice) and f.payload.kind == 1])
                == 1
            )

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["nak", "disconnect"])
def test_i2c_target_fault_distinguishes_an_already_transmitted_request(twin_binary, kind, monkeypatch):
    async def scenario():
        logs, events, held = [], [], []
        received = asyncio.Event()
        stepped = []
        original_model = Sht3x.step

        def record(self, state, event, t_ns):
            if isinstance(event, Frame) and isinstance(event.payload, I2cRequest):
                stepped.append(event.seq)
            return original_model(self, state, event, t_ns)

        monkeypatch.setattr(Sht3x, "step", record)
        async with (
            asyncio.timeout(5),
            LinkServer(
                (Device("sensor", Sht3x()),), port=0, log=logs.append, observe=lambda c, e: events.append(e)
            ) as server,
            target(twin_binary, server.port) as twin,
        ):
            connection = await server.next_connection()
            await connection.wait_ready()
            original_route = connection._route

            def intercept(frame):
                if isinstance(frame.payload, I2cRequest):
                    held.append(frame)
                    received.set()
                else:
                    original_route(frame)

            monkeypatch.setattr(connection, "_route", intercept)
            seq = await twin.command(f"I2C_SENDRECV 1 68 1 {DEADLINE_NS} 6 2c06")
            await received.wait()
            await connection.fault("sensor", "i2c", kind, 123)
            original_route(held.pop())
            await connection.bindings["sensor"].pending
            if kind == "disconnect":
                assert await twin.completion(seq) == I2cResponse(1, b"")
                assert not stepped and not connection.session.pending_i2c
                assert any(event.kind == "i2c_target_fault" and event.frame.seq == seq for event in events)
                assert any("I2C_TARGET_FAULT" in line for line in logs)
            else:
                reply = await twin.completion(seq)
                verify_sht(reply.data, 25, 50)
                assert stepped == [seq] and reply.status == 0
            monkeypatch.setattr(connection, "_route", original_route)
            before = list(stepped)
            _, local = await twin.transaction(f"I2C_SENDRECV 1 68 1 {DEADLINE_NS} 6 2c06")
            assert local == I2cResponse(1, b"") and stepped == before
            await connection.fault("sensor", "i2c", "clear", 0)
            _, following = await twin.transaction(f"I2C_SENDRECV 1 68 1 {DEADLINE_NS} 6 2c06")
            assert following.status == 0 and connection.issue is None

    asyncio.run(scenario())


def test_silence_timeout_notice_cancel_stream_and_recovery(twin_binary):
    async def scenario():
        async with (
            asyncio.timeout(10),
            LinkServer((Device("sensor", Sht3x()),), port=0, log=lambda _: None) as server,
            target(twin_binary, server.port) as twin,
        ):
            connection = await server.next_connection()
            await connection.wait_ready()
            await connection.fault("sensor", "model", "silence", 42)
            seq, reply = await twin.transaction("I2C_SENDRECV 1 68 1 20000000 6 2c06")
            assert reply == I2cResponse(2, b"")
            await connection.wait_for(
                lambda c: any(
                    isinstance(f.payload, Notice) and f.payload.related_seq == seq and f.payload.kind == 2
                    for f in c.frames
                )
            )
            assert not connection.session.pending_i2c
            cancelled = []
            for _ in range(25):
                seq = await twin.command(f"I2C_SENDRECV 1 68 1 {DEADLINE_NS} 6 2c06")
                assert await twin.command(f"I2C_CANCEL {seq}") == seq
                cancelled.append(seq)
                await connection.wait_for(lambda c, seq=seq: c.session.target_seq == seq)
                if connection.bindings["sensor"].pending is not None:
                    await connection.bindings["sensor"].pending
                assert len(connection.session.pending_i2c) <= I2C_PENDING_LIMIT
                assert len(connection.session.expired_i2c) <= I2C_HISTORY_LIMIT
                assert len(connection._requests) <= I2C_PENDING_LIMIT
                assert connection.issue is None
            assert not any(isinstance(f.payload, I2cResponse) and f.seq in cancelled for f in connection.sent)
            await connection.fault("sensor", "model", "clear", 42)
            _, following = await twin.transaction(f"I2C_SENDRECV 1 68 1 {DEADLINE_NS} 6 2c06")
            assert following.status == 0 and connection.issue is None

    asyncio.run(scenario())


def test_stretch_uses_target_time_and_steps_second_request_before_wakeup(twin_binary, monkeypatch):
    async def scenario():
        scheduled = asyncio.Queue()
        async with (
            asyncio.timeout(5),
            LinkServer((Device("sensor", Sht3x()),), port=0, log=lambda _: None) as server,
            target(twin_binary, server.port) as twin,
        ):
            connection = await server.next_connection()
            await connection.wait_ready()
            original = connection._schedule
            original_wake = connection._wake
            allow_wake = asyncio.Event()

            async def wake(name):
                await allow_wake.wait()
                await original_wake(name)

            def schedule(name, due_ns):
                original(name, due_ns)
                scheduled.put_nowait(due_ns)

            monkeypatch.setattr(connection, "_schedule", schedule)
            monkeypatch.setattr(connection, "_wake", wake)
            delay = 100_000_000
            await connection.fault("sensor", "model", "stretch", 42, {"delay_ns": delay})
            seq = await twin.command(f"I2C_SENDRECV 1 68 1 {DEADLINE_NS} 6 2c06")
            due = await scheduled.get()
            request = next(f for f in connection.frames if f.seq == seq and isinstance(f.payload, I2cRequest))
            assert due == request.t_ns + delay
            assert connection.displays["sensor"].t_ns == request.t_ns
            # The wrapper deliberately steps the second request immediately.
            second = await twin.command(f"I2C_SEND 1 68 1 {DEADLINE_NS} 30a2")
            await connection.wait_for(lambda c: c.bindings["sensor"].state.pending == b"")
            allow_wake.set()
            for pending in (seq, second):
                reply = await twin.completion(pending)
                assert reply.status == 0
                req = next(f for f in connection.frames if f.seq == pending and isinstance(f.payload, I2cRequest))
                resp = next(f for f in connection.sent if f.seq == pending and isinstance(f.payload, I2cResponse))
                assert resp.t_ns >= req.t_ns + delay
            assert connection.issue is None

    asyncio.run(scenario())


def test_noise_matches_core_seed_and_repeats_across_sessions(twin_binary):
    async def scenario():
        model = Sht3x()
        async with asyncio.timeout(10), LinkServer((Device("sensor", model),), port=0, log=lambda _: None) as server:
            runs = []
            for seed in (42, 42, 43):
                async with target(twin_binary, server.port) as twin:
                    connection = await server.next_connection()
                    await connection.wait_ready()
                    await connection.fault("sensor", "model", "noise", seed, {"field": "temperature_c", "value": 10})
                    core = SensorFaults(model)
                    state, _ = core.step(core.initial_state(seed), SetSensorFault("temperature_c", "noise", 10), 0)
                    readings = []
                    for _ in range(3):
                        seq, reply = await twin.transaction(f"I2C_SENDRECV 1 68 1 {DEADLINE_NS} 6 2c06")
                        request = next(
                            f for f in connection.frames if f.seq == seq and isinstance(f.payload, I2cRequest)
                        )
                        state, effects = core.step(state, request, request.t_ns)
                        expected = next(effect.payload for effect in effects if isinstance(effect, I2cReply))
                        assert reply == expected
                        readings.append(reply.data)
                    runs.append(readings)
                await connection.closed.wait()
            assert runs[0] == runs[1] and runs[0] != runs[2]

    asyncio.run(scenario())


def test_reconnection_clears_target_and_model_faults_and_announces_reset(twin_binary):
    async def scenario():
        events, logs = [], []
        async with (
            asyncio.timeout(10),
            LinkServer(
                (Device("sensor", Sht3x()),), port=0, log=logs.append, observe=lambda c, e: events.append((c, e))
            ) as server,
        ):
            async with target(twin_binary, server.port) as twin:
                old = await server.next_connection()
                await old.wait_ready()
                await old.fault("sensor", "model", "silence", 42)
                await old.fault("sensor", "i2c", "disconnect", 42)
                assert old.target_faults
            await old.closed.wait()
            async with target(twin_binary, server.port) as twin:
                new = await server.next_connection()
                await new.wait_ready()
                assert new is not old and not new.target_faults
                _, reply = await twin.transaction(f"I2C_SENDRECV 1 68 1 {DEADLINE_NS} 6 2c06")
                verify_sht(reply.data, 25, 50)
                assert reply.status == 0 and new.issue is None
                assert any(c is new and e.kind == "fault_reset" for c, e in events)
                assert (
                    len([line for line in logs if "FAULT_RESET target=cleared model=cleared seed=reset" in line]) == 1
                )

    asyncio.run(scenario())


@pytest.mark.parametrize("completed_by", ["disconnect", "timeout"])
def test_clear_stretch_suppresses_already_completed_target_requests(twin_binary, completed_by):
    async def scenario():
        logs, events = [], []
        async with (
            asyncio.timeout(5),
            LinkServer(
                (Device("sensor", Sht3x()),), port=0, log=logs.append, observe=lambda c, e: events.append(e)
            ) as server,
            target(twin_binary, server.port) as twin,
        ):
            connection = await server.next_connection()
            await connection.wait_ready()
            await connection.fault("sensor", "model", "stretch", 42, {"delay_ns": 10_000_000_000})
            seq = await twin.command("I2C_SENDRECV 1 68 1 20000000 6 2c06")
            await connection.wait_for(lambda c: seq in c.bindings["sensor"].running.deferred_replies)
            if completed_by == "disconnect":
                await connection.fault("sensor", "i2c", "disconnect", 42)
                assert await twin.completion(seq) == I2cResponse(1, b"")
                assert any(event.kind == "i2c_target_fault" and event.frame.seq == seq for event in events)
                await connection.fault("sensor", "i2c", "clear", 42)
            else:
                assert await twin.completion(seq) == I2cResponse(2, b"")
                await connection.wait_for(lambda c: not c.session.pending_i2c)
            assert not connection.session.pending_i2c
            await connection.fault("sensor", "model", "clear", 42)
            assert not any(isinstance(f.payload, I2cResponse) and f.seq == seq for f in connection.sent)
            assert any(f"I2C_REPLY_LATE seq={seq} " in line for line in logs)
            _, reply = await twin.transaction(f"I2C_SENDRECV 1 68 1 {DEADLINE_NS} 6 2c06")
            assert reply.status == 0 and connection.issue is None

    asyncio.run(scenario())
