import asyncio
import fcntl
import os
import pty
import signal
import termios

import pytest
from typer.testing import CliRunner

from twinbench import __version__
from twinbench.cli import app
from twinbench.runtime import read_frame
from twinbench_core import __version__ as core_version
from twinbench_core.link import GPIO_COUNT, PWM_RANGE, Frame, GpioIn, GpioOut, Hello, Notice, TimeSync, encode
from twinbench_core.models import INPUT_APPLIED, OUTPUT, RELEASE


def test_version_prints_both_packages() -> None:
    result = CliRunner().invoke(app, ["version"])
    assert result.exit_code == 0, result.output
    assert result.output.strip() == f"twinbench {__version__} (core {core_version})"


def test_no_arguments_shows_help() -> None:
    result = CliRunner().invoke(app, [])
    assert "version" in result.output


def test_sim_help_documents_configuration_and_commands() -> None:
    result = CliRunner().invoke(app, ["sim", "--help"], color=False)
    assert result.exit_code == 0, result.output
    assert result.output.count("4242") == 1
    for word in (
        "--bench",
        "--host",
        "--port",
        "--connect-timeout",
        "wait [target]",
        "3 seconds",
        "4242",
        "[[devices]]",
        "contact_level",
        "bounce_ns",
        "hold_ns",
        "press",
        "release",
        "10.0.2.2",
    ):
        assert word in result.output


def test_invalid_bench_is_a_clear_cli_error(tmp_path) -> None:
    path = tmp_path / "bad.toml"
    path.write_text("devices=[]", encoding="utf-8")
    result = CliRunner().invoke(app, ["sim", "--bench", str(path)])
    assert result.exit_code == 2
    assert "ERROR bench:" in result.output


def test_live_cli_press_release_and_target_timestamp_log(bench_path, twin_binary, twin_client) -> None:
    import re
    import sys

    async def scenario() -> None:
        async with asyncio.timeout(10):
            cli = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                "from twinbench.cli import main; main()",
                "sim",
                "--bench",
                str(bench_path),
                "--port",
                "0",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            twin_process = None
            assert cli.stdout is not None and cli.stdin is not None and cli.stderr is not None
            cli_errors = asyncio.create_task(cli.stderr.read())
            logs: list[str] = []

            async def until(text: str) -> str:
                while True:
                    line = (await cli.stdout.readline()).decode("utf-8")
                    assert line, f"CLI exited {cli.returncode}: {logs}"
                    logs.append(line)
                    if text in line:
                        return line

            try:
                line = await until("Listening on")
                match = re.search(r"127\.0\.0\.1:(\d+)", line)
                assert match
                twin_process = await asyncio.create_subprocess_exec(
                    str(twin_binary),
                    "--host",
                    "127.0.0.1",
                    "--port",
                    match[1],
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                assert twin_process.stderr is not None
                twin_errors = asyncio.create_task(twin_process.stderr.read())
                twin = twin_client(twin_process)
                await until("BENCH_READY")
                for command in ("SELECT 20 0", "PUD 20 2", "EVENT 20 7 99 3", "SELECT 16 1"):
                    await twin.command(command)
                for action, level, edge in (("press", 1, 2), ("release", 0, 1)):
                    cli.stdin.write(f"{action} button\n".encode("ascii"))
                    await cli.stdin.drain()
                    event = await twin.event()
                    assert event[3] == edge
                    await twin.command(f"WRITE 16 {level}")
                    line = await until(f"DISPLAY led value={level}")
                    assert re.search(r"t_ns=\d+ DISPLAY", line)
                cli.stdin.write(b"quit\n")
                await cli.stdin.drain()
                await until("OBSERVATION_COMPLETE")
                assert await cli.wait() == 0, await cli_errors
                assert not any(line.startswith("ERROR") for line in logs)
                assert "verdict=INCONCLUSIVE" in logs[-1]
            finally:
                for process in (cli, twin_process):
                    if process is not None and process.returncode is None:
                        process.terminate()
                    if process is not None:
                        await process.wait()
                await cli_errors
                if twin_process is not None:
                    await twin_errors

    asyncio.run(scenario())


@pytest.mark.parametrize("ending", ["quit", "eof"])
def test_commands_from_regular_file_run_led_button(tmp_path, ending, cli_process, fake_handshake) -> None:
    async def scenario() -> None:
        path = tmp_path / "commands.txt"
        path.write_text(
            "wait\npress button\nrelease button\n" + ("quit\n" if ending == "quit" else ""), encoding="utf-8"
        )
        with path.open("rb") as source:
            async with cli_process(stdin=source) as cli:
                port = await cli.listening()
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                try:
                    seq = await fake_handshake(reader, writer)
                    target_ns = 200
                    levels: list[int] = []
                    while True:
                        frame = await read_frame(reader)
                        target_ns += 100
                        if isinstance(frame.payload, TimeSync):
                            writer.write(encode(Frame(frame.seq, target_ns, TimeSync(1, frame.payload.host_ns))))
                            if len(levels) == 2:
                                await writer.drain()
                                break
                        else:
                            assert isinstance(frame.payload, GpioIn)
                            levels.append(frame.payload.level)
                            applied = 0 if frame.payload.level == 0 else 1
                            seq = (seq + 1) % 2**32
                            writer.write(encode(Frame(seq, target_ns, Notice(INPUT_APPLIED, 20, applied, frame.seq))))
                            seq = (seq + 1) % 2**32
                            writer.write(encode(Frame(seq, target_ns, GpioOut(16, 1 - applied, OUTPUT, 0))))
                        await writer.drain()
                    await cli.until("OBSERVATION_COMPLETE")
                    assert levels == [0, RELEASE]
                    assert any("DISPLAY led value=1" in line for line in cli.logs)
                    assert any("DISPLAY led value=0" in line for line in cli.logs)
                    assert "verdict=INCONCLUSIVE" in cli.logs[-1]
                    assert not any(line.startswith("ERROR") for line in cli.logs)
                    await cli.wait(0)
                finally:
                    writer.close()
                    await writer.wait_closed()

    asyncio.run(scenario())


def test_dev_null_eof_is_a_clean_quit(cli_process) -> None:
    async def scenario() -> None:
        with open(os.devnull, "rb") as source:
            async with cli_process(stdin=source) as cli:
                await cli.until("OBSERVATION_STOPPED")
                assert "verdict=INCONCLUSIVE reason=no_target_connected" in cli.logs[-1]
                await cli.wait(0)
                assert await cli.errors == b""

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["pipe", "tty"])
@pytest.mark.parametrize("nonblocking", [False, True])
@pytest.mark.parametrize("ending", ["quit", "eof", "sigint", "error"])
def test_inherited_stdin_flags_are_restored(kind, nonblocking, ending, cli_process) -> None:
    async def scenario() -> None:
        if kind == "pipe":
            descriptor, sender = os.pipe()
        else:
            sender, descriptor = pty.openpty()
            attributes = termios.tcgetattr(descriptor)
            attributes[3] |= termios.ICANON
            attributes[6][termios.VEOF] = b"\x04"
            termios.tcsetattr(descriptor, termios.TCSANOW, attributes)
        try:
            flags = fcntl.fcntl(descriptor, fcntl.F_GETFL)
            flags = flags | os.O_NONBLOCK if nonblocking else flags & ~os.O_NONBLOCK
            fcntl.fcntl(descriptor, fcntl.F_SETFL, flags)
            async with cli_process(stdin=descriptor) as cli:
                port = await cli.listening()
                os.write(sender, b"invalid\n")
                await cli.until("ERROR Expected:")
                assert fcntl.fcntl(descriptor, fcntl.F_GETFL) & os.O_NONBLOCK
                if ending == "quit":
                    os.write(sender, b"quit\n")
                elif ending == "eof":
                    if kind == "pipe":
                        os.close(sender)
                        sender = None
                    else:
                        os.write(sender, b"\x04")
                elif ending == "sigint":
                    cli.process.send_signal(signal.SIGINT)
                else:
                    reader, writer = await asyncio.open_connection("127.0.0.1", port)
                    await read_frame(reader)
                    raw = bytearray(encode(Frame(9, 100, Hello(1, GPIO_COUNT, PWM_RANGE, 3))))
                    raw[2] = 2
                    writer.write(raw)
                    await writer.drain()
                    await cli.until("ERROR INCOMPATIBLE_VERSION")
                    writer.close()
                    await writer.wait_closed()
                await cli.wait(130 if ending == "sigint" else 2 if ending == "error" else 0)
                assert fcntl.fcntl(descriptor, fcntl.F_GETFL) == flags
        finally:
            os.close(descriptor)
            if sender is not None:
                os.close(sender)

    asyncio.run(scenario())


@pytest.mark.parametrize("action", ["press button", "release button", "motion pir"])
@pytest.mark.parametrize("ending", ["quit", "eof"])
def test_action_without_target_does_not_block_quit_or_eof(tmp_path, action, ending, cli_process) -> None:
    async def scenario() -> None:
        path = tmp_path / "commands.txt"
        path.write_text(action + "\n" + ("quit\n" if ending == "quit" else ""), encoding="utf-8")
        async with asyncio.timeout(2):
            with path.open("rb") as source:
                async with cli_process(stdin=source) as cli:
                    await cli.until("ERROR NO_TARGET")
                    await cli.until("OBSERVATION_STOPPED")
                    assert "reason=no_target_connected" in cli.logs[-1]
                    await cli.wait(0)

    asyncio.run(scenario())


@pytest.mark.parametrize("ending", ["quit", "eof"])
def test_action_during_handshake_does_not_block_quit_or_eof(ending, cli_process) -> None:
    async def scenario() -> None:
        async with asyncio.timeout(2), cli_process() as cli:
            port = await cli.listening()
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            try:
                await read_frame(reader)
                # Keep the target connected without sending HELLO or its snapshot.
                assert cli.process.stdin is not None
                cli.process.stdin.write(b"press button\n")
                await cli.process.stdin.drain()
                await cli.until("ERROR NO_TARGET")
                if ending == "quit":
                    cli.process.stdin.write(b"quit\n")
                    await cli.process.stdin.drain()
                else:
                    cli.process.stdin.close()
                await cli.until("OBSERVATION_STOPPED")
                assert "reason=target_not_ready" in cli.logs[-1]
                await cli.wait(0)
            finally:
                writer.close()
                await writer.wait_closed()

    asyncio.run(scenario())


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf"])
def test_connect_timeout_requires_positive_finite_seconds(value, bench_path) -> None:
    result = CliRunner().invoke(app, ["sim", "--bench", str(bench_path), "--connect-timeout", value])
    assert result.exit_code == 2
    assert "positive finite" in result.output and "seconds" in result.output


@pytest.mark.parametrize("phase", ["disconnected", "tcp", "snapshot"])
def test_wait_deadline_includes_connection_and_session_readiness(phase, cli_process) -> None:
    async def scenario() -> None:
        async with asyncio.timeout(2), cli_process(connect_timeout=0.05) as cli:
            port = await cli.listening()
            writer = None
            try:
                if phase != "disconnected":
                    reader, writer = await asyncio.open_connection("127.0.0.1", port)
                    await read_frame(reader)
                    if phase == "snapshot":
                        writer.write(encode(Frame(0, 100, Hello(1, GPIO_COUNT, PWM_RANGE, 3))))
                        for pin in range(GPIO_COUNT - 1):
                            writer.write(encode(Frame(pin + 1, 100, GpioOut(pin, 0, 0, 0))))
                        await writer.drain()
                assert cli.process.stdin is not None
                cli.process.stdin.write(b"wait target\n")
                await cli.process.stdin.drain()
                await cli.until("WAITING_FOR_TARGET")
                await cli.until("OBSERVATION_STOPPED")
                assert "verdict=INCONCLUSIVE reason=no_target_connected" in cli.logs[-1]
                await cli.wait(0)
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["disconnected", "tcp", "snapshot"])
@pytest.mark.parametrize("ending", ["quit", "eof"])
def test_quit_or_eof_interrupts_wait(phase, ending, cli_process) -> None:
    async def scenario() -> None:
        # The wait deadline cannot be responsible for this timely exit.
        async with asyncio.timeout(2), cli_process(connect_timeout=60) as cli:
            port = await cli.listening()
            writer = None
            try:
                if phase != "disconnected":
                    reader, writer = await asyncio.open_connection("127.0.0.1", port)
                    await read_frame(reader)
                    if phase == "snapshot":
                        writer.write(encode(Frame(0, 100, Hello(1, GPIO_COUNT, PWM_RANGE, 3))))
                        for pin in range(GPIO_COUNT - 1):
                            writer.write(encode(Frame(pin + 1, 100, GpioOut(pin, 0, 0, 0))))
                        await writer.drain()
                assert cli.process.stdin is not None
                cli.process.stdin.write(b"wait\n")
                await cli.process.stdin.drain()
                await cli.until("WAITING_FOR_TARGET")
                if ending == "quit":
                    cli.process.stdin.write(b"quit\n")
                    await cli.process.stdin.drain()
                else:
                    cli.process.stdin.close()
                await cli.until("OBSERVATION_STOPPED")
                assert "verdict=INCONCLUSIVE" in cli.logs[-1]
                await cli.wait(0)
            finally:
                if writer is not None:
                    writer.close()
                    await writer.wait_closed()

    asyncio.run(scenario())


def test_wait_script_with_hostsim_connected_after_cli_start(tmp_path, cli_process, twin_binary, twin_client) -> None:
    async def scenario() -> None:
        path = tmp_path / "commands.txt"
        path.write_text("wait\npress button\nrelease button\nquit\n", encoding="utf-8")
        with path.open("rb") as source:
            async with cli_process(stdin=source, connect_timeout=5) as cli:
                port = await cli.listening()
                await cli.until("WAITING_FOR_TARGET")
                accepted = asyncio.get_running_loop().create_future()
                # Hold HELLO until the sample's stdin setup has completed.
                async with await asyncio.start_server(
                    lambda reader, writer: accepted.set_result((reader, writer)), "127.0.0.1", 0
                ) as proxy:
                    process = await asyncio.create_subprocess_exec(
                        str(twin_binary),
                        "--host",
                        "127.0.0.1",
                        "--port",
                        str(proxy.sockets[0].getsockname()[1]),
                        "--timeout-ms",
                        "10000",
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    assert process.stderr is not None
                    diagnostics = asyncio.create_task(process.stderr.read())
                    jobs: list[asyncio.Task[None]] = []
                    target_writer = host_writer = None
                    try:
                        twin = twin_client(process)
                        for command in ("SELECT 20 0", "PUD 20 2", "EVENT 20 7 99 3", "SELECT 16 1", "WRITE 16 0"):
                            await twin.command(command)
                        target_reader, target_writer = await accepted
                        host_reader, host_writer = await asyncio.open_connection("127.0.0.1", port)
                        input_count = output_count = 0
                        outputs_changed = asyncio.Condition()

                        async def commands() -> None:
                            nonlocal input_count
                            try:
                                while True:
                                    frame = await read_frame(host_reader)
                                    if isinstance(frame.payload, TimeSync):
                                        # The script advances after the sample handles each edge.
                                        async with outputs_changed:
                                            await outputs_changed.wait_for(
                                                lambda count=input_count: output_count == count
                                            )
                                    elif isinstance(frame.payload, GpioIn):
                                        input_count += 1
                                    target_writer.write(encode(frame))
                                    await target_writer.drain()
                            except asyncio.IncompleteReadError:
                                return

                        async def observations() -> None:
                            nonlocal output_count
                            try:
                                while True:
                                    frame = await read_frame(target_reader)
                                    payload = frame.payload
                                    if (
                                        isinstance(payload, GpioOut)
                                        and payload.pin == 16
                                        and payload.select == OUTPUT
                                        and output_count < input_count
                                        and payload.level == (1 if output_count == 0 else 0)
                                    ):
                                        async with outputs_changed:
                                            output_count += 1
                                            outputs_changed.notify_all()
                                    host_writer.write(encode(frame))
                                    await host_writer.drain()
                            except asyncio.IncompleteReadError:
                                return

                        async def sample() -> None:
                            for edge, level in ((2, 1), (1, 0)):
                                event = await twin.event()
                                assert event[:4] == [7, 99, 20, edge]
                                await twin.command(f"WRITE 16 {level}")

                        jobs = [
                            asyncio.create_task(commands()),
                            asyncio.create_task(observations()),
                            asyncio.create_task(sample()),
                        ]
                        await cli.until("OBSERVATION_COMPLETE")
                        await jobs[-1]
                        await cli.wait(0)
                        assert input_count == output_count == 2
                        assert any("TARGET_READY" in line for line in cli.logs)
                        assert any("DISPLAY led value=1" in line for line in cli.logs)
                        assert any("DISPLAY led value=0" in line for line in cli.logs)
                        assert not any(line.startswith("ERROR") for line in cli.logs)
                    finally:
                        for job in jobs:
                            job.cancel()
                        results = await asyncio.gather(*jobs, return_exceptions=True)
                        for writer in (target_writer, host_writer):
                            if writer is not None:
                                writer.close()
                                await writer.wait_closed()
                        if process.returncode is None:
                            process.terminate()
                        await process.wait()
                        stderr = (await diagnostics).decode("utf-8")
                        assert "AddressSanitizer" not in stderr and "runtime error:" not in stderr, stderr
                        assert all(
                            result is None or isinstance(result, asyncio.CancelledError) for result in results
                        ), results

    asyncio.run(scenario())
