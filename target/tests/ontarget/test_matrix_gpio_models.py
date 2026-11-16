"""New GPIO compatibility claims require their own models and preserve limitations."""

import json
import tomllib
from dataclasses import replace
from pathlib import Path

import pytest

from twinbench.run_targets import ROOT
from twinbench_core.link import Frame, Notice
from twinbench_core.models import Led, RotaryEncoder, RotaryEncoderState
from twinbench_core.scenario import parse_scenario
from twinbench_core.scenario_schema import Device

from .matrix_registry import Evidence, MatrixError, status, validate_model_scenario

NAMES = ("eletromagnet-relay", "7-segment-display", "led-rgb-4-wire", "rotary-encoder")


def program(name):
    data = tomllib.loads((ROOT / "scenarios/compatibility.toml").read_text())
    return next(p for p in data["programs"] if p["name"] == name)


@pytest.mark.parametrize("name", NAMES)
def test_gpio_rows_cannot_claim_pass_without_own_model_and_reading(name):
    p = program(name)
    assert p["scenario"] and not p["missing_model"]
    s = parse_scenario(tomllib.loads((ROOT / "scenarios" / p["scenario"]).read_text()))
    assert s.program is not None
    validate_model_scenario(p, s)
    for changed in [
        replace(s, devices=(Device("led", Led()),)),
        replace(s, devices=()),
        replace(s, checks=()),
        replace(s, program=replace(s.program, sample="led-blink")),
    ]:
        with pytest.raises(MatrixError):
            validate_model_scenario(p, changed)
    with pytest.raises(MatrixError):
        status(dict(p, scenario=""), Evidence(clean=True, scenario="PASS", target_stamped=True))
    verdict, reason = status(p, Evidence(clean=True, scenario="PASS", target_stamped=True))
    assert verdict == ("PARTIAL" if name == "rotary-encoder" else "PASS")
    if name == "eletromagnet-relay":
        assert "Build preparation:" in reason and "build/aarch64le-debug/src" in reason
    if name == "rotary-encoder":
        assert "FALLING-only" in reason
        with pytest.raises(MatrixError):
            validate_model_scenario(p, replace(s, program=replace(s.program, output_contains=())))


def test_recorded_ccw_limit_and_default_interval_have_margin():
    fixture = json.loads((Path(__file__).parent / "fixtures/gpio-encoder-calibration.json").read_text())
    assert fixture["recorded"] and "TCG" in fixture["configuration"]
    accepted = [r for r in fixture["runs"] if r["label"].startswith("25ms")]
    assert len(accepted) == 3
    default = RotaryEncoder().edge_ns
    for row in accepted:
        assert row["verdict"] == "PASS" and default >= 2 * row["edge_ns"]
        assert max(e["applied_ns"] - e["due_ns"] for e in row["inputs"]) <= default // 2
    for row in fixture["runs"]:
        if row["verdict"] == "PASS":
            assert default >= row["edge_ns"]
            assert max(e["applied_ns"] - e["due_ns"] for e in row["inputs"]) <= default // 2
    regression = next(r for r in fixture["runs"] if r["label"] == "tiny")
    assert regression["verdict"] == "FAIL"
    limit = next(r for r in fixture["runs"] if r["label"] == "ccw-two")
    assert limit["verdict"] == "FAIL" and "PROGRAM_OUTPUT Rotated to -2" not in limit["output"]
    model, state = RotaryEncoder(), RotaryEncoderState()
    positions = []
    for e in limit["inputs"]:
        frame = Frame(e["seq"], e["applied_ns"], Notice(1, e["pin"], e["level"], e["seq"]))
        state, _ = model.step(state, frame, frame.t_ns)
        positions.append(state.position)
    assert positions[7] == -2 and positions[-1] == 1  # All cycles reached the target intact.
    assert status(program("rotary-encoder"), Evidence(clean=True, scenario="FAIL", target_stamped=True))[0] == "FAIL"


def test_recorded_startup_phase_requires_next_cycle_and_rejects_old_deadline():
    from twinbench_core.models import SevenSegmentDisplay
    from twinbench_core.scenario import DisplayObservation, RunState, WaitStep, advance
    from twinbench_core.timeline import Timeline, Verdict

    fixture = json.loads((Path(__file__).parent / "fixtures/gpio-seven-startup-phase.json").read_text())
    assert fixture["recorded"] and "no sleep" in fixture["control"]
    assert [r["verdict"] for r in fixture["runs"]] == ["INCONCLUSIVE", "PASS"]
    row = fixture["runs"][1]
    s = parse_scenario(tomllib.loads((ROOT / "scenarios/run-qemu-seven-segment.toml").read_text()))
    first = s.steps[0]
    assert isinstance(first, WaitStep)
    s = replace(s, steps=(first,))
    readings = row["readings"]
    entry = next(d["t_ns"] for d in readings if d["symbol"] == "1")
    following_zero = next(d["t_ns"] for d in readings if d["symbol"] == "0" and d["t_ns"] > entry)
    assert following_zero - entry <= first.deadline_ns // 2
    for deadline, expected in [(4_000_000_000, Verdict.INCONCLUSIVE), (first.deadline_ns, Verdict.PASS)]:
        end = min(following_zero, entry + deadline)
        observations = tuple(
            DisplayObservation(
                "display",
                SevenSegmentDisplay(
                    d["t_ns"],
                    19,
                    True,
                    d["mask"],
                    int(d["symbol"].rstrip(".")),
                    d["symbol"],
                    False,
                    bool(d["mask"] & 128),
                ),
            )
            for d in readings
            if d["t_ns"] <= end
        )
        timeline = Timeline((), readings[0]["t_ns"], end)
        decision = advance(
            replace(s, steps=(replace(first, deadline_ns=deadline),)),
            RunState(entered_ns=entry, event_start_ns=entry),
            timeline,
            observations,
        )
        assert decision.state.results[0].result.verdict == expected
        if expected == Verdict.PASS:
            assert decision.state.results[0].result.t_ns == following_zero
