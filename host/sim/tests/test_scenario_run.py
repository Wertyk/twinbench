"""Real CLI runs and certified action/event boundaries."""

import asyncio
import os
import re
import signal
import subprocess
import sys
import tomllib
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

import twinbench.scenario_run as runner
from twinbench.run_targets import ROOT, TwinTarget
from twinbench.signals import ShutdownSignals
from twinbench_core.link import Notice
from twinbench_core.scenario import parse_scenario
from twinbench_core.timeline import Verdict


def bounded(coroutine, *, timeout=10):
    async def scope():
        async with asyncio.timeout(timeout):
            return await coroutine

    return asyncio.run(scope())


def cli(*args):
    return subprocess.run(
        [sys.executable, "-c", "from twinbench.cli import main; main()", "run", *map(str, args)],
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=10,
    )


def spec(tmp_path, *, steps="", checks="", devices="", target="twin", program=""):
    path = tmp_path / "scenario.toml"
    path.write_text(
        f'name = "Boundary test"\ntarget = "{target}"\n'
        + ("steps = []\n" if not steps else "")
        + program
        + (devices or '[[devices]]\nname = "led"\nkind = "led"\npin = 16\n')
        + steps
        + (
            checks
            or """
[[checks]]
name = "Initial output is LOW"
kind = "eventually"
condition = {kind = "gpio", pin = 16, level = "low"}
"""
        )
    )
    return path


def assert_reaped(output):
    pids = re.findall(r"TARGET_STARTED target=twin pid=(\d+)", output)
    assert pids
    for pid in pids:
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid), 0)


@pytest.mark.parametrize(
    "example,code,verdict",
    [
        ("run-button-led.toml", 0, "PASS"),
        ("run-sensor.toml", 0, "PASS"),
        ("run-stuck-led.toml", 1, "FAIL"),
        ("run-silent-sensor.toml", 1, "FAIL"),
        ("run-link-loss.toml", 2, "INCONCLUSIVE"),
    ],
)
def test_real_examples_reports_and_pid_cleanup(tmp_path, example, code, verdict):
    junit, html = tmp_path / "result.xml", tmp_path / "result.html"
    result = cli(ROOT / "scenarios" / example, "--junit", junit, "--html", html, "--timeout", 3)
    assert result.returncode == code, result.stdout + result.stderr
    assert f"verdict={verdict}" in result.stdout.split("SCENARIO ")[-1]
    suite = ET.fromstring(junit.read_text())
    assert suite.attrib["tests"] == "1"
    assert int(suite.attrib["failures"]) == (verdict == "FAIL")
    assert int(suite.attrib["errors"]) == (verdict == "INCONCLUSIVE")
    if verdict == "INCONCLUSIVE":
        assert suite.find("testcase/error").attrib["type"] == verdict
    for text in (result.stdout, result.stderr, junit.read_text(), html.read_text()):
        assert str(ROOT) not in text and str(tmp_path) not in text
        assert "Traceback" not in text
    assert_reaped(result.stdout)


def test_combined_run_fail_precedence_and_all_three_junit_states(tmp_path):
    junit = tmp_path / "suite.xml"
    result = cli(
        "scenarios/run-sensor.toml",
        "scenarios/run-link-loss.toml",
        "scenarios/run-stuck-led.toml",
        "--junit",
        junit,
    )
    assert result.returncode == 1
    suite = ET.fromstring(junit.read_text())
    assert (suite.attrib["tests"], suite.attrib["errors"], suite.attrib["failures"]) == ("3", "1", "1")
    assert_reaped(result.stdout)


@pytest.mark.parametrize(
    "bad,field",
    [
        ("name = [", "Invalid value"),
        ('name="bad"\ntarget="twin"\nextra=1', "extra: unknown key"),
        ('name="bad"\nsteps=[]\ndevices=[]\nchecks=[]', "target: required field"),
        (
            """name="bad"
target="twin"
[[devices]]
name="button"
kind="button"
pin=20
[[steps]]
name="Press missing device"
kind="press"
device="missing"
[[checks]]
name="unused"
kind="eventually"
condition={kind="gpio", pin=16, level="high"}
""",
            "steps[0].device",
        ),
    ],
)
def test_invalid_scenario_is_inconclusive_before_target_start(tmp_path, bad, field):
    path = tmp_path / "broken.toml"
    path.write_text(bad)
    result = cli(path, "--timeout", 0.1)
    assert result.returncode == 2
    assert field in result.stdout
    assert "TARGET_STARTED" not in result.stdout and "RUN_STARTED" not in result.stdout
    assert "Traceback" not in result.stdout + result.stderr
    assert str(tmp_path) not in result.stdout


def test_missing_file_and_unwritable_report_have_no_traceback(tmp_path):
    result = cli(tmp_path / "absent.toml", "--junit", tmp_path / "missing/out.xml")
    assert result.returncode == 2
    assert "SCENARIO_INPUT" in result.stdout and "REPORT_WRITE_FAILED" in result.stdout
    assert str(tmp_path) not in result.stdout + result.stderr
    assert "Traceback" not in result.stderr
    failed = cli("scenarios/run-stuck-led.toml", "--junit", tmp_path / "missing/out.xml")
    assert failed.returncode == 1 and "REPORT_WRITE_FAILED" in failed.stdout


def test_wait_timeout_is_inconclusive_and_does_not_complete_the_timeline(tmp_path, monkeypatch):
    path = spec(
        tmp_path,
        steps="""
[[steps]]
name = "Wait for missing output"
kind = "wait"
deadline_ms = 30
condition = {kind="gpio", pin=16, level="high"}
""",
    )
    original = runner.evaluate_scenario
    timelines = []

    def evaluate(scenario, timeline, *args, **kwargs):
        timelines.append(timeline)
        return original(scenario, timeline, *args, **kwargs)

    monkeypatch.setattr(runner, "evaluate_scenario", evaluate)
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
    assert result.verdict == Verdict.INCONCLUSIVE
    assert "Wait deadline expired" in result.reason
    assert len(timelines) == 1 and not timelines[0].complete


def test_acknowledge_uses_reply_watermark_and_finish_follows_all_steps(tmp_path, monkeypatch):
    path = spec(
        tmp_path,
        steps="""
[[steps]]
name="Program configures output"
kind="twin"
command="SELECT 16 1"
[[steps]]
name="Observe target interval"
kind="observe"
duration_ms=30
""",
    )
    barrier = runner._barrier
    ack = runner.acknowledge
    evaluate = runner.evaluate_scenario
    watermarks = []
    acknowledged = []

    async def checked_barrier(connection):
        value = await barrier(connection)
        assert value == connection.session.watermark_ns
        assert value == connection.frames[-1].t_ns - 1
        watermarks.append(value)
        return value

    def checked_ack(scenario, decision, t_ns):
        assert t_ns == watermarks[-1]
        acknowledged.append(t_ns)
        return ack(scenario, decision, t_ns)

    def checked_evaluate(scenario, timeline, *args, **kwargs):
        assert timeline.complete and len(kwargs["steps"]) == len(scenario.steps)
        assert timeline.end_ns >= acknowledged[0] + 30_000_000
        return evaluate(scenario, timeline, *args, **kwargs)

    monkeypatch.setattr(runner, "_barrier", checked_barrier)
    monkeypatch.setattr(runner, "acknowledge", checked_ack)
    monkeypatch.setattr(runner, "evaluate_scenario", checked_evaluate)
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
    assert result.verdict == Verdict.PASS and len(acknowledged) == 1


def test_action_event_between_start_and_confirmation_passes_on_actual_twin(tmp_path, monkeypatch):
    """A fast target event retains its real time and closes the next wait."""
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
name="Press"
kind="press"
device="button"
[[steps]]
name="Wait for applied press"
kind="wait"
deadline_ms=30
condition={kind="notice", notice="input_applied", pin=20, level="low"}
""",
    )
    original = runner.advance
    applied = []

    def advance(scenario, state, timeline, observations):
        applied.extend(
            frame.t_ns
            for frame in timeline.frames
            if isinstance(frame.payload, Notice) and frame.payload.kind == 1 and frame.payload.level == 0
        )
        return original(scenario, state, timeline, observations)

    monkeypatch.setattr(runner, "advance", advance)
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
    assert applied and max(applied) < result.steps[0].result.t_ns
    assert result.verdict == Verdict.PASS
    assert result.steps[1].result.t_ns == max(applied)


def test_motion_and_clear_faults_use_live_runtime(tmp_path):
    path = spec(
        tmp_path,
        devices="""
[[devices]]
name="pir"
kind="pir"
pin=21
hold_ns=1000000
[[devices]]
name="led"
kind="led"
pin=16
""",
        steps="""
[[steps]]
name="Move"
kind="motion"
device="pir"
[[steps]]
name="Stick LED high"
kind="target_fault"
scope="gpio"
pin=16
fault="stuck_high"
[[steps]]
name="Clear LED fault"
kind="target_fault"
scope="gpio"
pin=16
fault="clear"
[[steps]]
name="Observe motion"
kind="observe"
duration_ms=20
""",
        checks="""
[[checks]]
name="Motion reached target"
kind="eventually"
condition={kind="notice", notice="input_applied", pin=21, level="high"}
[[checks]]
name="Clear restores low"
kind="never"
after="Clear LED fault"
condition={kind="gpio", pin=16, level="high"}
""",
    )
    result = cli(path, "--timeout", 2)
    assert result.returncode == 0, result.stdout


def test_sigint_stops_observation_and_child_without_traceback(tmp_path):
    path = spec(
        tmp_path,
        steps="""
[[steps]]
name="Long target observation"
kind="observe"
duration_ms=60000
""",
    )

    async def run():
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "from twinbench.cli import main; main()",
            "run",
            str(path),
            "--timeout",
            "60",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        output = b""
        try:
            async with asyncio.timeout(5):
                while b"TARGET_STARTED" not in output:
                    line = await process.stdout.readline()
                    assert line
                    output += line
                process.send_signal(signal.SIGINT)
                more, errors = await process.communicate()
                output += more
            assert process.returncode == 2
            assert b"INTERRUPTED" in output
            assert b"Traceback" not in errors
            assert_reaped(output.decode())
        finally:
            if process.returncode is None:
                process.kill()
            await process.wait()

    bounded(run())


def test_twin_cleanup_explicitly_terminates_and_reaps_its_pid():
    async def run():
        target = TwinTarget(lambda _: None)
        target.process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import signal; signal.pause()",
        )
        pid = target.process.pid
        try:
            await target.close()
            assert target.process.returncode is not None
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
        finally:
            if target.process.returncode is None:
                target.process.kill()
            await target.process.wait()

    bounded(run())


def test_sensor_without_observations_cannot_claim_pass(monkeypatch):
    original = runner.evaluate_scenario
    seen = []

    def evaluate(scenario, timeline, observations, **kwargs):
        assert any(isinstance(item, runner.DisplayObservation) for item in observations)
        assert any(isinstance(item, runner.I2cReply) for item in observations)
        without = original(scenario, timeline, (), **kwargs)
        assert without.verdict != Verdict.PASS
        seen.append(True)
        return original(scenario, timeline, observations, **kwargs)

    monkeypatch.setattr(runner, "evaluate_scenario", evaluate)
    scenario = parse_scenario(tomllib.loads((ROOT / "scenarios/run-sensor.toml").read_text()))
    result = bounded(
        runner.run_scenario(
            scenario,
            port=0,
            timeout=2,
            access=Path("unused"),
            signals=ShutdownSignals(),
            log=lambda _: None,
        )
    )
    assert result.verdict == Verdict.PASS and seen == [True]


def test_help_describes_run_and_hides_guest_override():
    result = cli("--help")
    assert result.returncode == 0
    assert "INCONCLUSIVE" in result.stdout and "--junit" in result.stdout and "--timeout" in result.stdout
    assert "--guest-command" not in result.stdout


def test_absent_target_has_host_deadline_and_no_traceback(tmp_path, monkeypatch):
    async def start(self, port):
        return None

    monkeypatch.setattr(TwinTarget, "start", start)
    scenario = parse_scenario(tomllib.loads(spec(tmp_path).read_text()))
    result = bounded(
        runner.run_scenario(
            scenario,
            port=0,
            timeout=0.05,
            access=Path("unused"),
            signals=ShutdownSignals(),
            log=lambda _: None,
        )
    )
    assert result.verdict == Verdict.INCONCLUSIVE and "SCENARIO_TIMEOUT" in result.reason


def test_omitted_noise_seed_preserves_existing_stream():
    from twinbench.bench import Device
    from twinbench.fault_control import validate_fault
    from twinbench_core.models import Sht3x

    device = Device("climate", Sht3x())
    parameters = {"field": "temperature_c", "value": 1.0}
    assert validate_fault(device, "model", "noise", None, parameters).event.seed is None
    assert validate_fault(device, "model", "noise", 42, parameters).event.seed == 42


def test_first_observe_starts_at_entry_watermark_after_startup(tmp_path, monkeypatch):
    path = spec(
        tmp_path,
        steps="""
[[steps]]
name="Observe after target startup"
kind="observe"
duration_ms=30
""",
    )
    advance = runner.advance
    evaluate = runner.evaluate_scenario
    entry = []

    def checked_advance(scenario, state, timeline, observations):
        if not entry:
            assert state.entered_ns == timeline.end_ns
            entry.append(state.entered_ns)
        return advance(scenario, state, timeline, observations)

    def checked_evaluate(scenario, timeline, observations, **kwargs):
        assert entry and timeline.end_ns >= entry[0] + 30_000_000
        return evaluate(scenario, timeline, observations, **kwargs)

    monkeypatch.setattr(runner, "advance", checked_advance)
    monkeypatch.setattr(runner, "evaluate_scenario", checked_evaluate)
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
    assert result.verdict == Verdict.PASS
