"""Interrupted twin runs retain reports; only a later signal cancels their writer."""

import asyncio
import os
import signal
import subprocess
import sys
from contextlib import suppress
from html.parser import HTMLParser
from xml.etree import ElementTree as ET

import pytest

from twinbench.signals import ShutdownSignals

from .test_scenario_run import assert_reaped, bounded, spec

CLI = "from twinbench.cli import main; main()"
INTERRUPTED = "INTERRUPTED: shutdown requested"


def _observing_scenario(tmp_path):
    return spec(
        tmp_path,
        steps="""
[[steps]]
name="Ready to interrupt"
kind="twin"
command="NOW"
[[steps]]
name="Keep observing"
kind="observe"
duration_ms=60000
""",
    )


async def _until_observing(process):
    output = b""
    while b'STEP verdict=PASS name="Ready to interrupt"' not in output:
        line = await process.stdout.readline()
        assert line, (process.returncode, output)
        output += line
    return output


class _HtmlText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.text = []

    def handle_data(self, data):
        self.text.append(data)


def _assert_interrupted_report(path):
    text = path.read_text()
    if path.suffix == ".xml":
        suite = ET.fromstring(text)
        assert (suite.get("tests"), suite.get("errors"), suite.get("failures")) == ("1", "1", "0")
        error = suite.find("testcase/error")
        assert error is not None and error.get("type") == "INCONCLUSIVE"
        assert INTERRUPTED in error.get("message") and INTERRUPTED in error.text
    else:
        parser = _HtmlText()
        parser.feed(text)
        parser.close()
        assert text.endswith("</body></html>")
        assert "Boundary test: INCONCLUSIVE" in parser.text
        assert INTERRUPTED in "".join(parser.text)


@pytest.mark.parametrize("registration_gap", [False, True])
def test_report_signal_checkpoint_preserves_shutdown_and_catches_registration_gap(registration_gap):
    signals = ShutdownSignals()
    signals._receive(signal.SIGINT, None)  # pyright: ignore[reportPrivateUsage]
    generation = signals.generation
    if registration_gap:
        signals._receive(signal.SIGTERM, None)  # pyright: ignore[reportPrivateUsage]
    calls = []
    signals.bind_after(lambda: calls.append("stop"), generation)
    assert signals.requested
    assert calls == (["stop"] if registration_gap else [])
    signals._receive(signal.SIGTERM, None)  # pyright: ignore[reportPrivateUsage]
    assert calls == ["stop"] * (2 if registration_gap else 1)
    signals.bind(None)
    assert signals.requested


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("merged", [False, True])
def test_signal_during_real_scenario_retains_both_reports(tmp_path, sig, merged):
    scenario = _observing_scenario(tmp_path)
    junit, html = tmp_path / "result.xml", tmp_path / "result.html"

    async def run():
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            CLI,
            "run",
            str(scenario),
            "--junit",
            str(junit),
            "--html",
            str(html),
            "--timeout",
            "60",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT if merged else asyncio.subprocess.PIPE,
        )
        try:
            async with asyncio.timeout(8):
                output = await _until_observing(process)
                process.send_signal(sig)
                more, errors = await process.communicate()
            output += more
            assert process.returncode == 2, (output, errors)
            assert INTERRUPTED.encode() in output
            assert b"REPORT_WRITE_FAILED" not in output + (errors or b"")
            assert b"Traceback" not in output + (errors or b"")
            assert_reaped(output.decode())
            for path in (junit, html):
                _assert_interrupted_report(path)
            assert not list(tmp_path.glob(".twinbench-report-*.tmp"))
        finally:
            if process.returncode is None:
                process.kill()
            await process.communicate()

    bounded(run(), timeout=10)


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("option", ["--junit", "--html"])
def test_second_signal_cancels_only_active_report_once(tmp_path, sig, option):
    scenario = _observing_scenario(tmp_path)
    junit, html, ready = tmp_path / "result.xml", tmp_path / "result.html", tmp_path / "ready"
    report, other = (junit, html) if option == "--junit" else (html, junit)
    worker = f"""
import os, signal, sys
from pathlib import Path
from twinbench.scenario_run import _report_worker
original = Path.open
def blocked(path, *args, **kwargs):
    stream = original(path, *args, **kwargs)
    if path.name.startswith('.twinbench-report-') and Path(sys.argv[1]).name == {report.name!r}:
        stream.write('partial report')
        stream.flush()
        ready = Path({str(ready)!r})
        pending = ready.with_suffix('.tmp')
        pending.write_text(str(os.getpid()))
        pending.replace(ready)
        signal.pause()
    return stream
Path.open = blocked
_report_worker()
"""
    code = f"""
import twinbench.scenario_run as runner
runner.REPORT_WORKER = {worker!r}
runner.REPORT_TIMEOUT = 60
{CLI}
"""

    async def run():
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            code,
            "run",
            str(scenario),
            "--junit",
            str(junit),
            "--html",
            str(html),
            "--timeout",
            "60",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        exited = asyncio.create_task(process.wait())
        writer_pid = None
        try:
            async with asyncio.timeout(8):
                output = await _until_observing(process)
                process.send_signal(sig)
                while not ready.is_file():
                    assert process.returncode is None, "CLI exited before starting the interrupted run's report"
                    await asyncio.wait({exited}, timeout=0.01)
                writer_pid = int(ready.read_text())
                assert not report.exists()
                assert next(tmp_path.glob(".twinbench-report-*.tmp")).read_text() == "partial report"
                process.send_signal(sig)
                async with asyncio.timeout(3):
                    more, _ = await process.communicate()
            output += more
            assert process.returncode == 2, output
            failures = [line for line in output.splitlines() if line.startswith(b"REPORT_WRITE_FAILED")]
            assert failures == [
                f"REPORT_WRITE_FAILED option={option} verdict=INCONCLUSIVE "
                "reason=report write interrupted by shutdown".encode()
            ], output
            assert b"Traceback" not in output
            assert not report.exists() and not list(tmp_path.glob(".twinbench-report-*.tmp"))
            _assert_interrupted_report(other)
            assert_reaped(output.decode())
            with pytest.raises(ProcessLookupError):
                os.kill(writer_pid, 0)
        finally:
            if process.returncode is None:
                process.kill()
            await process.communicate()
            exited.cancel()
            await asyncio.gather(exited, return_exceptions=True)
            if writer_pid is not None:
                with suppress(ProcessLookupError):
                    os.kill(writer_pid, signal.SIGKILL)

    bounded(run(), timeout=10)


@pytest.mark.parametrize("preflight", [False, True])
@pytest.mark.parametrize("sink", ["pipe", "file"])
def test_report_error_is_single_line_when_output_streams_share_destination(tmp_path, preflight, sink):
    report = tmp_path / "report"
    if preflight:
        report.mkdir()
    else:
        report = tmp_path / "missing/report"
    with (tmp_path / "cli.log").open("w+") as stream:
        result = subprocess.run(
            [sys.executable, "-c", CLI, "run", str(tmp_path / "missing.toml"), "--junit", str(report)],
            stdout=subprocess.PIPE if sink == "pipe" else stream,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=5,
        )
        stream.seek(0)
        output = result.stdout if sink == "pipe" else stream.read()
    assert result.returncode == 2, output
    assert output.count("REPORT_WRITE_FAILED option=--junit") == 1, output
    assert "Traceback" not in output
