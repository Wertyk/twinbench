"""Fault control validation and deterministic device FIFO interleavings."""

import asyncio
from dataclasses import replace

import pytest

from twinbench.bench import Device
from twinbench.fault_control import validate_fault
from twinbench.runtime import LinkServer, read_frame
from twinbench_core.faults import SensorFaults, SetSensorFault
from twinbench_core.link import Fault, Frame, I2cRequest, TimeSync, encode
from twinbench_core.models import Bh1750, Button, Drv8833, I2cReply, Led, Sg90, Sht3x

from .test_i2c_runtime import connection_for, route


@pytest.mark.parametrize(
    "model,scope,kind,seed,parameters",
    [
        (Led(16), "model", "noise", 1, {"field": "temperature_c", "value": 1}),
        (Sht3x(), "model", "noise", 1, {"field": "illuminance_lux", "value": 1}),
        (Sht3x(), "model", "stuck", 1, {"field": "temperature_c", "value": 200}),
        (Sht3x(), "model", "noise", 1, {"field": "temperature_c", "value": True}),
        (Sht3x(), "model", "noise", 1, {"field": "temperature_c", "value": float("nan")}),
        (Sht3x(), "model", "stretch", 1, {"delay_ns": 0}),
        (Sht3x(), "model", "stretch", 1, {"delay_ns": True}),
        (Sht3x(), "model", "unknown", 1, {}),
        (Sht3x(), "model", "silence", -1, {}),
        (Sht3x(), "model", "clear", True, {}),
        (Sht3x(), "model", "clear", 2**64, {}),
        (Button(), "model", "bounce", 1, {"offsets_ns": [1]}),
        (Button(), "model", "bounce", 1, {"offsets_ns": [2, 1]}),
        (Button(), "gpio", "stuck_high", 1, {"pin": 19}),
        (Sg90(), "gpio", "stuck_high", 1, {}),
        (Drv8833(), "gpio", "disconnect", 1, {}),
        (Led(16), "i2c", "nak", 1, {}),
        (Sht3x(), "gpio", "stuck_high", 1, {}),
        (Sht3x(), "i2c", "stuck_high", 1, {}),
        (Sht3x(), "i2c", "nak", 1, {"ignored": 1}),
        (Sht3x(), "other", "clear", 1, {}),
    ],
)
def test_bad_faults_are_rejected_before_changing_the_connection(model, scope, kind, seed, parameters):
    async def scenario():
        connection, _, _ = connection_for((Device("device", model),))
        before = connection.bindings["device"].state
        with pytest.raises(ValueError):
            await connection.fault("device", scope, kind, seed, parameters)
        assert connection.issue is None and not connection.writer.closed
        assert connection.bindings["device"].state == before and not connection.sent

    asyncio.run(scenario())


@pytest.mark.parametrize("fault_first", [True, False])
def test_fault_and_settings_merge_only_inside_fifo(fault_first, monkeypatch):
    async def scenario():
        model = Sht3x(temperature_c=10, humidity_pct=30)
        connection, logs, events = connection_for((Device("sensor", model),))
        binding = connection.bindings["sensor"]
        gate = asyncio.get_running_loop().create_future()
        binding.pending = gate
        queued = asyncio.Queue()
        original_step = connection._step

        def step(*args, **kwargs):
            job = original_step(*args, **kwargs)
            queued.put_nowait(job)
            return job

        async def barrier():
            return None

        monkeypatch.setattr(connection, "wait_ready", barrier)
        monkeypatch.setattr(connection, "synchronize", barrier)
        monkeypatch.setattr(connection, "_step", step)
        connection.session = replace(connection.session, target_ns=100)
        jobs = []
        async with asyncio.timeout(3):
            try:
                operations = [
                    lambda: connection.fault("sensor", "model", "noise", 42, {"field": "temperature_c", "value": 5}),
                    lambda: connection.configure("sensor", "temperature_c", 22.5),
                ]
                if not fault_first:
                    operations.reverse()
                operations += [
                    lambda: connection.fault("sensor", "model", "stuck", 77, {"field": "humidity_pct", "value": 65}),
                    lambda: connection.configure("sensor", "humidity_pct", 40),
                ]
                for operation in operations:
                    jobs.append(asyncio.create_task(operation()))
                    reservation = asyncio.create_task(queued.get())
                    done, _ = await asyncio.wait((jobs[-1], reservation), return_when=asyncio.FIRST_COMPLETED)
                    assert reservation in done, "Command completed without joining the device FIFO"
                    queued_step = reservation.result()
                    assert not queued_step.done()
                assert binding.device.model == model and binding.state.t_ns == 0
                assert binding.running.wrapped_state is None
                assert not any(event.kind == "fault" for event in events)
                request = Frame(1, 101, I2cRequest(1, 68, 1, 6, b"\x2c\x06"))
                route(connection, request)
            finally:
                gate.set_result(None)
            await asyncio.gather(*jobs)
            await binding.pending
        configured = replace(model, temperature_c=22.5, humidity_pct=40)
        reference = SensorFaults(configured)
        state = reference.initial_state(42)
        state, _ = reference.step(state, SetSensorFault("temperature_c", "noise", 5), 100)
        state, _ = reference.step(state, SetSensorFault("humidity_pct", "stuck", 65), 100)
        _, effects = reference.step(state, request, request.t_ns)
        expected = next(effect.payload for effect in effects if isinstance(effect, I2cReply))
        assert connection.sent[-1].payload == expected
        assert binding.device.model == configured and connection.issue is None
        assert len([event for event in events if event.kind == "fault"]) == 2
        assert any("seed=42" in line for line in logs)

    asyncio.run(scenario())


def test_capability_error_does_not_send_fault_or_break_session(fake_handshake):
    async def scenario():
        async with asyncio.timeout(3), LinkServer((Device("button", Button()),), port=0, log=lambda _: None) as server:
            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            connection = await server.next_connection()
            try:
                await fake_handshake(reader, writer)
                await connection.wait_ready()

                async def respond():
                    while True:
                        request = await read_frame(reader)
                        assert isinstance(request.payload, TimeSync), "Unsupported target received a FAULT"
                        writer.write(encode(Frame(request.seq, 300, TimeSync(1, request.payload.host_ns))))
                        await writer.drain()

                responder = asyncio.create_task(respond())
                before = list(connection.sent)
                try:
                    with pytest.raises(ValueError, match="FAULT_NOT_NEGOTIATED"):
                        await connection.fault("button", "gpio", "stuck_high", 1)
                    assert connection.sent == before and connection.issue is None
                    assert (await connection.synchronize()).t_ns == 300
                finally:
                    responder.cancel()
                    await asyncio.gather(responder, return_exceptions=True)
            finally:
                writer.close()
                await writer.wait_closed()

    asyncio.run(scenario())


def test_target_binding_and_core_parameter_names():
    direction = validate_fault(Device("motor", Drv8833()), "gpio", "stuck_low", 0, {"pin": 10})
    assert direction.payload.resource == 10
    sensor = validate_fault(Device("light", Bh1750()), "model", "noise", 1, {"field": "illuminance_lux", "value": 2})
    assert sensor.event == SetSensorFault("illuminance_lux", "noise", 2, seed=1)


@pytest.mark.parametrize("model", [Sg90(), Drv8833()])
def test_pwm_fault_is_rejected_by_validation(model):
    with pytest.raises(ValueError, match="PWM"):
        validate_fault(Device("pwm", model), "gpio", "stuck_high", 42, {})


def test_unknown_device_is_a_command_error():
    async def scenario():
        connection, _, _ = connection_for(())
        with pytest.raises(ValueError, match="Unknown device"):
            await connection.fault("missing", "model", "silence", 0)
        assert connection.issue is None

    asyncio.run(scenario())


def test_target_fault_waits_behind_the_device_fifo(monkeypatch):
    async def scenario():
        connection, _, events = connection_for((Device("led", Led(16)),))
        connection.session = replace(connection.session, capabilities=23)
        gate = asyncio.get_running_loop().create_future()
        binding = connection.bindings["led"]
        binding.pending = gate
        queued = asyncio.Event()
        original = connection._step

        def step(*args, **kwargs):
            job = original(*args, **kwargs)
            queued.set()
            return job

        async def ready():
            return None

        async def sync():
            return Frame(1, 100, TimeSync(1, 0))

        monkeypatch.setattr(connection, "wait_ready", ready)
        monkeypatch.setattr(connection, "synchronize", sync)
        monkeypatch.setattr(connection, "_step", step)
        async with asyncio.timeout(3):
            job = asyncio.create_task(connection.fault("led", "gpio", "stuck_high", 42))
            try:
                reservation = asyncio.create_task(queued.wait())
                done, _ = await asyncio.wait((job, reservation), return_when=asyncio.FIRST_COMPLETED)
                assert reservation in done, "Target fault bypassed the device FIFO"
                assert not job.done() and not connection.sent and not connection.target_faults
                assert not any(event.kind == "fault" for event in events)
            finally:
                gate.set_result(None)
            await job
        assert [frame.payload for frame in connection.sent] == [Fault(1, 16, 0, 2)]
        assert connection.issue is None

    asyncio.run(scenario())
