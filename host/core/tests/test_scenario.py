"""Target evidence, pure step decisions and every verdict precedence rule."""

import tomllib
from dataclasses import replace
from itertools import permutations

import pytest
from hypothesis import given
from hypothesis import strategies as st

import twinbench_core.scenario as module
from twinbench_core.link import Frame, GpioIn, GpioOut, I2cRequest, I2cResponse, Notice, Pwm, TimeSync
from twinbench_core.models import Bh1750Display, Display, I2cReply, Lcd1602Display, Sg90Display, Sht3xDisplay
from twinbench_core.scenario import (
    ActionStep,
    DisplayObservation,
    NamedResult,
    RunState,
    WaitStep,
    acknowledge,
    advance,
    evaluate_check,
    evaluate_scenario,
    parse_scenario,
)
from twinbench_core.timeline import CheckResult, Timeline, Verdict

MS = 1_000_000
DEVICES = [
    {"name": "led", "kind": "led", "pin": 16},
    {"name": "button", "kind": "button", "pin": 20},
    {"name": "climate", "kind": "sht3x", "bus": 1, "address": 0x44},
    {"name": "light", "kind": "bh1750", "bus": 1, "address": 0x23},
    {"name": "lcd", "kind": "lcd1602", "bus": 1, "address": 0x27},
    {"name": "servo", "kind": "sg90", "pin": 18},
]
LIT = {"kind": "gpio", "pin": 16, "level": "high", "select": "output"}
APPLIED = {"kind": "notice", "notice": "input_applied", "pin": 20, "level": "low"}


def scenario(checks=None, steps=None):
    return parse_scenario(
        {
            "name": "Button",
            "target": "twin",
            "devices": DEVICES,
            "steps": steps or [],
            "checks": checks or [{"name": "lit", "kind": "eventually", "condition": LIT}],
        }
    )


def lit(t=5):
    return Frame(2, t, GpioOut(16, 1, 1, 0))


def applied(t=1):
    return Frame(1, t, Notice(1, 20, 0, 42))


def check(condition, kind="eventually", trigger=None, within_ms=1):
    row = {"name": "proof", "kind": kind, "condition": condition}
    if kind == "within":
        row.update(trigger=trigger, within_ms=within_ms)
    return scenario([row]).checks[0]


def test_complete_module_example_is_valid_toml():
    text = module.__doc__.split("::\n", 1)[1].split("\nGPIO edges", 1)[0]
    parsed = tomllib.loads("\n".join(line[4:] if line.startswith("    ") else line for line in text.splitlines()))
    result = parse_scenario(parsed)
    assert len(result.steps) == 4 and result.checks[0].kind == "within"


def test_fail_beats_inconclusive_in_either_check_order():
    checks = [
        {"name": "violation", "kind": "never", "condition": LIT},
        {"name": "unknown", "kind": "within", "condition": LIT, "trigger": APPLIED, "within_ms": 1},
    ]
    timeline = Timeline((lit(),), 0, 10)
    for order in permutations(checks):
        result = evaluate_scenario(scenario(list(order)), timeline)
        assert result.verdict == Verdict.FAIL
        assert "violation" in result.reason and "t_ns=5" in result.reason
        assert result.t_ns == 5


def test_only_inconclusive_checks_give_inconclusive():
    result = evaluate_scenario(scenario(), Timeline((), 0, 10))
    assert result.verdict == Verdict.INCONCLUSIVE
    assert "lit" in result.reason and "t_ns=10" in result.reason


def test_all_pass_on_complete_timeline_give_pass():
    result = evaluate_scenario(scenario(), Timeline((lit(),), 0, 10, True))
    assert result.verdict == Verdict.PASS
    assert "lit" in result.reason and "t_ns=5" in result.reason


def test_all_checks_pass_on_incomplete_timeline_is_inconclusive():
    timeline = Timeline((lit(),), 0, 10)
    result = evaluate_scenario(scenario(), timeline)
    assert all(check.result.verdict == Verdict.PASS for check in result.checks)
    assert result.verdict == Verdict.INCONCLUSIVE


def test_timeline_issue_gives_inconclusive_even_with_witness():
    result = evaluate_scenario(scenario(), Timeline((lit(),), 0, 10, True, "Sequence gap"))
    assert result.verdict == Verdict.INCONCLUSIVE
    assert "Sequence gap" in result.reason and "lit" in result.reason


def test_fail_beats_step_timeout_and_incomplete_execution():
    spec = scenario(
        [{"name": "forbidden", "kind": "never", "condition": LIT}],
        [{"name": "ready", "kind": "wait", "condition": APPLIED, "deadline_ms": 1}],
    )
    timeline = Timeline((lit(),), 0, MS)
    decision = advance(spec, RunState(), timeline)
    assert decision.state.stopped
    result = evaluate_scenario(spec, timeline, steps=decision.state.results)
    assert result.verdict == Verdict.FAIL and "forbidden" in result.reason


def test_wait_deadline_is_inconclusive_and_names_the_step():
    spec = scenario(steps=[{"name": "Sample config", "kind": "wait", "condition": APPLIED, "deadline_ms": 1}])
    timeline = Timeline((lit(),), 0, MS, True)
    decision = advance(spec, RunState(), timeline)
    assert decision.step is None and decision.state.stopped
    assert decision.state.results[0].result == CheckResult(Verdict.INCONCLUSIVE, "Wait deadline expired", MS)
    result = evaluate_scenario(spec, timeline, steps=decision.state.results)
    assert result.verdict == Verdict.INCONCLUSIVE
    assert "Sample config" in result.reason and f"t_ns={MS}" in result.reason
    assert advance(spec, decision.state, timeline) == decision


def test_unexecuted_steps_cannot_pass_a_complete_timeline():
    spec = scenario(steps=[{"name": "Press", "kind": "press", "device": "button"}])
    result = evaluate_scenario(spec, Timeline((lit(),), 0, 10, True))
    assert result.verdict == Verdict.INCONCLUSIVE and "Press" in result.reason


def test_waits_for_observed_sample_configuration_before_action():
    spec = scenario(
        steps=[
            {"name": "pull", "kind": "wait", "condition": {"kind": "gpio", "pin": 20, "pull": "up"}, "deadline_ms": 1},
            {
                "name": "output",
                "kind": "wait",
                "condition": {"kind": "gpio", "pin": 16, "select": "output"},
                "deadline_ms": 1,
            },
            {"name": "Press", "kind": "press", "device": "button"},
        ]
    )
    timeline = Timeline((Frame(0, 0, TimeSync(1, 0)),), 0, 0)
    decision = advance(spec, RunState(), timeline)
    assert isinstance(decision.step, WaitStep) and decision.step.name == "pull"
    assert decision.deadline_ns == MS
    pull = Frame(1, 1, GpioOut(20, 1, 0, 2))
    timeline = replace(timeline, frames=(*timeline.frames, pull), end_ns=1)
    decision = advance(spec, decision.state, timeline)
    assert decision.step.name == "output" and len(decision.state.results) == 1
    timeline = replace(timeline, frames=(*timeline.frames, lit(2)), end_ns=3)
    decision = advance(spec, decision.state, timeline)
    assert isinstance(decision.step, ActionStep) and decision.step.action == "press"
    assert len(decision.state.results) == 2
    assert advance(spec, decision.state, timeline) == decision
    done = acknowledge(spec, decision, 3)
    assert done.index == 3 and done.results[-1].result.t_ns == 3
    assert advance(spec, done, timeline).step is None
    assert evaluate_scenario(spec, replace(timeline, complete=True), steps=done.results).verdict == Verdict.PASS


@pytest.mark.parametrize("witness,expected", [(MS, Verdict.PASS), (MS + 1, Verdict.INCONCLUSIVE)])
def test_wait_includes_deadline_and_rejects_late_witness(witness, expected):
    spec = scenario(steps=[{"name": "ready", "kind": "wait", "condition": LIT, "deadline_ms": 1}])
    decision = advance(spec, RunState(), Timeline((lit(witness),), 0, MS + 1))
    assert decision.state.results[0].result.verdict == expected


def test_state_wait_accepts_existing_state_after_action():
    spec = scenario(
        steps=[
            {"name": "Press", "kind": "press", "device": "button"},
            {"name": "new LED", "kind": "wait", "condition": LIT, "deadline_ms": 1},
        ]
    )
    timeline = Timeline((lit(1),), 0, 10)
    decision = advance(spec, RunState(), timeline)
    state = acknowledge(spec, decision, 10)
    done = advance(spec, state, timeline)
    assert done.step is None and done.state.results[-1].result.verdict == Verdict.PASS
    assert done.state.results[-1].result.t_ns == 10


@pytest.mark.parametrize("timeline", [Timeline(), Timeline((), 0, 10, issue="Disconnected")])
def test_no_target_or_issue_stops_actions_without_claiming_success(timeline):
    spec = scenario(steps=[{"name": "Press", "kind": "press", "device": "button"}])
    decision = advance(spec, RunState(), timeline)
    assert decision.step is None and decision.state.stopped
    assert decision.state.results[0].result.verdict == Verdict.INCONCLUSIVE


def test_bad_acknowledgments_and_result_prefix_are_rejected():
    spec = scenario(steps=[{"name": "Press", "kind": "press", "device": "button"}])
    pending = advance(spec, RunState(), Timeline((), 0, 10))
    with pytest.raises(ValueError):
        acknowledge(spec, replace(pending, step=None), 10)
    for t_ns in (-1, True, 2**64):
        with pytest.raises(ValueError):
            acknowledge(spec, pending, t_ns)
    with pytest.raises(ValueError, match="steps"):
        evaluate_scenario(
            spec, Timeline((), 0, 10, True), steps=(NamedResult("foreign", CheckResult(Verdict.PASS, "")),)
        )


def test_gpio_pwm_notice_and_i2c_request_conditions():
    payloads = [
        ({"kind": "gpio", "pin": 16, "level": "high", "select": "output", "pull": "up"}, GpioOut(16, 1, 1, 2)),
        (
            {"kind": "pwm", "pin": 18, "duty": 77, "frequency_hz": 50, "mode": "ms"},
            Pwm(18, 1024, 77, 50, 1),
        ),
        (
            {"kind": "notice", "notice": "i2c_timeout", "related_seq": 42},
            Notice(2, 255, 0, 42),
        ),
        (
            {"kind": "i2c", "bus": 1, "address": 0x44, "read_len": 6, "stop": True, "data": [44, 6]},
            I2cRequest(1, 0x44, 1, 6, b"\x2c\x06"),
        ),
    ]
    for condition, payload in payloads:
        spec = check(condition)
        result = evaluate_check(spec, Timeline((Frame(42, 123, payload),), 0, 124, True))
        assert result.verdict == Verdict.PASS and result.t_ns == 123
        condition = {
            **condition,
            "related_seq" if condition["kind"] == "notice" else "pin" if "pin" in condition else "address": 0,
        }
        assert (
            evaluate_check(check(condition), Timeline((Frame(42, 123, payload),), 0, 124, True)).verdict == Verdict.FAIL
        )


@pytest.mark.parametrize("status,name", [(0, "ok"), (1, "nak"), (2, "timeout")])
def test_i2c_status_uses_host_reply_at_request_or_target_timeout_notice(status, name):
    request = Frame(42, 10, I2cRequest(1, 0x44, 1, 0, b"\x30\xa2"))
    response = I2cResponse(status, b"")
    reply = I2cReply(9000, 42, response)
    spec = check({"kind": "i2c", "bus": 1, "address": 0x44, "status": name})
    frames = (request, Frame(99, 100, Notice(2, 255, 0, 42))) if status == 2 else (request,)
    result = evaluate_check(spec, Timeline(frames, 0, 200, True), (reply,) if status != 2 else ())
    assert result.verdict == Verdict.PASS and result.t_ns == (100 if status == 2 else 10)
    if status != 2:
        assert "Host model reply" in result.reason
    unrelated = replace(reply, seq=777)
    assert evaluate_check(spec, Timeline((request,), 0, 200, True), (unrelated,)).verdict == (
        Verdict.FAIL if status == 2 else Verdict.INCONCLUSIVE
    )
    # A response frame's host estimate is not target completion evidence.
    estimated = Frame(42, 50, response)
    assert evaluate_check(spec, Timeline((request, estimated), 0, 200, True)).verdict != Verdict.PASS


@pytest.mark.parametrize("kind,source", [("rising", "out"), ("falling", "out"), ("either", "applied")])
def test_gpio_edges_ignore_first_snapshot_repeats_and_arrival_order(kind, source):
    old, new = (1, 0) if kind == "falling" else (0, 1)

    def event(t, level):
        return Frame(900 - t * 3, t, GpioOut(16, level, 1, 0) if source == "out" else Notice(1, 16, level, 0))

    spec = check({"kind": "gpio_edge", "pin": 16, "edge": kind, "source": source})
    frames = (event(1, old), event(2, old), event(3, new), event(4, new))
    for ordered in permutations(frames):
        result = evaluate_check(spec, Timeline(ordered, 0, 5, True))
        assert result.verdict == Verdict.PASS and result.t_ns == 3
    assert evaluate_check(spec, Timeline((event(1, new), event(2, new)), 0, 5, True)).verdict == Verdict.FAIL
    contradictory = (event(1, old), event(2, old), event(2, new), event(3, new))
    assert evaluate_check(spec, Timeline(contradictory, 0, 5, True)).verdict == Verdict.INCONCLUSIVE


@pytest.mark.parametrize(
    "device,field,op,value,display",
    [
        ("led", "value", "eq", True, Display(5, 16, True)),
        ("climate", "temperature_c", "ge", 20, Sht3xDisplay(5, 1, 0x44, True, 22.5, 65)),
        ("climate", "humidity_pct", "lt", 70, Sht3xDisplay(5, 1, 0x44, True, 22.5, 65)),
        ("light", "illuminance_lux", "gt", 99, Bh1750Display(5, 1, 0x23, True, 100)),
        ("servo", "angle_deg", "le", 90, Sg90Display(5, 18, True, 90, 1500)),
        ("servo", "pulse_us", "ne", 500, Sg90Display(5, 18, True, 90, 1500)),
        ("lcd", "lines[0]", "contains", "Hello", Lcd1602Display(5, 1, 0x27, True, ("Hello world", "TwinBench"), True)),
        ("lcd", "lines[1]", "eq", "TwinBench", Lcd1602Display(5, 1, 0x27, True, ("Hello world", "TwinBench"), True)),
        ("lcd", "backlight", "ne", False, Lcd1602Display(5, 1, 0x27, True, ("", ""), True)),
    ],
)
def test_display_subclass_fields_numeric_text_and_boolean(device, field, op, value, display):
    spec = check({"kind": "display", "device": device, "field": field, "op": op, "value": value})
    observed = DisplayObservation(device, display)
    timeline = Timeline((), 0, 10, True)
    result = evaluate_check(spec, timeline, (observed,))
    assert result.verdict == Verdict.PASS and result.t_ns == 5
    assert evaluate_check(spec, timeline, (replace(observed, device="foreign"),)).verdict == Verdict.FAIL
    if field == "angle_deg":
        assert (
            evaluate_check(spec, timeline, (replace(observed, display=replace(display, angle_deg=None)),)).verdict
            == Verdict.FAIL
        )


def test_within_uses_actual_application_and_display_time_and_delegates(monkeypatch):
    spec = check(
        {"kind": "display", "device": "led", "field": "value", "op": "eq", "value": True},
        "within",
        APPLIED,
        within_ms=20,
    )
    timeline = Timeline((Frame(42, 1, GpioIn(20, 0)), applied(200 * MS)), 0, 220 * MS, True)
    observed = (DisplayObservation("led", Display(205 * MS, 16, True)),)
    assert evaluate_check(spec, timeline, observed).verdict == Verdict.PASS
    sentinel = CheckResult(Verdict.INCONCLUSIVE, "Delegated")
    calls = []

    def wrapped(projected, trigger, expected, delta):
        calls.append((projected, trigger, expected, delta))
        return sentinel

    monkeypatch.setattr(module, "within", wrapped)
    assert evaluate_check(spec, timeline, observed) is sentinel
    assert calls[0][3] == 20 * MS and calls[0][0].complete
    for kind in ("eventually", "never"):
        monkeypatch.setattr(module, kind, lambda *args: sentinel)
        assert evaluate_check(check(LIT, kind), timeline) is sentinel


@pytest.mark.parametrize("stamp", [-1, 11, 2**64])
def test_display_timestamp_must_be_inside_target_coverage(stamp):
    with pytest.raises(ValueError, match=r"observations\.t_ns"):
        evaluate_check(check(LIT), Timeline((), 0, 10, True), (DisplayObservation("led", Display(stamp, 16, True)),))


@given(
    complete=st.booleans(),
    violation=st.booleans(),
    issue=st.one_of(st.none(), st.just("Link lost")),
    offset=st.integers(0, 1000),
)
def test_verdict_properties_for_proven_violation_completeness_and_issue(complete, violation, issue, offset):
    checks = [{"name": "seen", "kind": "eventually", "condition": LIT}]
    if violation:
        checks.append({"name": "forbidden", "kind": "never", "condition": LIT})
    result = evaluate_scenario(scenario(checks), Timeline((lit(offset),), 0, 1000, complete, issue))
    expected = (
        Verdict.INCONCLUSIVE
        if issue is not None
        else Verdict.FAIL
        if violation
        else Verdict.PASS
        if complete
        else Verdict.INCONCLUSIVE
    )
    assert result.verdict == expected


@given(order=st.permutations((0, 1, 2)), t=st.integers(0, 1000))
def test_mixed_results_never_allow_inconclusive_to_beat_fail(order, t):
    rows = [
        {"name": "pass", "kind": "eventually", "condition": LIT},
        {"name": "fail", "kind": "never", "condition": LIT},
        {"name": "unknown", "kind": "within", "condition": LIT, "trigger": APPLIED, "within_ms": 1},
    ]
    result = evaluate_scenario(scenario([rows[i] for i in order]), Timeline((lit(t),), 0, 1000))
    assert result.verdict == Verdict.FAIL and result.t_ns == t


@given(start_ns=st.integers(0, 10**12), deadline_ms=st.integers(1, 1000), complete=st.booleans())
def test_wait_timeout_property_preserves_name_and_target_deadline(start_ns, deadline_ms, complete):
    spec = scenario(steps=[{"name": "Sample ready", "kind": "wait", "condition": APPLIED, "deadline_ms": deadline_ms}])
    end_ns = start_ns + deadline_ms * MS
    timeline = Timeline((lit(start_ns),), start_ns, end_ns, complete)
    decision = advance(spec, RunState(), timeline)
    result = evaluate_scenario(spec, timeline, steps=decision.state.results)
    assert result.verdict == Verdict.INCONCLUSIVE
    assert "Sample ready" in result.reason and f"t_ns={end_ns}" in result.reason
    assert decision.state.results[0].result.t_ns == end_ns


def test_many_satisfied_waits_advance_without_recursion():
    spec = scenario(
        steps=[{"name": f"wait {i}", "kind": "wait", "condition": LIT, "deadline_ms": 1} for i in range(1100)]
    )
    decision = advance(spec, RunState(), Timeline((lit(1),), 0, 2))
    assert decision.step is None and decision.state.index == 1100
    assert len(decision.state.results) == 1100


def test_fault_decisions_preserve_layers_until_shell_acknowledges():
    spec = scenario(
        steps=[
            {"name": "Model NAK", "kind": "model_fault", "device": "climate", "fault": "nak"},
            {"name": "Target NAK", "kind": "target_fault", "scope": "i2c", "bus": 1, "address": 0x44, "fault": "nak"},
            {
                "name": "Clear target",
                "kind": "target_fault",
                "scope": "i2c",
                "bus": 1,
                "address": 0x44,
                "fault": "clear",
            },
            {"name": "Clear model", "kind": "model_fault", "device": "climate", "fault": "clear"},
        ]
    )
    state = RunState()
    for i, expected in enumerate(spec.steps):
        timeline = Timeline((), 0, i)
        decision = advance(spec, state, timeline)
        assert decision.step == expected
        assert advance(spec, decision.state, timeline) == decision
        state = acknowledge(spec, decision, i)
    assert state.index == len(spec.steps)
    assert all(entry.result.verdict == Verdict.PASS for entry in state.results)


def test_unresolved_check_cannot_hide_the_timed_out_step_name():
    spec = scenario(steps=[{"name": "Sample ready", "kind": "wait", "condition": APPLIED, "deadline_ms": 1}])
    timeline = Timeline((), 0, MS)
    decision = advance(spec, RunState(), timeline)
    result = evaluate_scenario(spec, timeline, steps=decision.state.results)
    assert result.verdict == Verdict.INCONCLUSIVE and result.t_ns == MS
    assert "Sample ready" in result.reason and "lit" in result.reason
    assert f"t_ns={MS}" in result.reason and "deadline" in result.reason


def test_wait_stops_when_scenario_ends_before_its_deadline():
    spec = scenario(steps=[{"name": "Sample ready", "kind": "wait", "condition": APPLIED, "deadline_ms": 1}])
    timeline = Timeline((lit(5),), 0, 10, True)
    decision = advance(spec, RunState(), timeline)
    assert decision.step is None and decision.state.stopped
    assert decision.state.results[0].result == CheckResult(
        Verdict.INCONCLUSIVE, "Scenario ended before wait completed", 10
    )
    result = evaluate_scenario(spec, timeline, steps=decision.state.results)
    assert result.verdict == Verdict.INCONCLUSIVE and "Sample ready" in result.reason
