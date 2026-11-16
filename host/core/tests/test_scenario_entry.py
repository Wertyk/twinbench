"""Imperative entry moves deadlines without consuming or discarding evidence."""

from dataclasses import replace

import pytest

from twinbench_core.link import Frame, Notice
from twinbench_core.scenario import NamedResult, RunState, enter_imperative_step
from twinbench_core.timeline import CheckResult, Timeline, Verdict


def test_entry_retains_all_progress_and_the_event_boundary():
    event = Frame(1, 20, Notice(1, 20, 0, 0))
    results = (NamedResult("Press", CheckResult(Verdict.PASS, "confirmed", 30), 10),)
    state = RunState(1, 30, results, False, frozenset({event}), 10)
    timeline = Timeline((event,), 10, 50)
    entered = enter_imperative_step(state, timeline, 50)
    assert entered == replace(state, entered_ns=50)
    assert entered.results is state.results and entered.consumed_events is state.consumed_events
    assert state.entered_ns == 30 and entered.event_start_ns == 10
    assert enter_imperative_step(entered, timeline, 50) == entered


def test_entry_can_initialize_a_draft_without_rewriting_other_fields():
    state = RunState()
    assert enter_imperative_step(state, Timeline(start_ns=10, end_ns=50), 50) == replace(state, entered_ns=50)


@pytest.mark.parametrize("watermark", [None, True, 50.0, -1, 2**64, 9, 51])
def test_entry_rejects_noninteger_or_uncovered_watermark(watermark):
    with pytest.raises(ValueError, match="certified target coverage"):
        enter_imperative_step(RunState(entered_ns=20), Timeline(start_ns=10, end_ns=50), watermark)


@pytest.mark.parametrize(
    "timeline",
    [Timeline(), Timeline(start_ns=10), Timeline(end_ns=50), Timeline(start_ns=10, end_ns=50, issue="LINK_LOST")],
)
def test_entry_requires_both_coverage_bounds_without_an_issue(timeline):
    with pytest.raises(ValueError, match="certified target coverage"):
        enter_imperative_step(RunState(), timeline, 50)


def test_entry_rejects_a_covered_timestamp_that_is_not_the_watermark():
    with pytest.raises(ValueError, match="current target watermark"):
        enter_imperative_step(RunState(entered_ns=20), Timeline(start_ns=10, end_ns=50), 40)


def test_entry_rejects_moving_backwards_even_to_a_current_watermark():
    with pytest.raises(ValueError, match="backwards"):
        enter_imperative_step(RunState(entered_ns=60), Timeline(start_ns=10, end_ns=50), 50)


def test_entry_does_not_revive_a_stopped_run():
    with pytest.raises(ValueError, match="stopped"):
        enter_imperative_step(RunState(stopped=True), Timeline(start_ns=10, end_ns=50), 50)
