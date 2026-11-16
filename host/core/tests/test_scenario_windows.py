"""State at window entry, completed steps, and distinct event witnesses."""

from dataclasses import replace
from itertools import permutations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from twinbench_core.link import Frame, GpioOut, I2cRequest, I2cResponse, Notice, Pwm
from twinbench_core.models import OUTPUT, PWM_MS, Display, I2cReply
from twinbench_core.scenario import (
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
LIT = {"kind": "gpio", "pin": 16, "level": "high"}
EDGE = {"kind": "gpio_edge", "pin": 16, "edge": "rising"}
OPEN = {"name": "open", "kind": "twin", "command": "NOW"}
DEVICES = [
    {"name": "led", "kind": "led", "pin": 16},
    {"name": "button", "kind": "button", "pin": 20},
    {"name": "servo", "kind": "sg90", "pin": 18},
    {"name": "climate", "kind": "sht3x", "bus": 1, "address": 68},
]


def spec(condition=LIT, *, kind="eventually", steps=(), **extra):
    return parse_scenario(
        {
            "name": "Window",
            "target": "twin",
            "devices": DEVICES,
            "steps": list(steps),
            "checks": [{"name": "proof", "kind": kind, "condition": condition, **extra}],
        }
    )


def confirmed(t_ns=50 * MS, verdict=Verdict.PASS):
    return (NamedResult("open", CheckResult(verdict, "Certified target watermark", t_ns)),)


def gpio(t_ns, level, pin=16, seq=9):
    return Frame(seq, t_ns, GpioOut(pin, level, OUTPUT, 0))


def wait(name, condition=EDGE):
    return {"name": name, "kind": "wait", "deadline_ms": 100, "condition": condition}


@pytest.mark.parametrize(
    "condition,frames,observations",
    [
        (LIT, (gpio(10 * MS, 1),), ()),
        ({"kind": "pwm", "pin": 18, "duty": 40}, (Frame(4, 10 * MS, Pwm(18, 1024, 40, 50, PWM_MS)),), ()),
        (
            {"kind": "display", "device": "led", "field": "value", "op": "eq", "value": True},
            (),
            (DisplayObservation("led", Display(10 * MS, 16, True)),),
        ),
    ],
)
@pytest.mark.parametrize("kind,expected", [("eventually", Verdict.PASS), ("never", Verdict.FAIL)])
def test_after_sees_state_already_established_before_the_window(condition, frames, observations, kind, expected):
    scenario = spec(condition, kind=kind, steps=(OPEN,), after="open")
    timeline = Timeline(frames, 0, 100 * MS, True)
    result = evaluate_check(scenario.checks[0], timeline, observations, steps=confirmed())
    assert result.verdict == expected and result.t_ns == 50 * MS
    assert evaluate_scenario(scenario, timeline, observations, steps=confirmed()).verdict == expected


def test_after_uses_latest_state_instead_of_any_older_matching_snapshot():
    scenario = spec(steps=(OPEN,), after="open")
    timeline = Timeline((gpio(10 * MS, 1), gpio(40 * MS, 0)), 0, 100 * MS, True)
    assert evaluate_check(scenario.checks[0], timeline, steps=confirmed()).verdict == Verdict.FAIL
    later = replace(timeline, frames=(*timeline.frames, gpio(75 * MS, 1)))
    assert evaluate_check(scenario.checks[0], later, steps=confirmed()).t_ns == 75 * MS


def test_after_injects_state_for_the_trigger_as_well_as_the_condition():
    scenario = spec(
        {"kind": "pwm", "pin": 18, "duty": 40}, kind="within", steps=(OPEN,), after="open", trigger=LIT, within_ms=2
    )
    frames = (gpio(10 * MS, 1), Frame(4, 51 * MS, Pwm(18, 1024, 40, 50, PWM_MS)))
    assert (
        evaluate_check(scenario.checks[0], Timeline(frames, 0, 100 * MS, True), steps=confirmed()).verdict
        == Verdict.PASS
    )
    scenario = spec(
        LIT,
        kind="within",
        steps=(OPEN,),
        after="open",
        trigger={"kind": "notice", "notice": "input_applied", "pin": 20},
        within_ms=0,
    )
    frames = (gpio(10 * MS, 1), Frame(42, 50 * MS, Notice(1, 20, 0, 0)))
    result = evaluate_check(scenario.checks[0], Timeline(frames, 0, 100 * MS, True), steps=confirmed())
    assert result.verdict == Verdict.PASS and result.t_ns == 50 * MS


@pytest.mark.parametrize("at_entry,expected", [(True, Verdict.PASS), (False, Verdict.FAIL)])
def test_edge_at_after_boundary_keeps_its_pre_window_level(at_entry, expected):
    scenario = spec(EDGE, steps=(OPEN,), after="open")
    edge_ns = 50 * MS if at_entry else 49 * MS
    frames = (gpio(10 * MS, 0, seq=700), gpio(edge_ns, 1, seq=2))
    result = evaluate_check(scenario.checks[0], Timeline(frames, 0, 100 * MS, True), steps=confirmed())
    assert result.verdict == expected
    if at_entry:
        assert result.t_ns == edge_ns


@pytest.mark.parametrize(
    "condition,frame",
    [
        ({"kind": "notice", "notice": "input_applied", "pin": 20}, Frame(42, 50 * MS, Notice(1, 20, 0, 0))),
        ({"kind": "i2c", "bus": 1, "address": 68}, Frame(42, 50 * MS, I2cRequest(1, 68, 1, 1, b""))),
    ],
)
def test_after_events_include_the_boundary_but_exclude_older_events(condition, frame):
    scenario = spec(condition, steps=(OPEN,), after="open")
    assert (
        evaluate_check(scenario.checks[0], Timeline((frame,), 0, 100 * MS, True), steps=confirmed()).verdict
        == Verdict.PASS
    )
    assert (
        evaluate_check(
            scenario.checks[0], Timeline((replace(frame, t_ns=49 * MS),), 0, 100 * MS, True), steps=confirmed()
        ).verdict
        == Verdict.FAIL
    )


@pytest.mark.parametrize(
    "trigger,condition",
    [
        (EDGE, {**EDGE, "edge": "either"}),
        ({**EDGE, "edge": "falling"}, {**EDGE, "edge": "either"}),
        ({**LIT, "select": "output"}, LIT),
        (
            {"kind": "notice", "notice": "input_applied", "pin": 20, "level": "low"},
            {"kind": "notice", "notice": "input_applied", "pin": 20},
        ),
        ({"kind": "pwm", "pin": 18, "duty": 40}, {"kind": "pwm", "pin": 18}),
    ],
)
def test_within_rejects_trigger_that_implies_its_condition(trigger, condition):
    with pytest.raises(ValueError, match=r"checks\[0\]\.trigger:.*max_gap"):
        spec(condition, kind="within", trigger=trigger, within_ms=10)


@pytest.mark.parametrize(
    "trigger,condition",
    [
        (EDGE, {**EDGE, "edge": "falling"}),
        ({**EDGE, "edge": "either"}, EDGE),
        (EDGE, {**EDGE, "pin": 20}),
        (LIT, {**LIT, "select": "output"}),
        (
            {"kind": "notice", "notice": "input_applied", "pin": 20},
            {"kind": "notice", "notice": "input_applied", "pin": 20, "level": "low"},
        ),
        (
            {"kind": "display", "device": "led", "field": "value", "op": "eq", "value": True},
            {"kind": "display", "device": "button", "field": "value", "op": "eq", "value": True},
        ),
    ],
)
def test_within_allows_non_implying_or_different_resource_conditions(trigger, condition):
    assert spec(condition, kind="within", trigger=trigger, within_ms=10).checks[0].kind == "within"


@pytest.mark.parametrize(
    "prefix",
    [
        (),
        confirmed(10 * MS),
        (*confirmed(10 * MS), NamedResult("watch", CheckResult(Verdict.INCONCLUSIVE, "Not covered", 20 * MS))),
    ],
)
def test_incomplete_steps_make_absence_inconclusive_even_on_complete_timeline(prefix):
    scenario = spec(steps=(OPEN, {"name": "watch", "kind": "observe", "duration_ms": 100}))
    result = evaluate_scenario(scenario, Timeline((), 0, 100 * MS, True), steps=prefix)
    assert result.verdict == Verdict.INCONCLUSIVE
    assert result.checks[0].result.verdict == Verdict.INCONCLUSIVE


def test_all_steps_confirmed_keep_complete_absence_as_fail():
    scenario = spec(steps=(OPEN,))
    result = evaluate_scenario(scenario, Timeline((), 0, 100 * MS, True), steps=confirmed())
    assert result.verdict == Verdict.FAIL


def test_unfinished_steps_preserve_proven_never_and_within_violations():
    scenario = spec(kind="never", steps=(OPEN,))
    assert evaluate_scenario(scenario, Timeline((gpio(10 * MS, 1),), 0, 100 * MS, True)).verdict == Verdict.FAIL
    scenario = spec(
        kind="within", steps=(OPEN,), trigger={"kind": "notice", "notice": "input_applied", "pin": 20}, within_ms=10
    )
    result = evaluate_scenario(scenario, Timeline((Frame(5, 10 * MS, Notice(1, 20, 0, 0)),), 0, 100 * MS, True))
    assert result.verdict == Verdict.FAIL and result.t_ns == 20 * MS


def test_two_edge_waits_require_two_distinct_edges_across_calls():
    scenario = spec(steps=(wait("first"), wait("second", {**EDGE, "edge": "either"})))
    first_frames = (gpio(0, 0, seq=700), gpio(10 * MS, 1, seq=2))
    timeline = Timeline(first_frames, 0, 10 * MS)
    waiting = advance(scenario, RunState(), timeline)
    assert waiting.state.index == 1 and waiting.step.name == "second"
    assert len(waiting.state.consumed_events) == 1
    assert advance(scenario, waiting.state, timeline) == waiting
    # A repeat of the stable level is not a second edge.
    same_level = replace(timeline, frames=(*first_frames, gpio(15 * MS, 1, seq=3)), end_ns=15 * MS)
    assert advance(scenario, waiting.state, same_level).state.index == 1
    second = replace(timeline, frames=(*first_frames, gpio(20 * MS, 0, seq=4)), end_ns=20 * MS)
    done = advance(scenario, waiting.state, second)
    assert done.step is None and done.state.index == 2
    assert [r.result.t_ns for r in done.state.results] == [10 * MS, 20 * MS]


def test_action_acknowledgment_preserves_consumed_events():
    scenario = spec(steps=(wait("first"), OPEN, wait("second")))
    timeline = Timeline((gpio(0, 0), gpio(10 * MS, 1)), 0, 10 * MS)
    action = advance(scenario, RunState(), timeline)
    assert action.step.name == "open"
    state = acknowledge(scenario, action, 10 * MS)
    assert state.consumed_events == action.state.consumed_events
    waiting = advance(scenario, state, timeline)
    assert isinstance(waiting.step, WaitStep) and waiting.state.index == 2


@pytest.mark.parametrize(
    "condition,frames",
    [
        ({"kind": "notice", "notice": "input_applied"}, (Frame(42, 10 * MS, Notice(1, 20, 0, 0)),)),
        ({"kind": "i2c", "bus": 1, "address": 68}, (Frame(42, 10 * MS, I2cRequest(1, 68, 1, 1, b"")),)),
        (
            {"kind": "i2c", "bus": 1, "address": 68, "status": "timeout"},
            (Frame(42, 0, I2cRequest(1, 68, 1, 1, b"")), Frame(99, 10 * MS, Notice(2, 255, 0, 42))),
        ),
    ],
)
def test_single_notice_or_i2c_event_cannot_close_two_waits(condition, frames):
    scenario = spec(steps=(wait("first", condition), wait("second", condition)))
    decision = advance(scenario, RunState(), Timeline(frames, 0, 10 * MS))
    assert decision.state.index == 1 and decision.step.name == "second"


def test_distinct_simultaneous_notices_remain_available_to_separate_waits():
    condition = {"kind": "notice", "notice": "input_applied", "pin": 20}
    scenario = spec(steps=(wait("first", condition), wait("second", condition)))
    frames = (Frame(42, 10 * MS, Notice(1, 20, 0, 7)), Frame(43, 10 * MS, Notice(1, 20, 0, 8)))
    for order in permutations(frames):
        done = advance(scenario, RunState(), Timeline(order, 0, 10 * MS))
        assert done.step is None and done.state.index == 2
        assert [r.result.t_ns for r in done.state.results] == [10 * MS, 10 * MS]
    single = advance(scenario, RunState(), Timeline((frames[0], frames[0]), 0, 10 * MS))
    assert single.state.index == 1


@pytest.mark.parametrize("status", ["ok", "nak", "timeout"])
@pytest.mark.parametrize("kind,expected", [("eventually", Verdict.FAIL), ("never", Verdict.PASS)])
def test_no_request_to_address_is_decidable_for_i2c_status(status, kind, expected):
    scenario = spec({"kind": "i2c", "bus": 1, "address": 68, "status": status}, kind=kind)
    other = Frame(5, 10 * MS, I2cRequest(1, 69, 1, 1, b""))
    for frames in ((), (other,), (Frame(9, 20 * MS, Notice(2, 255, 0, 999)),)):
        result = evaluate_scenario(scenario, Timeline(frames, 0, 100 * MS, True))
        assert result.verdict == expected


@pytest.mark.parametrize("status", ["ok", "nak"])
@pytest.mark.parametrize("kind", ["eventually", "never"])
def test_request_without_host_reply_still_needs_evidence(status, kind):
    scenario = spec({"kind": "i2c", "bus": 1, "address": 68, "status": status}, kind=kind)
    request = Frame(42, 10 * MS, I2cRequest(1, 68, 1, 1, b""))
    assert evaluate_scenario(scenario, Timeline((request,), 0, 100 * MS, True)).verdict == Verdict.INCONCLUSIVE


@pytest.mark.parametrize(
    "condition,payload",
    [
        ({"kind": "pwm", "pin": 18}, GpioOut(18, 1, OUTPUT, 0)),
        ({"kind": "gpio", "pin": 16}, Pwm(16, 1024, 40, 50, PWM_MS)),
    ],
)
def test_minimal_state_condition_distinguishes_payload_type(condition, payload):
    scenario = spec(condition)
    result = evaluate_check(scenario.checks[0], Timeline((Frame(5, 10 * MS, payload),), 0, 100 * MS, True))
    assert result.verdict == Verdict.FAIL
    waiting = advance(
        spec(steps=(wait("state", condition),)), RunState(), Timeline((Frame(5, 10 * MS, payload),), 0, 10 * MS)
    )
    assert isinstance(waiting.step, WaitStep) and waiting.state.results == ()


@pytest.mark.parametrize(
    "condition,frames",
    [
        (EDGE, (gpio(5 * MS, 0), gpio(10 * MS, 1, seq=2))),
        ({"kind": "notice", "notice": "input_applied"}, (Frame(42, 10 * MS, Notice(1, 20, 0, 0)),)),
        ({"kind": "i2c", "bus": 1, "address": 68}, (Frame(42, 10 * MS, I2cRequest(1, 68, 1, 1, b"")),)),
    ],
)
def test_event_exactly_at_step_entry_can_close_the_wait(condition, frames):
    scenario = spec(steps=(wait("event", condition),))
    result = advance(scenario, RunState(entered_ns=10 * MS), Timeline(frames, 0, 10 * MS))
    assert result.step is None and result.state.results[0].result.t_ns == 10 * MS


def test_observe_uses_deadline_instead_of_a_later_watermark():
    scenario = spec(
        steps=(
            {"name": "first", "kind": "observe", "duration_ms": 10},
            {"name": "second", "kind": "observe", "duration_ms": 10},
        )
    )
    decision = advance(scenario, RunState(), Timeline((), 5 * MS, 20 * MS))
    assert decision.state.results[0].result.t_ns == 15 * MS
    assert decision.deadline_ns == 25 * MS and decision.step.name == "second"


@pytest.mark.parametrize("stamp", [10 * MS, 50 * MS])
def test_contradictory_state_batch_at_entry_does_not_satisfy_wait(stamp):
    scenario = spec(steps=(wait("state", LIT),))
    frames = (gpio(stamp, 0, seq=5), gpio(stamp, 1, seq=6))
    for order in permutations(frames):
        timeline = Timeline(order, 0, 50 * MS)
        waiting = advance(scenario, RunState(entered_ns=50 * MS), timeline)
        assert isinstance(waiting.step, WaitStep) and waiting.state.results == ()
        resolved = replace(timeline, frames=(*order, gpio(51 * MS, 1, seq=7)), end_ns=51 * MS)
        assert advance(scenario, waiting.state, resolved).state.results[0].result.t_ns == 51 * MS


@given(pin=st.one_of(st.integers(), st.booleans(), st.text(), st.none()))
def test_timeout_notice_never_accepts_a_pin_field(pin):
    with pytest.raises(ValueError, match=r"checks\[0\]\.condition\.pin: unknown key"):
        spec({"kind": "notice", "notice": "i2c_timeout", "pin": pin})


@pytest.mark.parametrize(
    "result",
    [
        CheckResult(Verdict.FAIL, "Failed step", 50 * MS),
        CheckResult(Verdict.INCONCLUSIVE, "Unfinished step", 50 * MS),
        CheckResult(Verdict.PASS, "No timestamp"),
        CheckResult(Verdict.PASS, "Before coverage", 0),
        CheckResult(Verdict.PASS, "After coverage", 101 * MS),
    ],
)
def test_after_needs_a_passing_confirmation_within_coverage(result):
    scenario = spec(steps=(OPEN,), after="open")
    timeline = Timeline((gpio(10 * MS, 1),), 5 * MS, 100 * MS, True)
    actual = evaluate_check(scenario.checks[0], timeline, steps=(NamedResult("open", result),))
    assert actual.verdict == Verdict.INCONCLUSIVE


@pytest.mark.parametrize(
    "responses",
    [
        (I2cResponse(0, b"a"), I2cResponse(1, b"")),
        (I2cResponse(0, b"a"), I2cResponse(0, b"b")),
    ],
)
def test_conflicting_replies_for_one_seq_leave_status_unresolved(responses):
    scenario = spec({"kind": "i2c", "bus": 1, "address": 68, "status": "ok"})
    request = Frame(42, 20 * MS, I2cRequest(1, 68, 1, 1, b""))
    replies = tuple(I2cReply(30 * MS + i, 42, response) for i, response in enumerate(responses))
    for order in permutations(replies):
        assert (
            evaluate_check(scenario.checks[0], Timeline((request,), 0, 100 * MS, True), order).verdict
            == Verdict.INCONCLUSIVE
        )


@pytest.mark.parametrize("notice_ms,expected", [(10, Verdict.INCONCLUSIVE), (20, Verdict.PASS), (30, Verdict.PASS)])
def test_timeout_notice_must_not_precede_its_request(notice_ms, expected):
    scenario = spec({"kind": "i2c", "bus": 1, "address": 68, "status": "timeout"})
    request = Frame(42, 20 * MS, I2cRequest(1, 68, 1, 1, b""))
    notice = Frame(5, notice_ms * MS, Notice(2, 255, 0, 42))
    result = evaluate_check(scenario.checks[0], Timeline((notice, request), 0, 100 * MS, True))
    assert result.verdict == expected
    if expected == Verdict.PASS:
        assert result.t_ns == notice_ms * MS


@pytest.mark.parametrize(
    "status,data,expected",
    [
        ("ok", b"", Verdict.INCONCLUSIVE),
        ("ok", b"a", Verdict.PASS),
        ("ok", b"ab", Verdict.INCONCLUSIVE),
        ("nak", b"", Verdict.PASS),
        ("nak", b"a", Verdict.INCONCLUSIVE),
    ],
)
def test_i2c_reply_data_length_agrees_with_request_and_status(status, data, expected):
    scenario = spec({"kind": "i2c", "bus": 1, "address": 68, "status": status})
    request = Frame(42, 20 * MS, I2cRequest(1, 68, 1, 1, b""))
    reply = I2cReply(30 * MS, 42, I2cResponse(0 if status == "ok" else 1, data))
    result = evaluate_check(scenario.checks[0], Timeline((request,), 0, 100 * MS, True), (reply,))
    assert result.verdict == expected


@pytest.mark.parametrize(
    "char", ["\x0b", "\x0c", "\x85", "\u2028", "\x1b", "\ud800", "\t", "\n", "\r", "\x00", "\x7f", "é"]
)
def test_twin_command_rejects_controls_non_ascii_and_surrogates(char):
    with pytest.raises(ValueError, match=r"steps\[0\]\.command:.*printable ASCII"):
        spec(steps=({**OPEN, "command": "NOW" + char},))


@given(code=st.one_of(st.integers(0, 31), st.integers(127, 0x10FFFF)))
def test_every_non_printable_ascii_character_is_rejected(code):
    with pytest.raises(ValueError, match=r"steps\[0\]\.command"):
        spec(steps=({**OPEN, "command": "NOW " + chr(code)},))


def test_printable_ascii_and_spaces_are_preserved_in_twin_command():
    command = "WRITE 16 1 " + "".join(chr(code) for code in range(32, 127))
    assert spec(steps=({**OPEN, "command": command},)).steps[0].command == command


@pytest.mark.parametrize(
    "step",
    [
        {"name": "set", "kind": "set", "device": "led", "field": "temperature_c", "value": 30},
        {
            "name": "fault",
            "kind": "model_fault",
            "device": "led",
            "field": "temperature_c",
            "fault": "noise",
            "amplitude": 1,
        },
    ],
)
def test_device_without_sensor_fields_has_a_specific_error(step):
    with pytest.raises(ValueError, match=r"steps\[0\]\.field: device has no supported sensor fields"):
        spec(steps=(step,))


@given(offset=st.integers(0, 10**12), complete=st.booleans())
def test_unfinished_action_never_proves_absence_with_arbitrary_target_origin(offset, complete):
    scenario = spec(steps=(OPEN,))
    result = evaluate_scenario(scenario, Timeline((), offset, offset + 100, complete))
    assert result.verdict == Verdict.INCONCLUSIVE
    assert result.checks[0].result.verdict == Verdict.INCONCLUSIVE
