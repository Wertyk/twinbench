"""Actual CLI scenarios and recorded target marks, including negative checks."""

import re
import tomllib

import pytest

import twinbench.scenario_run as runner
from twinbench.run_targets import ROOT
from twinbench.signals import ShutdownSignals
from twinbench_core.link import GpioIn, Notice
from twinbench_core.models import RotaryEncoder
from twinbench_core.scenario import parse_scenario
from twinbench_core.timeline import Verdict

from .test_scenario_run import assert_reaped, bounded, cli


@pytest.mark.parametrize("device", ["relay", "seven-segment", "rgb-led", "rotary-encoder"])
def test_real_run_and_wrong_expectation(device, tmp_path):
    path = ROOT / f"scenarios/run-{device}.toml"
    result = cli(path, "--port", 0, "--timeout", 4)
    assert result.returncode == 0, result.stdout + result.stderr
    assert re.search(r"t_ns=\d+ CHECK verdict=PASS", result.stdout)
    assert_reaped(result.stdout)
    text = path.read_text()
    # Keep the program/actions/readiness intact; change only the final assertion.
    before, checks = text.split("[[checks]]", 1)
    old, new = {
        "relay": ("value = true", "value = false"),
        "seven-segment": ("value = 63", "value = 1"),
        "rgb-led": ('value = "black"', 'value = "cyan"'),
        "rotary-encoder": ("value = -1", "value = -9"),
    }[device]
    if device == "relay":
        # A window may contain both states; reject the proven contact closing.
        checks = checks.replace('kind = "eventually"', 'kind = "never"', 1)
    else:
        checks = checks.replace(old, new, 1)
    negative = tmp_path / "wrong.toml"
    negative.write_text(before + "[[checks]]" + checks)
    failed = cli(negative, "--port", 0, "--timeout", 4)
    assert failed.returncode == 1, failed.stdout + failed.stderr
    assert re.search(r"t_ns=\d+ CHECK verdict=FAIL", failed.stdout)
    assert_reaped(failed.stdout)


def test_real_encoder_trace_links_scheduled_frames_actual_notices_and_readings(monkeypatch, tmp_path):
    events, connections = [], []
    original = runner.Connection._emit

    def emit(connection, event):
        if not connections:
            connections.append(connection)
        events.append(event)
        original(connection, event)

    monkeypatch.setattr(runner.Connection, "_emit", emit)
    source = ROOT / "scenarios/run-rotary-encoder.toml"
    result = bounded(
        runner.run_scenario(
            parse_scenario(tomllib.loads(source.read_text())),
            port=0,
            timeout=4,
            access=tmp_path / "unused",
            signals=ShutdownSignals(),
            log=lambda _: None,
        )
    )
    assert result.verdict == Verdict.PASS, result
    sent = {f.seq: f for f in connections[0].sent if isinstance(f.payload, GpioIn) and f.payload.pin in (17, 18)}
    notices = [
        e.frame
        for e in events
        if e.kind == "frame" and isinstance(e.frame.payload, Notice) and e.frame.payload.related_seq in sent
    ]
    readings = [e.display for e in events if e.kind == "display" and e.display.pin == 17]
    assert len(sent) == len(notices) == 16
    assert [(f.payload.pin, f.payload.level) for f in notices] == [
        (f.payload.pin, f.payload.level) for f in sent.values()
    ]
    assert all(f.t_ns >= sent[f.payload.related_seq].t_ns for f in notices)
    # No rounding to host receipt time: the completed cycles use final NOTICE.
    for frame in (notices[3], notices[7], notices[11], notices[15]):
        assert any(d.t_ns == frame.t_ns for d in readings)
    print(
        "RECORDED_POSIX_ENCODER_TRACE",
        [(sent[f.payload.related_seq].t_ns, f.t_ns, f.payload.pin, f.payload.level) for f in notices],
    )
    for name in ("Back one", "Forward three"):
        mark = next(step for step in result.steps if step.name == name)
        first = next(f for f in sent.values() if f.t_ns >= mark.start_ns)
        # A slow acknowledgment may arrive after the first edge; intent is
        # future relative to the decision, independently of network latency.
        assert first.t_ns >= mark.start_ns + RotaryEncoder().lead_ns
