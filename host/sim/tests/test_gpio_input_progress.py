"""Autonomous target-clock probes and fault isolation on the real POSIX twin."""

import asyncio
from dataclasses import replace
from itertools import pairwise

import pytest

from twinbench.bench import Device
from twinbench.runtime import LinkServer, read_frame
from twinbench_core.link import Frame, GpioIn, Notice, TimeSync, encode
from twinbench_core.models import RotaryEncoder
from twinbench_core.timeline import Verdict, eventually

from .test_i2c_integration import target
from .test_i2c_runtime import connection_for


def test_automatic_probe_rechecks_interval_after_waiting_for_manual_sync(monkeypatch):
    async def scenario():
        now = 1000
        monkeypatch.setattr("twinbench.runtime.monotonic_ns", lambda: now)
        connection, _, _ = connection_for(())
        connection.session = replace(connection.session, target_ns=100)
        await connection._input(GpioIn(18, 0), 200)
        exchanges = []

        async def exchange():
            exchanges.append(now)

        monkeypatch.setattr(connection, "_exchange_sync", exchange)
        try:
            async with connection._sync_lock:
                probe = asyncio.create_task(connection._probe_inputs())
                # A caller finishes a sync before the scheduled probe gets the lock.
                connection.session = replace(connection.session, last_sync_ns=now)
            await probe
            assert not exchanges
            now += 100_000_000
            await connection._probe_inputs()
            assert exchanges == [now]
            connection.session = replace(connection.session, pending_gpio=())
            now += 100_000_000
            await connection._probe_inputs()
            assert exchanges == [now - 100_000_000]
        finally:
            connection._input_wake.cancel()

    asyncio.run(scenario())


@pytest.mark.parametrize("reply", [False, True])
def test_silent_input_window_probes_without_caller_and_reports_inconclusive(fake_handshake, reply):
    async def scenario():
        logs = []
        async with asyncio.timeout(6), LinkServer((), port=0, log=logs.append, timeout=0.5) as server:
            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            connection = await server.next_connection()
            try:
                await fake_handshake(reader, writer)
                await connection.wait_ready()
                await connection._input(GpioIn(18, 0), connection.session.target_ns + 1)
                assert isinstance((await read_frame(reader)).payload, GpioIn)
                request = await read_frame(reader)
                assert isinstance(request.payload, TimeSync)
                stamps = [request.payload.host_ns]
                while reply and not connection.closed.is_set():
                    # A responsive transport with a stalled target clock still expires.
                    writer.write(encode(Frame(request.seq, 200, TimeSync(1, request.payload.host_ns))))
                    await writer.drain()
                    try:
                        request = await read_frame(reader)
                    except asyncio.IncompleteReadError:
                        break
                    assert isinstance(request.payload, TimeSync)
                    stamps.append(request.payload.host_ns)
                await connection.closed.wait()
                assert all(b - a >= 100_000_000 for a, b in pairwise(stamps))
                reason = "GPIO_INPUT_TIMEOUT" if reply else "TIME_SYNC_FAILED"
                assert reason in connection.issue
                assert any(reason in line and "verdict=INCONCLUSIVE" in line for line in logs)
                assert (
                    eventually(connection.timeline(), lambda f: isinstance(f.payload, Notice)).verdict
                    == Verdict.INCONCLUSIVE
                )
            finally:
                writer.close()
                await writer.wait_closed()

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["stuck_high", "disconnect"])
def test_faulted_encoder_does_not_block_other_device_and_clear_applies_retained_input(twin_binary, kind):
    async def scenario():
        devices = (Device("encoder", RotaryEncoder()), Device("other", RotaryEncoder(a=1, b=2, button=3)))
        async with asyncio.timeout(10), LinkServer(devices, port=0, log=lambda _: None) as server:
            async with target(twin_binary, server.port) as twin:
                connection = await server.next_connection()
                await connection.wait_ready()
                for pin in (17, 18, 27, 1, 2, 3):
                    await twin.command(f"PUD {pin} 2")
                await connection.fault("encoder", "gpio", kind, 1, {"pin": 18})
                await connection.action("encoder", "rotate", steps=1, direction="cw")
                first = connection.session.pending_gpio[0]
                await connection.action("other", "rotate", steps=1, direction="cw")
                # No manual synchronize(): the connection must make its own progress.
                await connection.wait_for(lambda c: c.bindings["other"].state.position == 1, timeout=3)
                assert connection.issue is None and not connection.closed.is_set()
                assert not any(
                    isinstance(f.payload, Notice) and f.payload.related_seq == first.seq for f in connection.frames
                )
                other = [f for f in connection.sent if isinstance(f.payload, GpioIn) and f.payload.pin in (1, 2)]
                assert [f.payload.pin for f in other] == [2, 1, 2, 1]
                assert connection.bindings["encoder"].state.position == 0
                retained = [f for f in connection.sent if isinstance(f.payload, GpioIn) and f.payload.pin == 18][-1]
                await connection.fault("encoder", "gpio", "clear", 1, {"pin": 18})
                await connection.wait_for(
                    lambda c: c.applied.get(18) is not None and c.applied[18].payload.related_seq == retained.seq
                )
                await connection.action("encoder", "rotate", steps=1, direction="cw")
                await connection.wait_for(lambda c: c.bindings["encoder"].state.position == 1)
                assert connection.issue is None
            await connection.closed.wait()
            async with target(twin_binary, server.port):
                fresh = await server.next_connection()
                await fresh.wait_ready()
                assert not fresh.session.pending_gpio and not fresh.session.queued_gpio
                assert fresh.bindings["encoder"].state.position == 0

    asyncio.run(scenario())
