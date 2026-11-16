"""Exercise the installed pytest11 entry point in isolated pytest processes."""

import asyncio
import json
import os
import signal
import subprocess
import sys
from contextlib import suppress
from xml.etree import ElementTree as ET

import pytest

from twinbench.run_targets import ROOT

from .test_run_qemu import assert_access_reaped, update_state
from .test_run_qemu import guest as guest
from .test_scenario_run import bounded, cli


def pytest_command(directory, source, *, conftest="", extra=()):
    (directory / "test_case.py").write_text(source)
    (directory / "conftest.py").write_text(conftest)
    (directory / "pytest.ini").write_text("[pytest]\n")
    return [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "-vv",
        "--tb=short",
        "--color=no",
        "-s",
        "--junitxml=result.xml",
        *extra,
        "test_case.py",
    ]


def child_pytest(directory, source, *, conftest="", extra=()):
    result = subprocess.run(
        pytest_command(directory, source, conftest=conftest, extra=extra),
        cwd=directory,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert "INTERNALERROR" not in result.stdout + result.stderr
    xml = ET.fromstring((directory / "result.xml").read_text())
    return result, xml


def assert_outcome(result, xml, verdict, reason=None):
    suite = xml.find("testsuite")
    assert suite is not None
    assert (suite.attrib["tests"], suite.attrib["failures"], suite.attrib["errors"], suite.attrib["skipped"]) == (
        "1",
        str(int(verdict == "FAIL")),
        str(int(verdict == "INCONCLUSIVE")),
        "0",
    )
    assert result.returncode == (0 if verdict == "PASS" else 1), result.stdout + result.stderr
    case = suite.find("testcase")
    if verdict == "INCONCLUSIVE":
        assert case.find("failure") is None and case.find("skipped") is None
        error = case.find("error")
        assert error is not None and "INCONCLUSIVE:" in error.attrib["message"]
        lines = result.stdout.splitlines()
        assert any(line.startswith("ERROR ") and "INCONCLUSIVE:" in line for line in lines), result.stdout
        if reason:
            assert reason in error.attrib["message"]
    elif verdict == "FAIL":
        assert case.find("failure") is not None and case.find("error") is None
        assert "AssertionError" in result.stdout and "target t_ns=" in result.stdout
        if reason:
            assert reason in case.find("failure").attrib["message"]


@pytest.mark.parametrize(
    "example,verdict",
    [
        ("run-button-led.toml", "PASS"),
        ("run-sensor.toml", "PASS"),
        ("run-stuck-led.toml", "FAIL"),
        ("run-silent-sensor.toml", "FAIL"),
        ("run-link-loss.toml", "INCONCLUSIVE"),
    ],
)
@pytest.mark.parametrize("file_runner", [False, True])
def test_file_and_equivalent_immediate_steps_have_cli_verdict(tmp_path, example, verdict, file_runner):
    path = ROOT / "scenarios" / example
    command = cli(path, "--timeout", 3)
    assert command.returncode == {"PASS": 0, "FAIL": 1, "INCONCLUSIVE": 2}[verdict]
    if file_runner:
        source = f"""
def test_equivalent(run_file):
    result = run_file({str(path)!r}, timeout=3)
    assert result.verdict.value == 'PASS'
"""
    else:
        source = f"""
import tomllib
from pathlib import Path
def test_equivalent(bench, sample):
    data = tomllib.loads(Path({str(path)!r}).read_text())
    with bench({str(path)!r}, timeout=3).run(sample.twin()) as run:
        for step in data['steps']:
            fields = dict(step)
            getattr(run, fields.pop('kind'))(**fields)
        for check in data['checks']:
            fields = dict(check)
            getattr(run, fields.pop('kind'))(**fields)
    assert run.result.verdict.value == 'PASS'
"""
    result, xml = child_pytest(tmp_path, source)
    assert_outcome(result, xml, verdict)


def test_entrypoint_is_lazy_and_unused_fixtures_do_not_change_ordinary_tests(tmp_path):
    source = """
import sys
from importlib.metadata import entry_points
def test_plain():
    assert any(p.name == 'twinbench' and p.value == 'twinbench.pytest_plugin'
               for p in entry_points(group='pytest11'))
    assert 'twinbench.runtime' not in sys.modules
    assert 'twinbench.scenario_run' not in sys.modules
"""
    for extra in ((), ("-p", "no:twinbench")):
        result, xml = child_pytest(tmp_path, source, extra=extra)
        assert_outcome(result, xml, "PASS")


def test_early_never_check_observes_the_whole_timeline(tmp_path):
    result, xml = child_pytest(
        tmp_path,
        """
def test_late_violation(bench, sample):
    with bench(devices=[dict(name='led', kind='led', pin=16)]).run(sample.twin()) as run:
        run.never(name='LED stays low', condition=dict(kind='gpio', pin=16, level='high'))
        run.twin(name='Configure', command='SELECT 16 1')
        run.twin(name='Late violation', command='WRITE 16 1')
        run.observe(name='Cover tail', duration_ms=10)
""",
    )
    assert_outcome(result, xml, "FAIL", "LED stays low")


def test_unfinished_wait_cannot_pass_an_absence_check(tmp_path):
    result, xml = child_pytest(
        tmp_path,
        """
def test_missing_evidence(bench, sample):
    with bench(devices=[dict(name='led', kind='led', pin=16)]).run(sample.twin()) as run:
        run.never(name='No high', condition=dict(kind='gpio', pin=16, level='high'))
        run.wait(name='Missing event', deadline_ms=10, condition=dict(kind='gpio', pin=16, level='high'))
""",
    )
    assert_outcome(result, xml, "INCONCLUSIVE", "Wait deadline expired")


@pytest.mark.parametrize("method", ["context", "run_file"])
def test_start_failure_is_error_instead_of_failure_skip_or_pass(tmp_path, method):
    conftest = """
from twinbench.run_targets import TwinTarget, TargetError
async def unavailable(self, port):
    raise TargetError('TARGET_UNAVAILABLE: injected')
TwinTarget.start = unavailable
"""
    body = (
        f"run_file({str(ROOT / 'scenarios/run-sensor.toml')!r})"
        if method == "run_file"
        else "with bench(devices=[dict(name='led',kind='led',pin=16)]).run(sample.twin()):\n        pass"
    )
    source = f"""
def test_unavailable(bench, sample, run_file):
    {body}
"""
    result, xml = child_pytest(tmp_path, source, conftest=conftest)
    assert_outcome(result, xml, "INCONCLUSIVE", "TARGET_UNAVAILABLE")


def test_actions_both_fault_layers_and_checks_use_shared_executor(tmp_path):
    result, xml = child_pytest(
        tmp_path,
        """
import twinbench.scenario_run as executor
def test_actions(bench, sample, monkeypatch):
    calls = []
    execute = executor._execute
    async def traced(step, connection, target):
        calls.append(step.name)
        await execute(step, connection, target)
    monkeypatch.setattr(executor, '_execute', traced)
    devices = [dict(name='button',kind='button',pin=20), dict(name='pir',kind='pir',pin=21),
               dict(name='led',kind='led',pin=16), dict(name='sensor',kind='sht3x',bus=1,address=68)]
    with bench(devices=devices).run(sample.twin()) as run:
        run.twin(name='Setup',command='PUD 20 2')
        run.press(name='Press',device='button')
        run.wait(name='Applied',deadline_ms=100,condition=dict(kind='notice',notice='input_applied',pin=20,level='low'))
        run.release(name='Release',device='button')
        run.motion(name='Move',device='pir')
        run.set(name='Set',device='sensor',field='temperature_c',value=30)
        run.model_fault(name='Noise',device='sensor',fault='noise',field='temperature_c',amplitude=1,seed=42)
        run.model_fault(name='Clear noise',device='sensor',fault='clear',field='temperature_c')
        run.model_fault(name='Silence',device='sensor',fault='silence')
        run.model_fault(name='Clear silence',device='sensor',fault='clear')
        run.target_fault(name='Stick',scope='gpio',pin=16,fault='stuck_high')
        run.target_fault(name='Clear pin',scope='gpio',pin=16,fault='clear')
        run.target_fault(name='NAK',scope='i2c',bus=1,address=68,fault='nak')
        run.target_fault(name='Clear bus',scope='i2c',bus=1,address=68,fault='clear')
        run.observe(name='Coverage',duration_ms=10)
        run.eventually(name='Press seen',condition=dict(kind='notice',notice='input_applied',pin=20,level='low'))
        run.within(name='Release reaction',within_ms=1000,
                   trigger=dict(kind='notice',notice='input_applied',pin=20,level='low'),
                   condition=dict(kind='notice',notice='input_applied',pin=20,level='high'))
        run.never(name='Restored',after='Clear pin',condition=dict(kind='gpio',pin=16,level='high'))
        run.max_gap(name='Input gaps',max_gap_ms=1000,condition=dict(kind='notice',notice='input_applied',pin=20))
        assert calls == ['Setup','Press','Release','Move','Set','Noise','Clear noise','Silence','Clear silence',
                         'Stick','Clear pin','NAK','Clear bus']
    assert len(run.result.steps) == 15 and len(run.result.checks) == 4
""",
    )
    assert_outcome(result, xml, "PASS")


OWNERSHIP = """
import asyncio
from pathlib import Path
from twinbench.run_targets import TwinTarget, ROOT, TWIN_BINARY
spawn = asyncio.create_subprocess_exec
async def owned(*args, **kwargs):
    if args[0] == str(ROOT / TWIN_BINARY):
        args = (*args, '--reconnect', '--timeout-ms', '600000')
    process = await spawn(*args, **kwargs)
    Path('owned.pid').write_text(str(process.pid))
    return process
asyncio.create_subprocess_exec = owned
close = TwinTarget.close
async def closed(self):
    await close(self)
    Path('closed').write_text('closed')
TwinTarget.close = closed
"""


def assert_owned_reaped(directory):
    pid = int((directory / "owned.pid").read_text())
    try:
        assert (directory / "closed").is_file()
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    finally:
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


def test_assertion_in_context_stops_owned_pid(tmp_path):
    result, xml = child_pytest(
        tmp_path,
        """
def test_assertion(bench, sample):
    with bench(devices=[dict(name='led',kind='led',pin=16)]).run(sample.twin()) as run:
        run.twin(name='Setup',command='SELECT 16 1')
        assert False, 'ordinary test assertion'
""",
        conftest=OWNERSHIP,
    )
    assert result.returncode == 1
    assert xml.find("testsuite/testcase/failure") is not None
    assert "ordinary test assertion" in result.stdout
    assert_owned_reaped(tmp_path)


def test_sigint_during_step_stops_owned_pid(tmp_path):
    conftest = (
        OWNERSHIP
        + """
import twinbench.scenario_run as runner
tick = runner._changed_or_tick
async def observing(*args):
    print('OBSERVING', flush=True)
    await tick(*args)
runner._changed_or_tick = observing
"""
    )
    source = """
def test_interrupt(bench, sample):
    with bench(devices=[dict(name='led',kind='led',pin=16)], timeout=60).run(sample.twin()) as run:
        run.observe(name='Long observation',duration_ms=60000)
"""

    async def run():
        process = await asyncio.create_subprocess_exec(
            *pytest_command(tmp_path, source, conftest=conftest),
            cwd=tmp_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            async with asyncio.timeout(8):
                while b"OBSERVING" not in (line := await process.stdout.readline()):
                    assert line
                process.send_signal(signal.SIGINT)
                output, errors = await process.communicate()
            assert process.returncode == 2, (output, errors)
            assert_owned_reaped(tmp_path)
        finally:
            if process.returncode is None:
                process.kill()
            await process.communicate()

    bounded(run())


@pytest.mark.parametrize(
    "program", ["sample.qemu(sample='led-button')", "sample.qemu(binary='program',args=['arg'],i2c=True)"]
)
def test_marked_qemu_uses_guest_command_and_unavailable_is_error(tmp_path, guest, program):
    command, state, root = guest
    update_state(state, mode="unavailable")
    conftest = f"from pathlib import Path\nimport twinbench.run_targets as targets\ntargets.ROOT=Path({str(root)!r})\n"
    source = f"""
import pytest
@pytest.mark.twinbench_qemu
def test_guest(bench, sample):
    with bench(devices=[dict(name='led',kind='led',pin=16)],
               guest_command={str(command)!r}, timeout=2).run({program}) as run:
        run.eventually(name='Low',condition=dict(kind='gpio',pin=16,level='low'))
"""
    result, xml = child_pytest(tmp_path, source, conftest=conftest)
    assert_outcome(result, xml, "INCONCLUSIVE", "GUEST_UNAVAILABLE")
    assert "TARGET_STARTED target=twin" not in result.stdout
    assert json.loads(state.read_text())["operations"]
    assert_access_reaped(state)
    result, xml = child_pytest(tmp_path, source, conftest=conftest, extra=("-m", "not twinbench_qemu"))
    assert result.returncode == 5 and "1 deselected" in result.stdout


def test_marker_cannot_silently_run_twin(tmp_path):
    result, xml = child_pytest(
        tmp_path,
        """
import pytest
@pytest.mark.twinbench_qemu
def test_wrong_target(bench, sample):
    with bench(devices=[dict(name='led',kind='led',pin=16)]).run(sample.twin()):
        pass
""",
    )
    assert_outcome(result, xml, "INCONCLUSIVE", "TARGET_SELECTION")
    assert "TARGET_STARTED" not in result.stdout


def test_no_checks_is_error_and_plain_bench_file_is_supported(tmp_path):
    result, xml = child_pytest(
        tmp_path,
        f"""
def test_no_checks(bench, sample):
    with bench({str(ROOT / "scenarios/led-button.toml")!r}).run(sample.twin()) as run:
        run.observe(name='Observation without assertions',duration_ms=2)
""",
    )
    assert_outcome(result, xml, "INCONCLUSIVE", "Scenario has no checks")


@pytest.mark.parametrize("fixture", ["bench", "run_file"])
def test_file_inputs_reject_fifo_without_waiting(tmp_path, fixture):
    fifo = tmp_path / "input.toml"
    os.mkfifo(fifo)
    result, xml = child_pytest(
        tmp_path,
        f"""
def test_pipe({fixture}):
    {fixture}({str(fifo)!r})
""",
    )
    assert_outcome(result, xml, "INCONCLUSIVE", "regular scenario file")


def test_marked_qemu_steps_use_fake_guest_and_target_timestamps(tmp_path, guest):
    command, state, root = guest
    conftest = (
        f"""
from pathlib import Path
import twinbench.run_targets as targets
targets.ROOT=Path({str(root)!r})
"""
        + """
import asyncio
from twinbench.runtime import read_frame
from twinbench_core.link import Frame, Hello, GpioOut, TimeSync, encode
async def emulate(port):
    reader, writer = await asyncio.open_connection('127.0.0.1', port)
    try:
        await read_frame(reader)
        writer.write(encode(Frame(1, 100, Hello(1, 28, 1024, 3))))
        for pin in range(28):
            writer.write(encode(Frame(2+pin, 100, GpioOut(pin, 0, 0, 0))))
        await writer.drain()
        stamp = 100
        while True:
            request = await read_frame(reader)
            assert isinstance(request.payload, TimeSync)
            stamp += 10_000_000
            writer.write(encode(Frame(request.seq, stamp, TimeSync(1, request.payload.host_ns))))
            await writer.drain()
    finally:
        writer.close()
        await writer.wait_closed()
start = targets.QemuTarget.start
close = targets.QemuTarget.close
async def start_link(self, port):
    await start(self, port)
    self.fake_link = asyncio.create_task(emulate(port))
async def close_link(self):
    try:
        await close(self)
    finally:
        if hasattr(self, 'fake_link'):
            self.fake_link.cancel()
            await asyncio.gather(self.fake_link, return_exceptions=True)
targets.QemuTarget.start = start_link
targets.QemuTarget.close = close_link
"""
    )
    result, xml = child_pytest(
        tmp_path,
        f"""
import pytest
@pytest.mark.twinbench_qemu
def test_guest(bench, sample):
    with bench(devices=[dict(name='led',kind='led',pin=16)],
               guest_command={str(command)!r}, timeout=3).run(sample.qemu(sample='led-button')) as run:
        run.wait(name='Program state',deadline_ms=100,condition=dict(kind='gpio',pin=16,level='low'))
        run.observe(name='Target interval',duration_ms=20)
        run.never(name='No high',condition=dict(kind='gpio',pin=16,level='high'))
    assert run.result.steps[1].result.t_ns - run.result.steps[0].result.t_ns >= 20_000_000
""",
        conftest=conftest,
    )
    assert_outcome(result, xml, "PASS")
    data = json.loads(state.read_text())
    assert not data["alive"] and not data["nodes"] and not data["files"]
    assert [row["label"] for row in data["operations"] if row["operation"] == "launch"] == ["twinbenchd", "program"]
    assert_access_reaped(state)
