"""Controlled model-step races across actions, wakeups and link observations."""

import asyncio
from typing import cast

import pytest

from twinbench.bench import Device
from twinbench.runtime import Connection, LinkServer, read_frame
from twinbench_core.link import Frame, GpioIn, GpioOut, Notice, TimeSync, decode, encode
from twinbench_core.models import INPUT_APPLIED, Led, Motion, Pir, PirState, Tick
from twinbench_core.session import CAP_GPIO, Session, SessionError


@pytest.mark.parametrize("source", ["frame", "action", "wake", "gap"])
def test_pir_step_keeps_all_effects_before_the_next_step(source, fake_handshake, monkeypatch) -> None:
    async def reply_sync(reader, writer, t_ns: int) -> None:
        request = await read_frame(reader)
        assert isinstance(request.payload, TimeSync)
        writer.write(encode(Frame(request.seq, t_ns, TimeSync(1, request.payload.host_ns))))
        await writer.drain()

    async def scenario() -> None:
        # Long target intervals keep automatic timers outside this test's deadline.
        hold_ns = 100_000_000_000
        start_ns = 200
        repeat_ns = start_ns + hold_ns
        expire_ns = start_ns + 3 * hold_ns
        blocked, release = asyncio.Event(), asyncio.Event()
        jobs: list[asyncio.Task] = []
        async with (
            asyncio.timeout(5),
            LinkServer(
                (Device("pir", Pir(21, hold_ns=hold_ns)), Device("led", Led(16))), port=0, log=lambda _: None
            ) as server,
        ):
            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            connection = await server.next_connection()
            try:
                seq = await fake_handshake(reader, writer)
                await connection.wait_ready()
                initial = asyncio.create_task(connection.action("pir", "motion"))
                jobs.append(initial)
                await reply_sync(reader, writer, start_ns)
                await initial
                assert (await read_frame(reader)).payload == GpioIn(21, 1)

                drain = connection.writer.drain

                async def delayed_drain() -> None:
                    if not blocked.is_set() and connection.sent[-1].payload == GpioIn(21, 0):
                        blocked.set()
                        await release.wait()
                    await drain()

                monkeypatch.setattr(connection.writer, "drain", delayed_drain)
                repeat = asyncio.create_task(connection.action("pir", "motion"))
                jobs.append(repeat)
                await reply_sync(reader, writer, repeat_ns)
                await blocked.wait()
                low = await read_frame(reader)
                assert low.payload == GpioIn(21, 0) and low.t_ns == repeat_ns

                if source in ("frame", "gap"):
                    seq = (seq + 1) % 2**32
                    notice = Frame(seq, expire_ns, Notice(INPUT_APPLIED, 21, 0, low.seq))
                    writer.write(encode(notice))
                    await writer.drain()
                else:
                    following = asyncio.create_task(
                        connection.action("pir", "motion") if source == "action" else connection._wake("pir")
                    )
                    jobs.append(following)
                    await reply_sync(reader, writer, expire_ns)

                # The RX loop must pass a pending device step and still validate
                # the next counted frame and service a TIME_SYNC reply.
                seq = (seq + (2 if source == "gap" else 1)) % 2**32
                observation = Frame(seq, expire_ns, GpioOut(16, 1, 1, 0))
                writer.write(encode(observation))
                await writer.drain()
                if source == "gap":
                    await connection.closed.wait()
                    assert connection.issue is not None and connection.issue.startswith("SEQ_GAP:")
                    assert connection.bindings["pir"].state.t_ns == repeat_ns
                    assert [f.payload for f in connection.sent if isinstance(f.payload, GpioIn)] == [
                        GpioIn(21, 1),
                        GpioIn(21, 0),
                    ]
                    return
                barrier = asyncio.create_task(connection.synchronize())
                jobs.append(barrier)
                await reply_sync(reader, writer, expire_ns)
                await barrier
                assert connection.session.target_seq == seq and observation in connection.frames
                await connection.wait_for(lambda c: c.displays["led"].value)
                state_while_blocked = connection.bindings["pir"].state
                release.set()
                await asyncio.gather(*jobs)
                pending = connection.bindings["pir"].pending
                assert pending is not None
                await pending

                tail = [await read_frame(reader), await read_frame(reader)]
                if source == "action":
                    tail.append(await read_frame(reader))
                inputs = [low, *tail]
                expected = [(repeat_ns, 0), (repeat_ns, 1), (expire_ns, 0)]
                if source == "action":
                    expected.append((expire_ns, 1))
                assert [(frame.t_ns, frame.payload.level) for frame in inputs] == expected
                assert isinstance(state_while_blocked, PirState)
                assert state_while_blocked.t_ns == repeat_ns and state_while_blocked.active
                state = connection.bindings["pir"].state
                assert isinstance(state, PirState) and state.active == (source == "action")
                assert connection.displays["pir"].value == state.active
                assert connection.issue is None
            finally:
                release.set()
                await asyncio.gather(*jobs, return_exceptions=True)
                writer.close()
                await writer.wait_closed()

    asyncio.run(scenario())


def test_buffered_frames_keep_their_order_before_a_resumed_action(fake_handshake) -> None:
    async def scenario() -> None:
        async with (
            asyncio.timeout(5),
            LinkServer((Device("pir", Pir(21, hold_ns=100_000_000_000)),), port=0, log=lambda _: None) as server,
        ):
            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            connection = await server.next_connection()
            action: asyncio.Task[None] | None = None
            try:
                seq = await fake_handshake(reader, writer)
                await connection.wait_ready()
                action = asyncio.create_task(connection.action("pir", "motion"))
                request = await read_frame(reader)
                assert isinstance(request.payload, TimeSync)
                first = Frame((seq + 1) % 2**32, 201, Notice(INPUT_APPLIED, 21, 0, 0))
                second = Frame((seq + 2) % 2**32, 202, Notice(INPUT_APPLIED, 21, 0, 0))
                # One buffered batch: the sync resumes action before frame jobs run.
                writer.write(
                    encode(Frame(request.seq, 200, TimeSync(1, request.payload.host_ns)))
                    + encode(first)
                    + encode(second)
                )
                await writer.drain()
                await action
                high = await read_frame(reader)
                assert high.payload == GpioIn(21, 1) and high.t_ns == second.t_ns
                state = connection.bindings["pir"].state
                assert isinstance(state, PirState) and state.applied == second and state.active
                assert connection.issue is None
            finally:
                if action is not None:
                    await asyncio.gather(action, return_exceptions=True)
                writer.close()
                await writer.wait_closed()

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["disconnect", "timeout", "cancel"])
def test_failed_or_cancelled_effect_aborts_queued_steps(failure) -> None:
    async def scenario() -> None:
        blocked, release = asyncio.Event(), asyncio.Event()
        wire: list[Frame] = []
        logs: list[str] = []

        class Writer:
            closed = False

            def write(self, data: bytes) -> None:
                wire.append(decode(data))

            async def drain(self) -> None:
                blocked.set()
                await release.wait()
                if failure == "disconnect":
                    raise BrokenPipeError("injected disconnect")
                raise TimeoutError("injected drain timeout")

            def close(self) -> None:
                self.closed = True

        writer = Writer()
        connection = Connection(
            asyncio.StreamReader(),
            cast(asyncio.StreamWriter, writer),
            (Device("pir", Pir(21, hold_ns=100)),),
            logs.append,
            3,
        )
        connection.session = Session(hello_sent=True, target_seq=0, capabilities=CAP_GPIO)
        async with asyncio.timeout(3):
            first = connection._step("pir", Motion(), 100)
            await blocked.wait()
            before = connection.bindings["pir"].state
            following = connection._step("pir", Tick(), 300)
            if failure == "cancel":
                first.cancel()
            else:
                release.set()
            results = await asyncio.gather(first, following, return_exceptions=True)
            assert all(isinstance(result, (SessionError, asyncio.CancelledError)) for result in results)
            assert connection.bindings["pir"].state is before
            assert [frame.payload for frame in wire] == [GpioIn(21, 1)]
            label = {
                "disconnect": "LINK_DISCONNECTED:",
                "timeout": "LINK_WRITE_FAILED:",
                "cancel": "MODEL_STEP_CANCELLED:",
            }[failure]
            assert connection.issue is not None and connection.issue.startswith(label)
            assert writer.closed and any("verdict=INCONCLUSIVE" in log for log in logs)

    asyncio.run(scenario())
