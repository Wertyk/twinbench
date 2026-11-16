"""Explicit Chrome-only UI tests; the host check never launches a browser."""

import asyncio
import concurrent.futures
import socket
import threading
from collections import defaultdict
from contextlib import contextmanager

import pytest
import uvicorn

from twinbench.bench import Device, load_bench
from twinbench.board import CLIENT_QUEUE_SIZE, Board, BoardServer, create_app
from twinbench_core.models import Bh1750, Button, Drv8833, Lcd1602, Led, Pir, Sg90, Sht3x


def pytest_collection_modifyitems(config, items):
    explicit = any("e2e" in str(arg) for arg in config.invocation_params.args)
    if not explicit:
        for item in items:
            if "/e2e/" in str(item.path):
                item.add_marker(pytest.mark.skip(reason="Run explicitly: uv run pytest host/sim/tests/e2e"))


@pytest.fixture(scope="session")
def browser_type_launch_args(browser_type_launch_args):
    return {**browser_type_launch_args, "channel": "chrome", "headless": True}


class LocalServer(BoardServer):
    @contextmanager
    def capture_signals(self):
        # The fixture owns this thread and stops its server explicitly.
        yield


class ObservedBoard(Board):
    def __init__(self, devices):
        super().__init__(devices, log=lambda _: None)
        self.ready_event = asyncio.Event()

    def observe(self, connection, event):
        super().observe(connection, event)
        if event.kind == "ready":
            self.ready_event.set()


class WebBench:
    def __init__(self, binary, *, devices=None):
        self.binary = binary
        self.devices = devices
        self.started = concurrent.futures.Future()
        self.thread = threading.Thread(target=self._thread, daemon=True)
        self.thread.start()
        self.started.result(timeout=10)

    def _thread(self):
        try:
            asyncio.run(self._serve())
        except BaseException as error:
            if not self.started.done():
                self.started.set_exception(error)
            else:
                self.error = error

    def run(self, coroutine):
        future = asyncio.run_coroutine_threadsafe(coroutine, self.loop)
        try:
            return future.result(timeout=10)
        finally:
            if not future.done():
                future.cancel()

    async def _serve(self):
        self.loop = asyncio.get_running_loop()
        self.stop = asyncio.Event()
        self.error = None
        devices = (
            self.devices
            if self.devices is not None
            else (
                Device("led", Led(16)),
                Device("button", Button(20)),
                Device("motion", Pir(21)),
                Device("servo", Sg90(18)),
                Device("motor", Drv8833(pin=12, right_pins=(1, 2), left_pins=(3, 4))),
                Device("climate", Sht3x()),
                Device("light", Bh1750()),
                Device("lcd", Lcd1602()),
            )
        )
        self.board = ObservedBoard(devices)
        self.process = None
        with socket.create_server(("127.0.0.1", 0)) as listener:
            listener.setblocking(False)
            self.url = "http://127.0.0.1:" + str(listener.getsockname()[1])
            config = uvicorn.Config(create_app(self.board, port=0), ws="websockets-sansio", log_level="warning")
            self.server = LocalServer(config, self.board)
            job = asyncio.create_task(self.server.serve(sockets=[listener]))
            try:
                async with asyncio.timeout(8):
                    await self.server.listening.wait()
                    await self.start_target()
                self.started.set_result(True)
                await self.stop.wait()
            finally:
                await self.stop_target()
                self.server.should_exit = True
                await job

    async def start_target(self):
        async with asyncio.timeout(5):
            await self._start_target()

    async def _start_target(self):
        self.board.ready_event.clear()
        self.results = {}
        self.i2c = defaultdict(asyncio.Queue)
        self.events = asyncio.Queue()
        self.line_number = 0
        self.process = await asyncio.create_subprocess_exec(
            str(self.binary),
            "--host",
            "127.0.0.1",
            "--port",
            str(self.board.link.port),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self.diagnostics = asyncio.create_task(self.process.stderr.read())
        self.reader = asyncio.create_task(self._read())
        self.sample = asyncio.create_task(self._button_sample())
        await self.board.ready_event.wait()
        for command in ("SELECT 20 0", "PUD 20 2", "EVENT 20 7 99 3", "SELECT 16 1", "WRITE 16 0"):
            await self.command(command)

    async def _read(self):
        while line := await self.process.stdout.readline():
            fields = line.decode().split()
            if fields[0] == "RESULT":
                self.results.pop(int(fields[1])).set_result((int(fields[2]), int(fields[3])))
            elif fields[0] == "EVENT":
                self.events.put_nowait([int(value) for value in fields[1:]])
            elif fields[0] == "I2C_RESULT":
                self.i2c[int(fields[1])].put_nowait((int(fields[2]), fields[4]))
            else:
                raise AssertionError("Unexpected hostsim output: " + line.decode())

    async def _button_sample(self):
        # Test-only stand-in for the sample client: tb_core still delivers the real edge.
        while True:
            event = await self.events.get()
            assert event[:3] == [7, 99, 20], event
            await self.command("WRITE 16 " + ("1" if event[4] == 0 else "0"))

    async def command(self, text):
        async with asyncio.timeout(4):
            self.line_number += 1
            future = self.loop.create_future()
            self.results[self.line_number] = future
            self.process.stdin.write((text + "\n").encode())
            await self.process.stdin.drain()
            status, value = await future
            assert status == 0, (text, status)
            return value

    async def transaction(self, text):
        async with asyncio.timeout(4):
            seq = await self.command(text)
            status, data = await self.i2c[seq].get()
            assert status == 0, (text, status)
            return seq, data

    async def stop_target(self):
        if self.process is None:
            return
        connection = self.board.connection
        self.sample.cancel()
        await asyncio.gather(self.sample, return_exceptions=True)
        if not self.sample.cancelled():
            self.sample.result()
        if self.process.returncode is None:
            self.process.terminate()
        async with asyncio.timeout(4):
            await self.process.wait()
            await connection.closed.wait()
            await self.reader
            diagnostics = (await self.diagnostics).decode()
        assert "AddressSanitizer" not in diagnostics and "runtime error:" not in diagnostics, diagnostics
        self.process = None

    async def snapshot(self):
        return self.board.snapshot()

    async def lag_client(self):
        # No yield: a full per-browser queue must generate a real 1013 close.
        for _ in range(CLIENT_QUEUE_SIZE + 1):
            self.board.publish(self.board.snapshot())

    async def frames(self):
        return tuple(self.board.connection.frames)

    def close(self):
        self.loop.call_soon_threadsafe(self.stop.set)
        self.thread.join(timeout=10)
        assert not self.thread.is_alive(), "UI fixture did not stop within its deadline"
        assert self.error is None, self.error


@pytest.fixture
def web_bench(twin_binary):
    assert twin_binary.is_file(), "Build the host CMake preset before the UI tests."
    bench = WebBench(twin_binary)
    try:
        yield bench
    finally:
        bench.close()


@pytest.fixture
def led_button_bench(twin_binary, bench_path):
    assert twin_binary.is_file(), "Build the host CMake preset before the UI tests."
    bench = WebBench(twin_binary, devices=load_bench(bench_path))
    try:
        yield bench
    finally:
        bench.close()
