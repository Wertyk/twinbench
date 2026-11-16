"""Action intervals, event consumption and after windows in target time."""

import pytest

from twinbench_core.link import Frame, GpioOut, Notice
from twinbench_core.scenario import (
    NamedResult,
    ObserveStep,
    RunState,
    WaitStep,
    acknowledge,
    advance,
    evaluate_check,
    parse_scenario,
)
from twinbench_core.timeline import CheckResult, Timeline, Verdict

MS = 1_000_000
PRESS = {"name": "Press", "kind": "press", "device": "button"}
APPLIED = {"kind": "notice", "notice": "input_applied", "pin": 20, "level": "low"}
HIGH = {"kind": "gpio", "pin": 16, "level": "high"}


def spec(steps, checks=None):
    return parse_scenario(
        {
            "name": "Action interval",
            "target": "twin",
            "devices": [{"name": "button", "kind": "button", "pin": 20}, {"name": "led", "kind": "led", "pin": 16}],
            "steps": steps,
            "checks": checks or [{"name": "LED", "kind": "eventually", "condition": HIGH}],
        }
    )


def wait(name="Applied", condition=None):
    return {"name": name, "kind": "wait", "condition": condition or APPLIED, "deadline_ms": 3}


def notice(t, seq=1):
    return Frame(seq, t, Notice(1, 20, 0, seq))


def gpio(t, level):
    return Frame(100 + t % 100, t, GpioOut(16, level, 1, 0))


def action(scenario, start=MS, confirmation=10 * MS, frames=()):
    decision = advance(scenario, RunState(), Timeline(frames, 0, start))
    assert decision.start_ns == start
    state = acknowledge(scenario, decision, confirmation)
    assert state.results[-1].start_ns == start
    assert state.results[-1].result.t_ns == confirmation
    return state


def test_actual_twin_input_applied_precedes_press_confirmation():
    beginning = 1443351421800000
    applied = 1443351421849000
    confirmed = 1443351422085999
    scenario = spec([PRESS, wait()])
    state = action(scenario, beginning, confirmed)
    done = advance(scenario, state, Timeline((notice(applied),), beginning - 1, confirmed))
    assert done.step is None and done.state.index == 2
    assert done.state.results[-1].result.t_ns == applied
    assert done.state.entered_ns == confirmed


def test_event_between_action_start_and_confirmation_closes_wait():
    scenario = spec([PRESS, wait()])
    done = advance(scenario, action(scenario), Timeline((notice(4 * MS),), 0, 10 * MS))
    assert done.state.results[-1].result.verdict == Verdict.PASS
    assert done.state.results[-1].result.t_ns == 4 * MS


def test_event_before_action_start_cannot_close_wait():
    scenario = spec([PRESS, wait()])
    pending = advance(scenario, action(scenario), Timeline((notice(MS - 1),), 0, 10 * MS))
    assert isinstance(pending.step, WaitStep) and pending.state.index == 1
    assert pending.deadline_ns == 13 * MS


def test_two_actions_preserve_first_action_event_boundary():
    scenario = spec([PRESS, {"name": "Release", "kind": "release", "device": "button"}, wait()])
    state = action(scenario)
    second = advance(scenario, state, Timeline((notice(4 * MS),), 0, 12 * MS))
    assert second.start_ns == 12 * MS
    state = acknowledge(scenario, second, 15 * MS)
    done = advance(scenario, state, Timeline((notice(4 * MS),), 0, 15 * MS))
    assert done.state.index == 3 and done.state.results[-1].result.t_ns == 4 * MS


def test_two_event_waits_consume_distinct_events_from_one_action():
    scenario = spec([PRESS, wait("One"), wait("Two")])
    frames = (notice(4 * MS), notice(5 * MS, 2))
    done = advance(scenario, action(scenario), Timeline(frames, 0, 10 * MS))
    assert done.step is None
    assert [item.result.t_ns for item in done.state.results[1:]] == [4 * MS, 5 * MS]
    assert done.state.entered_ns == 10 * MS
    assert len(done.state.consumed_events) == 2


def test_one_event_cannot_close_two_waits_even_before_confirmation():
    scenario = spec([PRESS, wait("One"), wait("Two")])
    pending = advance(scenario, action(scenario), Timeline((notice(4 * MS),), 0, 10 * MS))
    assert pending.state.index == 2 and isinstance(pending.step, WaitStep)
    assert pending.deadline_ns == 13 * MS


def test_state_wait_resets_event_boundary_to_its_completion():
    scenario = spec([PRESS, wait("LED", HIGH), wait()])
    frames = (notice(4 * MS), gpio(5 * MS, 1))
    pending = advance(scenario, action(scenario), Timeline(frames, 0, 10 * MS))
    assert pending.state.index == 2
    assert pending.state.results[-1].result.t_ns == 10 * MS
    assert pending.state.event_start_ns == 10 * MS
    assert isinstance(pending.step, WaitStep)


def test_observe_after_early_event_wait_starts_at_confirmation():
    scenario = spec([PRESS, wait(), {"name": "Observe", "kind": "observe", "duration_ms": 3}])
    state = action(scenario)
    pending = advance(scenario, state, Timeline((notice(4 * MS),), 0, 12 * MS))
    assert isinstance(pending.step, ObserveStep) and pending.deadline_ns == 13 * MS
    done = advance(scenario, pending.state, Timeline((notice(4 * MS),), 0, 13 * MS))
    assert done.step is None and done.state.results[-1].result.t_ns == 13 * MS
    assert done.state.event_start_ns == 13 * MS


def test_state_after_early_event_wait_is_read_at_confirmation():
    scenario = spec([PRESS, wait(), wait("LED", HIGH)])
    frames = (notice(4 * MS), gpio(5 * MS, 1), gpio(9 * MS, 0))
    pending = advance(scenario, action(scenario), Timeline(frames, 0, 10 * MS))
    assert isinstance(pending.step, WaitStep) and pending.step.name == "LED"
    assert pending.deadline_ns == 13 * MS
    done = advance(scenario, pending.state, Timeline((*frames, gpio(11 * MS, 1)), 0, 11 * MS))
    assert done.state.results[-1].result.t_ns == 11 * MS


def test_action_start_is_current_watermark_not_old_entry():
    scenario = spec([PRESS])
    decision = advance(scenario, RunState(entered_ns=MS), Timeline((), 0, 5 * MS))
    assert decision.start_ns == 5 * MS and decision.state.event_start_ns == 5 * MS
    with pytest.raises(ValueError, match="watermark"):
        acknowledge(scenario, decision, 5 * MS - 1)


@pytest.mark.parametrize(
    "kind,expected",
    [("eventually", Verdict.PASS), ("never", Verdict.FAIL), ("within", Verdict.PASS), ("max_gap", Verdict.PASS)],
)
def test_after_action_includes_events_between_start_and_confirmation(kind, expected):
    check = {"name": "Interval", "kind": kind, "after": "Press", "condition": APPLIED}
    if kind == "within":
        check.update(trigger=APPLIED, condition=HIGH, within_ms=2)
    if kind == "max_gap":
        check["max_gap_ms"] = 5
    scenario = spec([PRESS], [check])
    state = action(scenario)
    frames = (notice(4 * MS), gpio(5 * MS, 1), notice(8 * MS, 2), gpio(9 * MS, 1))
    result = evaluate_check(scenario.checks[0], Timeline(frames, 0, 12 * MS, True), steps=state.results)
    assert result.verdict == expected
    if kind == "never":
        assert result.t_ns == 4 * MS


def test_after_action_max_gap_head_starts_at_action_start():
    scenario = spec(
        [PRESS], [{"name": "Period", "kind": "max_gap", "max_gap_ms": 2, "after": "Press", "condition": APPLIED}]
    )
    state = action(scenario)
    result = evaluate_check(scenario.checks[0], Timeline((notice(4 * MS),), 0, 11 * MS, True), steps=state.results)
    assert result.verdict == Verdict.FAIL and result.t_ns == MS


@pytest.mark.parametrize("kind,expected", [("eventually", Verdict.PASS), ("never", Verdict.FAIL)])
def test_after_action_preexisting_state_is_witness_at_confirmation(kind, expected):
    scenario = spec([PRESS], [{"name": "State", "kind": kind, "after": "Press", "condition": HIGH}])
    state = action(scenario, 5 * MS)
    result = evaluate_check(scenario.checks[0], Timeline((gpio(MS, 1),), 0, 20 * MS, True), steps=state.results)
    assert result.verdict == expected and result.t_ns == 10 * MS


def test_after_action_state_removed_before_confirmation_is_not_a_witness():
    scenario = spec([PRESS], [{"name": "State", "kind": "eventually", "after": "Press", "condition": HIGH}])
    state = action(scenario, 5 * MS)
    frames = (gpio(MS, 1), gpio(8 * MS, 0))
    result = evaluate_check(scenario.checks[0], Timeline(frames, 0, 20 * MS, True), steps=state.results)
    assert result.verdict == Verdict.FAIL


def test_after_action_state_pulse_inside_window_keeps_its_timestamp():
    scenario = spec([PRESS], [{"name": "State", "kind": "eventually", "after": "Press", "condition": HIGH}])
    state = action(scenario, 5 * MS)
    frames = (gpio(MS, 0), gpio(6 * MS, 1), gpio(8 * MS, 0))
    result = evaluate_check(scenario.checks[0], Timeline(frames, 0, 20 * MS, True), steps=state.results)
    assert result.verdict == Verdict.PASS and result.t_ns == 6 * MS


def test_after_action_state_arising_inside_window_adds_no_confirmation_witness():
    check = {"name": "State", "kind": "max_gap", "max_gap_ms": 12, "after": "Press", "condition": HIGH}
    scenario = spec([PRESS], [check])
    state = action(scenario, 5 * MS)
    frames = (gpio(MS, 0), gpio(6 * MS, 1))
    result = evaluate_check(scenario.checks[0], Timeline(frames, 0, 20 * MS, True), steps=state.results)
    # The only witness is the change at 6 ms; a second one at confirmation (10 ms) would hide the 14 ms tail.
    assert result.verdict == Verdict.FAIL


def test_after_action_edge_retains_context_before_window():
    edge = {"kind": "gpio_edge", "pin": 16, "edge": "rising"}
    scenario = spec([PRESS], [{"name": "Edge", "kind": "eventually", "after": "Press", "condition": edge}])
    state = action(scenario, 5 * MS)
    result = evaluate_check(
        scenario.checks[0], Timeline((gpio(MS, 0), gpio(6 * MS, 1)), 0, 20 * MS, True), steps=state.results
    )
    assert result.verdict == Verdict.PASS and result.t_ns == 6 * MS


@pytest.mark.parametrize("step", [wait("Anchor"), {"name": "Anchor", "kind": "observe", "duration_ms": 3}])
def test_after_wait_or_observe_keeps_confirmation_window(step):
    scenario = spec([step], [{"name": "Event", "kind": "eventually", "after": "Anchor", "condition": APPLIED}])
    steps = (NamedResult("Anchor", CheckResult(Verdict.PASS, "covered", 10 * MS)),)
    result = evaluate_check(scenario.checks[0], Timeline((notice(9 * MS),), 0, 20 * MS, True), steps=steps)
    assert result.verdict == Verdict.FAIL
    result = evaluate_check(scenario.checks[0], Timeline((notice(11 * MS),), 0, 20 * MS, True), steps=steps)
    assert result.verdict == Verdict.PASS and result.t_ns == 11 * MS


def test_initial_event_boundary_includes_program_startup_event():
    scenario = spec([wait()])
    timeline = Timeline((notice(5 * MS),), 0, 10 * MS)
    done = advance(scenario, RunState(entered_ns=10 * MS, event_start_ns=MS), timeline)
    assert done.step is None and done.state.results[-1].result.t_ns == 5 * MS
    assert done.state.entered_ns == 10 * MS
    pending = advance(scenario, RunState(entered_ns=10 * MS), timeline)
    assert isinstance(pending.step, WaitStep)


def test_initial_event_boundary_survives_a_leading_action():
    scenario = spec([PRESS, wait()])
    startup = (notice(5 * MS),)
    decision = advance(scenario, RunState(entered_ns=10 * MS, event_start_ns=MS), Timeline(startup, 0, 10 * MS))
    assert decision.start_ns == 10 * MS
    done = advance(scenario, acknowledge(scenario, decision, 12 * MS), Timeline(startup, 0, 12 * MS))
    assert done.step is None and done.state.results[-1].result.t_ns == 5 * MS
    assert done.state.entered_ns == 12 * MS
    # Without a launch boundary the leading action itself starts the chain.
    decision = advance(scenario, RunState(entered_ns=10 * MS), Timeline(startup, 0, 10 * MS))
    pending = advance(scenario, acknowledge(scenario, decision, 12 * MS), Timeline(startup, 0, 12 * MS))
    assert isinstance(pending.step, WaitStep) and pending.state.index == 1


@pytest.mark.parametrize("boundary", [-1, 10 * MS + 1, True])
def test_invalid_initial_event_boundary_is_rejected(boundary):
    with pytest.raises(ValueError, match="event_start_ns"):
        advance(spec([wait()]), RunState(entered_ns=10 * MS, event_start_ns=boundary), Timeline((), 0, 10 * MS))


def test_initial_event_boundary_outside_observed_coverage_is_rejected():
    with pytest.raises(ValueError, match="event_start_ns"):
        advance(spec([wait()]), RunState(entered_ns=10 * MS, event_start_ns=MS), Timeline((), 2 * MS, 10 * MS))


def test_observe_breaks_action_chain_for_next_event_wait():
    scenario = spec([PRESS, {"name": "Observe", "kind": "observe", "duration_ms": 1}, wait()])
    pending = advance(scenario, action(scenario), Timeline((notice(4 * MS),), 0, 11 * MS))
    assert pending.state.index == 2 and pending.state.event_start_ns == 11 * MS
    assert isinstance(pending.step, WaitStep)
