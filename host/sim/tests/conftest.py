"""Shared process and target helpers for the host shell tests."""

import asyncio
import re
import sys
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from twinbench.bench import Device, load_bench
from twinbench.runtime import LinkServer, read_frame
from twinbench_core.link import GPIO_COUNT, PWM_RANGE, Frame, GpioOut, Hello, Pwm, TimeSync, encode

ROOT = Path(__file__).resolve().parents[3]
BINARY = ROOT / "target/build/host/hostsim/twinbench-hostsim"
BENCH = ROOT / "scenarios/led-button.toml"


class Twin:
    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process
        self.line_number = 0
        self.events: deque[list[int]] = deque()

    async def line(self) -> list[str]:
        assert self.process.stdout is not None
        line = await self.process.stdout.readline()
        assert line, f"hostsim exited: {self.process.returncode}"
        return line.decode("ascii").split()

    async def command(self, command: str) -> int:
        self.line_number += 1
        assert self.process.stdin is not None
        self.process.stdin.write((command + "\n").encode("ascii"))
        await self.process.stdin.drain()
        while True:
            fields = await self.line()
            if fields[0] == "EVENT":
                self.events.append([int(value) for value in fields[1:]])
                continue
            assert fields[:3] == ["RESULT", str(self.line_number), "0"], fields
            return int(fields[3])

    async def event(self) -> list[int]:
        if not self.events:
            fields = await self.line()
            assert fields[0] == "EVENT", fields
            self.events.append([int(value) for value in fields[1:]])
        return self.events.popleft()


@asynccontextmanager
async def _running_twin(devices: tuple[Device, ...] | None = None):
    assert BINARY.is_file(), "Build the host CMake preset before pytest (tools/check.sh does this)."
    async with asyncio.timeout(10), LinkServer(devices or load_bench(BENCH), port=0, log=lambda _: None) as server:
        process = await asyncio.create_subprocess_exec(
            str(BINARY),
            "--host",
            "127.0.0.1",
            "--port",
            str(server.port),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert process.stderr is not None
        diagnostics = asyncio.create_task(process.stderr.read())
        twin = Twin(process)
        try:
            connection = await server.next_connection()
            await connection.wait_ready()
            yield connection, twin
        finally:
            if process.returncode is None:
                process.terminate()  # asyncio targets this child PID only.
            async with asyncio.timeout(3):
                await process.wait()
            stderr = (await diagnostics).decode("utf-8")
            assert "AddressSanitizer" not in stderr and "runtime error:" not in stderr, stderr


async def _fake_handshake(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, *, capabilities: int = 3) -> int:
    hello = await read_frame(reader)
    assert hello.payload == Hello(2, GPIO_COUNT, PWM_RANGE, 31)
    seq = 0xFFFFFFF0
    writer.write(encode(Frame(seq, 100, Hello(1, GPIO_COUNT, PWM_RANGE, capabilities))))
    for pin in range(GPIO_COUNT):
        seq = (seq + 1) % 2**32
        writer.write(encode(Frame(seq, 100, GpioOut(pin, 0, 0, 0))))
    seq = (seq + 1) % 2**32
    writer.write(encode(Frame(seq, 100, Pwm(16, PWM_RANGE, 256, 50, 1))))
    await writer.drain()
    request = await read_frame(reader)
    assert isinstance(request.payload, TimeSync) and request.payload.mode == 0
    writer.write(encode(Frame(request.seq, 200, TimeSync(1, request.payload.host_ns))))
    await writer.drain()
    return seq


@pytest.fixture
def bench_path() -> Path:
    return BENCH


@pytest.fixture
def twin_binary() -> Path:
    return BINARY


@pytest.fixture
def twin_client():
    return Twin


@pytest.fixture
def running_twin():
    return _running_twin


@pytest.fixture
def fake_handshake():
    return _fake_handshake


class Cli:
    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process
        self.logs: list[str] = []
        assert process.stderr is not None
        self.errors = asyncio.create_task(process.stderr.read())

    async def until(self, text: str) -> str:
        assert self.process.stdout is not None
        while True:
            line = (await self.process.stdout.readline()).decode("utf-8")
            assert line, f"CLI exited {self.process.returncode}: {self.logs}"
            self.logs.append(line)
            if text in line:
                return line

    async def listening(self) -> int:
        line = await self.until("Listening on")
        match = re.search(r"127\.0\.0\.1:(\d+)", line)
        assert match is not None
        await self.until("Commands:")
        return int(match[1])

    async def wait(self, expected: int) -> None:
        assert await self.process.wait() == expected, await self.errors
        assert b"Traceback" not in await self.errors


@asynccontextmanager
async def _cli_process(stdin=asyncio.subprocess.PIPE, *, connect_timeout: float = 3):
    async with asyncio.timeout(10):
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "from twinbench.cli import main; main()",
            "sim",
            "--bench",
            str(BENCH),
            "--port",
            "0",
            "--connect-timeout",
            str(connect_timeout),
            stdin=stdin,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        cli = Cli(process)
        try:
            yield cli
        finally:
            if process.returncode is None:
                process.terminate()
            async with asyncio.timeout(3):
                await process.wait()
                await cli.errors


@pytest.fixture
def cli_process():
    return _cli_process
