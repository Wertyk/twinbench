"""WebSocket v1 contract and live target integration, without a browser."""

import asyncio
import json
import socket
from contextlib import asynccontextmanager

import pytest
import uvicorn
from fastapi import WebSocket
from websockets.asyncio.client import connect

from twinbench.bench import Device, load_bench
from twinbench.board import Board, BoardServer, _websocket, create_app
from twinbench.runtime import read_frame
from twinbench_core.link import Frame, GpioIn, GpioOut, Notice, TimeSync, encode
from twinbench_core.models import INPUT_APPLIED, OUTPUT, Led, Pir


@asynccontextmanager
async def running_board(bench_path, *, queue_size=256, devices=None):
    async with asyncio.timeout(10):
        board = Board(devices or load_bench(bench_path), queue_size=queue_size, log=lambda _: None)
        with socket.create_server(("127.0.0.1", 0)) as listener:
            listener.setblocking(False)
            port = listener.getsockname()[1]
            config = uvicorn.Config(
                create_app(board, port=0), ws="websockets-sansio", log_level="warning", timeout_graceful_shutdown=1
            )
            server = BoardServer(config, board)
            job = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                await server.listening.wait()
                yield board, port
            finally:
                server.should_exit = True
                await job


async def until(ws, predicate, messages=None):
    while True:
        message = json.loads(await ws.recv())
        if messages is not None:
            messages.append(message)
        if predicate(message):
            return message


async def ready(ws, session_id=1, messages=None):
    return await until(
        ws,
        lambda m: m["type"] == "snapshot" and m["session"]["ready"] and m["session"]["id"] == session_id,
        messages,
    )


async def send_action(ws, session_id, action="press", device="button", request_id="a"):
    await ws.send(
        json.dumps(
            {
                "type": "action",
                "id": request_id,
                "session_id": session_id,
                "device": device,
                "action": action,
            }
        )
    )


async def http_snapshot(port):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(b"GET /api/snapshot HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
        await writer.drain()
        response = await reader.read()
        headers, body = response.split(b"\r\n\r\n", 1)
        assert headers.startswith(b"HTTP/1.1 200")
        return json.loads(body)
    finally:
        writer.close()
        await writer.wait_closed()


def test_snapshot_and_invalid_action_contract(bench_path):
    async def scenario():
        async with running_board(bench_path) as (_, port), connect(f"ws://127.0.0.1:{port}/ws") as ws:
            snapshot = json.loads(await ws.recv())
            assert snapshot == await http_snapshot(port)
            assert snapshot == {
                "type": "snapshot",
                "version": 1,
                "cursor": 0,
                "live": True,
                "last_session": None,
                "session": {
                    "id": None,
                    "status": "waiting",
                    "ready": False,
                    "t_ns": None,
                    "start_ns": None,
                    "issue": None,
                    "complete": False,
                    "verdict": None,
                },
                "devices": [
                    {"name": "led", "kind": "led", "config": {"pin": 16}, "state": None, "display": None},
                    {
                        "name": "button",
                        "kind": "button",
                        "config": {
                            "pin": 20,
                            "contact_level": 0,
                            "bounce_ns": [],
                        },
                        "state": None,
                        "display": None,
                    },
                ],
            }
            for raw in (
                "{",
                "{}",
                "[]",
                '{"type":"action","id":"a","session_id":true}',
                '"press button"',
                b"binary action",
            ):
                await ws.send(raw)
                assert json.loads(await ws.recv()) == {
                    "type": "error",
                    "code": "BAD_ACTION",
                    "detail": "Invalid action message.",
                }
            await send_action(ws, 1)
            result = json.loads(await ws.recv())
            assert result["type"] == "action_result" and result["code"] == "STALE_SESSION"
            assert result["id"] == "a" and result["session_id"] == 1

    asyncio.run(scenario())


def test_target_frames_displays_actions_and_late_browser_snapshot(bench_path, fake_handshake):
    async def scenario():
        async with running_board(bench_path) as (board, port), connect(f"ws://127.0.0.1:{port}/ws") as ws:
            await ws.recv()
            reader, writer = await asyncio.open_connection("127.0.0.1", board.link.port)
            try:
                seq = await fake_handshake(reader, writer)
                messages = []
                snapshot = await ready(ws, messages=messages)
                assert messages[0]["type"] == "session" and messages[0]["session"]["status"] == "connecting"
                frames = [m for m in messages if m["type"] == "frame"]
                assert frames[0]["frame_type"] == "HELLO" and frames[0]["t_ns"] == "100"
                assert frames[0]["payload"] == {"role": 1, "gpio_count": 28, "pwm_range": 1024, "capabilities": 3}
                assert [m["payload"]["pin"] for m in frames if m["frame_type"] == "GPIO_OUT"] == list(range(28))
                assert frames[-2]["frame_type"] == "PWM" and frames[-1]["frame_type"] == "TIME_SYNC"
                assert snapshot["session"]["complete"] is False and snapshot["session"]["verdict"] is None
                assert snapshot["devices"][0]["display"] == {"t_ns": "100", "pin": 16, "value": False}
                await send_action(ws, 1)
                sync = await read_frame(reader)
                writer.write(encode(Frame(sync.seq, 300, TimeSync(1, sync.payload.host_ns))))
                await writer.drain()
                gpio = await read_frame(reader)
                assert gpio.payload.pin == 20 and gpio.payload.level == 0 and gpio.t_ns == 300
                writer.write(encode(Frame(seq + 1, 310, Notice(INPUT_APPLIED, 20, 0, gpio.seq))))
                writer.write(encode(Frame(seq + 2, 320, GpioOut(16, 1, OUTPUT, 0))))
                await writer.drain()
                action_messages = []
                await until(
                    ws, lambda m: m["type"] == "display" and m["device"] == "led" and m["value"], action_messages
                )
                assert any(m["type"] == "action_result" and m["code"] == "OK" for m in action_messages)
                assert any(
                    m["type"] == "frame" and m["frame_type"] == "NOTICE" and m["t_ns"] == "310" for m in action_messages
                )
                async with connect(f"ws://127.0.0.1:{port}/ws") as late:
                    latest = json.loads(await late.recv())
                    assert latest["devices"][0]["display"] == {"t_ns": "320", "pin": 16, "value": True}
                    assert latest["devices"][1]["state"]["pressed"] is True
                    assert latest["devices"][1]["state"]["applied"]["t_ns"] == "310"
                await send_action(ws, 1, device="missing")
                assert (await until(ws, lambda m: m["type"] == "action_result"))["code"] == "ACTION_FAILED"
                precise_ns = 2**63 + 17
                writer.write(encode(Frame(seq + 3, precise_ns, GpioOut(16, 0, OUTPUT, 0))))
                await writer.drain()
                display = await until(ws, lambda m: m["type"] == "display" and m["device"] == "led")
                assert display["t_ns"] == str(precise_ns) and display["value"] is False
            finally:
                writer.close()
                await writer.wait_closed()
            ended = await until(ws, lambda m: m["type"] == "session" and m["session"]["status"] == "disconnected")
            assert ended["session"]["verdict"] == "INCONCLUSIVE"
            assert "LINK_DISCONNECTED" in ended["session"]["issue"]
            await send_action(ws, 1)
            assert (await until(ws, lambda m: m["type"] == "action_result"))["code"] == "NO_TARGET"

    asyncio.run(scenario())


def test_hostsim_reconnect_same_clients_and_new_hello_snapshot(bench_path, twin_binary, twin_client):
    async def scenario():
        async with (
            running_board(bench_path) as (board, port),
            connect(f"ws://127.0.0.1:{port}/ws") as first,
            connect(f"ws://127.0.0.1:{port}/ws") as second,
        ):
            assert await first.recv() == await second.recv()
            process = await asyncio.create_subprocess_exec(
                str(twin_binary),
                "--host",
                "127.0.0.1",
                "--port",
                str(board.link.port),
                "--reconnect",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            diagnostics = asyncio.create_task(process.stderr.read())
            twin = twin_client(process)
            try:
                a, b = [], []
                await ready(first, messages=a)
                await ready(second, messages=b)
                assert a == b
                for command in ("SELECT 20 0", "PUD 20 2", "EVENT 20 7 99 3", "SELECT 16 1", "WRITE 16 1"):
                    await twin.command(command)
                a, b = [], []

                def marker(m):
                    return m["type"] == "display" and m["device"] == "led" and m["value"]

                await until(first, marker, a)
                await until(second, marker, b)
                assert a == b
                original = board.connection
                original.writer.close()  # Break only this target transport; hostsim must reconnect itself.
                a, b = [], []
                snapshot = await ready(first, 2, a)
                await ready(second, 2, b)
                assert a == b
                ended = [m for m in a if m["type"] == "session" and m["session"]["status"] == "disconnected"]
                assert len(ended) == 1 and ended[0]["session"]["verdict"] == "INCONCLUSIVE"
                assert snapshot["last_session"]["id"] == 1 and snapshot["last_session"]["complete"] is False
                frames = [m for m in a if m["type"] == "frame" and m["session_id"] == 2]
                assert frames[0]["frame_type"] == "HELLO"
                pins = [m["payload"]["pin"] for m in frames if m["frame_type"] == "GPIO_OUT"]
                assert pins == list(range(28))
                assert snapshot["devices"][0]["display"]["value"] is True
                await send_action(first, 1)
                assert (await until(first, lambda m: m["type"] == "action_result"))["code"] == "STALE_SESSION"
                await send_action(first, 2)
                assert (await twin.event())[:5] == [7, 99, 20, 2, 0]
                action_messages = []

                def applied_and_completed(_message):
                    return any(m["type"] == "action_result" for m in action_messages) and any(
                        m["type"] == "frame" and m["frame_type"] == "NOTICE" for m in action_messages
                    )

                await until(first, applied_and_completed, action_messages)
                assert next(m for m in action_messages if m["type"] == "action_result")["code"] == "OK"
                notice = next(m for m in action_messages if m["type"] == "frame" and m["frame_type"] == "NOTICE")
                assert notice["payload"]["kind"] == INPUT_APPLIED
                assert int(notice["t_ns"]) >= int(snapshot["session"]["t_ns"])
                await twin.command("QUIT")
                assert await process.wait() == 0
            finally:
                if process.returncode is None:
                    process.terminate()
                await process.wait()
                stderr = (await diagnostics).decode()
                assert "AddressSanitizer" not in stderr and "runtime error:" not in stderr, stderr

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["partial", "gap"])
def test_bad_session_never_reports_pass_and_server_survives(bench_path, fake_handshake, failure):
    async def scenario():
        async with running_board(bench_path) as (board, port), connect(f"ws://127.0.0.1:{port}/ws") as ws:
            await ws.recv()
            reader, writer = await asyncio.open_connection("127.0.0.1", board.link.port)
            try:
                if failure == "gap":
                    seq = await fake_handshake(reader, writer)
                    await ready(ws)
                    writer.write(encode(Frame(seq + 2, 300, GpioOut(16, 1, OUTPUT, 0))))
                else:
                    await read_frame(reader)
                    writer.write(b"T")
                await writer.drain()
                writer.write_eof()
                message = await until(ws, lambda m: m["type"] == "session" and m["session"]["status"] == "disconnected")
                assert message["session"]["verdict"] == "INCONCLUSIVE"
                assert message["session"]["complete"] is False
                assert ("SEQ_GAP" if failure == "gap" else "TRUNCATED_FRAME") in message["session"]["issue"]
                assert (await http_snapshot(port))["last_session"] == message["session"]
            finally:
                writer.close()
                await writer.wait_closed()

    asyncio.run(scenario())


@asynccontextmanager
async def stalled_browser(board):
    blocked = asyncio.Event()
    closed = asyncio.get_running_loop().create_future()
    incoming = asyncio.Queue()
    incoming.put_nowait({"type": "websocket.connect"})

    async def send(message):
        if message["type"] == "websocket.send":
            blocked.set()
            await asyncio.get_running_loop().create_future()
        elif message["type"] == "websocket.close":
            closed.set_result(message)

    job = asyncio.create_task(_websocket(board, WebSocket({"type": "websocket"}, incoming.get, send)))
    try:
        await blocked.wait()
        assert board.queue_size == 256
        yield closed, job
    finally:
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)


def test_slow_browser_send_timeout_does_not_delay_fast_client(bench_path, fake_handshake):
    async def scenario():
        async with (
            running_board(bench_path) as (board, port),
            connect(f"ws://127.0.0.1:{port}/ws", close_timeout=0.1) as fast,
        ):
            await fast.recv()
            async with stalled_browser(board) as (closed, job):
                reader, writer = await asyncio.open_connection("127.0.0.1", board.link.port)
                try:
                    # A common send lock would hold this client until the 3 s send timeout.
                    async with asyncio.timeout(0.5):
                        await fake_handshake(reader, writer)
                        await ready(fast)
                    assert not closed.done() and len(board.clients) == 2
                    close = await closed
                    assert close["code"] == 1013 and close["reason"].startswith("CLIENT_SEND_TIMEOUT")
                    await job
                    assert len(board.clients) == 1 and board.connection.issue is None
                finally:
                    writer.close()
                    await writer.wait_closed()

    asyncio.run(scenario())


def test_slow_browser_queue_overflow_does_not_delay_fast_client(bench_path, fake_handshake):
    async def scenario():
        async with (
            running_board(bench_path) as (board, port),
            connect(f"ws://127.0.0.1:{port}/ws", close_timeout=0.1) as fast,
        ):
            await fast.recv()
            async with stalled_browser(board) as (closed, job):
                reader, writer = await asyncio.open_connection("127.0.0.1", board.link.port)
                try:
                    seq = await fake_handshake(reader, writer)
                    async with asyncio.timeout(0.5):
                        await ready(fast)
                        # Drain the fast client at every chunk; only the stalled queue fills.
                        for index in range(288):
                            seq = (seq + 1) % 2**32
                            writer.write(encode(Frame(seq, 300 + index, GpioOut(16, index % 2, OUTPUT, 0))))
                            if index % 32 == 31:
                                await writer.drain()
                                await until(fast, lambda m, expected=seq: m["type"] == "frame" and m["seq"] == expected)
                        await until(fast, lambda m: m["type"] == "display" and m["t_ns"] == "587")
                    close = await closed
                    assert close["code"] == 1013 and close["reason"].startswith("CLIENT_LAGGED")
                    await job
                    assert len(board.clients) == 1 and board.connection.issue is None
                finally:
                    writer.close()
                    await writer.wait_closed()

    asyncio.run(scenario())


def test_action_without_ready_target_is_immediate(bench_path):
    async def scenario():
        async with running_board(bench_path) as (board, port), connect(f"ws://127.0.0.1:{port}/ws") as ws:
            await ws.recv()
            reader, writer = await asyncio.open_connection("127.0.0.1", board.link.port)
            try:
                await read_frame(reader)
                await until(ws, lambda m: m["type"] == "session")
                async with asyncio.timeout(0.5):
                    await send_action(ws, 1)
                    result = await until(ws, lambda m: m["type"] == "action_result")
                assert result["code"] == "NO_TARGET"
                assert board.status == "connecting" and board.connection.issue is None
            finally:
                writer.close()
                await writer.wait_closed()

    asyncio.run(scenario())


def test_browser_disconnect_during_action_does_not_cancel_model(bench_path, fake_handshake):
    async def scenario():
        async with running_board(bench_path) as (board, port), connect(f"ws://127.0.0.1:{port}/ws") as ws:
            await ws.recv()
            reader, writer = await asyncio.open_connection("127.0.0.1", board.link.port)
            try:
                await fake_handshake(reader, writer)
                await ready(ws)
                await send_action(ws, 1)
                sync = await read_frame(reader)  # The action is accepted, awaiting the target barrier.
                await ws.close()
                writer.write(encode(Frame(sync.seq, 300, TimeSync(1, sync.payload.host_ns))))
                await writer.drain()
                gpio = await read_frame(reader)
                assert gpio.payload.pin == 20 and gpio.payload.level == 0
                await board.connection.wait_for(lambda c: "button" in c.displays)
                assert board.connection.displays["button"].value is True
                assert board.connection.issue is None and board.status == "ready"
            finally:
                writer.close()
                await writer.wait_closed()

    asyncio.run(scenario())


def test_browser_action_keeps_device_fifo_during_blocked_effect(bench_path, fake_handshake, monkeypatch):
    async def scenario():
        hold_ns = 100_000_000_000
        start_ns, repeat_ns, expire_ns = 200, 200 + hold_ns, 200 + 3 * hold_ns
        devices = (Device("pir", Pir(21, hold_ns=hold_ns)), Device("led", Led(16)))
        blocked, release = asyncio.Event(), asyncio.Event()
        barrier = None
        async with (
            running_board(bench_path, devices=devices) as (board, port),
            connect(f"ws://127.0.0.1:{port}/ws") as first,
            connect(f"ws://127.0.0.1:{port}/ws") as second,
        ):
            await first.recv()
            await second.recv()
            reader, writer = await asyncio.open_connection("127.0.0.1", board.link.port)

            async def sync(t_ns):
                request = await read_frame(reader)
                assert isinstance(request.payload, TimeSync)
                writer.write(encode(Frame(request.seq, t_ns, TimeSync(1, request.payload.host_ns))))
                await writer.drain()

            async def result(ws, request_id):
                message = await until(ws, lambda m: m["type"] == "action_result" and m["id"] == request_id)
                assert message["code"] == "OK"

            try:
                seq = await fake_handshake(reader, writer)
                await ready(first)
                await ready(second)
                await send_action(first, 1, "motion", "pir", "initial")
                await sync(start_ns)
                assert (await read_frame(reader)).payload == GpioIn(21, 1)
                await result(first, "initial")
                connection = board.connection
                drain = connection.writer.drain
                # Target time is advanced by explicit barriers/NOTICE, not host timers.
                wakes = []
                monkeypatch.setattr(connection, "_schedule", lambda name, due_ns: wakes.append((name, due_ns)))

                async def held_drain():
                    if not blocked.is_set() and connection.sent[-1].payload == GpioIn(21, 0):
                        blocked.set()
                        await release.wait()
                    await drain()

                monkeypatch.setattr(connection.writer, "drain", held_drain)
                await send_action(first, 1, "motion", "pir", "repeat")
                await sync(repeat_ns)
                low = await read_frame(reader)
                assert low.payload == GpioIn(21, 0) and low.t_ns == repeat_ns
                await blocked.wait()
                seq = (seq + 1) % 2**32
                writer.write(encode(Frame(seq, expire_ns, Notice(INPUT_APPLIED, 21, 0, low.seq))))
                await writer.drain()
                await until(second, lambda m: m["type"] == "frame" and m["frame_type"] == "NOTICE")
                await send_action(second, 1, "motion", "pir", "next")
                await sync(expire_ns)
                # Acquiring the next sync lock proves the second action has reserved its step.
                barrier = asyncio.create_task(connection.synchronize())
                await sync(expire_ns)
                await barrier
                assert connection.bindings["pir"].state.t_ns == repeat_ns
                release.set()
                await result(first, "repeat")
                await result(second, "next")
                tail = [await read_frame(reader) for _ in range(3)]
                assert [(frame.t_ns, frame.payload) for frame in tail] == [
                    (repeat_ns, GpioIn(21, 1)),
                    (expire_ns, GpioIn(21, 0)),
                    (expire_ns, GpioIn(21, 1)),
                ]
                assert connection.issue is None and connection.displays["pir"].value is True
            finally:
                release.set()
                if barrier is not None:
                    await asyncio.gather(barrier, return_exceptions=True)
                writer.close()
                await writer.wait_closed()

    asyncio.run(scenario())
