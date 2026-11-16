"""Regressions for the shared scenario command, before pytest adaptation."""

import asyncio
import json
import signal
import socket
import subprocess
import sys
import tomllib
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

import twinbench.scenario_run as runner
from twinbench.signals import ShutdownSignals
from twinbench_core.scenario import WaitStep, parse_scenario
from twinbench_core.timeline import Verdict

from .test_run_fix1 import CLI
from .test_scenario_run import assert_reaped, bounded, cli, spec


def test_package_import_with_run_argument_preserves_signal_handlers():
    code = """
import signal, sys
sys.argv = ['consumer', 'run']
before = [signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)]
import twinbench
assert before == [signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)]
"""
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=5)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("interrupt", [False, True])
@pytest.mark.parametrize("proven_failure", [False, True])
def test_final_output_has_deadline_and_interrupt_after_reports(tmp_path, interrupt, proven_failure):
    steps = "\n".join(f'[[steps]]\nname="Step {i}"\nkind="twin"\ncommand="NOW"' for i in range(800))
    checks = (
        '\n[[checks]]\nname="Missing high"\nkind="eventually"\ncondition={kind="gpio",pin=16,level="high"}'
        if proven_failure
        else ""
    )
    path = spec(tmp_path, steps=steps, checks=checks)
    report = tmp_path / "ready.xml"

    async def run():
        process = await asyncio.create_subprocess_exec(
            *CLI,
            str(path),
            "--junit",
            str(report),
            "--timeout",
            "8",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=1024,
        )
        exited = asyncio.create_task(process.wait())
        try:
            async with asyncio.timeout(12):
                while not report.exists():
                    assert process.returncode is None
                    await asyncio.wait({exited}, timeout=0.01)
                if interrupt:
                    process.send_signal(signal.SIGINT)
                # stdout is deliberately not consumed until the child has exited.
                async with asyncio.timeout(4):
                    while process.returncode is None:
                        await asyncio.wait({exited}, timeout=0.01)
                output, errors = await process.communicate()
            assert process.returncode == (1 if proven_failure else 2), (output, errors)
            assert b"FINAL_OUTPUT_INTERRUPTED" in errors
            assert_reaped(output.decode())
        finally:
            if process.returncode is None:
                process.kill()
            await process.communicate()
            exited.cancel()
            await asyncio.gather(exited, return_exceptions=True)

    bounded(run(), timeout=15)


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_signal_after_verdict_during_process_exit_retains_verdict_code(tmp_path, sig):
    path = spec(tmp_path)
    # A handshake holds interpreter shutdown after the final line is observable.
    code = """
import atexit, os, signal, sys
def exit_barrier():
    assert signal.getsignal(signal.SIGINT) == signal.SIG_IGN
    assert signal.getsignal(signal.SIGTERM) == signal.SIG_IGN
    os.write(2, b'EXIT_READY\\n')
    sys.stdin.readline()
atexit.register(exit_barrier)
from twinbench.cli import main
main()
"""

    async def run():
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            code,
            "run",
            str(path),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            async with asyncio.timeout(5):
                assert await process.stderr.readline() == b"EXIT_READY\n"
                process.send_signal(sig)
                process.stdin.write(b"continue\n")
                await process.stdin.drain()
                output, errors = await process.communicate()
            assert b"verdict=PASS" in output
            assert process.returncode == 0, errors
        finally:
            if process.returncode is None:
                process.kill()
            await process.communicate()

    bounded(run())


def test_report_failure_uses_independent_stderr_when_stdout_is_blocked(tmp_path):
    code = """
import sys
import twinbench.scenario_run as runner
from dataclasses import replace
from twinbench_core.scenario import ScenarioResult
from twinbench_core.timeline import Verdict
async def fake(scenario, **options):
    options['log']('x' * 950 + '\\n' + 'x' * 100000)
    return ScenarioResult(scenario.name, Verdict.PASS, 'complete', None, (), ())
runner.run_scenario = fake
from twinbench.cli import main
main()
"""
    paths = [spec(tmp_path)] * 40

    async def run():
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            code,
            "run",
            *map(str, paths),
            "--junit",
            str(tmp_path / "absent/out.xml"),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=1024,
        )
        try:
            async with asyncio.timeout(7):
                errors = await process.stderr.read()
                output, _ = await process.communicate()
            assert process.returncode == 2, output
            assert b"REPORT_WRITE_FAILED option=--junit" in errors
        finally:
            if process.returncode is None:
                process.kill()
            await process.communicate()

    bounded(run())


def test_timeout_primary_reason_precedes_bounded_step_details(tmp_path):
    steps = "\n".join(f'[[steps]]\nname="Unfinished {i}"\nkind="twin"\ncommand="NOW"' for i in range(100))
    result = cli(spec(tmp_path, steps=steps), "--timeout", 0.001)
    summary = next(line for line in result.stdout.splitlines() if line.startswith("SCENARIO "))
    assert result.returncode == 2
    assert "reason=SCENARIO_TIMEOUT:" in summary
    assert len(summary.encode()) < 1024 and summary.count("Step has not completed") <= 2


def test_unreadable_scenario_does_not_prevent_next_scenario_or_report(tmp_path):
    path = spec(tmp_path)
    path.chmod(0)
    report = tmp_path / "result.xml"
    try:
        result = cli(path, "scenarios/run-sensor.toml", "--junit", report)
    finally:
        path.chmod(0o600)
    assert result.returncode == 2
    suite = ET.fromstring(report.read_text())
    assert suite.attrib["tests"] == "2" and suite.attrib["errors"] == "1"
    assert "SCENARIO_INPUT" in result.stdout and "SCENARIO verdict=PASS" in result.stdout
    assert str(tmp_path) not in result.stdout + result.stderr


def test_summary_has_verdict_first_and_json_name(tmp_path):
    path = spec(tmp_path)
    name = 'real verdict=PASS reason=fine "quoted"'
    path.write_text(path.read_text().replace('"Boundary test"', json.dumps(name)))
    result = cli(path)
    summary = next(line for line in result.stdout.splitlines() if line.startswith("SCENARIO "))
    assert summary.startswith("SCENARIO verdict=PASS name=")
    decoded, _ = json.JSONDecoder().raw_decode(summary.split("name=", 1)[1])
    assert decoded == name


def test_busy_port_is_inconclusive_with_port_number(tmp_path):
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        port = occupied.getsockname()[1]
        result = cli(spec(tmp_path), "--port", port)
    assert result.returncode == 2
    assert f"LINK_PORT_IN_USE: port={port}" in result.stdout
    assert "RUNNER_ERROR" not in result.stdout


def test_first_twin_event_wait_includes_start_of_actual_coverage(tmp_path, monkeypatch):
    path = spec(
        tmp_path,
        steps="""
[[steps]]
name="Startup output event"
kind="wait"
deadline_ms=100
condition={kind="gpio_edge",pin=16,edge="falling"}
""",
    )
    advance = runner.advance
    observed = []

    def checked(scenario, state, timeline, observations):
        if state.index == 0 and isinstance(scenario.steps[0], WaitStep):
            # These are the live twin's startup timestamps, not invented marks.
            observed.append((timeline.start_ns, state.event_start_ns, state.entered_ns))
        return advance(scenario, state, timeline, observations)

    monkeypatch.setattr(runner, "advance", checked)
    result = bounded(
        runner.run_scenario(
            parse_scenario(tomllib.loads(path.read_text())),
            port=0,
            timeout=1,
            access=Path("unused"),
            signals=ShutdownSignals(),
            log=lambda _: None,
        )
    )
    assert observed and result.verdict == Verdict.INCONCLUSIVE
    assert all(boundary == start and entered > start for start, boundary, entered in observed)
