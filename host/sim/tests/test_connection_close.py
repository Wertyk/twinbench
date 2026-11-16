"""Real TCP backpressure must not keep a connection or its server alive."""

import asyncio
import socket

import pytest

import twinbench.scenario_run as runner
from twinbench.bench import Device
from twinbench.runtime import LinkServer, read_frame
from twinbench.signals import ShutdownSignals
from twinbench_core.link import Frame, I2cRequest, TimeSync, encode
from twinbench_core.models import Pcf8591
from twinbench_core.scenario import parse_scenario
from twinbench_core.timeline import Verdict, eventually


async def fill_output(connection, writer, seq, monkeypatch):
    """Send valid, sequential requests until an actual reply exceeds high water."""
    writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
    connection.writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1024)
    writer.transport.pause_reading()
    written = asyncio.Event()
    write = connection.writer.write

    def record(data):
        write(data)
        written.set()

    monkeypatch.setattr(connection.writer, "write", record)
    _, high = connection.writer.transport.get_write_buffer_limits()
    while connection.writer.transport.get_write_buffer_size() <= high:
        assert connection.issue is None
        written.clear()
        seq = (seq + 1) % 2**32
        writer.write(encode(Frame(seq, connection.session.target_ns + 1, I2cRequest(1, 0x48, 1, 512, b"\x00"))))
        await writer.drain()
        try:
            async with asyncio.timeout(2):
                await written.wait()
        except TimeoutError:
            pytest.fail(
                f"No reply: seq={seq} issue={connection.issue} buffered="
                f"{connection.writer.transport.get_write_buffer_size()} sent={len(connection.sent)}"
            )
    assert connection.writer.transport.get_write_buffer_size() > high
    assert connection._jobs


async def finish(connection, reader, writer):
    task = asyncio.create_task(connection.finish())
    request = await read_frame(reader)
    assert isinstance(request.payload, TimeSync)
    writer.write(encode(Frame(request.seq, connection.session.target_ns + 1, TimeSync(1, request.payload.host_ns))))
    await writer.drain()
    assert (await task).complete


@pytest.mark.parametrize("completed", [False, True])
@pytest.mark.parametrize("shutdown", ["close", "write_timeout", "server_exit", "cancel_run"])
def test_close_deadline_aborts_full_output_and_reaps_tasks(fake_handshake, monkeypatch, shutdown, completed):
    async def scenario():
        baseline = asyncio.all_tasks()
        logs = []
        async with asyncio.timeout(10):
            server = LinkServer((Device("adc", Pcf8591()),), port=0, timeout=0.1, log=logs.append)
            async with server:
                reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
                connection = await server.next_connection()
                host_socket = connection.writer.get_extra_info("socket")
                try:
                    seq = await fake_handshake(reader, writer, capabilities=7)
                    await connection.wait_ready()
                    if completed:
                        await finish(connection, reader, writer)
                    await fill_output(connection, writer, seq, monkeypatch)
                    jobs = set(connection._jobs) | set(server._tasks)
                    async with asyncio.timeout(0.8):
                        if shutdown == "close":
                            await connection.close()
                        elif shutdown == "write_timeout":
                            await connection.closed.wait()
                        elif shutdown == "server_exit":
                            await server.__aexit__()
                        else:
                            for job in server._tasks:
                                job.cancel()
                            await asyncio.gather(*server._tasks, return_exceptions=True)
                    assert connection.closed.is_set()
                    assert all(job.done() for job in jobs)
                    assert host_socket.fileno() == -1
                    assert connection.writer.transport.get_write_buffer_size() == 0
                    assert eventually(connection.timeline(), lambda _: True).verdict == Verdict.INCONCLUSIVE
                    failures = [line for line in logs if "LINK_CLOSE_TIMEOUT" in line]
                    assert len(failures) == 1 and "verdict=INCONCLUSIVE" in failures[0]
                    assert "transport=aborted" in failures[0]
                    assert connection.close_issue in connection.timeline().issue
                finally:
                    writer.transport.abort()
                    await writer.wait_closed()
            assert not (asyncio.all_tasks() - baseline)
            assert server._server.sockets == ()

    asyncio.run(scenario())


def test_normal_close_flushes_pending_frames_in_order(fake_handshake, monkeypatch):
    async def scenario():
        logs = []
        async with (
            asyncio.timeout(10),
            LinkServer((Device("adc", Pcf8591()),), port=0, timeout=1, log=logs.append) as server,
        ):
            reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
            connection = await server.next_connection()
            try:
                seq = await fake_handshake(reader, writer, capabilities=7)
                await connection.wait_ready()
                await finish(connection, reader, writer)
                first_reply = len(connection.sent)
                await fill_output(connection, writer, seq, monkeypatch)
                expected = b"".join(encode(frame) for frame in connection.sent[first_reply:])
                closing = asyncio.Event()
                close = connection.writer.close

                def record_close():
                    close()
                    closing.set()

                monkeypatch.setattr(connection.writer, "close", record_close)
                task = asyncio.create_task(connection.close())
                async with asyncio.timeout(2):
                    await closing.wait()
                    assert not connection.closed.is_set()
                    writer.transport.resume_reading()
                    assert await reader.read() == expected
                    await task
                assert not any("LINK_CLOSE_" in line for line in logs)
                assert connection.closed.is_set()
                assert connection.timeline().complete and connection.timeline().issue is None
                assert connection.writer.get_extra_info("socket").fileno() == -1
            finally:
                writer.transport.abort()
                await writer.wait_closed()

    asyncio.run(scenario())


def test_server_exit_rejects_an_accept_that_has_not_started(monkeypatch):
    async def scenario():
        baseline = asyncio.all_tasks()
        async with asyncio.timeout(2):
            server = LinkServer((), port=0, timeout=0.1, log=lambda _: None)
            accepted, release = asyncio.Event(), asyncio.Event()
            serve = server._serve

            async def pending(reader, writer):
                accepted.set()
                await release.wait()
                await serve(reader, writer)

            monkeypatch.setattr(server, "_serve", pending)
            async with server:
                close = server._server.close

                def closing():
                    close()
                    release.set()

                monkeypatch.setattr(server._server, "close", closing)
                reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
                await accepted.wait()
            try:
                assert await reader.read() == b""
                assert server._active is None
                assert not (asyncio.all_tasks() - baseline)
                assert server._server.sockets == ()
            finally:
                writer.close()
                await writer.wait_closed()

    asyncio.run(scenario())


def test_flush_failure_after_completed_scenario_is_logged_and_inconclusive(fake_handshake, monkeypatch, tmp_path):
    instances = []

    class Target:
        configuration = "Test TCP target"
        program_status = None

        def __init__(self, log, *, hcsr04):
            instances.append(self)
            self.server = None

        async def start(self, port):
            self.reader, self.writer = await asyncio.open_connection("127.0.0.1", port)
            self.seq = await fake_handshake(self.reader, self.writer, capabilities=7)
            self.connection = self.server._active

            async def respond():
                while True:
                    frame = await read_frame(self.reader)
                    assert isinstance(frame.payload, TimeSync)
                    self.writer.write(
                        encode(
                            Frame(frame.seq, self.connection.session.target_ns + 1, TimeSync(1, frame.payload.host_ns))
                        )
                    )
                    await self.writer.drain()

            self.task = asyncio.create_task(respond())

        async def program(self):
            pass

        async def health(self, *, force=False):
            pass

        async def close(self):
            assert self.connection.timeline().complete
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            await fill_output(self.connection, self.writer, self.seq, monkeypatch)

    enter = LinkServer.__aenter__

    async def track_server(self):
        instances[0].server = self
        return await enter(self)

    monkeypatch.setattr(runner, "TwinTarget", Target)
    monkeypatch.setattr(LinkServer, "__aenter__", track_server)

    async def scenario():
        baseline = asyncio.all_tasks()
        logs = []
        spec = parse_scenario(
            dict(
                name="Flush at completion",
                target="twin",
                steps=[],
                devices=[dict(name="adc", kind="pcf8591", bus=1, address=0x48)],
                checks=[dict(name="Snapshot", kind="eventually", condition=dict(kind="gpio", pin=16, level="low"))],
            )
        )
        async with asyncio.timeout(10):
            try:
                result = await runner.run_scenario(
                    spec, port=0, timeout=3, access=tmp_path, signals=ShutdownSignals(), log=logs.append
                )
                assert result.verdict == Verdict.INCONCLUSIVE
                assert "LINK_CLOSE_TIMEOUT" in result.reason
                assert sum("LINK_CLOSE_TIMEOUT" in line for line in logs) == 1
                assert instances[0].connection.closed.is_set()
                assert not (asyncio.all_tasks() - baseline)
            finally:
                instances[0].writer.transport.abort()
                await instances[0].writer.wait_closed()

    asyncio.run(scenario())
