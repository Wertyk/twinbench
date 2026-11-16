"""Review regressions for scoped interruption, imperative entry and pytest metadata."""

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
from contextlib import suppress
from xml.etree import ElementTree as ET

import pytest

from twinbench.run_targets import ROOT
from twinbench.scenario_run import summary_line
from twinbench_core.scenario import ScenarioResult
from twinbench_core.timeline import Verdict

from .test_pytest_plugin import OWNERSHIP, assert_outcome, assert_owned_reaped, child_pytest, pytest_command
from .test_run_fix1 import CLI
from .test_scenario_run import assert_reaped, bounded, cli, spec


def interrupt_pytest(directory, source, conftest, sig=signal.SIGINT, *, owned=True):
    source += """
def test_02_must_not_run():
    from pathlib import Path
    Path('continued').write_text('unexpected continuation')
"""
    conftest += """
import signal
previous_term = signal.getsignal(signal.SIGTERM)
def pytest_sessionfinish():
    assert signal.getsignal(signal.SIGTERM) == previous_term
"""

    async def run():
        process = await asyncio.create_subprocess_exec(
            *pytest_command(directory, source, conftest=conftest),
            cwd=directory,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        output = b""
        try:
            async with asyncio.timeout(8):
                while b"INTERRUPT_READY" not in output:
                    line = await process.stdout.readline()
                    assert line, output
                    output += line
                process.send_signal(sig)
                more, errors = await process.communicate()
                output += more
            assert process.returncode == 2, (output, errors)
            assert not (directory / "continued").exists(), output
            for unexpected in (b"BaseEventLoop.__del__", b"never awaited", b"Exception ignored", b"Task exception"):
                assert unexpected not in output + errors, (output, errors)
            if owned:
                assert_owned_reaped(directory)
            return output, errors
        finally:
            if process.returncode is None:
                process.kill()
            await process.communicate()
            if owned and (directory / "owned.pid").exists():
                with suppress(ProcessLookupError):
                    os.kill(int((directory / "owned.pid").read_text()), signal.SIGKILL)

    return bounded(run())


@pytest.mark.parametrize("mode", ["run_file", "context_exit"])
@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_interrupt_stops_session_after_cleanup_on_file_and_context_exit(tmp_path, mode, sig):
    if mode == "run_file":
        path = spec(tmp_path, steps='[[steps]]\nname="Long"\nkind="observe"\nduration_ms=60000\n')
        conftest = (
            OWNERSHIP
            + """
import twinbench.scenario_run as runner
tick = runner._changed_or_tick
async def pending(*args):
    print('INTERRUPT_READY', flush=True)
    await tick(*args)
runner._changed_or_tick = pending
"""
        )
        source = f"""
def test_01_interrupt(run_file):
    run_file({str(path)!r}, timeout=60)
"""
    else:
        conftest = (
            OWNERSHIP
            + """
from twinbench.runtime import Connection
async def pending(self):
    print('INTERRUPT_READY', flush=True)
    await asyncio.Event().wait()
Connection.finish = pending
"""
        )
        source = """
def test_01_interrupt(bench, sample):
    with bench(devices=[dict(name='led',kind='led',pin=16)],timeout=60).run(sample.twin()) as run:
        run.eventually(name='Low',condition=dict(kind='gpio',pin=16,level='low'))
"""
    interrupt_pytest(tmp_path, source, conftest, sig)


def test_sigterm_cleans_a_nonexiting_qemu_target_and_restores_handler(tmp_path):
    conftest = """
import asyncio, signal, sys
from pathlib import Path
import twinbench.scenario_run as runner
class NonexitingTarget:
    configuration = 'test target'
    program_status = None
    def __init__(self, *args, **kwargs):
        self.process = None
    async def start(self, port):
        self.process = await asyncio.create_subprocess_exec(sys.executable, '-c', 'import signal; signal.pause()',
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        Path('owned.pid').write_text(str(self.process.pid))
        print('INTERRUPT_READY', flush=True)
    async def health(self, **options):
        return None
    async def close(self):
        self.process.terminate()
        await self.process.wait()
        Path('closed').write_text('closed')
runner.QemuTarget = NonexitingTarget
"""
    source = """
import pytest
@pytest.mark.twinbench_qemu
def test_01_interrupt(bench, sample):
    with bench(devices=[dict(name='led',kind='led',pin=16)],timeout=60).run(sample.qemu(binary='fake')):
        raise AssertionError('target never connects')
"""
    interrupt_pytest(tmp_path, source, conftest, signal.SIGTERM)


PAUSE = """
import asyncio
import twinbench.scenario_run as executor
from twinbench.run_targets import TwinTarget
connections, targets = [], []
barrier, start = executor._barrier, TwinTarget.start
async def trace(connection):
    connections.append(connection)
    return await barrier(connection)
async def launched(self, port):
    await start(self, port)
    targets.append(self)
executor._barrier, TwinTarget.start = trace, launched
async def user_code_pause(emit=False):
    connection = connections[-1]
    beginning = await barrier(connection)
    emitted = False
    async with asyncio.timeout(3):
        while connection.session.watermark_ns < beginning + 400_000_000:
            if emit and not emitted and connection.session.watermark_ns >= beginning + 200_000_000:
                await targets[-1].command('WRITE 16 1')
                emitted = True
            await barrier(connection)
    return beginning, connection.session.watermark_ns
"""


def test_observe_starts_at_call_watermark_after_user_code_pause(tmp_path):
    result, xml = child_pytest(
        tmp_path,
        PAUSE
        + """
def test_observe(bench, sample):
    with bench(devices=[dict(name='led',kind='led',pin=16)]).run(sample.twin()) as run:
        run.twin(name='Setup',command='SELECT 16 1')
        beginning, pause_end = run.loop.run(user_code_pause())
        run.observe(name='More coverage',duration_ms=300)
        run.eventually(name='Low',condition=dict(kind='gpio',pin=16,level='low'))
    assert pause_end - beginning >= 400_000_000
    assert run.result.steps[-1].result.t_ns >= pause_end + 300_000_000
""",
    )
    assert_outcome(result, xml, "PASS")


def test_wait_deadline_starts_at_call_after_user_code_pause(tmp_path):
    result, xml = child_pytest(
        tmp_path,
        PAUSE
        + """
def test_wait(bench, sample):
    run = None
    try:
        with bench(devices=[dict(name='led',kind='led',pin=16)]).run(sample.twin()) as run:
            run.twin(name='Setup',command='SELECT 16 1')
            run.never(name='No high',condition=dict(kind='gpio',pin=16,level='high'))
            _, pause_end = run.loop.run(user_code_pause())
            run.wait(name='Missing',deadline_ms=200,condition=dict(kind='gpio',pin=16,level='high'))
    finally:
        if run is not None and run.result is not None:
            assert run.result.steps[-1].result.t_ns >= pause_end + 200_000_000
""",
    )
    assert_outcome(result, xml, "INCONCLUSIVE", "Wait deadline expired")


def test_wait_finds_a_real_target_event_emitted_during_user_code_pause(tmp_path):
    result, xml = child_pytest(
        tmp_path,
        PAUSE
        + """
from twinbench_core.link import GpioOut
def test_event(bench, sample):
    with bench(devices=[dict(name='led',kind='led',pin=16)]).run(sample.twin()) as run:
        run.twin(name='Setup',command='SELECT 16 1')
        run.twin(name='Initial low',command='WRITE 16 0')
        beginning, pause_end = run.loop.run(user_code_pause(emit=True))
        run.wait(name='Retain pause event',deadline_ms=200,
                 condition=dict(kind='gpio_edge',pin=16,edge='rising'))
        run.eventually(name='High',condition=dict(kind='gpio',pin=16,level='high'))
    event = next(f for f in connections[-1].frames
                 if isinstance(f.payload,GpioOut) and f.payload.pin == 16 and f.payload.level == 1)
    assert beginning + 200_000_000 <= event.t_ns < pause_end
    assert run.result.steps[-1].result.t_ns == event.t_ns
""",
    )
    assert_outcome(result, xml, "PASS")


@pytest.mark.parametrize("status", [0, 7, 123])
def test_summary_preserves_primary_cause_and_program_exit_with_many_details(status):
    cause = "SCENARIO_TIMEOUT: host deadline"
    reason = "; ".join([cause, *("Step detail " + "x" * 400 for _ in range(20)), f"PROGRAM_EXITED status={status}"])
    line = summary_line(ScenarioResult("program", Verdict.INCONCLUSIVE, reason, None, (), ()))
    assert "reason=" + cause in line and f"PROGRAM_EXITED status={status}" in line
    assert len(line.encode()) < 1024


def test_program_exit_fragment_in_a_check_name_cannot_expand_the_summary():
    reason = "Check 'name; PROGRAM_EXITED status=" + "9" * 2000 + "; tail' at target t_ns=1: Expected observation found"
    line = summary_line(ScenarioResult("scenario", Verdict.PASS, reason, 1, (), ()))
    assert len(line.encode()) < 1024


@pytest.mark.parametrize("marked", [False, True])
def test_run_file_target_must_match_marker(tmp_path, marked):
    path = spec(
        tmp_path, target="twin" if marked else "qemu", program="" if marked else '[program]\nbinary="fake"\ni2c=false\n'
    )
    mark = "import pytest\n@pytest.mark.twinbench_qemu\n" if marked else ""
    result, xml = child_pytest(
        tmp_path,
        mark
        + f"""
def test_selection(run_file):
    run_file({str(path)!r}, guest_command='absent-access')
""",
    )
    assert_outcome(result, xml, "INCONCLUSIVE", "TARGET_SELECTION")
    assert "TARGET_STARTED" not in result.stdout


def test_marker_is_registered_for_strict_markers(tmp_path):
    result, xml = child_pytest(
        tmp_path,
        """
import pytest
@pytest.mark.twinbench_qemu
def test_marker():
    pass
""",
        extra=("--strict-markers",),
    )
    assert_outcome(result, xml, "PASS")


def test_sample_arguments_and_i2c_reach_qemu_target(tmp_path):
    conftest = """
import json
from pathlib import Path
from twinbench.run_targets import QemuTarget, TargetError
async def start(self, port):
    Path('program.json').write_text(json.dumps(dict(binary=self.spec.binary,args=self.spec.args,i2c=self.spec.i2c)))
    raise TargetError('GUEST_UNAVAILABLE: injected')
QemuTarget.start = start
"""
    result, xml = child_pytest(
        tmp_path,
        """
import pytest
@pytest.mark.twinbench_qemu
def test_arguments(bench, sample):
    with bench(devices=[dict(name='led',kind='led',pin=16)]).run(
        sample.qemu(binary='fake-program',args=['two words','--flag'],i2c=True)):
        pass
""",
        conftest=conftest,
    )
    assert_outcome(result, xml, "INCONCLUSIVE", "GUEST_UNAVAILABLE")
    assert json.loads((tmp_path / "program.json").read_text()) == dict(
        binary="fake-program", args=["two words", "--flag"], i2c=True
    )


@pytest.mark.parametrize(
    "example,verdict",
    [("run-sensor.toml", "PASS"), ("run-stuck-led.toml", "FAIL"), ("run-link-loss.toml", "INCONCLUSIVE")],
)
@pytest.mark.parametrize("file_runner", [False, True])
def test_verdict_is_a_public_junit_user_property(tmp_path, example, verdict, file_runner):
    path = ROOT / "scenarios" / example
    if file_runner:
        source = f"def test_verdict(run_file):\n    run_file({str(path)!r})\n"
    else:
        source = f"""
import tomllib
from pathlib import Path
def test_verdict(bench,sample):
    data = tomllib.loads(Path({str(path)!r}).read_text())
    with bench({str(path)!r}).run(sample.twin()) as run:
        for step in data['steps']:
            fields = dict(step)
            getattr(run, fields.pop('kind'))(**fields)
        for check in data['checks']:
            fields = dict(check)
            getattr(run, fields.pop('kind'))(**fields)
"""
    result, xml = child_pytest(tmp_path, source)
    assert_outcome(result, xml, verdict)
    properties = xml.findall("testsuite/testcase/properties/property")
    assert [p.attrib for p in properties] == [dict(name="twinbench_verdict", value=verdict)]


def test_fixture_paths_are_relative_to_pytest_rootdir_not_cwd(tmp_path):
    path = spec(tmp_path)
    (tmp_path / "board.toml").write_text('[[devices]]\nname="led"\nkind="led"\npin=16\n')
    command = pytest_command(
        tmp_path,
        f"""
from pathlib import Path
def test_root(bench,sample,run_file):
    assert Path.cwd().name == 'work'
    with bench('board.toml').run(sample.twin()) as run:
        run.eventually(name='Low',condition=dict(kind='gpio',pin=16,level='low'))
    run_file({path.name!r})
""",
    )
    work = tmp_path / "work"
    work.mkdir()
    command[-1:] = ["-c", str(tmp_path / "pytest.ini"), str(tmp_path / "test_case.py")]
    result = subprocess.run(command, cwd=work, capture_output=True, text=True, timeout=15)
    xml = ET.fromstring((work / "result.xml").read_text())
    assert_outcome(result, xml, "PASS")


def test_sigint_during_loop_bootstrap_has_no_asyncio_finalizer_traceback(tmp_path):
    conftest = """
import asyncio, os, signal
original = asyncio.SelectorEventLoop._make_self_pipe
fired = False
def interrupted(self):
    global fired
    if not fired:
        fired = True
        os.kill(os.getpid(), signal.SIGINT)
    return original(self)
asyncio.SelectorEventLoop._make_self_pipe = interrupted
"""
    command = pytest_command(
        tmp_path,
        """
def test_bootstrap(bench,sample):
    with bench(devices=[dict(name='led',kind='led',pin=16)]).run(sample.twin()):
        pass
""",
        conftest=conftest,
    )
    result = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, timeout=8)
    assert result.returncode == 2, result.stdout + result.stderr
    for unexpected in ("BaseEventLoop.__del__", "never awaited", "Exception ignored", "UnraisableException"):
        assert unexpected not in result.stdout + result.stderr


def test_pytest_busy_port_reason_is_not_duplicated_and_missing_stamp_is_dash(tmp_path):
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        port = occupied.getsockname()[1]
        result, xml = child_pytest(
            tmp_path,
            f"""
def test_busy(bench,sample):
    with bench(devices=[dict(name='led',kind='led',pin=16)],port={port}).run(sample.twin()):
        pass
""",
        )
    assert_outcome(result, xml, "INCONCLUSIVE", f"LINK_PORT_IN_USE: port={port}")
    message = xml.find("testsuite/testcase/error").attrib["message"]
    assert message.count("LINK_PORT_IN_USE") == 1
    assert "t_ns=-" in message and "t_ns=None" not in message


def test_progress_names_are_json_fields(tmp_path):
    name = 'real verdict=FAIL "quoted"\nforged'
    path = spec(
        tmp_path,
        steps="\n[[steps]]\nname=" + json.dumps(name) + '\nkind="twin"\ncommand="NOW"\n',
        checks="\n[[checks]]\nname="
        + json.dumps(name)
        + '\nkind="eventually"\ncondition={kind="gpio",pin=16,level="low"}\n',
    )
    path.write_text(path.read_text().replace('"Boundary test"', json.dumps(name)))
    result = cli(path)
    assert result.returncode == 0
    for prefix in ("RUN_STARTED ", "STEP ", "CHECK "):
        line = next(line for line in result.stdout.splitlines() if prefix in line)
        field = line.split("name=", 1)[1]
        decoded, end = json.JSONDecoder().raw_decode(field)
        assert decoded == name and field[end:].startswith(" ")
    assert "\nforged" not in result.stdout


def test_interrupted_cli_with_writable_stdout_has_no_output_interruption_diagnostic(tmp_path):
    path = spec(tmp_path, steps='[[steps]]\nname="Long"\nkind="observe"\nduration_ms=60000\n')

    async def run():
        process = await asyncio.create_subprocess_exec(
            *CLI, str(path), "--timeout", "60", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        output = b""
        try:
            async with asyncio.timeout(8):
                while b"TARGET_STARTED" not in output:
                    line = await process.stdout.readline()
                    assert line
                    output += line
                process.send_signal(signal.SIGINT)
                more, errors = await process.communicate()
                output += more
            assert process.returncode == 2
            assert b"INTERRUPTED" in output and b"FINAL_OUTPUT_INTERRUPTED" not in errors
            assert_reaped(output.decode())
        finally:
            if process.returncode is None:
                process.kill()
            await process.communicate()

    bounded(run())


def test_final_output_signal_is_faster_than_its_deadline(tmp_path):
    code = """
import os
import twinbench.scenario_run as runner
import twinbench.output as output
async def fake(*args, **options):
    options['finals'].extend(['x' * 950] * 200)
    return 0
runner.run_files = fake
write = output.write_final_lines
def ready(lines, **options):
    if options.get('fd',1) == 1:
        os.write(2, b'FINAL_OUTPUT_STARTED\\n')
    return write(lines, **options)
output.write_final_lines = ready
from twinbench.cli import main
main()
"""

    async def run():
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            code,
            "run",
            "unused.toml",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=1024,
        )
        exited = asyncio.create_task(process.wait())
        try:
            async with asyncio.timeout(5):
                assert await process.stderr.readline() == b"FINAL_OUTPUT_STARTED\n"
                process.send_signal(signal.SIGINT)
                # Do not drain stdout: a reader would also release a mutant that ignores the signal.
                async with asyncio.timeout(0.8):
                    while process.returncode is None:
                        await asyncio.wait({exited}, timeout=0.01)
                output, errors = await process.communicate()
            assert process.returncode == 2, output
            assert b"FINAL_OUTPUT_INTERRUPTED" in errors
        finally:
            if process.returncode is None:
                process.kill()
            await process.communicate()
            exited.cancel()
            await asyncio.gather(exited, return_exceptions=True)

    bounded(run())


def test_sigterm_during_user_code_cleans_target_before_interrupt(tmp_path):
    interrupt_pytest(
        tmp_path,
        """
import signal
def test_01_interrupt(bench,sample):
    with bench(devices=[dict(name='led',kind='led',pin=16)]).run(sample.twin()):
        print('INTERRUPT_READY', flush=True)
        signal.pause()
""",
        OWNERSHIP,
        signal.SIGTERM,
    )


@pytest.mark.parametrize("file_runner", [False, True])
def test_async_use_is_rejected_without_creating_an_unawaited_runner_coroutine(tmp_path, file_runner):
    body = (
        "run_file('absent.toml')"
        if file_runner
        else ("with bench(devices=[dict(name='led',kind='led',pin=16)]).run(sample.twin()):\n            pass")
    )
    result, xml = child_pytest(
        tmp_path,
        f"""
import asyncio, pytest
def test_async(bench,sample,run_file):
    async def invoke():
        {body}
    with pytest.raises(RuntimeError,match='asynchronous tests'):
        asyncio.run(invoke())
""",
    )
    assert_outcome(result, xml, "PASS")
    assert "never awaited" not in result.stdout + result.stderr
