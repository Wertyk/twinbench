"""Concurrent sensor settings merge when their queued device steps apply."""

import asyncio
from dataclasses import replace

import pytest

from twinbench.bench import Device
from twinbench_core.link import Frame, I2cRequest
from twinbench_core.models import Sht3x

from .test_i2c_runtime import Writer, connection_for, route, settle


@pytest.mark.parametrize(
    "settings",
    [
        (("temperature_c", 22.5), ("humidity_pct", 65.0)),
        (("humidity_pct", 65.0), ("temperature_c", 22.5)),
    ],
)
def test_configure_merges_fields_after_waiting_in_device_fifo(settings, monkeypatch):
    async def scenario():
        initial = Sht3x(bus=2, address=0x45, temperature_c=10, humidity_pct=30)
        writer = Writer()
        connection, logs, _ = connection_for((Device("sensor", initial),), writer=writer)
        binding = connection.bindings["sensor"]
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
        async with asyncio.timeout(3):
            try:
                route(connection, Frame(1, 100, I2cRequest(initial.bus, initial.address, 1, 0, b"\x2c\x06")))
                await blocked.wait()
                state = binding.state
                connection.session = replace(connection.session, target_ns=101)
                monkeypatch.setattr(connection, "_step", step)
                first = asyncio.create_task(connection.configure("sensor", *settings[0]))
                first_step = await queued.get()
                second = asyncio.create_task(connection.configure("sensor", *settings[1]))
                second_step = await queued.get()
                assert binding.pending is second_step
                assert not first_step.done() and not second_step.done()
                assert binding.device.model == initial and binding.state is state
            finally:
                release.set()
            await asyncio.gather(first, second)
            await settle(connection)

        assert binding.device.model == replace(initial, temperature_c=22.5, humidity_pct=65.0)
        assert binding.state == replace(state, t_ns=101)
        assert connection.issue is None
        assert [line for line in logs if " CONFIG " in line] == [
            f"t_ns=101 CONFIG sensor {field}={value}" for field, value in settings
        ]

    asyncio.run(scenario())
