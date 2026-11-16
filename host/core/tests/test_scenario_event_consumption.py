"""Event identity is shared by every condition derived from one frame."""

from dataclasses import replace

import pytest

from twinbench_core.link import Frame, GpioOut, I2cRequest, I2cResponse, Notice
from twinbench_core.models import INPUT_APPLIED, Display, I2cReply
from twinbench_core.scenario import DisplayObservation, RunState, WaitStep, advance, parse_scenario
from twinbench_core.timeline import Timeline, Verdict

NOTICE = {"kind": "notice", "notice": "input_applied", "pin": 20, "level": "high"}
EDGE = {"kind": "gpio_edge", "source": "applied", "pin": 20, "edge": "rising"}

# Captured from the POSIX twin on 2026-11-15 with button_scenario(2) in
# host/sim/tests/test_scenario_event_consumption.py. seq and t_ns are unchanged.
TWIN_FRAMES = (
    Frame(30, 1513828538429000, Notice(INPUT_APPLIED, 20, 1, 0)),
    Frame(31, 1513828539494000, Notice(INPUT_APPLIED, 20, 0, 11)),
    Frame(32, 1513828540322000, Notice(INPUT_APPLIED, 20, 1, 17)),
    Frame(33, 1513828541149000, Notice(INPUT_APPLIED, 20, 0, 23)),
    Frame(34, 1513828542015000, Notice(INPUT_APPLIED, 20, 1, 29)),
)
TWIN_START = 1513828537038000
TWIN_PRESS_START = 1513828539085999
TWIN_FIRST_CONFIRMATION = 1513828540530999
TWIN_SECOND_CONFIRMATION = 1513828542245999


def spec(*conditions):
    return parse_scenario(
        {
            "name": "Event consumption",
            "target": "twin",
            "devices": [
                {"name": "button", "kind": "button", "pin": 20},
                {"name": "led", "kind": "led", "pin": 16},
                {"name": "climate", "kind": "sht3x", "bus": 1, "address": 68},
            ],
            "steps": [
                {"name": f"Wait {i}", "kind": "wait", "deadline_ms": 100, "condition": condition}
                for i, condition in enumerate(conditions)
            ],
            "checks": [{"name": "Applied", "kind": "eventually", "condition": NOTICE}],
        }
    )


@pytest.mark.parametrize("reverse", [False, True], ids=["notice-edge", "edge-notice"])
def test_notice_and_derived_edge_consume_one_live_frame_across_calls(reverse):
    scenario = spec(*((EDGE, NOTICE) if reverse else (NOTICE, EDGE)))
    state = RunState(entered_ns=TWIN_FIRST_CONFIRMATION, event_start_ns=TWIN_PRESS_START)
    timeline = Timeline(TWIN_FRAMES[:3], TWIN_START, TWIN_FIRST_CONFIRMATION)
    waiting = advance(scenario, state, timeline)
    assert waiting.state.index == 1 and isinstance(waiting.step, WaitStep)
    assert waiting.state.results[0].result.t_ns == TWIN_FRAMES[2].t_ns
    assert advance(scenario, waiting.state, timeline) == waiting
    assert waiting.state.consumed_events == frozenset({TWIN_FRAMES[2]})

    done = advance(scenario, waiting.state, Timeline(TWIN_FRAMES, TWIN_START, TWIN_SECOND_CONFIRMATION))
    assert done.step is None and done.state.index == 2
    assert [item.result.t_ns for item in done.state.results] == [TWIN_FRAMES[2].t_ns, TWIN_FRAMES[4].t_ns]
    assert done.state.consumed_events == frozenset({TWIN_FRAMES[2], TWIN_FRAMES[4]})


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("difference", ["seq", "pin"])
def test_distinct_simultaneous_notices_close_mixed_waits(reverse, difference):
    second_pin = 21 if difference == "pin" else 20
    second = {**EDGE, "pin": second_pin}
    scenario = spec(*((second, NOTICE) if reverse else (NOTICE, second)))
    first = Frame(42, 10, Notice(INPUT_APPLIED, 20, 1, 7))
    other = replace(first, seq=43) if difference == "seq" else replace(first, payload=Notice(INPUT_APPLIED, 21, 1, 7))
    frames = (
        Frame(40, 0, Notice(INPUT_APPLIED, 20, 0, 0)),
        Frame(41, 0, Notice(INPUT_APPLIED, 21, 0, 0)),
        first,
        other,
    )
    for order in (frames, tuple(reversed(frames))):
        done = advance(scenario, RunState(), Timeline(order, 0, 10))
        assert done.step is None and done.state.index == 2
        assert [item.result.t_ns for item in done.state.results] == [10, 10]
        assert done.state.consumed_events == frozenset({first, other})


@pytest.mark.parametrize("source", ["out", "applied"])
def test_edge_variants_share_frame_identity_and_keep_same_time_frames_distinct(source):
    edge = {"kind": "gpio_edge", "source": source, "pin": 20, "edge": "rising"}
    scenario = spec(edge, {**edge, "edge": "either"})

    def frame(seq, t_ns, level):
        payload = GpioOut(20, level, 1, 0) if source == "out" else Notice(INPUT_APPLIED, 20, level, 0)
        return Frame(seq, t_ns, payload)

    initial, rising = frame(1, 0, 0), frame(2, 10, 1)
    waiting = advance(scenario, RunState(), Timeline((initial, rising), 0, 10))
    assert waiting.state.index == 1 and isinstance(waiting.step, WaitStep)
    # A separate frame in the same target batch remains separate evidence.
    simultaneous = replace(rising, seq=3)
    done = advance(scenario, RunState(), Timeline((initial, rising, simultaneous), 0, 10))
    assert done.step is None and done.state.consumed_events == frozenset({rising, simultaneous})
    # Repeating the very same frame is not a new event.
    duplicate = advance(scenario, waiting.state, Timeline((initial, rising, rising), 0, 10))
    assert duplicate.state.index == 1
    # A stable level in a later batch is not another edge either.
    stable = advance(scenario, waiting.state, Timeline((initial, rising, frame(3, 11, 1)), 0, 11))
    assert stable.state.index == 1


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("status", ["ok", "nak"])
def test_i2c_request_and_reply_condition_share_the_request_frame(reverse, status):
    request_condition = {"kind": "i2c", "bus": 1, "address": 68}
    reply_condition = {**request_condition, "status": status}
    scenario = spec(*((reply_condition, request_condition) if reverse else (request_condition, reply_condition)))
    request = Frame(42, 10, I2cRequest(1, 68, 1, 0, b"x"))
    reply = I2cReply(999, request.seq, I2cResponse(0 if status == "ok" else 1, b""))
    waiting = advance(scenario, RunState(), Timeline((request,), 0, 10), (reply,))
    assert waiting.state.index == 1 and isinstance(waiting.step, WaitStep)
    assert waiting.state.consumed_events == frozenset({request})
    other = replace(request, seq=43)
    done = advance(scenario, RunState(), Timeline((request, other), 0, 10), (reply, replace(reply, seq=43)))
    assert done.step is None and done.state.consumed_events == frozenset({request, other})


@pytest.mark.parametrize("reverse", [False, True])
def test_i2c_timeout_and_notice_condition_share_the_timeout_frame(reverse):
    timeout_condition = {"kind": "i2c", "bus": 1, "address": 68, "status": "timeout"}
    notice_condition = {"kind": "notice", "notice": "i2c_timeout"}
    scenario = spec(*((notice_condition, timeout_condition) if reverse else (timeout_condition, notice_condition)))
    request = Frame(42, 0, I2cRequest(1, 68, 1, 1, b""))
    timeout = Frame(99, 10, Notice(2, 255, 0, 42))
    waiting = advance(scenario, RunState(), Timeline((request, timeout), 0, 10))
    assert waiting.state.index == 1 and isinstance(waiting.step, WaitStep)
    assert waiting.state.consumed_events == frozenset({timeout})
    other_request = replace(request, seq=43)
    other_timeout = replace(timeout, seq=100, payload=Notice(2, 255, 0, 43))
    done = advance(scenario, RunState(), Timeline((request, other_request, timeout, other_timeout), 0, 10))
    assert done.step is None and done.state.consumed_events == frozenset({timeout, other_timeout})


def test_device_readings_remain_reusable_state_witnesses():
    condition = {"kind": "display", "device": "led", "field": "value", "op": "eq", "value": True}
    scenario = spec(condition, {**condition, "op": "ne", "value": False})
    reading = DisplayObservation("led", Display(0, 16, True))
    done = advance(scenario, RunState(), Timeline((), 0, 10), (reading,))
    assert done.step is None and all(item.result.verdict == Verdict.PASS for item in done.state.results)
    assert not done.state.consumed_events
