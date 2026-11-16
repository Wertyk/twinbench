"""Shell effect handling and FIFO tests, independent of session negotiation."""

import asyncio
from typing import cast

import pytest

from twinbench.bench import Device
from twinbench.runtime import Connection
from twinbench_core.link import GPIO_COUNT, Frame, I2cRequest, I2cResponse, Notice, decode
from twinbench_core.models import I2cDisplay, I2cReply, Led, Sht3x, Sht3xState
from twinbench_core.session import Session, SessionError
from twinbench_core.timeline import Verdict, eventually


class Writer:
    def __init__(self, failure=None):
        self.frames = []
        self.closed = False
        self.failure = failure

    def write(self, data):
        if self.failure == "write":
            raise BrokenPipeError("injected write failure")
        self.frames.append(decode(data))

    async def drain(self):
        if self.failure == "drain":
            raise ConnectionResetError("injected drain failure")
        if self.failure == "timeout":
            raise TimeoutError("injected drain timeout")

    def close(self):
        self.closed = True


def connection_for(devices, *, writer=None, base=0):
    logs, events = [], []
    connection = Connection(
        asyncio.StreamReader(),
        cast(asyncio.StreamWriter, writer or Writer()),
        devices,
        logs.append,
        1,
        lambda c, e: events.append(e),
    )
    connection.session = Session(
        hello_sent=True,
        target_seq=base,
        capabilities=7,
        snapshot_pins=frozenset(range(GPIO_COUNT)),
        offset_ns=0,
    )
    return connection, logs, events


def route(connection, frame):
    connection.session = connection.session.receive(frame, 1000)
    connection.frames.append(frame)
    connection._route(frame)


async def settle(connection):
    async with asyncio.timeout(2):
        while connection._jobs:
            await asyncio.gather(*tuple(connection._jobs), return_exceptions=True)


def test_i2c_routing_uses_bus_and_address_and_falls_back_to_nak():
    async def scenario():
        connection, logs, events = connection_for(
            (Device("one", Sht3x(1, 68, 10, 30)), Device("two", Sht3x(2, 68, 40, 70))),
            base=0xFFFFFFFE,
        )
        expected = []
        for index, (seq, bus, address) in enumerate(((0xFFFFFFFF, 1, 68), (0, 2, 68), (1, 3, 68), (2, 1, 69))):
            request = Frame(seq, 100 + index, I2cRequest(bus, address, 1, 6, b"\x2c\x06"))
            route(connection, request)
            await settle(connection)
            expected.append(seq)
            response = connection.sent[-1]
            assert response.seq == request.seq and response.t_ns == request.t_ns
            assert isinstance(response.payload, I2cResponse)
            assert response.payload.status == (0 if bus in (1, 2) and address == 68 else 1)
        assert [f.seq for f in connection.sent] == expected
        first, second = connection.sent[:2]
        assert first.payload.data != second.payload.data
        assert connection.session.next_seq == 0  # Replies do not consume host-owned sequence numbers.
        assert connection.issue is None and set(connection.displays) == {"one", "two"}
        assert all(isinstance(e.display, I2cDisplay) for e in events if e.kind == "display")
        assert len([e for e in events if e.kind == "i2c_reply"]) == 4
        assert any("TX I2C_XFER_RESP" in line for line in logs)

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["exception", "unknown", "missing", "duplicate", "seq", "length", "status"])
def test_bad_i2c_model_sends_nak_and_reports_model_error(failure, monkeypatch):
    def broken(self, state, event, t_ns):
        if failure == "exception":
            raise RuntimeError("injected sensor failure")
        reply = I2cReply(t_ns, event.seq, I2cResponse(0, b"123456"))
        effects = {
            "unknown": (object(),),
            "missing": (),
            "duplicate": (reply, reply),
            "seq": (I2cReply(t_ns, event.seq + 1, reply.payload),),
            "length": (I2cReply(t_ns, event.seq, I2cResponse(0, b"1")),),
            "status": (I2cReply(t_ns, event.seq, I2cResponse(3, b"")),),
        }
        return state, effects[failure]

    async def scenario():
        monkeypatch.setattr(Sht3x, "step", broken)
        connection, logs, _ = connection_for((Device("sensor", Sht3x()),), base=43)
        route(connection, Frame(44, 200, I2cRequest(1, 68, 1, 6, b"\x2c\x06")))
        await settle(connection)
        assert connection.sent == [Frame(44, 200, I2cResponse(1, b""))]
        assert connection.issue is not None and connection.issue.startswith("MODEL_ERROR: device=sensor")
        assert any("verdict=INCONCLUSIVE" in line for line in logs)
        assert eventually(connection.timeline(), lambda _: False).verdict == Verdict.INCONCLUSIVE
        assert connection.writer.closed

    asyncio.run(scenario())


def test_unknown_gpio_effect_is_never_silent(monkeypatch):
    async def scenario():
        monkeypatch.setattr(Led, "step", lambda self, state, event, t: (state, (object(),)))
        connection, logs, _ = connection_for((Device("led", Led(16)),))
        with pytest.raises(SessionError, match=r"MODEL_ERROR:.*Unknown effect type: object"):
            await connection._step("led", Frame(1, 100, Notice(1, 16, 0, 0)), 100)
        assert any("MODEL_ERROR:" in line and "verdict=INCONCLUSIVE" in line for line in logs)
        assert connection.writer.closed

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["write", "drain", "timeout"])
def test_i2c_send_failure_has_precise_inconclusive_label(failure):
    async def scenario():
        writer = Writer(failure)
        connection, logs, _ = connection_for((), writer=writer, base=34)
        route(connection, Frame(35, 200, I2cRequest(1, 99, 1, 1, b"")))
        await settle(connection)
        assert connection.issue.startswith("I2C_REPLY_FAILED: seq=35")
        assert writer.closed and any("verdict=INCONCLUSIVE" in line for line in logs)

    asyncio.run(scenario())


def test_i2c_steps_keep_state_and_effects_in_fifo_order(monkeypatch):
    async def scenario():
        writer = Writer()
        connection, _, _ = connection_for((Device("sensor", Sht3x()),), writer=writer)
        blocked, release = asyncio.Event(), asyncio.Event()

        async def drain():
            if len(writer.frames) == 1:
                blocked.set()
                await release.wait()

        monkeypatch.setattr(writer, "drain", drain)
        async with asyncio.timeout(3):
            try:
                route(connection, Frame(1, 100, I2cRequest(1, 68, 1, 0, b"\x2c\x06")))
                await blocked.wait()
                state = connection.bindings["sensor"].state
                assert isinstance(state, Sht3xState) and len(state.pending) == 6
                route(connection, Frame(2, 101, I2cRequest(1, 68, 1, 6, b"")))
                assert connection.bindings["sensor"].state is state and len(writer.frames) == 1
            finally:
                release.set()
            await settle(connection)
        assert [f.seq for f in writer.frames] == [1, 2]
        assert [f.payload for f in writer.frames] == [I2cResponse(0, b""), I2cResponse(0, state.pending)]
        assert connection.bindings["sensor"].state.pending == b"" and connection.issue is None

    asyncio.run(scenario())


def test_timeout_notice_is_observed_without_routing_to_gpio():
    async def scenario():
        connection, _, _ = connection_for((Device("led", Led(16)), Device("sensor", Sht3x())), base=59)
        states = [binding.state for binding in connection.bindings.values()]
        route(connection, Frame(60, 500, Notice(2, 255, 0, 59)))
        await settle(connection)
        assert [binding.state for binding in connection.bindings.values()] == states
        assert all(b.pending is None for b in connection.bindings.values())
        assert not connection.applied and not connection.sent

    asyncio.run(scenario())


@pytest.mark.parametrize("devices", [(), (Device("sensor", Sht3x()),)])
def test_buffered_expirations_beyond_history_bound_suppress_every_queued_reply(devices):
    async def scenario():
        connection, logs, _ = connection_for(devices)
        for index in range(20):
            seq, t_ns = 2 * index + 1, 100 + 2 * index
            route(connection, Frame(seq, t_ns, I2cRequest(1, 68, 1, 6, b"\x2c\x06")))
            route(connection, Frame(seq + 1, t_ns + 1, Notice(2, 255, 0, seq)))
        await settle(connection)
        assert len(connection.session.expired_i2c) == 8 and not connection.session.pending_i2c
        assert not connection.sent and not connection.displays and connection.issue is None
        assert len([line for line in logs if "I2C_REPLY_LATE" in line]) == 20

    asyncio.run(scenario())
