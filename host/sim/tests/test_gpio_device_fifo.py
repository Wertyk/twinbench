"""Controlled transport backpressure cannot reorder target-scheduled edges."""

import asyncio
from dataclasses import replace

import pytest

from twinbench.bench import Device
from twinbench_core.link import Frame, GpioIn, Notice
from twinbench_core.models import RotaryEncoder

from .test_i2c_runtime import Writer, connection_for, route, settle


@pytest.mark.parametrize("target_advanced", [False, True])
def test_rotation_count_and_notice_follow_the_device_fifo_when_send_blocks(monkeypatch, target_advanced):
    async def scenario():
        writer = Writer()
        connection, _, _ = connection_for((Device("encoder", RotaryEncoder(edge_ns=10, lead_ns=100)),), writer=writer)
        blocked, release = asyncio.Event(), asyncio.Event()
        queued = asyncio.Queue()

        async def drain():
            blocked.set()
            await release.wait()

        async def no_wait():
            return None

        original_step = connection._step

        def step(*args, **kwargs):
            job = original_step(*args, **kwargs)
            queued.put_nowait(job)
            return job

        monkeypatch.setattr(writer, "drain", drain)
        monkeypatch.setattr(connection, "wait_ready", no_wait)
        monkeypatch.setattr(connection, "synchronize", no_wait)
        monkeypatch.setattr(connection, "_step", step)
        connection.session = replace(connection.session, target_ns=100)
        async with asyncio.timeout(3):
            try:
                first = asyncio.create_task(connection.action("encoder", "rotate", steps=2, direction="cw"))
                await queued.get()
                await blocked.wait()
                second = asyncio.create_task(connection.action("encoder", "rotate", steps=1, direction="ccw"))
                await queued.get()
                notice = Frame(1, 205, Notice(1, 18, 0, 0))
                queued_notice = connection._step("encoder", notice, notice.t_ns)
                await queued.get()
                assert not queued_notice.done()
                assert len(writer.frames) == 1 and writer.frames[0].t_ns == 200
                assert connection.bindings["encoder"].state.phase == 3
                if target_advanced:
                    connection.session = replace(connection.session, target_ns=400)
            finally:
                release.set()
            await asyncio.gather(first, second, queued_notice)
            await settle(connection)
            assert len(writer.frames) == 1
            assert len(connection.session.queued_gpio) == 11
            assert connection.displays["encoder"].t_ns == 205
            assert connection.bindings["encoder"].state.position == 0
            for index in range(12):
                sent = writer.frames[index]
                route(
                    connection,
                    Frame(
                        index + 1,
                        max(connection.session.target_ns, sent.t_ns + 5),
                        Notice(1, sent.payload.pin, sent.payload.level, sent.seq),
                    ),
                )
                await settle(connection)
                assert len(connection.session.pending_gpio) <= 1
        frames = writer.frames
        assert len(frames) == 12 and all(isinstance(f.payload, GpioIn) for f in frames)
        assert [f.t_ns for f in frames] == list(range(200, 320, 10))
        assert [f.payload.pin for f in frames[:8]] == [18, 17, 18, 17] * 2
        assert [f.payload.pin for f in frames[8:]] == [17, 18, 17, 18]
        assert connection.displays["encoder"].t_ns == (400 if target_advanced else 315)
        assert connection.bindings["encoder"].state.position == 1
        assert connection.issue is None

    asyncio.run(scenario())


def test_configured_reconnect_snapshot_waits_for_sync_before_scheduling_decode():
    from twinbench.runtime import LinkServer, read_frame
    from twinbench_core.link import GPIO_COUNT, PWM_RANGE, GpioOut, Hello, TimeSync, encode
    from twinbench_core.models import SevenSegment

    async def scenario():
        model = SevenSegment(settle_ns=100_000_000_000)
        async with asyncio.timeout(3), LinkServer((Device("digit", model),), port=0, log=lambda _: None) as server:
            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            connection = await server.next_connection()
            try:
                assert isinstance((await read_frame(reader)).payload, Hello)
                writer.write(encode(Frame(0, 100, Hello(1, GPIO_COUNT, PWM_RANGE, 31))))
                for pin in range(GPIO_COUNT):
                    writer.write(encode(Frame(pin + 1, 100, GpioOut(pin, 0, int(pin in model.pins), 0))))
                await writer.drain()
                request = await read_frame(reader)
                assert isinstance(request.payload, TimeSync)
                writer.write(encode(Frame(request.seq, 200, TimeSync(1, request.payload.host_ns))))
                await writer.drain()
                await connection.wait_ready()
                await settle(connection)
                assert "digit" in connection._wakes and not connection._initial_wakes
                assert connection.issue is None
            finally:
                writer.close()
                await writer.wait_closed()

    asyncio.run(scenario())
