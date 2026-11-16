"""Real TCP integration with tb_core and deliberately faulty Python targets."""

import asyncio
import socket
import struct

import pytest

from twinbench.bench import Device, load_bench
from twinbench.runtime import LinkServer, read_frame
from twinbench_core.link import GPIO_COUNT, PWM_RANGE, Frame, GpioIn, GpioOut, Hello, Notice, Pwm, TimeSync, encode
from twinbench_core.models import INPUT_APPLIED, Button, ButtonState, Led, LedState, Pir
from twinbench_core.session import SessionError
from twinbench_core.timeline import Verdict, eventually, never, within


def pressed(frame: Frame) -> bool:
    return (
        isinstance(frame.payload, Notice)
        and frame.payload.kind == INPUT_APPLIED
        and frame.payload.pin == 20
        and frame.payload.level == 0
    )


def lit(frame: Frame) -> bool:
    return (
        isinstance(frame.payload, GpioOut)
        and frame.payload.pin == 16
        and frame.payload.level == 1
        and frame.payload.select == 1
    )


def test_led_button_end_to_end_with_target_time_within(running_twin) -> None:
    async def scenario() -> None:
        async with running_twin() as (connection, twin):
            assert connection.sent[0].payload == Hello(2, GPIO_COUNT, PWM_RANGE, 31)
            assert connection.session.snapshot_pins == frozenset(range(GPIO_COUNT))
            for command in ("SELECT 20 0", "PUD 20 2", "EVENT 20 7 99 3", "SELECT 16 1", "WRITE 16 0"):
                await twin.command(command)
            await connection.action("button", "press")
            event = await twin.event()
            assert event[:5] == [7, 99, 20, 2, 0]
            await twin.command("WRITE 16 1")
            await connection.wait_for(lambda c: c.displays["led"].value)
            applied = connection.applied[20]
            assert applied.t_ns == event[-1]
            request = next(frame for frame in connection.sent if frame.payload == GpioIn(20, 0))
            assert applied.payload == Notice(INPUT_APPLIED, 20, 0, request.seq)
            assert applied.t_ns >= request.t_ns
            timeline = await connection.finish()
            assert timeline.complete and timeline.issue is None
            assert within(timeline, pressed, lit, 1_000_000_000).verdict == Verdict.PASS
            assert eventually(timeline, lit).verdict == Verdict.PASS
            state = connection.bindings["button"].state
            assert isinstance(state, ButtonState) and state.applied == applied
            led = connection.bindings["led"].state
            assert isinstance(led, LedState) and led.lit
            await connection.action("button", "release")
            event = await twin.event()
            assert event[:5] == [7, 99, 20, 1, 1]
            await twin.command("WRITE 16 0")
            await connection.wait_for(lambda c: not c.displays["led"].value)
            assert any(frame.payload == GpioIn(20, 2) for frame in connection.sent)

    asyncio.run(scenario())


def test_pir_wakeup_services_tick_and_pwm_is_retained(running_twin) -> None:
    async def scenario() -> None:
        async with running_twin((Device("pir", Pir(21, hold_ns=2_000_000)),)) as (connection, twin):
            await twin.command("PWM_SETUP 16 1024 50 1")
            await twin.command("PWM_DUTY 16 512")
            await connection.wait_for(lambda c: 16 in c.pwm and c.pwm[16].payload.duty == 512)
            await connection.action("pir", "motion")
            await connection.wait_for(lambda c: any(frame.payload == GpioIn(21, 0) for frame in c.sent))
            await connection.wait_for(lambda c: c.applied.get(21) is not None and c.applied[21].payload.level == 0)
            inputs = [frame for frame in connection.sent if isinstance(frame.payload, GpioIn)]
            assert [frame.payload.level for frame in inputs] == [1, 0]
            assert inputs[1].t_ns >= inputs[0].t_ns + 2_000_000
            assert not connection.displays["pir"].value
            assert connection.issue is None

    asyncio.run(scenario())


def test_button_bounce_services_all_effects_in_order(running_twin) -> None:
    async def scenario() -> None:
        async with running_twin((Device("button", Button(20, bounce_ns=(1_000_000, 2_000_000))),)) as (connection, _):
            await connection.action("button", "press")
            await connection.wait_for(
                lambda c: len(c.applied) == 1 and len([f for f in c.sent if isinstance(f.payload, GpioIn)]) == 3
            )
            inputs = [frame for frame in connection.sent if isinstance(frame.payload, GpioIn)]
            assert [frame.payload.level for frame in inputs] == [0, 2, 0]
            assert [frame.seq for frame in connection.sent] == list(range(len(connection.sent)))
            assert inputs[1].t_ns >= inputs[0].t_ns + 1_000_000
            assert inputs[2].t_ns >= inputs[0].t_ns + 2_000_000

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "failure, expected",
    [
        ("gap", "SEQ_GAP"),
        ("version", "INCOMPATIBLE_VERSION"),
        ("bad", "BAD_FRAME"),
        ("eof", "LINK_DISCONNECTED"),
        ("reset", "LINK_DISCONNECTED"),
        ("truncated", "TRUNCATED_FRAME"),
        ("stalled", "FRAME_TIMEOUT"),
        ("sync_timeout", "TIME_SYNC_FAILED"),
    ],
)
def test_faulty_targets_are_inconclusive(failure: str, expected: str, bench_path, fake_handshake) -> None:
    async def scenario() -> None:
        logs: list[str] = []
        async with (
            asyncio.timeout(5),
            LinkServer(load_bench(bench_path), port=0, log=logs.append, timeout=0.2) as server,
        ):
            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            connection = await server.next_connection()
            try:
                seq = await fake_handshake(reader, writer)
                await connection.wait_ready()
                # A real witness must not hide later infrastructure loss.
                writer.write(encode(Frame((seq + 1) % 2**32, 201, Notice(INPUT_APPLIED, 20, 0, 8))))
                writer.write(encode(Frame((seq + 2) % 2**32, 202, GpioOut(16, 1, 1, 0))))
                await writer.drain()
                await connection.wait_for(lambda c: c.displays["led"].value)
                barrier = asyncio.create_task(connection.finish())
                request = await read_frame(reader)
                assert isinstance(request.payload, TimeSync)
                writer.write(encode(Frame(request.seq, 203, TimeSync(1, request.payload.host_ns))))
                await writer.drain()
                before_failure = await barrier
                assert within(before_failure, pressed, lit, 1_000_000).verdict == Verdict.PASS
                if failure == "gap":
                    writer.write(encode(Frame((seq + 4) % 2**32, 203, GpioOut(16, 0, 1, 0))))
                elif failure in ("bad", "version"):
                    data = bytearray(encode(Frame((seq + 3) % 2**32, 203, GpioOut(16, 0, 1, 0))))
                    data[2 if failure == "version" else 0] ^= 0x80
                    writer.write(data)
                elif failure == "eof":
                    writer.close()
                elif failure == "reset":
                    peer_socket = writer.get_extra_info("socket")
                    peer_socket.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                    writer.close()
                elif failure in ("truncated", "stalled"):
                    writer.write(b"T")
                    await writer.drain()
                    if failure == "truncated":
                        writer.close()
                else:
                    with pytest.raises(SessionError, match="TIME_SYNC_FAILED"):
                        await connection.synchronize()
                if not writer.is_closing():
                    await writer.drain()
                await connection.closed.wait()
                assert connection.issue is not None
                assert connection.issue.startswith(expected)
                timeline = connection.timeline()
                assert timeline.complete and any(lit(frame) for frame in timeline.frames)
                for result in (
                    within(timeline, pressed, lit, 1_000_000),
                    eventually(timeline, lit),
                    never(timeline, lit),
                ):
                    assert result.verdict == Verdict.INCONCLUSIVE
                assert any("verdict=INCONCLUSIVE" in log for log in logs)
                assert any(expected in log for log in logs)
            finally:
                writer.close()
                await writer.wait_closed()

    asyncio.run(scenario())


def test_initial_incompatible_version_is_reported_before_payload_arrives(bench_path) -> None:
    async def scenario() -> None:
        async with asyncio.timeout(3), LinkServer(load_bench(bench_path), port=0, log=lambda _: None) as server:
            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            connection = await server.next_connection()
            try:
                await read_frame(reader)  # Host HELLO arrives first.
                raw = bytearray(encode(Frame(9, 100, Hello(1, GPIO_COUNT, PWM_RANGE, 3))))
                raw[2] = 2
                writer.write(raw[:18])
                await writer.drain()
                await connection.closed.wait()
                with pytest.raises(SessionError, match="INCOMPATIBLE_VERSION"):
                    await connection.wait_ready()
                assert connection.timeline().issue is not None
            finally:
                writer.close()
                await writer.wait_closed()

    asyncio.run(scenario())


def test_snapshot_pwm_input_applied_and_timestamp_batch_completion(bench_path, fake_handshake) -> None:
    async def scenario() -> None:
        async with asyncio.timeout(5), LinkServer(load_bench(bench_path), port=0, log=lambda _: None) as server:
            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            connection = await server.next_connection()
            try:
                seq = await fake_handshake(reader, writer)
                await connection.wait_ready()
                assert connection.pwm[16].payload == Pwm(16, PWM_RANGE, 256, 50, 1)
                action = asyncio.create_task(connection.action("button", "press"))
                request = await read_frame(reader)
                assert isinstance(request.payload, TimeSync)
                writer.write(encode(Frame(request.seq, 300, TimeSync(1, request.payload.host_ns))))
                await writer.drain()
                await action
                gpio = await read_frame(reader)
                assert gpio.payload == GpioIn(20, 0) and gpio.t_ns == 300
                # Deliberately later than requested time; this is the trigger oracle.
                writer.write(encode(Frame((seq + 1) % 2**32, 1000, Notice(INPUT_APPLIED, 20, 0, gpio.seq))))
                writer.write(encode(Frame((seq + 2) % 2**32, 1020, GpioOut(16, 1, 1, 0))))
                await writer.drain()
                await connection.wait_for(lambda c: c.displays["led"].value)
                assert connection.applied[20].t_ns == 1000
                finish = asyncio.create_task(connection.finish())
                request = await read_frame(reader)
                assert isinstance(request.payload, TimeSync)
                # A later frame at the barrier timestamp must not enter coverage.
                writer.write(encode(Frame(request.seq, 1100, TimeSync(1, request.payload.host_ns))))
                writer.write(encode(Frame((seq + 3) % 2**32, 1100, GpioOut(16, 0, 1, 0))))
                await writer.drain()
                timeline = await finish
                assert timeline.end_ns == 1099 and timeline.complete
                assert all(frame.t_ns < 1100 for frame in timeline.frames)
                assert within(timeline, pressed, lit, 25).verdict == Verdict.PASS
                await connection.close()
            finally:
                writer.close()
                await writer.wait_closed()

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["silent", "snapshot", "oversize", "empty_payload_eof"])
def test_incomplete_handshakes_and_headers_have_bounded_failure(failure: str, bench_path) -> None:
    async def scenario() -> None:
        async with (
            asyncio.timeout(3),
            LinkServer(load_bench(bench_path), port=0, log=lambda _: None, timeout=0.1) as server,
        ):
            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            connection = await server.next_connection()
            try:
                await read_frame(reader)
                raw = encode(Frame(123, 100, Hello(1, GPIO_COUNT, PWM_RANGE, 3)))
                if failure == "snapshot":
                    writer.write(raw)
                    await writer.drain()
                    request = await read_frame(reader)
                    assert isinstance(request.payload, TimeSync)
                    writer.write(encode(Frame(request.seq, 200, TimeSync(1, request.payload.host_ns))))
                    expected = "INCOMPLETE_SNAPSHOT"
                elif failure == "oversize":
                    header = bytearray(raw[:18])
                    header[16:18] = (1025).to_bytes(2, "little")
                    writer.write(header)
                    expected = "BAD_FRAME"
                elif failure == "empty_payload_eof":
                    writer.write(raw[:18])
                    await writer.drain()
                    writer.close()
                    expected = "TRUNCATED_FRAME"
                else:
                    expected = "HANDSHAKE_FAILED"
                if not writer.is_closing():
                    await writer.drain()
                await connection.closed.wait()
                assert connection.issue is not None and expected in connection.issue
                with pytest.raises(SessionError):
                    await connection.wait_ready()
                assert eventually(connection.timeline(), lit).verdict == Verdict.INCONCLUSIVE
            finally:
                writer.close()
                await writer.wait_closed()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "payload", [Pwm(16, PWM_RANGE, 1, 50, 1), Notice(INPUT_APPLIED, 20, 0, 0), GpioOut(0, 0, 0, 0)]
)
def test_snapshot_order_failure_is_inconclusive(payload, bench_path) -> None:
    async def scenario() -> None:
        logs: list[str] = []
        async with asyncio.timeout(3), LinkServer(load_bench(bench_path), port=0, log=logs.append) as server:
            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            connection = await server.next_connection()
            try:
                await read_frame(reader)
                for frame in (
                    Frame(70, 100, Hello(1, GPIO_COUNT, PWM_RANGE, 3)),
                    Frame(71, 100, GpioOut(0, 0, 0, 0)),
                    Frame(72, 100, payload),
                ):
                    writer.write(encode(frame))
                await writer.drain()
                await connection.closed.wait()
                assert connection.issue is not None and connection.issue.startswith("SNAPSHOT_ORDER:")
                assert any(log.startswith("ERROR SNAPSHOT_ORDER:") and "verdict=INCONCLUSIVE" in log for log in logs)
                assert eventually(connection.timeline(), lit).verdict == Verdict.INCONCLUSIVE
            finally:
                writer.close()
                await writer.wait_closed()

    asyncio.run(scenario())


@pytest.mark.parametrize("source", ["frame", "action"])
def test_model_exception_has_its_own_label(source, bench_path, fake_handshake, monkeypatch) -> None:
    def broken_step(*args):
        raise ValueError("injected model failure")

    async def scenario() -> None:
        logs: list[str] = []
        async with asyncio.timeout(3), LinkServer(load_bench(bench_path), port=0, log=logs.append) as server:
            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            connection = await server.next_connection()
            try:
                seq = await fake_handshake(reader, writer)
                await connection.wait_ready()
                if source == "frame":
                    monkeypatch.setattr(Led, "step", broken_step)
                    writer.write(encode(Frame((seq + 1) % 2**32, 201, GpioOut(16, 1, 1, 0))))
                    await writer.drain()
                else:
                    monkeypatch.setattr(Button, "step", broken_step)
                    action = asyncio.create_task(connection.action("button", "press"))
                    request = await read_frame(reader)
                    assert isinstance(request.payload, TimeSync)
                    writer.write(encode(Frame(request.seq, 201, TimeSync(1, request.payload.host_ns))))
                    await writer.drain()
                    with pytest.raises(SessionError, match=r"^MODEL_ERROR:"):
                        await action
                await connection.closed.wait()
                assert connection.issue is not None and connection.issue.startswith("MODEL_ERROR:")
                assert "injected model failure" in connection.issue
                assert any(log.startswith("ERROR MODEL_ERROR:") and "verdict=INCONCLUSIVE" in log for log in logs)
                assert eventually(connection.timeline(), lit).verdict == Verdict.INCONCLUSIVE
            finally:
                writer.close()
                await writer.wait_closed()

    asyncio.run(scenario())
