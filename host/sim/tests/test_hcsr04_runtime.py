"""Live PHYS/echo transport and FIFO ordering, without host-time measurements."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from time import monotonic_ns

import pytest

from twinbench.bench import Device, load_bench
from twinbench.run_targets import ROOT, TwinTarget
from twinbench.runtime import LinkServer, read_frame
from twinbench_core.link import GPIO_COUNT, PWM_RANGE, Frame, GpioOut, Hello, Notice, Phys, TimeSync, encode
from twinbench_core.models import Hcsr04, Tick
from twinbench_core.session import CAP_PHYS

from .test_i2c_runtime import Writer, connection_for, settle

DEVICES = (Device("range", Hcsr04()),)


@asynccontextmanager
async def live_sensor(devices=DEVICES):
    logs = []
    async with asyncio.timeout(5), LinkServer(devices, port=0, log=logs.append) as server:
        sensors = tuple((device.model.trigger, device.model.echo) for device in devices)
        target = TwinTarget(logs.append, hcsr04=sensors)
        try:
            await target.start(server.port)
            connection = await server.next_connection()
            await connection.wait_ready()
            await connection.synchronize()  # Receipt barrier for the initial PHYS.
            yield connection, target, logs
        finally:
            await target.close()


async def pulse(connection, target, *, trigger=13, echo=25):
    await target.command(f"SELECT {trigger} 1")
    await target.command(f"SELECT {echo} 0")
    await target.command(f"WRITE {trigger} 1")
    await connection.synchronize()
    high = connection.session.target_ns
    # The target's minimum trigger HIGH is 10 us, not a host sleep.
    async with asyncio.timeout(2):
        while connection.session.target_ns - high < 10_000:
            await connection.synchronize()
    await target.command(f"WRITE {trigger} 0")


async def measurement(connection, target, *, name="range", trigger=13, echo=25):
    before = connection.displays[name].t_ns
    await pulse(connection, target, trigger=trigger, echo=echo)
    await connection.wait_for(lambda c: c.displays[name].t_ns > before and c.displays[name].echo_us is not None)
    return connection.displays[name]


def test_bench_adapter_initial_phys_and_two_distances_reach_real_target():
    async def scenario():
        devices = load_bench(ROOT / "scenarios/hcsr04.toml")
        assert devices[0].model == Hcsr04(trigger=13, echo=25, distance_mm=1000)
        assert devices[0].pins == frozenset({13, 25})
        async with live_sensor(devices) as (connection, target, logs):
            assert connection.session.capabilities & CAP_PHYS
            physical = [frame for frame in connection.sent if isinstance(frame.payload, Phys)]
            assert len(physical) == 1 and physical[0].payload == Phys(13, 1, 1000)
            assert logs.index(next(line for line in logs if "TX PHYS" in line)) < logs.index(
                next(line for line in logs if "BENCH_READY" in line)
            )
            first = await measurement(connection, target)
            await connection.configure("range", "distance_mm", 3500)
            await connection.synchronize()
            second = await measurement(connection, target)
            assert second.echo_us > first.echo_us
            for distance, display in ((1000, first), (3500, second)):
                # Source: target/hostsim/README.md and its 5 ms POSIX scheduling budget.
                expected_ns = (distance * 2_000_000 + 171) // 343
                assert abs(display.echo_us * 1000 - expected_ns) <= 5_000_000
                assert display.distance_mm == distance
                assert display.measured_mm == pytest.approx(display.echo_us * 0.0343 * 10 / 2)
                fronts = [
                    f
                    for f in connection.frames
                    if isinstance(f.payload, Notice) and f.payload.pin == 25 and f.t_ns <= display.t_ns
                ]
                rise, fall = fronts[-2:]
                assert (rise.payload.level, fall.payload.level) == (1, 0)
                assert rise.payload.related_seq == fall.payload.related_seq == 0
                assert display.t_ns == fall.t_ns
                assert display.echo_us == (fall.t_ns - rise.t_ns) / 1000
            assert [frame.payload.value for frame in connection.sent if isinstance(frame.payload, Phys)] == [1000, 3500]
            assert connection.issue is None

    asyncio.run(scenario())


def test_phys_configuration_and_received_frames_share_device_fifo(monkeypatch):
    async def scenario():
        writer = Writer()
        connection, _, _ = connection_for(DEVICES, writer=writer)
        connection.session = replace(connection.session, capabilities=31)
        binding = connection.bindings["range"]
        blocked, release = asyncio.Event(), asyncio.Event()
        queued = asyncio.Queue()

        async def drain():
            blocked.set()
            await release.wait()

        async def ready():
            return None

        async def sync():
            return None

        original_step = connection._step

        def step(*args, **kwargs):
            job = original_step(*args, **kwargs)
            queued.put_nowait(job)
            return job

        monkeypatch.setattr(writer, "drain", drain)
        monkeypatch.setattr(connection, "wait_ready", ready)
        monkeypatch.setattr(connection, "synchronize", sync)
        monkeypatch.setattr(connection, "_step", step)
        async with asyncio.timeout(2):
            try:
                connection._step("range", Tick(), 100)
                await queued.get()
                await blocked.wait()
                connection.session = replace(connection.session, target_ns=101)
                setting = asyncio.create_task(connection.configure("range", "distance_mm", 3500))
                configured = await queued.get()
                rx = connection._step("range", Frame(1, 102, GpioOut(13, 1, 1, 0)), 102)
                await queued.get()
                assert not configured.done() and not rx.done()
                assert binding.device.model.distance_mm == binding.state.distance_mm == 1000
                assert [frame.payload.value for frame in writer.frames] == [1000]
            finally:
                release.set()
            await setting
            await settle(connection)
        assert binding.state.t_ns == 102 and binding.state.trigger_snapshot.level == 1
        assert binding.device.model.distance_mm == binding.state.distance_mm == 3500
        assert [frame.payload.value for frame in writer.frames] == [1000, 3500]
        assert connection.issue is None and not writer.closed

    asyncio.run(scenario())


def test_initial_phys_waits_for_device_fifo_before_ready(monkeypatch):
    async def scenario():
        async with asyncio.timeout(3), LinkServer(DEVICES, port=0, log=lambda _: None) as server:
            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            release, queued = asyncio.Event(), asyncio.Event()
            connection = await server.next_connection()
            blocker = asyncio.create_task(release.wait())
            connection.bindings["range"].pending = blocker
            original_step = connection._step

            def step(*args, **kwargs):
                job = original_step(*args, **kwargs)
                queued.set()
                return job

            monkeypatch.setattr(connection, "_step", step)
            try:
                assert isinstance((await read_frame(reader)).payload, Hello)
                writer.write(encode(Frame(0, 100, Hello(1, GPIO_COUNT, PWM_RANGE, 31))))
                for pin in range(GPIO_COUNT):
                    writer.write(encode(Frame(pin + 1, 100, GpioOut(pin, 0, 0, 0))))
                await writer.drain()
                request = await read_frame(reader)
                writer.write(encode(Frame(request.seq, 200, TimeSync(1, request.payload.host_ns))))
                await writer.drain()
                ready = asyncio.create_task(connection.wait_ready())
                queue_wait = asyncio.create_task(queued.wait())
                await asyncio.wait((ready, queue_wait), return_when=asyncio.FIRST_COMPLETED)
                assert queued.is_set() and not ready.done()
                assert not any(isinstance(f.payload, Phys) for f in connection.sent)
                assert connection.bindings["range"].state.distance_mm is None
                release.set()
                await blocker
                await ready
                await queue_wait
                assert (await read_frame(reader)).payload == Phys(13, 1, 1000)
                assert connection.issue is None
            finally:
                release.set()
                await blocker
                writer.close()
                await writer.wait_closed()

    asyncio.run(scenario())


def test_delayed_fifo_uses_actual_notice_marks_not_host_delivery_or_processing_time(monkeypatch):
    async def scenario():
        async with live_sensor() as (connection, target, _):
            release, blocked = asyncio.Event(), asyncio.Event()

            async def block():
                blocked.set()
                await release.wait()

            job = asyncio.create_task(block())
            await blocked.wait()
            connection.bindings["range"].pending = job
            arrivals = []
            original_route = connection._route

            def route(frame):
                if isinstance(frame.payload, Notice) and frame.payload.pin == 25:
                    arrivals.append((frame, monotonic_ns()))
                original_route(frame)

            monkeypatch.setattr(connection, "_route", route)
            try:
                await pulse(connection, target)
                await connection.wait_for(lambda _: len(arrivals) == 2)
                # Advance certified target coverage while both device steps remain queued.
                await connection.synchronize()
                watermark = connection.session.target_ns
                assert connection.displays["range"].echo_us is None
            finally:
                release.set()
            await job
            await connection.wait_for(lambda c: c.displays["range"].echo_us is not None)
            display = connection.displays["range"]
            rise, fall = (item[0] for item in arrivals)
            assert watermark > fall.t_ns
            assert display.t_ns == fall.t_ns
            assert display.echo_us == (fall.t_ns - rise.t_ns) / 1000
            assert display.measured_mm == pytest.approx(display.echo_us * 0.0343 * 10 / 2)
            assert connection.issue is None

    asyncio.run(scenario())


def test_no_phys_capability_rejects_setting_and_keeps_live_session(fake_handshake):
    async def scenario():
        async with asyncio.timeout(3), LinkServer(DEVICES, port=0, log=lambda _: None) as server:
            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            try:
                await fake_handshake(reader, writer)
                connection = await server.next_connection()
                await connection.wait_ready()
                for value in (2000, 3500):
                    with pytest.raises(ValueError, match="PHYS_NOT_NEGOTIATED"):
                        await connection.configure("range", "distance_mm", value)
                assert not any(isinstance(f.payload, Phys) for f in connection.sent)
                assert connection.bindings["range"].device.model.distance_mm == 1000
                # A fresh TIME_SYNC still works over the same socket after rejection.
                request = asyncio.create_task(connection.synchronize())
                frame = await read_frame(reader)
                assert isinstance(frame.payload, TimeSync)
                writer.write(encode(Frame(frame.seq, 300, TimeSync(1, frame.payload.host_ns))))
                await writer.drain()
                await request
                assert connection.issue is None and not connection.closed.is_set()
            finally:
                writer.close()
                await writer.wait_closed()

    asyncio.run(scenario())


@pytest.mark.parametrize("value", [19, 4001, 20.0, True, "1000", float("nan"), float("inf")])
def test_bad_distance_does_not_mutate_or_disconnect(value):
    async def scenario():
        async with live_sensor() as (connection, _, _):
            before = connection.bindings["range"].device.model
            count = len(connection.sent)
            with pytest.raises(ValueError, match="distance_mm"):
                await connection.configure("range", "distance_mm", value)
            assert connection.bindings["range"].device.model == before
            assert len(connection.sent) == count and connection.issue is None
            await connection.synchronize()

    asyncio.run(scenario())
