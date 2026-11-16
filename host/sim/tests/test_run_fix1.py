"""Review regressions: real command failures, terminal output and target ownership."""

import asyncio
import json
import os
import re
import signal
import subprocess
import sys
import tomllib
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

import twinbench.run_targets as targets
import twinbench.scenario_run as runner
from twinbench.runtime import Connection
from twinbench.signals import ShutdownSignals
from twinbench_core.link import Fault, TimeSync
from twinbench_core.scenario import parse_scenario
from twinbench_core.timeline import Verdict

from .test_scenario_run import bounded, cli, spec

CLI = [sys.executable, "-c", "from twinbench.cli import main; main()", "run"]


def test_silence_is_necessary_for_example_failure(tmp_path):
    source = (targets.ROOT / "scenarios/run-silent-sensor.toml").read_text()
    without = re.sub(r'(?ms)^\[\[steps\]\]\nname = "Sensor stops answering".*?(?=^\[\[steps\]\])', "", source)
    assert without != source
    path = tmp_path / "no-fault.toml"
    path.write_text(without)
    result = cli(path, "--timeout", 3)
    assert result.returncode == 0, result.stdout + result.stderr
    with_fault = cli("scenarios/run-silent-sensor.toml", "--timeout", 3)
    assert with_fault.returncode == 1 and "Forbidden observation found" in with_fault.stdout


def test_release_step_must_send_a_new_input_application(tmp_path):
    result = cli("scenarios/run-button-led.toml", "--timeout", 3)
    assert result.returncode == 0, result.stdout
    press = re.search(r't_ns=(\d+) STEP verdict=PASS name="Wait for actual press"', result.stdout)
    release = re.search(r't_ns=(\d+) STEP verdict=PASS name="Wait for actual release"', result.stdout)
    assert press and release and int(release[1]) > int(press[1])


def test_target_fault_uses_connection_fault_and_emits_wire_frame(monkeypatch):
    original = Connection.fault
    calls = []

    async def fault(self, *args, **kwargs):
        calls.append(args)
        await original(self, *args, **kwargs)
        assert any(isinstance(frame.payload, Fault) for frame in self.sent)

    monkeypatch.setattr(Connection, "fault", fault)
    scenario = parse_scenario(tomllib.loads((targets.ROOT / "scenarios/run-stuck-led.toml").read_text()))
    result = bounded(
        runner.run_scenario(
            scenario, port=0, timeout=2, access=Path("unused"), signals=ShutdownSignals(), log=lambda _: None
        )
    )
    assert result.verdict == Verdict.FAIL
    assert len(calls) == 1 and calls[0][:3] == ("led", "gpio", "stuck_low")


def test_runner_closes_twin_that_survives_link_loss(tmp_path, monkeypatch):
    instances = []
    closed = []

    class SurvivingTwin(targets.TwinTarget):
        async def start(self, port):
            instances.append(self)
            self.process = await asyncio.create_subprocess_exec(
                str(targets.ROOT / targets.TWIN_BINARY),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--reconnect",
                "--timeout-ms",
                "600000",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            self._reader = asyncio.create_task(self._read())
            self._stderr = asyncio.create_task(self._drain_stderr())

        async def close(self):
            closed.append(True)
            await super().close()

    monkeypatch.setattr(runner, "TwinTarget", SurvivingTwin)
    scenario = parse_scenario(tomllib.loads(spec(tmp_path).read_text()))

    async def run():
        try:
            result = await runner.run_scenario(
                scenario, port=0, timeout=2, access=Path("unused"), signals=ShutdownSignals(), log=lambda _: None
            )
            assert result.verdict == Verdict.PASS
            assert closed == [True] and instances[0].process.returncode is not None
            with pytest.raises(ProcessLookupError):
                os.kill(instances[0].process.pid, 0)
        finally:
            for instance in instances:
                await targets.TwinTarget.close(instance)

    bounded(run())


def test_cleanup_failure_invalidates_passing_run(tmp_path, monkeypatch):
    original = targets.TwinTarget.close

    async def close(self):
        await original(self)
        raise targets.TargetError("cleanup verification failed")

    monkeypatch.setattr(targets.TwinTarget, "close", close)
    scenario = parse_scenario(tomllib.loads(spec(tmp_path).read_text()))
    result = bounded(
        runner.run_scenario(
            scenario, port=0, timeout=2, access=Path("unused"), signals=ShutdownSignals(), log=lambda _: None
        )
    )
    assert result.verdict == Verdict.INCONCLUSIVE and "CLEANUP_FAILED" in result.reason


def test_impossible_twin_command_is_inconclusive_with_result(tmp_path):
    path = spec(tmp_path, steps='[[steps]]\nname="Invalid write"\nkind="twin"\ncommand="WRITE 16 2"\n')
    result = cli(path, "--timeout", 2)
    assert result.returncode == 2 and "TWIN_COMMAND_FAILED: RESULT 1 1 0" in result.stdout
    assert "Traceback" not in result.stderr


def test_junit_failure_is_failure_and_report_errors_are_independent(tmp_path):
    xml = tmp_path / "fail.xml"
    result = cli("scenarios/run-stuck-led.toml", "--junit", xml)
    assert result.returncode == 1
    root = ET.fromstring(xml.read_text())
    assert root.find("testcase/failure") is not None and root.find("testcase/error") is None
    html = tmp_path / "result.html"
    result = cli("scenarios/run-sensor.toml", "--junit", tmp_path / "missing/fail.xml", "--html", html)
    assert result.returncode == 2 and html.is_file()
    assert "REPORT_WRITE_FAILED option=--junit" in result.stdout
    valid_xml = tmp_path / "pass.xml"
    result = cli("scenarios/run-sensor.toml", "--junit", valid_xml, "--html", tmp_path / "missing/result.html")
    assert result.returncode == 2 and valid_xml.is_file()
    assert "REPORT_WRITE_FAILED option=--html" in result.stdout
    assert "POSIX target twin" in html.read_text() and "QEMU TCG" not in html.read_text()
    assert re.search(r"Host: \w+", html.read_text())


def test_closed_stdout_is_inconclusive_without_traceback():
    result = subprocess.run(
        [*CLI, "scenarios/run-sensor.toml"],
        cwd=targets.ROOT,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        preexec_fn=lambda: os.close(1),
        timeout=5,
    )
    assert result.returncode == 2
    assert "verdict=INCONCLUSIVE" in result.stderr and "Traceback" not in result.stderr
    assert len(result.stderr.splitlines()) == 1


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("delay", [0.03, 0.05])
def test_early_signal_during_import_is_reported(sig, delay):
    async def run():
        process = await asyncio.create_subprocess_exec(
            *CLI, "scenarios/run-sensor.toml", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )

        def interrupt():
            if process.returncode is None:
                process.send_signal(sig)

        timer = asyncio.get_running_loop().call_later(delay, interrupt)
        try:
            async with asyncio.timeout(5):
                output, errors = await process.communicate()
            assert process.returncode == 2, (output, errors)
            assert b"INCONCLUSIVE" in output + errors and b"Traceback" not in errors
        finally:
            timer.cancel()
            if process.returncode is None:
                process.kill()
            await process.wait()

    bounded(run())


def test_control_characters_and_long_names_cannot_forge_verdicts(tmp_path):
    path = spec(tmp_path, steps='[[steps]]\nname="safe\\nSCENARIO forged verdict=PASS"\nkind="twin"\ncommand="NOW"\n')
    text = path.read_text().replace('name = "Boundary test"', "name = " + json.dumps("x" * 5000 + "\nforged"))
    path.write_text(text)
    result = cli(path)
    assert result.returncode == 0
    summaries = [line for line in result.stdout.splitlines() if line.startswith("SCENARIO ")]
    assert len(summaries) == 1 and "verdict=PASS" in summaries[0]
    assert len(summaries[0].encode()) < 1024
    assert "\\nSCENARIO forged" in result.stdout and "\nSCENARIO forged" not in result.stdout


def test_summaries_survive_backpressure_after_event_loop_finishes(tmp_path):
    steps = "\n".join(f'[[steps]]\nname="Step {i}"\nkind="twin"\ncommand="NOW"\n' for i in range(800))
    path = spec(tmp_path, steps=steps)
    report = tmp_path / "finished.xml"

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
            async with asyncio.timeout(10):
                while not report.exists():
                    assert process.returncode is None
                    await asyncio.wait({exited}, timeout=0.01)
                output, errors = await process.communicate()
            assert process.returncode == 0, (output, errors)
            assert b'SCENARIO verdict=PASS name="Boundary test"' in output
            assert b"Traceback" not in errors
        finally:
            if process.returncode is None:
                process.kill()
            await process.wait()
            exited.cancel()
            await asyncio.gather(exited, return_exceptions=True)

    bounded(run(), timeout=15)


def test_fifo_is_rejected_without_opening_it(tmp_path):
    fifo = tmp_path / "scenario.toml"
    os.mkfifo(fifo)
    result = cli(fifo, "--timeout", 0.1)
    assert result.returncode == 2 and "regular scenario file" in result.stdout
    assert "TARGET_STARTED" not in result.stdout


@pytest.mark.parametrize(
    "devices,step,field",
    [
        (
            '[[devices]]\nname="led"\nkind="led"\npin=16\n',
            'kind="target_fault"\nscope="gpio"\npin=17\nfault="stuck_low"\n',
            "pin",
        ),
        (
            '[[devices]]\nname="sensor"\nkind="sht3x"\nbus=1\naddress=68\n',
            'kind="target_fault"\nscope="i2c"\nbus=1\naddress=69\nfault="nak"\n',
            "address",
        ),
        (
            '[[devices]]\nname="servo"\nkind="sg90"\npin=18\n',
            'kind="target_fault"\nscope="gpio"\npin=18\nfault="stuck_low"\n',
            "pin",
        ),
    ],
)
def test_bad_fault_binding_is_rejected_before_start(tmp_path, devices, step, field):
    path = spec(tmp_path, devices=devices, steps='[[steps]]\nname="Fault"\n' + step)
    result = cli(path)
    assert result.returncode == 2 and f"steps[0].{field}" in result.stdout
    assert "RUN_STARTED" not in result.stdout and "TARGET_STARTED" not in result.stdout
    assert "StopIteration" not in result.stdout


def test_host_paths_are_removed_from_output_and_both_reports(tmp_path):
    path = spec(
        tmp_path,
        steps="[[steps]]\nname=" + json.dumps(str(tmp_path / "private-step")) + '\nkind="twin"\ncommand="NOW"\n',
    )
    path.write_text(
        path.read_text().replace('name = "Boundary test"', "name = " + json.dumps(str(targets.ROOT / "private")))
    )
    xml, html = tmp_path / "result.xml", tmp_path / "result.html"
    result = cli(path, "--junit", xml, "--html", html)
    assert result.returncode == 0
    for text in (result.stdout, result.stderr, xml.read_text(), html.read_text()):
        assert str(targets.ROOT) not in text and str(tmp_path) not in text


def test_acknowledgment_watermark_is_obtained_after_execution(tmp_path, monkeypatch):
    execute = runner._execute
    ack = runner.acknowledge
    observations = []

    async def checked_execute(step, connection, target):
        before = connection.session.watermark_ns
        await execute(step, connection, target)
        await connection.synchronize()
        observations.append((connection, before, connection.session.watermark_ns))

    def checked_ack(scenario, decision, t_ns):
        connection, before, after = observations[-1]
        assert t_ns > before and t_ns >= after
        assert t_ns == connection.session.watermark_ns
        reply = next(frame for frame in reversed(connection.frames) if isinstance(frame.payload, TimeSync))
        assert t_ns == reply.t_ns - 1
        return ack(scenario, decision, t_ns)

    monkeypatch.setattr(runner, "_execute", checked_execute)
    monkeypatch.setattr(runner, "acknowledge", checked_ack)
    scenario = parse_scenario(
        tomllib.loads(spec(tmp_path, steps='[[steps]]\nname="Command"\nkind="twin"\ncommand="NOW"\n').read_text())
    )
    result = bounded(
        runner.run_scenario(
            scenario, port=0, timeout=2, access=Path("unused"), signals=ShutdownSignals(), log=lambda _: None
        )
    )
    assert result.verdict == Verdict.PASS and len(observations) == 1


def test_unexpected_command_exception_is_inconclusive_without_traceback(tmp_path):
    path = spec(tmp_path)
    code = (
        "import twinbench.scenario_run as runner; "
        'runner.run_files = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("injected")); '
        "from twinbench.cli import main; main()"
    )
    result = subprocess.run(
        [sys.executable, "-c", code, "run", str(path)], cwd=targets.ROOT, text=True, capture_output=True, timeout=5
    )
    assert result.returncode == 2 and "COMMAND_FAILED" in result.stderr
    assert "Traceback" not in result.stderr and len(result.stderr.splitlines()) == 1


def test_twin_result_wait_has_its_own_deadline(monkeypatch):
    monkeypatch.setattr(targets, "COMMAND_TIMEOUT", 0.05)

    async def run():
        target = targets.TwinTarget(lambda _: None)
        target.process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import signal; signal.pause()",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            with pytest.raises(targets.TargetError, match="TWIN_COMMAND_TIMEOUT"):
                await target.command("NOW")
        finally:
            await target.close()
        with pytest.raises(ProcessLookupError):
            os.kill(target.process.pid, 0)

    bounded(run())


def test_clearing_gpio_fault_retains_early_input_applied(tmp_path):
    path = spec(
        tmp_path,
        devices="""
[[devices]]
name="button"
kind="button"
pin=20
[[devices]]
name="led"
kind="led"
pin=16
""",
        steps="""
[[steps]]
name="Pull input up"
kind="twin"
command="PUD 20 2"
[[steps]]
name="Stick input high"
kind="target_fault"
scope="gpio"
pin=20
fault="stuck_high"
[[steps]]
name="Press under fault"
kind="press"
device="button"
[[steps]]
name="Clear fault"
kind="target_fault"
scope="gpio"
pin=20
fault="clear"
[[steps]]
name="Observe retained input"
kind="wait"
deadline_ms=200
condition={kind="notice", notice="input_applied", pin=20, level="low"}
""",
        checks="""
[[checks]]
name="Input applied during clear"
kind="eventually"
after="Clear fault"
condition={kind="notice", notice="input_applied", pin=20, level="low"}
""",
    )
    result = cli(path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'STEP verdict=PASS name="Observe retained input"' in result.stdout
