"""CLI listener discovery and bounded signal shutdown without either peer."""

import asyncio
import json
import os
import re
import signal
import socket
import sys

import pytest
from typer.testing import CliRunner
from websockets.asyncio.client import connect

from twinbench.cli import app
from twinbench.runtime import read_frame


def test_up_help_and_validation(bench_path):
    result = CliRunner().invoke(app, ["up", "--help"])
    assert result.exit_code == 0
    for text in ("127.0.0.1", "8000", "4242", "/ws", "--http-port", "--timeout", "SIGINT/SIGTERM"):
        assert text in result.output
    for value in ("0", "-1", "nan", "inf"):
        result = CliRunner().invoke(app, ["up", "--bench", str(bench_path), "--timeout", value])
        assert result.exit_code == 2 and "positive finite" in result.output


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("peer", ["none", "browser", "handshake", "ready"])
def test_up_starts_without_target_and_stops_by_signal(bench_path, fake_handshake, sig, peer):
    async def scenario():
        async with asyncio.timeout(8):
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                "from twinbench.cli import main; main()",
                "up",
                "--bench",
                str(bench_path),
                "--port",
                "0",
                "--http-port",
                "0",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            errors = asyncio.create_task(process.stderr.read())
            writer = ws = None
            try:
                link_line = (await process.stdout.readline()).decode()
                http_line = (await process.stdout.readline()).decode()
                link = re.fullmatch(r"Link listening on 127\.0\.0\.1:(\d+)\n", link_line)
                http = re.fullmatch(
                    r"HTTP listening on http://127\.0\.0\.1:(\d+); WebSocket ws://127\.0\.0\.1:\1/ws\n", http_line
                )
                assert link and http, (link_line, http_line, await errors if process.returncode else "")
                if peer == "browser":
                    ws = await connect(f"ws://127.0.0.1:{http[1]}/ws")
                    assert json.loads(await ws.recv())["session"]["status"] == "waiting"
                elif peer in ("handshake", "ready"):
                    reader, writer = await asyncio.open_connection("127.0.0.1", int(link[1]))
                    if peer == "handshake":
                        await read_frame(reader)
                    else:
                        await fake_handshake(reader, writer)
                process.send_signal(sig)
                async with asyncio.timeout(2):
                    assert await process.wait() == 0
                stderr = await errors
                assert stderr == b"", stderr.decode()
                assert b"SERVER_STOPPED verdict=INCONCLUSIVE" in await process.stdout.read()
            finally:
                if ws is not None:
                    await ws.close()
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                if process.returncode is None:
                    process.terminate()
                await process.wait()
                await errors

    asyncio.run(scenario())


@pytest.mark.parametrize("option", ["--port", "--http-port"])
def test_up_occupied_port_reports_inconclusive(bench_path, option):
    async def scenario():
        with socket.create_server(("127.0.0.1", 0)) as listener:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                "from twinbench.cli import main; main()",
                "up",
                "--bench",
                str(bench_path),
                "--port",
                "0",
                "--http-port",
                "0",
                option,
                str(listener.getsockname()[1]),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                async with asyncio.timeout(3):
                    stdout, stderr = await process.communicate()
                assert process.returncode == 2
                assert b"SERVER_FAILED" in stderr and b"verdict=INCONCLUSIVE" in stderr
                assert b"Traceback" not in stdout + stderr
            finally:
                if process.returncode is None:
                    process.terminate()
                async with asyncio.timeout(2):
                    await process.wait()

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["double", "late"])
def test_repeated_sigint_finishes_cleanly(bench_path, phase):
    async def scenario():
        script = "from twinbench.cli import main; main()"
        if phase == "late":
            # Gate process finalization after asyncio.run and the up command returned.
            script = (
                "import atexit, os\n"
                "def finalizing():\n"
                "    os.write(1, b'ATEXIT_READY\\n')\n"
                "    os.read(0, 1)\n"
                "atexit.register(finalizing)\n" + script
            )
        async with asyncio.timeout(8):
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                script,
                "up",
                "--bench",
                str(bench_path),
                "--port",
                "0",
                "--http-port",
                "0",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            errors = asyncio.create_task(process.stderr.read())
            logs = []
            try:
                logs.append(await process.stdout.readline())
                http_line = await process.stdout.readline()
                logs.append(http_line)
                port = re.search(rb"http://127\.0\.0\.1:(\d+)", http_line)[1].decode()
                async with connect(f"ws://127.0.0.1:{port}/ws") as ws:
                    await ws.recv()
                    process.send_signal(signal.SIGINT)
                    if phase == "double":
                        sent = asyncio.get_running_loop().create_future()

                        def interrupt_again():
                            try:
                                process.send_signal(signal.SIGINT)
                                sent.set_result(None)
                            except ProcessLookupError as error:
                                sent.set_exception(error)

                        # A timed stimulus reproduces closely spaced signals; no readiness sleep.
                        timer = asyncio.get_running_loop().call_later(0.01, interrupt_again)
                        try:
                            await sent
                        finally:
                            timer.cancel()
                    await ws.wait_closed()
                if phase == "late":
                    async with asyncio.timeout(2):
                        while True:
                            line = await process.stdout.readline()
                            assert line, logs
                            logs.append(line)
                            if line == b"ATEXIT_READY\n":
                                break
                        process.send_signal(signal.SIGINT)
                        process.stdin.write(b"x")
                        await process.stdin.drain()
                async with asyncio.timeout(2):
                    await process.wait()
                    stderr = await errors
                    logs.append(await process.stdout.read())
                assert b"Traceback" not in stderr and b"KeyboardInterrupt" not in stderr, stderr.decode()
                assert b"SERVER_STOPPED" in b"".join(logs)
                assert b"CLIENT_CLOSE_FAILED" not in b"".join(logs)
            finally:
                if process.stdin is not None:
                    process.stdin.close()
                if process.returncode is None:
                    process.terminate()
                try:
                    async with asyncio.timeout(2):
                        await process.wait()
                        await errors
                except TimeoutError:
                    process.kill()
                    await process.wait()

    asyncio.run(scenario())


@pytest.mark.parametrize("merged", [False, True])
def test_full_unread_stdout_does_not_block_link_websocket_http_or_shutdown(bench_path, fake_handshake, merged):
    from twinbench_core.link import Frame, GpioOut, TimeSync, encode

    async def scenario():
        async with asyncio.timeout(8):
            read_fd, write_fd = os.pipe()
            source = os.fdopen(read_fd, "rb", buffering=0)
            output = asyncio.StreamReader()
            transport, _ = await asyncio.get_running_loop().connect_read_pipe(
                lambda: asyncio.StreamReaderProtocol(output),
                source,
            )
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                "import asyncio, logging, signal; from twinbench.cli import main; "
                "signal.signal(signal.SIGUSR1, "
                "lambda *_: asyncio.get_running_loop().call_soon("
                "logging.getLogger('uvicorn.error').warning, 'injected warning')); "
                "main()",
                "up",
                "--bench",
                str(bench_path),
                "--port",
                "0",
                "--http-port",
                "0",
                stdout=write_fd,
                stderr=write_fd if merged else asyncio.subprocess.PIPE,
            )
            errors = asyncio.create_task(process.stderr.read()) if process.stderr is not None else None
            writer = None
            try:
                link_line = (await output.readline()).decode()
                http_line = (await output.readline()).decode()
                link_port = re.search(r"127\.0\.0\.1:(\d+)", link_line)[1]
                http_port = re.search(r"http://127\.0\.0\.1:(\d+)", http_line)[1]
                async with connect(f"ws://127.0.0.1:{http_port}/ws", close_timeout=0.1) as ws:
                    await ws.recv()
                    reader, writer = await asyncio.open_connection("127.0.0.1", int(link_port))
                    seq = await fake_handshake(reader, writer)
                    while True:
                        message = json.loads(await ws.recv())
                        if message["type"] == "snapshot" and message["session"]["ready"]:
                            break
                    while b"BENCH_READY" not in await output.readline():
                        assert not output.at_eof()
                    # The writer has flushed initialization; no reader remains during backpressure.
                    transport.pause_reading()
                    # Prove actual pipe saturation; do not assume its capacity on this OS.
                    assert os.get_blocking(write_fd)
                    was_blocking = os.get_blocking(write_fd)
                    os.set_blocking(write_fd, False)
                    filled = 0
                    try:
                        for chunk in (b"filler\n" * 64, b"x"):
                            try:
                                while True:
                                    filled += os.write(write_fd, chunk)
                            except BlockingIOError:
                                continue
                        assert filled > 0
                    finally:
                        os.set_blocking(write_fd, was_blocking)
                    process.send_signal(signal.SIGUSR1)
                    writer.write(encode(Frame(seq + 1, 300, GpioOut(16, 1, 1, 0))))
                    await writer.drain()
                    async with asyncio.timeout(0.5):
                        while True:
                            message = json.loads(await ws.recv())
                            if message["type"] == "display" and message["device"] == "led" and message["value"]:
                                break
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "action",
                                    "id": "press",
                                    "session_id": 1,
                                    "device": "button",
                                    "action": "press",
                                }
                            )
                        )
                        sync = await read_frame(reader)
                        assert isinstance(sync.payload, TimeSync)
                        writer.write(encode(Frame(sync.seq, 400, TimeSync(1, sync.payload.host_ns))))
                        await writer.drain()
                        gpio = await read_frame(reader)
                        assert gpio.payload.pin == 20 and gpio.payload.level == 0
                        while True:
                            message = json.loads(await ws.recv())
                            if message["type"] == "action_result":
                                assert message["code"] == "OK"
                                break
                        http_reader, http_writer = await asyncio.open_connection("127.0.0.1", int(http_port))
                        try:
                            http_writer.write(
                                b"GET /api/snapshot HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
                            )
                            await http_writer.drain()
                            assert (await http_reader.read()).startswith(b"HTTP/1.1 200")
                        finally:
                            http_writer.close()
                            await http_writer.wait_closed()
                process.terminate()
                async with asyncio.timeout(4):
                    assert await process.wait() == 2
                    if errors is not None:
                        stderr = await errors
                        assert b"Traceback" not in stderr and b"--- Logging error ---" not in stderr
                        assert b"LOG_DROPPED count=" in stderr and b"OUTPUT_INCOMPLETE" in stderr
                assert os.get_blocking(write_fd)  # Inherited flags never changed by up.
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()
                if process.returncode is None:
                    process.terminate()
                try:
                    async with asyncio.timeout(2):
                        await process.wait()
                        if errors is not None:
                            await errors
                except TimeoutError:
                    process.kill()
                    async with asyncio.timeout(2):
                        await process.wait()
                        if errors is not None:
                            await errors
                finally:
                    os.close(write_fd)
                    transport.resume_reading()
                    async with asyncio.timeout(2):
                        remaining = await output.read()
                    assert b"Traceback" not in remaining and b"--- Logging error ---" not in remaining
                    transport.close()

    asyncio.run(scenario())
