"""Silent target cancellation through the standard CMake-built POSIX twin."""

import asyncio

import pytest

from twinbench.bench import Device
from twinbench.runtime import Connection, LinkServer
from twinbench_core.link import Frame, I2cRequest, I2cResponse, Notice
from twinbench_core.models import Sht3x
from twinbench_core.session import I2C_HISTORY_LIMIT, I2C_PENDING_LIMIT

from .test_i2c_integration import DEADLINE_NS, target, verify_sht


@pytest.mark.parametrize("count", [9, 25])
@pytest.mark.parametrize("with_model", [False, True])
def test_cancel_stream_keeps_session_and_next_model_transaction_alive(twin_binary, monkeypatch, count, with_model):
    async def scenario():
        gate = asyncio.get_running_loop().create_future()
        original_reply, original_step = Connection._reply_i2c, Sht3x.step
        stepped, logs = [], []

        async def delayed_reply(self, request, effect, name=None):
            await asyncio.shield(gate)
            await original_reply(self, request, effect, name)

        def record_step(self, state, event, t_ns):
            if isinstance(event, Frame) and isinstance(event.payload, I2cRequest):
                stepped.append(event.seq)
            return original_step(self, state, event, t_ns)

        monkeypatch.setattr(Connection, "_reply_i2c", delayed_reply)
        monkeypatch.setattr(Sht3x, "step", record_step)
        async with (
            asyncio.timeout(10),
            LinkServer((Device("sensor", Sht3x()),), port=0, log=logs.append) as server,
            target(twin_binary, server.port) as twin,
        ):
            connection = await server.next_connection()
            await connection.wait_ready()
            if with_model:
                connection.bindings["sensor"].pending = gate
            try:
                cancelled = []
                for _ in range(count):
                    address = 68 if with_model else 69
                    seq = await twin.command(f"I2C_SENDRECV 1 {address} 1 {DEADLINE_NS} 6 2c06")
                    assert await twin.command(f"I2C_CANCEL {seq}") == seq
                    cancelled.append(seq)
                    await connection.wait_for(lambda c, seq=seq: c.session.target_seq == seq)
                    assert connection.issue is None and not connection.closed.is_set()
                    assert len(connection.session.pending_i2c) <= I2C_PENDING_LIMIT
                    assert len(connection.session.expired_i2c) <= I2C_HISTORY_LIMIT
                assert [f.seq for f in connection.frames if isinstance(f.payload, I2cRequest)] == cancelled
                assert not any(isinstance(f.payload, Notice) and f.payload.kind == 2 for f in connection.frames)
                assert not any(isinstance(f.payload, I2cResponse) for f in connection.sent)
                evicted = cancelled[:-I2C_PENDING_LIMIT]
                gate.set_result(None)
                while connection._jobs:
                    await asyncio.gather(*tuple(connection._jobs))
                assert not any(f.seq in evicted and isinstance(f.payload, I2cResponse) for f in connection.sent)
                assert all(any(f"I2C_REPLY_LATE seq={seq} " in line for line in logs) for seq in evicted)
                assert stepped == (cancelled[-I2C_PENDING_LIMIT:] if with_model else [])
                assert not connection.session.pending_i2c and not twin.completed

                seq, reply = await twin.transaction(f"I2C_SENDRECV 1 68 1 {DEADLINE_NS} 6 2c06")
                assert reply.status == 0
                verify_sht(reply.data, 25, 50)
                assert any(f.seq == seq and f.payload == reply for f in connection.sent)
                assert connection.issue is None and not connection.closed.is_set()
                assert await twin.command("DROPPED") == 0
                assert not twin.completed
            finally:
                if not gate.done():
                    gate.set_result(None)

    asyncio.run(scenario())
