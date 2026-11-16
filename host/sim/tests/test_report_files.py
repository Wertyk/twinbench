"""Report destinations cannot block scenario startup or command shutdown."""

import asyncio
import errno
import os
import signal
import socket
import subprocess
import sys
from contextlib import suppress

import pytest

import twinbench.scenario_run as runner
from twinbench.signals import ShutdownSignals

from .test_scenario_run import bounded, cli, spec


@pytest.mark.parametrize("option", ["--junit", "--html"])
@pytest.mark.parametrize("kind", ["fifo", "directory", "symlink_fifo", "socket", "symlink_device"])
def test_special_report_path_is_rejected_before_any_scenario(tmp_path, monkeypatch, option, kind):
    report = tmp_path / "report"
    with socket.socket(socket.AF_UNIX) as listener:
        if kind == "fifo":
            os.mkfifo(report)
        elif kind == "directory":
            report.mkdir()
        elif kind == "symlink_fifo":
            fifo = tmp_path / "fifo"
            os.mkfifo(fifo)
            report.symlink_to(fifo)
        elif kind == "socket":
            monkeypatch.chdir(tmp_path)
            listener.bind(report.name)
        else:
            report.symlink_to(os.devnull)
        result = cli(spec(tmp_path), tmp_path / "missing.toml", option, report, "--timeout", 0.1)
    assert result.returncode == 2, result.stdout + result.stderr
    message = f"REPORT_WRITE_FAILED option={option} verdict=INCONCLUSIVE reason=expected a regular report file"
    assert message in result.stdout and message in result.stderr
    assert "RUN_STARTED" not in result.stdout and "TARGET_STARTED" not in result.stdout
    assert "SCENARIO_INPUT" not in result.stdout
    assert "Traceback" not in result.stdout + result.stderr
    assert str(tmp_path) not in result.stdout + result.stderr


@pytest.mark.parametrize("option", ["--junit", "--html"])
def test_report_path_swapped_to_fifo_after_preflight(tmp_path, option):
    report = tmp_path / "report"
    code = """
import os
import twinbench.scenario_run as runner
original = runner._report_stat
def swapped(path):
    info = original(path)
    os.mkfifo(path)
    return info
runner._report_stat = swapped
from twinbench.cli import main
main()
"""
    result = subprocess.run(
        [sys.executable, "-c", code, "run", str(tmp_path / "missing.toml"), option, str(report)],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 2, result.stdout + result.stderr
    assert "expected a regular report file" in result.stderr
    assert "Traceback" not in result.stdout + result.stderr
    assert report.is_fifo() and not report.is_file()
    assert not list(tmp_path.glob(".twinbench-report-*.tmp"))


def test_report_path_swapped_during_temporary_write(tmp_path, monkeypatch):
    report = tmp_path / "report"
    report.write_text("previous report")
    monkeypatch.setattr(
        runner,
        "REPORT_WORKER",
        """
import os, sys
from pathlib import Path
from twinbench.scenario_run import _report_worker
original = os.fchmod
def swapped(fd, mode):
    path = Path(sys.argv[1])
    path.unlink()
    os.mkfifo(path)
    original(fd, mode)
os.fchmod = swapped
_report_worker()
""",
    )
    with pytest.raises(OSError, match="expected a regular report file"):
        bounded(runner._write_report(report, "complete report", ShutdownSignals()), timeout=5)
    assert report.is_fifo() and not report.is_file()
    assert not list(tmp_path.glob(".twinbench-report-*.tmp"))


@pytest.mark.parametrize("option", ["--junit", "--html"])
@pytest.mark.parametrize("sig", [None, signal.SIGINT, signal.SIGTERM])
def test_stalled_report_write_has_deadline_and_responds_to_signals(tmp_path, option, sig):
    report, ready = tmp_path / "report", tmp_path / "ready"
    # Stop after partial data reaches the temporary file, before publication.
    worker = f"""
import os, signal
from pathlib import Path
from twinbench.scenario_run import _report_worker
original = Path.open
def blocked(path, *args, **kwargs):
    stream = original(path, *args, **kwargs)
    if path.name.startswith('.twinbench-report-'):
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
from twinbench_core.scenario import ScenarioResult
from twinbench_core.timeline import Verdict
async def complete(scenario, **options):
    return ScenarioResult(scenario.name, Verdict.PASS, 'complete', None, (), ())
runner.run_scenario = complete
runner.REPORT_WORKER = {worker!r}
from twinbench.cli import main
main()
"""

    async def run():
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            code,
            "run",
            str(spec(tmp_path)),
            option,
            str(report),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        exited = asyncio.create_task(process.wait())
        writer_pid = None
        try:
            async with asyncio.timeout(5):
                while not ready.exists():
                    assert process.returncode is None
                    await asyncio.wait({exited}, timeout=0.01)
                writer_pid = int(ready.read_text())
                assert not report.exists()
                assert next(tmp_path.glob(".twinbench-report-*.tmp")).read_text() == "partial report"
                if sig is not None:
                    process.send_signal(sig)
                output, errors = await process.communicate()
            assert process.returncode == 2, (output, errors)
            expected = b"report write deadline expired" if sig is None else b"report write interrupted by shutdown"
            assert expected in errors
            assert b"REPORT_WRITE_FAILED" in errors
            assert b"Traceback" not in output + errors
            assert not report.exists() and not list(tmp_path.glob(".twinbench-report-*.tmp"))
            with pytest.raises(ProcessLookupError):
                os.kill(writer_pid, 0)
        finally:
            if process.returncode is None:
                process.kill()
            await process.communicate()
            exited.cancel()
            await asyncio.gather(exited, return_exceptions=True)
            if writer_pid is not None:
                # Successful shutdown already proved that this owned PID no longer exists.
                with suppress(ProcessLookupError):
                    os.kill(writer_pid, signal.SIGKILL)

    bounded(run(), timeout=8)


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("symlink", [False, True])
def test_regular_report_is_complete_and_preserves_mode(tmp_path, monkeypatch, existing, symlink):
    monkeypatch.setenv("PYTHONIOENCODING", "ascii")
    destination = tmp_path / "report"
    if existing:
        destination.write_text("previous report")
        destination.chmod(0o640)
    path = destination
    if symlink:
        path = tmp_path / "link"
        path.symlink_to(destination)
    text = "Report: \u00e9\u2192\n" * 100_000
    bounded(runner._write_report(path, text, ShutdownSignals()), timeout=5)
    assert destination.read_text() == text
    if existing:
        assert destination.stat().st_mode & 0o777 == 0o640
    if symlink:
        assert path.is_symlink()
    assert not list(tmp_path.glob(".twinbench-report-*.tmp"))


def test_report_access_time_change_does_not_count_as_path_substitution(tmp_path, monkeypatch):
    report = tmp_path / "report"
    report.write_text("previous report")
    monkeypatch.setattr(
        runner,
        "REPORT_WORKER",
        """
import os, sys
from pathlib import Path
from twinbench.scenario_run import _report_worker
original = os.fchmod
def read_metadata(fd, mode):
    path = Path(sys.argv[1])
    info = path.stat()
    os.utime(path, ns=(info.st_atime_ns + 1000000000, info.st_mtime_ns))
    original(fd, mode)
os.fchmod = read_metadata
_report_worker()
""",
    )
    bounded(runner._write_report(report, "complete report", ShutdownSignals()), timeout=5)
    assert report.read_text() == "complete report"
    assert not list(tmp_path.glob(".twinbench-report-*.tmp"))


@pytest.mark.parametrize("option", ["--junit", "--html"])
@pytest.mark.parametrize("kind", ["readonly_file", "readonly_directory", "missing_directory"])
def test_report_permission_and_missing_directory_errors_keep_previous_behavior(tmp_path, option, kind):
    directory = tmp_path / "output"
    report = directory / "report"
    if kind != "missing_directory":
        directory.mkdir()
    if kind == "readonly_file":
        report.write_text("previous report")
        report.chmod(0o400)
    elif kind == "readonly_directory":
        directory.chmod(0o500)
    try:
        result = cli(tmp_path / "missing.toml", option, report)
        assert result.returncode == 2
        assert "SCENARIO_INPUT" in result.stdout and "REPORT_WRITE_FAILED" in result.stderr
        assert "Traceback" not in result.stdout + result.stderr
        if kind == "readonly_file":
            assert report.read_text() == "previous report"
        else:
            assert not report.exists()
    finally:
        if directory.exists():
            directory.chmod(0o700)
        if report.exists():
            report.chmod(0o600)


def test_partial_report_write_error_preserves_old_report(tmp_path, monkeypatch):
    report = tmp_path / "report"
    report.write_text("previous report")
    monkeypatch.setattr(
        runner,
        "REPORT_WORKER",
        f"""
import os
from pathlib import Path
from twinbench.scenario_run import _report_worker
def failed(fd, mode):
    raise OSError({errno.ENOSPC}, 'test disk full')
os.fchmod = failed
_report_worker()
""",
    )
    with pytest.raises(OSError, match="test disk full"):
        bounded(runner._write_report(report, "new report", ShutdownSignals()), timeout=5)
    assert report.read_text() == "previous report"
    assert not list(tmp_path.glob(".twinbench-report-*.tmp"))
