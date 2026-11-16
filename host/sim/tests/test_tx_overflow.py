"""A lost final GPIO observation must invalidate the TIME_SYNC completion barrier."""

import asyncio
import os
import socket

from twinbench.bench import load_bench
from twinbench.runtime import LinkServer
from twinbench_core.link import Frame, GpioOut, TimeSync
from twinbench_core.timeline import Verdict, never


def test_last_high_lost_to_real_target_tx_overflow_is_inconclusive(twin_binary, twin_client, bench_path) -> None:
    def high(frame: Frame) -> bool:
        return isinstance(frame.payload, GpioOut) and frame.payload.pin == 16 and frame.payload.level == 1

    async def scenario() -> None:
        async with asyncio.timeout(15), LinkServer(load_bench(bench_path), port=0, log=lambda _: None) as server:
            process = await asyncio.create_subprocess_exec(
                str(twin_binary),
                "--host",
                "127.0.0.1",
                "--port",
                str(server.port),
                "--reconnect",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            assert process.stderr is not None
            diagnostics = asyncio.create_task(process.stderr.read())
            twin = twin_client(process)
            try:
                connection = await server.next_connection()
                await connection.wait_ready()
                await twin.command("SELECT 16 1")
                await connection.synchronize()
                baseline = await twin.command("DROPPED")
                counted_before = len([f for f in connection.frames if not isinstance(f.payload, TimeSync)])
                connection.writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
                connection.writer.transport.pause_reading()
                try:
                    assert process.stdin is not None
                    pipe_buf = os.fpathconf(process.stdin.get_extra_info("pipe").fileno(), "PC_PIPE_BUF")
                    burst = b"PUD 1 2\nPUD 1 1\n" * min(16, pipe_buf // 16)
                    commands = burst.count(b"\n")
                    pulls = 0
                    assert 0 < len(burst) <= pipe_buf
                    # No assumption about the target's read boundaries: keep its TCP
                    # reader paused and stop only after the core reports an actual loss.
                    while True:
                        process.stdin.write(burst)
                        await process.stdin.drain()
                        for _ in range(commands):
                            twin.line_number += 1
                            assert (await twin.line())[:3] == ["RESULT", str(twin.line_number), "0"]
                        pulls += commands
                        dropped = await twin.command("DROPPED")
                        if dropped > baseline:
                            break
                    await twin.command("WRITE 16 1")
                    final_dropped = await twin.command("DROPPED")
                    assert final_dropped > dropped
                finally:
                    connection.writer.transport.resume_reading()
                expected = counted_before + 2 * pulls + 1 - (final_dropped - baseline)
                # The old implementation drains its accepted prefix, then admits the
                # TIME_SYNC barrier and falsely passes. The fixed target disconnects.
                await connection.wait_for(
                    lambda c: (
                        c.issue is not None
                        or c.closed.is_set()
                        or len([f for f in c.frames if not isinstance(f.payload, TimeSync)]) >= expected
                    )
                )
                timeline = await connection.finish()
                assert not any(high(frame) for frame in timeline.frames)
                assert never(timeline, high).verdict == Verdict.INCONCLUSIVE
                await connection.closed.wait()
                assert connection.issue is not None and connection.issue.startswith("LINK_DISCONNECTED")
            finally:
                if process.returncode is None:
                    process.terminate()
                async with asyncio.timeout(3):
                    await process.wait()
                    stderr = (await diagnostics).decode()
                assert "AddressSanitizer" not in stderr and "runtime error:" not in stderr, stderr

    asyncio.run(scenario())
