"""Real POSIX tb_core transactions through the host session and model adapters."""

import asyncio
import json
from contextlib import asynccontextmanager

import pytest
from websockets.asyncio.client import connect

from twinbench.bench import Device
from twinbench.runtime import LinkServer
from twinbench_core.link import I2cRequest, I2cResponse, Notice
from twinbench_core.models import Bh1750, I2cReply, Lcd1602, Led, Sht3x
from twinbench_core.timeline import Verdict, eventually

from .test_board import http_snapshot, ready, running_board, until
from .test_i2c_board import lcd_message

DEADLINE_NS = 1_000_000_000


class I2cTwin:
    def __init__(self, process):
        self.process = process
        self.line_number = 0
        self.results = {}
        self.completed = {}

    async def read(self):
        line = await self.process.stdout.readline()
        assert line, f"hostsim exited: {self.process.returncode}"
        fields = line.decode().split()
        if fields[0] == "RESULT":
            self.results[int(fields[1])] = (int(fields[2]), int(fields[3]))
        elif fields[0] == "I2C_RESULT":
            seq, status, length = map(int, fields[1:4])
            data = b"" if fields[4] == "-" else bytes.fromhex(fields[4])
            assert len(data) == length and seq not in self.completed
            self.completed[seq] = I2cResponse(status, data)
        else:
            raise AssertionError(f"Unexpected hostsim output: {line!r}")

    async def command(self, text):
        self.line_number += 1
        line = self.line_number
        self.process.stdin.write((text + "\n").encode())
        await self.process.stdin.drain()
        while line not in self.results:
            await self.read()
        status, value = self.results.pop(line)
        assert status == 0, (text, status, value)
        return value

    async def completion(self, seq):
        while seq not in self.completed:
            await self.read()
        return self.completed.pop(seq)

    async def transaction(self, command):
        seq = await self.command(command)
        return seq, await self.completion(seq)


@asynccontextmanager
async def target(binary, port):
    process = await asyncio.create_subprocess_exec(
        str(binary),
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    diagnostics = asyncio.create_task(process.stderr.read())
    twin = I2cTwin(process)
    try:
        yield twin
    finally:
        if process.returncode is None:
            process.terminate()
        async with asyncio.timeout(3):
            await process.wait()
            stderr = (await diagnostics).decode()
        assert "AddressSanitizer" not in stderr and "runtime error:" not in stderr, stderr


def crc_by_division(word):
    # SHT3x-DIS v7 table 20: CRC-8 x^8+x^5+x^4+1, init FF; BEEF -> 92.
    remainder = (0xFF << 16) ^ (int.from_bytes(word, "big") << 8)
    while remainder.bit_length() > 8:
        remainder ^= 0x131 << (remainder.bit_length() - 9)
    return remainder


def verify_sht(data, temperature, humidity):
    assert len(data) == 6 and crc_by_division(bytes.fromhex("beef")) == 0x92
    assert data[2] == crc_by_division(data[:2])
    assert data[5] == crc_by_division(data[3:5])
    assert -45 + 175 * int.from_bytes(data[:2], "big") / 65535 == pytest.approx(temperature, abs=175 / 65535 / 2)
    assert 100 * int.from_bytes(data[3:5], "big") / 65535 == pytest.approx(humidity, abs=100 / 65535 / 2 + 1e-12)


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("temperature,humidity", [(-12.7, 0.1), (25.3, 63.7), (130, 100)])
def test_posix_sht_data_crc_and_request_seq_arrive_before_core_deadline(twin_binary, split, temperature, humidity):
    async def scenario():
        model = Sht3x(temperature_c=temperature, humidity_pct=humidity)
        async with (
            asyncio.timeout(10),
            LinkServer((Device("climate", model),), port=0, log=lambda _: None) as server,
            target(twin_binary, server.port) as twin,
        ):
            connection = await server.next_connection()
            await connection.wait_ready()
            assert connection.session.capabilities == 31
            _, reset = await twin.transaction(f"I2C_SEND 1 68 1 {DEADLINE_NS} 30a2")
            assert reset == I2cResponse(0, b"")
            if split:
                _, written = await twin.transaction(f"I2C_SEND 1 68 1 {DEADLINE_NS} 2c06")
                assert written == I2cResponse(0, b"")
                command = f"I2C_RECV 1 68 1 {DEADLINE_NS} 6"
            else:
                command = f"I2C_SENDRECV 1 68 1 {DEADLINE_NS} 6 2c06"
            seq, reply = await twin.transaction(command)
            assert reply.status == 0  # tb_core would produce TIMEOUT after its own deadline.
            verify_sht(reply.data, temperature, humidity)
            now = await twin.command("NOW")
            request = next(f for f in connection.frames if f.seq == seq and isinstance(f.payload, I2cRequest))
            response = next(f for f in connection.sent if f.seq == seq and isinstance(f.payload, I2cResponse))
            assert response.payload == reply and response.t_ns == request.t_ns
            assert 0 <= now - request.t_ns < DEADLINE_NS
            assert not connection.session.pending_i2c and connection.issue is None
            assert not any(isinstance(f.payload, Notice) and f.payload.kind == 2 for f in connection.frames)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "devices,bus,address",
    [
        ((Device("climate", Sht3x()),), 1, 69),
        ((Device("climate", Sht3x()),), 2, 68),
        ((Device("led", Led(16)),), 1, 68),
        ((), 1, 68),
    ],
)
def test_posix_missing_address_or_bus_and_gpio_only_bench_reply_nak(twin_binary, devices, bus, address):
    async def scenario():
        async with (
            asyncio.timeout(10),
            LinkServer(devices, port=0, log=lambda _: None) as server,
            target(twin_binary, server.port) as twin,
        ):
            connection = await server.next_connection()
            await connection.wait_ready()
            assert connection.sent[0].payload.capabilities == 31
            seq, reply = await twin.transaction(f"I2C_SENDRECV {bus} {address} 1 {DEADLINE_NS} 6 2c06")
            assert reply == I2cResponse(1, b"")
            request = next(f for f in connection.frames if f.seq == seq and isinstance(f.payload, I2cRequest))
            assert await twin.command("NOW") - request.t_ns < DEADLINE_NS
            assert connection.issue is None and not connection.session.pending_i2c

    asyncio.run(scenario())


def test_posix_routes_identical_addresses_on_different_buses_to_their_models(twin_binary):
    async def scenario():
        devices = (Device("cold", Sht3x(1, 68, 10, 30)), Device("warm", Sht3x(2, 68, 40, 70)))
        async with (
            asyncio.timeout(10),
            LinkServer(devices, port=0, log=lambda _: None) as server,
            target(twin_binary, server.port) as twin,
        ):
            connection = await server.next_connection()
            await connection.wait_ready()
            for bus, temperature, humidity in ((1, 10, 30), (2, 40, 70)):
                _, reply = await twin.transaction(f"I2C_SENDRECV {bus} 68 1 {DEADLINE_NS} 6 2c06")
                assert reply.status == 0
                verify_sht(reply.data, temperature, humidity)
            await connection.wait_for(lambda c: set(c.displays) == {"cold", "warm"})
            assert connection.issue is None

    asyncio.run(scenario())


def test_posix_eight_inflight_requests_all_complete_before_core_deadline(twin_binary):
    async def scenario():
        async with (
            asyncio.timeout(10),
            LinkServer((Device("climate", Sht3x()),), port=0, log=lambda _: None) as server,
            target(twin_binary, server.port) as twin,
        ):
            connection = await server.next_connection()
            await connection.wait_ready()
            gate = asyncio.get_running_loop().create_future()
            connection.bindings["climate"].pending = gate
            try:
                sequences = [await twin.command(f"I2C_SENDRECV 1 68 1 {DEADLINE_NS} 6 2c06") for _ in range(8)]
                await connection.wait_for(lambda c: len(c.session.pending_i2c) == 8)
                gate.set_result(None)
                for seq in sequences:
                    reply = await twin.completion(seq)
                    assert reply.status == 0
                    verify_sht(reply.data, 25, 50)
                assert not connection.session.pending_i2c and connection.issue is None
            finally:
                if not gate.done():
                    gate.set_result(None)

    asyncio.run(scenario())


def test_posix_sensor_settings_preserve_latched_data_and_mode_for_the_next_measurement(twin_binary):
    async def scenario():
        devices = (Device("climate", Sht3x()), Device("light", Bh1750()))
        async with (
            asyncio.timeout(10),
            LinkServer(devices, port=0, log=lambda _: None) as server,
            target(twin_binary, server.port) as twin,
        ):
            connection = await server.next_connection()
            await connection.wait_ready()
            _, reply = await twin.transaction(f"I2C_SEND 1 68 1 {DEADLINE_NS} 2c06")
            assert reply == I2cResponse(0, b"")
            await connection.configure("climate", "temperature_c", 22.5)
            await connection.configure("climate", "humidity_pct", 65)
            _, latched = await twin.transaction(f"I2C_RECV 1 68 1 {DEADLINE_NS} 6")
            verify_sht(latched.data, 25, 50)
            _, changed = await twin.transaction(f"I2C_SENDRECV 1 68 1 {DEADLINE_NS} 6 2c06")
            verify_sht(changed.data, 22.5, 65)
            _, measuring = await twin.transaction(f"I2C_SEND 1 35 1 {DEADLINE_NS} 10")
            assert measuring == I2cResponse(0, b"")
            await connection.configure("light", "illuminance_lux", 450)
            _, light = await twin.transaction(f"I2C_RECV 1 35 1 {DEADLINE_NS} 2")
            assert light == I2cResponse(0, (540).to_bytes(2, "big"))
            assert connection.issue is None

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["exception", "unknown", "missing", "seq"])
def test_posix_bad_model_returns_nak_and_exact_inconclusive_error(twin_binary, monkeypatch, failure):
    def broken(self, state, event, t_ns):
        if failure == "exception":
            raise RuntimeError("injected I2C model failure")
        if failure == "seq":
            return state, (I2cReply(t_ns, (event.seq + 1) % 2**32, I2cResponse(0, b"123456")),)
        return state, (I2cReply(t_ns, event.seq, I2cResponse(0, b"123456")), object()) if failure == "unknown" else ()

    async def scenario():
        logs = []
        async with (
            asyncio.timeout(10),
            LinkServer((Device("climate", Sht3x()),), port=0, log=logs.append) as server,
            target(twin_binary, server.port) as twin,
        ):
            connection = await server.next_connection()
            await connection.wait_ready()
            monkeypatch.setattr(Sht3x, "step", broken)
            seq, reply = await twin.transaction(f"I2C_SENDRECV 1 68 1 {DEADLINE_NS} 6 2c06")
            assert reply == I2cResponse(1, b"")
            await connection.closed.wait()
            assert connection.issue.startswith("MODEL_ERROR: device=climate")
            details = {
                "exception": "injected I2C model failure",
                "unknown": "Unknown effect type: object",
                "missing": "Expected one I2cReply",
                "seq": "does not match its request seq",
            }
            assert details[failure] in connection.issue
            assert any("verdict=INCONCLUSIVE" in line and "MODEL_ERROR" in line for line in logs)
            assert eventually(connection.timeline(), lambda _: False).verdict == Verdict.INCONCLUSIVE
            assert any(f.seq == seq and f.payload == reply for f in connection.sent)

    asyncio.run(scenario())


def test_posix_reply_transport_failure_is_bounded_and_inconclusive(twin_binary, monkeypatch):
    async def scenario():
        logs = []
        async with (
            asyncio.timeout(10),
            LinkServer((), port=0, log=logs.append) as server,
            target(twin_binary, server.port) as twin,
        ):
            connection = await server.next_connection()
            await connection.wait_ready()
            write = connection.writer.write

            def broken(data):
                raise BrokenPipeError("injected I2C response write failure")

            monkeypatch.setattr(connection.writer, "write", broken)
            seq = await twin.command(f"I2C_RECV 1 68 1 {DEADLINE_NS} 6")
            await connection.closed.wait()
            assert connection.issue.startswith(f"I2C_REPLY_FAILED: seq={seq}")
            assert any("verdict=INCONCLUSIVE" in line for line in logs)
            assert eventually(connection.timeline(), lambda _: False).verdict == Verdict.INCONCLUSIVE
            monkeypatch.setattr(connection.writer, "write", write)

    asyncio.run(scenario())


def test_posix_timeout_notice_closes_queued_request_without_gpio_or_late_model_step(twin_binary):
    async def scenario():
        logs = []
        devices = (Device("climate", Sht3x()), Device("led", Led(16)))
        async with (
            asyncio.timeout(10),
            LinkServer(devices, port=0, log=logs.append) as server,
            target(twin_binary, server.port) as twin,
        ):
            connection = await server.next_connection()
            await connection.wait_ready()
            await connection.wait_for(lambda c: c.bindings["led"].pending is None or c.bindings["led"].pending.done())
            climate, led = connection.bindings["climate"], connection.bindings["led"]
            before = climate.state, led.state, led.pending
            gate = asyncio.get_running_loop().create_future()
            climate.pending = gate  # Controlled device backlog; RX and target expiry remain runnable.
            try:
                seq, reply = await twin.transaction("I2C_SENDRECV 1 68 1 20000000 6 2c06")
                assert reply == I2cResponse(2, b"")
                await connection.wait_for(
                    lambda c: any(isinstance(f.payload, Notice) and f.payload.related_seq == seq for f in c.frames)
                )
                notice = next(f for f in connection.frames if isinstance(f.payload, Notice) and f.payload.kind == 2)
                assert notice.payload == Notice(2, 255, 0, seq)
                assert not connection.session.pending_i2c
                gate.set_result(None)
                await climate.pending
                assert (climate.state, led.state, led.pending) == before
                assert not any(isinstance(f.payload, I2cResponse) and f.seq == seq for f in connection.sent)
                assert any("I2C_REPLY_LATE" in line and f"seq={seq}" in line for line in logs)
                assert connection.issue is None
                _, following = await twin.transaction(f"I2C_SENDRECV 1 68 1 {DEADLINE_NS} 6 2c06")
                assert following.status == 0
            finally:
                if not gate.done():
                    gate.set_result(None)

    asyncio.run(scenario())


def test_posix_i2c_websocket_and_lcd_log_keep_target_timestamps(twin_binary, bench_path):
    async def scenario():
        devices = (Device("climate", Sht3x()), Device("light", Bh1750()), Device("lcd", Lcd1602()))
        async with running_board(bench_path, devices=devices) as (board, port):
            logs = []
            board.log = logs.append
            board.link.log = logs.append
            async with connect(f"ws://127.0.0.1:{port}/ws") as ws, target(twin_binary, board.link.port) as twin:
                await ready(ws)
                transactions = (
                    ("climate", f"I2C_SENDRECV 1 68 1 {DEADLINE_NS} 6 2c06"),
                    ("light", f"I2C_SENDRECV 1 35 1 {DEADLINE_NS} 2 10"),
                    ("lcd", f"I2C_SEND 1 39 1 {DEADLINE_NS} {lcd_message().hex()}"),
                )
                displays = {}
                for name, command in transactions:
                    seq, response = await twin.transaction(command)
                    assert response.status == 0
                    messages = []
                    display = await until(
                        ws, lambda m, name=name: m["type"] == "display" and m["device"] == name, messages
                    )
                    request = next(m for m in messages if m["type"] == "frame" and m["frame_type"] == "I2C_XFER_REQ")
                    reply = next(m for m in messages if m["type"] == "i2c_reply")
                    assert request["seq"] == reply["seq"] == seq
                    assert display["t_ns"] == request["t_ns"] == reply["t_ns"]
                    assert reply["payload"] == {"status": 0, "data": response.data.hex()}
                    displays[name] = display
                assert displays["lcd"]["lines"] == ["Hello".ljust(16), "TwinBench".ljust(16)]
                assert any(
                    f"t_ns={displays['lcd']['t_ns']} DISPLAY lcd" in line and "TwinBench" in line for line in logs
                )
                async with connect(f"ws://127.0.0.1:{port}/ws") as late:
                    snapshot = json.loads(await late.recv())
                    assert snapshot == await http_snapshot(port)
                    for device in snapshot["devices"]:
                        assert device["display"]["t_ns"] == displays[device["name"]]["t_ns"]
                    assert snapshot["devices"][2]["display"]["lines"] == displays["lcd"]["lines"]

    asyncio.run(scenario())
