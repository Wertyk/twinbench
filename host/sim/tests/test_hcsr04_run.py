"""Real scenario commands, process cleanup and executable guest-access stand-ins."""

import json
import re
import tomllib
from dataclasses import replace
from xml.etree import ElementTree as ET

import pytest

import twinbench.scenario_run as runner
from twinbench.run_targets import ROOT, TwinTarget
from twinbench.runtime import Connection
from twinbench.signals import ShutdownSignals
from twinbench_core.link import GpioOut, Notice
from twinbench_core.models import Hcsr04Display
from twinbench_core.scenario import parse_scenario
from twinbench_core.timeline import Verdict

from .test_run_qemu import assert_access_reaped, fake_run
from .test_run_qemu import guest as guest
from .test_scenario_run import assert_reaped, bounded, cli


def test_real_distance_example_reports_pass_and_reaps_target(tmp_path):
    junit, html = tmp_path / "range.xml", tmp_path / "range.html"
    result = cli("scenarios/run-hcsr04.toml", "--port", 0, "--timeout", 4, "--junit", junit, "--html", html)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'CHECK verdict=PASS name="Far echo matches 3500 mm"' in result.stdout
    assert "SCENARIO verdict=PASS" in result.stdout
    assert re.search(r"t_ns=\d+ CHECK verdict=PASS", result.stdout)
    assert ET.fromstring(junit.read_text()).attrib["failures"] == "0"
    assert "POSIX target twin" in html.read_text()
    assert_reaped(result.stdout)


def test_wrong_echo_expectation_is_fail_with_target_witness(tmp_path):
    source = (ROOT / "scenarios/run-hcsr04.toml").read_text()
    changed = source.replace("min = 15408, max = 25409", "min = 50000, max = 60000")
    assert changed != source
    path = tmp_path / "wrong-width.toml"
    path.write_text(changed)
    result = cli(path, "--port", 0, "--timeout", 4)
    assert result.returncode == 1, result.stdout + result.stderr
    assert re.search(r't_ns=\d+ CHECK verdict=FAIL name="Far echo matches 3500 mm"', result.stdout)
    assert "SCENARIO verdict=FAIL" in result.stdout
    assert "Traceback" not in result.stderr
    assert_reaped(result.stdout)


@pytest.mark.parametrize("fault,code,verdict", [(True, 1, "FAIL"), (False, 0, "PASS")])
def test_echo_pin_fault_example_and_control_without_only_that_step(tmp_path, fault, code, verdict):
    source = (ROOT / "scenarios/run-hcsr04-stuck-echo.toml").read_text()
    if not fault:
        source, count = re.subn(
            r'\n\[\[steps\]\]\nname = "Stick echo LOW".*?(?=\n\[\[steps\]\])', "", source, flags=re.S
        )
        assert count == 1
    path = tmp_path / "echo-fault.toml"
    path.write_text(source)
    result = cli(path, "--port", 0, "--timeout", 4)
    assert result.returncode == code, result.stdout + result.stderr
    assert f"SCENARIO verdict={verdict}" in result.stdout
    assert re.search(rf't_ns=\d+ CHECK verdict={verdict} name="Echo matches 3500 mm"', result.stdout)
    assert_reaped(result.stdout)


def test_actual_echo_trace_covers_action_intervals_and_exact_model_measurement(monkeypatch, tmp_path):
    events, logs = [], []
    original_emit = Connection._emit

    def emit(connection, event):
        events.append(event)
        original_emit(connection, event)

    monkeypatch.setattr(Connection, "_emit", emit)
    spec = parse_scenario(tomllib.loads((ROOT / "scenarios/run-hcsr04.toml").read_text()))
    result = bounded(
        runner.run_scenario(
            spec,
            port=0,
            timeout=4,
            access=tmp_path / "unused",
            signals=ShutdownSignals(),
            log=logs.append,
        )
    )
    assert result.verdict == Verdict.PASS, result
    frames = [event.frame for event in events if event.kind == "frame"]
    displays = [event.display for event in events if isinstance(event.display, Hcsr04Display) and event.display.value]
    measured = [
        display
        for display in displays
        if any(
            isinstance(f.payload, Notice) and f.payload.pin == 25 and f.payload.level == 0 and f.t_ns == display.t_ns
            for f in frames
        )
    ]
    assert len(measured) == 2
    for display in measured:
        fronts = [f for f in frames if isinstance(f.payload, Notice) and f.payload.pin == 25 and f.t_ns <= display.t_ns]
        rise, fall = fronts[-2:]
        assert display.echo_us == (fall.t_ns - rise.t_ns) / 1000
        assert display.t_ns == fall.t_ns
        trigger = max(
            f.t_ns
            for f in frames
            if isinstance(f.payload, GpioOut) and f.payload.pin == 13 and f.payload.level == 0 and f.t_ns < rise.t_ns
        )
        assert trigger <= rise.t_ns < fall.t_ns
    # Retain a real trace's sequence numbers and target marks for review/regression evidence.
    trace = [
        (f.seq, f.t_ns, repr(f.payload))
        for f in frames
        if isinstance(f.payload, (GpioOut, Notice)) and f.payload.pin in (13, 25)
    ]
    print("RECORDED_POSIX_ECHO_TRACE", json.dumps(trace))
    assert_reaped("\n".join(logs))


@pytest.mark.parametrize("kind", ["disconnect", "death"])
def test_link_loss_and_twin_death_are_inconclusive_and_reaped(monkeypatch, tmp_path, kind):
    original = TwinTarget.command
    killed = False

    async def command(self, text):
        nonlocal killed
        if text == "SELECT 13 1" and not killed:
            killed = True
            if kind == "disconnect":
                await original(self, "QUIT")
            else:
                self.process.kill()  # Only this owned child PID.
                await self.process.wait()
            return
        await original(self, text)

    monkeypatch.setattr(TwinTarget, "command", command)
    spec = parse_scenario(tomllib.loads((ROOT / "scenarios/run-hcsr04.toml").read_text()))
    logs = []
    result = bounded(
        runner.run_scenario(
            spec,
            port=0,
            timeout=3,
            access=tmp_path / "unused",
            signals=ShutdownSignals(),
            log=logs.append,
        )
    )
    assert killed and result.verdict == Verdict.INCONCLUSIVE
    assert "LINK_" in result.reason or "TARGET_EXITED" in result.reason
    assert_reaped("\n".join(logs))


def test_qemu_run_passes_both_bindings_to_actual_access_command(guest, fake_handshake):
    command, state, _ = guest
    spec = parse_scenario(
        {
            "name": "Wiring only, no real QEMU",
            "target": "qemu",
            "program": {"binary": "program", "i2c": False},
            "devices": [
                {"name": "front", "kind": "hcsr04", "trigger": 13, "echo": 25},
                {"name": "rear", "kind": "hcsr04", "trigger": 4, "echo": 5},
            ],
            "steps": [],
            "checks": [
                {"name": "Snapshot", "kind": "eventually", "condition": {"kind": "gpio", "pin": 13, "level": "low"}}
            ],
        }
    )
    result, _, _ = bounded(fake_run(spec, command, fake_handshake))
    assert result.verdict == Verdict.PASS, result
    data = json.loads(state.read_text())
    launch = data["scripts"][0]
    assert "--hcsr04 13:25 --hcsr04 4:5" in launch
    assert "10.0.2.2 " in launch
    assert all("--hcsr04" not in script for script in data["scripts"][1:])
    assert not data["alive"] and not data["nodes"] and not data["files"]
    assert_access_reaped(state)


def test_missing_twin_binding_is_caught_by_real_echo_scenario(monkeypatch, tmp_path):
    original = TwinTarget.start

    async def no_wiring(self, port):
        self.hcsr04 = ()
        await original(self, port)

    monkeypatch.setattr(TwinTarget, "start", no_wiring)
    spec = parse_scenario(tomllib.loads((ROOT / "scenarios/run-hcsr04-stuck-echo.toml").read_text()))
    spec = replace(spec, steps=tuple(step for step in spec.steps if step.name != "Stick echo LOW"))
    result = bounded(
        runner.run_scenario(
            spec,
            port=0,
            timeout=3,
            access=tmp_path / "unused",
            signals=ShutdownSignals(),
            log=lambda _: None,
        )
    )
    assert result.verdict == Verdict.FAIL
