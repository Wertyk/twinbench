"""A full, unread OS pipe cannot prevent sim shutdown or resource cleanup."""

import fcntl
import os
import re
import select
import signal
import socket
import subprocess
import sys
from time import monotonic

import pytest

# A separate pipe acknowledges the actual write attempt, without replacing it.
WRITE_BARRIER = """
import os, sys, typer
from twinbench import cli, output
from twinbench.runtime import LinkServer
ready = int(sys.argv.pop(1))
enter = LinkServer.__aenter__
async def entered(self):
    result = await enter(self)
    os.write(ready, f'PORT={self.port}\\n'.encode())
    return result
LinkServer.__aenter__ = entered
attempted = False
def mark():
    global attempted
    if not attempted:
        attempted = True
        os.write(ready, b'WRITE_ATTEMPT\\n')
echo = typer.echo
def observed_echo(*args, **kwargs):
    if not kwargs.get('err'):
        mark()
    return echo(*args, **kwargs)
typer.echo = observed_echo
write = output.QueuedLog._write
def observed_write(self, fd, data):
    mark()
    return write(self, fd, data)
output.QueuedLog._write = observed_write
final = output.write_final_lines
def observed_final(*args, **kwargs):
    os.write(ready, b'FINAL_WRITE\\n')
    return final(*args, **kwargs)
output.write_final_lines = observed_final
cli.main()
"""


def _fill_pipe(fd):
    os.set_blocking(fd, False)
    count = 0
    while True:
        try:
            count += os.write(fd, b"x" * 4096)
        except BlockingIOError:
            break
    while True:
        try:
            count += os.write(fd, b"x")
        except BlockingIOError:
            break
    os.set_blocking(fd, True)
    assert count > 0


def _until(fd, marker, deadline):
    result = b""
    while marker not in result:
        remaining = deadline - monotonic()
        assert remaining > 0 and select.select([fd], [], [], remaining)[0], result
        chunk = os.read(fd, 4096)
        assert chunk, result
        result += chunk
    return result


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
@pytest.mark.parametrize("shared_stderr", [False, True])
def test_full_unread_pipe_has_bounded_signal_exit_and_cleanup(bench_path, signum, shared_stderr):
    output_r, output_w = os.pipe()
    input_r, input_w = os.pipe()
    ready_r, ready_w = os.pipe()
    original = fcntl.fcntl(input_r, fcntl.F_GETFL)
    process = None
    try:
        _fill_pipe(output_w)
        process = subprocess.Popen(
            [sys.executable, "-c", WRITE_BARRIER, str(ready_w), "sim", "--bench", str(bench_path), "--port", "0"],
            stdin=input_r,
            stdout=output_w,
            stderr=output_w if shared_stderr else subprocess.PIPE,
            pass_fds=(ready_w,),
        )
        os.close(ready_w)
        ready_w = None
        ready = _until(ready_r, b"WRITE_ATTEMPT\n", monotonic() + 5)
        port = int(re.search(rb"PORT=(\d+)\n", ready)[1])
        assert fcntl.fcntl(input_r, fcntl.F_GETFL) & os.O_NONBLOCK
        process.send_signal(signum)
        deadline = monotonic() + 4
        if shared_stderr:
            _until(ready_r, b"FINAL_WRITE\n", deadline)
            # A different signal during blocked final output preserves the first.
            process.send_signal(signal.SIGINT if signum == signal.SIGTERM else signal.SIGTERM)
        assert process.wait(timeout=max(0, deadline - monotonic())) == 128 + signum
        assert fcntl.fcntl(input_r, fcntl.F_GETFL) == original
        assert os.get_blocking(output_w)
        with socket.socket() as probe:
            probe.settimeout(1)
            assert probe.connect_ex(("127.0.0.1", port)) != 0
        if not shared_stderr:
            errors = process.stderr.read()
            assert re.search(rb"LOG_DROPPED count=[1-9]\d* reason=stdout_backpressure\n", errors)
            assert b"OUTPUT_INCOMPLETE dropped=" in errors
            assert re.search(
                rb"OBSERVATION_STOPPED verdict=INCONCLUSIVE reason=output_incomplete dropped=[1-9]\d*\n$", errors
            )
        with pytest.raises(ProcessLookupError):
            os.kill(process.pid, 0)
    finally:
        if process is not None:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=3)
            if process.stderr is not None:
                process.stderr.close()
        for fd in (output_r, output_w, input_r, input_w, ready_r, ready_w):
            if fd is not None:
                os.close(fd)


def test_readable_output_retains_command_and_verdict_order(bench_path):
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from twinbench.cli import main; main()",
            "sim",
            "--bench",
            str(bench_path),
            "--port",
            "0",
        ],
        input="press button\nrelease button\nquit\n",
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 0 and result.stderr == ""
    lines = result.stdout.splitlines()
    assert re.fullmatch(r"Listening on 127\.0\.0\.1:\d+; waiting for target", lines[0])
    assert lines[1] == (
        "Commands: wait [target] | press NAME | release NAME | motion NAME | set NAME FIELD VALUE | "
        "rotate NAME STEPS cw|ccw | fault NAME SCOPE KIND SEED [KEY=JSON ...] | quit"
    )
    assert lines[2:] == [
        "ERROR NO_TARGET target is not connected or ready; command ignored",
        "ERROR NO_TARGET target is not connected or ready; command ignored",
        "OBSERVATION_STOPPED verdict=INCONCLUSIVE reason=no_target_connected",
    ]


@pytest.mark.parametrize("scenario_code", [0, 1])
def test_run_marks_lost_console_evidence_without_erasing_proven_failure(scenario_code):
    code = """
import sys
from twinbench import scenario_run
async def emit(*args, **options):
    for index in range(600):
        options['log'](f'{index:06d} ' + 'x' * 890)
    options['finals'].append('SCENARIO verdict=PASS name="synthetic" reason=complete')
    return int(sys.argv.pop())
scenario_run.run_files = emit
from twinbench.cli import main
main()
"""
    read_fd, write_fd = os.pipe()
    process = None
    try:
        _fill_pipe(write_fd)
        process = subprocess.Popen(
            [sys.executable, "-c", code, "run", "unused.toml", str(scenario_code)],
            stdout=write_fd,
            stderr=subprocess.PIPE,
        )
        _, errors = process.communicate(timeout=6)
        assert process.returncode == (1 if scenario_code else 2), errors
        assert b"LOG_DROPPED count=600 reason=stdout_backpressure\n" in errors
        assert b"OUTPUT_INCOMPLETE dropped=600 verdict=INCONCLUSIVE\n" in errors
        assert errors.endswith(b"reason=FINAL_OUTPUT_INTERRUPTED output=incomplete\n")
        assert b"Traceback" not in errors
    finally:
        if process is not None:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=3)
            process.stderr.close()
        os.close(read_fd)
        os.close(write_fd)
