"""Actual twinbench run commands, target timestamps and controlled negative cases."""

import re
import tomllib

import pytest

import twinbench.scenario_run as runner
from twinbench.run_targets import ROOT
from twinbench.signals import ShutdownSignals
from twinbench_core.link import I2cRequest
from twinbench_core.scenario import parse_scenario
from twinbench_core.timeline import Verdict

from .test_scenario_run import assert_reaped, bounded, cli


@pytest.mark.parametrize("device", ["pcf8591", "sn3218a"])
def test_real_run_pass_and_changed_input_is_fail_without_changing_expectations(device, tmp_path):
    source = ROOT / f"scenarios/run-{device}.toml"
    result = cli(source, "--port", 0, "--timeout", 4)
    assert result.returncode == 0, result.stdout + result.stderr
    assert re.search(r"t_ns=\d+ CHECK verdict=PASS", result.stdout)
    assert_reaped(result.stdout)
    changed = (
        source.read_text().replace("value = 222\n", "value = 223\n", 1)
        if device == "pcf8591"
        else source.read_text().replace("01ff0000ff", "01fe0000ff", 1)
    )
    assert changed != source.read_text()
    path = tmp_path / "wrong-input.toml"
    path.write_text(changed)
    failed = cli(path, "--port", 0, "--timeout", 4)
    assert failed.returncode == 1, failed.stdout + failed.stderr
    assert re.search(r"t_ns=\d+ CHECK verdict=FAIL", failed.stdout)
    assert_reaped(failed.stdout)


def test_observations_use_real_request_marks_and_preserve_adc_pipeline(tmp_path, monkeypatch):
    events = []
    original = runner.Connection._emit

    def emit(connection, event):
        events.append(event)
        original(connection, event)

    monkeypatch.setattr(runner.Connection, "_emit", emit)
    scenario = parse_scenario(tomllib.loads((ROOT / "scenarios/run-pcf8591.toml").read_text()))
    result = bounded(
        runner.run_scenario(
            scenario, port=0, timeout=4, access=tmp_path / "unused", signals=ShutdownSignals(), log=lambda _: None
        )
    )
    assert result.verdict == Verdict.PASS, result
    requests = [e.frame for e in events if e.kind == "frame" and isinstance(e.frame.payload, I2cRequest)]
    readings = [e.display for e in events if e.kind == "display"]
    assert [r.t_ns for r in readings] == [f.t_ns for f in requests]
    assert [r.adc for r in readings] == [128, 17, 222, 222]
    print(
        "RECORDED_POSIX_PCF_TRACE",
        [
            (f.seq, f.t_ns, f.payload.data.hex(), f.payload.read_len, r.adc)
            for f, r in zip(requests, readings, strict=True)
        ],
    )
    # Replay an actual request/ack ordering against the pure scenario engine.
    after = next(s for s in result.steps if s.name == "Read changed")
    observed = next(r.t_ns for r in readings if r.adc == 222)
    assert after.start_ns <= observed <= after.result.t_ns
