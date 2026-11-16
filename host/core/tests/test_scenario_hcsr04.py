"""HC-SR04 schema and target-time assertions using LINK.md echo frame sequences.

The traces are constructed contract examples, not live runs. NOTICE may precede
an action's confirmation, as scenario.py documents.
"""

import re
from copy import deepcopy

import pytest

from twinbench_core.link import GPIO_COUNT, PWM_RANGE, Frame, GpioOut, Hello, Notice
from twinbench_core.models import Hcsr04, Hcsr04Display, Hcsr04State, SetDistance, Tick
from twinbench_core.scenario import (
    ActionStep,
    DisplayObservation,
    RunState,
    acknowledge,
    advance,
    evaluate_check,
    parse_scenario,
)
from twinbench_core.session import HOST_CAPABILITIES, Session
from twinbench_core.timeline import Timeline, Verdict

MS = 1_000_000
DEVICE = {"name": "range", "kind": "hcsr04", "trigger": 13, "echo": 25, "distance_mm": 1234}
SET = {"name": "Set range", "kind": "set", "device": "range", "field": "distance_mm", "value": 1234}
# Width chosen in target nanoseconds; the output distance uses Ultrasonic.c's formula.
RISE_NS = 2 * MS + 300_000
ECHO_US = 5830
FALL_NS = RISE_NS + ECHO_US * 1000
TRACE = (
    Frame(29, 2 * MS, GpioOut(13, 0, 1, 0)),
    Frame(30, 2 * MS + 10_000, GpioOut(13, 1, 1, 0)),
    Frame(31, 2 * MS + 20_000, GpioOut(13, 0, 1, 0)),
    Frame(32, RISE_NS, Notice(1, 25, 1, 0)),
    Frame(33, FALL_NS, Notice(1, 25, 0, 0)),
)


def reading(field="echo_us", value=ECHO_US, *, op="eq"):
    return {"kind": "display", "device": "range", "field": field, "op": op, "value": value}


def config(*, steps=None, checks=None, devices=None):
    return deepcopy(
        {
            "name": "Target echo evidence",
            "target": "twin",
            "devices": devices or [DEVICE],
            "steps": [] if steps is None else steps,
            "checks": [{"name": "Echo", "kind": "eventually", "condition": reading()}] if checks is None else checks,
        }
    )


def observations(frames=TRACE, host_delay=0):
    # No target process is involved: the codec/session/model boundary is exercised here.
    session, _ = Session().send(Hello(2, GPIO_COUNT, PWM_RANGE, HOST_CAPABILITIES), 0)
    session = session.receive(Frame(0, 0, Hello(1, GPIO_COUNT, PWM_RANGE, 31)), 1)
    for pin in range(GPIO_COUNT):
        session = session.receive(Frame(pin + 1, 0, GpioOut(pin, 0, 0, 0)), 2)
    model = Hcsr04(distance_mm=1234)
    state, effects = model.step(Hcsr04State(), Tick(), 0)
    result = tuple(DisplayObservation("range", effect) for effect in effects if isinstance(effect, Hcsr04Display))
    for index, frame in enumerate(frames):
        session = session.receive(frame, 10 + index * host_delay)
        state, effects = model.step(state, frame, frame.t_ns)
        result += tuple(DisplayObservation("range", effect) for effect in effects if isinstance(effect, Hcsr04Display))
    return result


def test_schema_binding_set_and_all_readings_share_names():
    scenario = parse_scenario(
        config(
            steps=[SET],
            checks=[
                {"name": field, "kind": "eventually", "condition": reading(field, value)}
                for field, value in (("distance_mm", 1234), ("echo_us", ECHO_US), ("measured_mm", 999.845))
            ],
        )
    )
    assert scenario.devices[0].model == Hcsr04(trigger=13, echo=25, distance_mm=1234)
    step = scenario.steps[0]
    assert isinstance(step, ActionStep) and step.field == "distance_mm"
    assert type(step.value) is int and step.value == 1234
    model = scenario.devices[0].model
    state, effects = model.step(Hcsr04State(), SetDistance(step.value), MS)
    assert state.distance_mm == 1234 and effects[0].payload.pin == model.trigger


@pytest.mark.parametrize("value", [20, 4000])
def test_distance_endpoints_are_accepted_without_float_coercion(value):
    scenario = parse_scenario(config(steps=[{**SET, "value": value}], devices=[{**DEVICE, "distance_mm": value}]))
    assert type(scenario.steps[0].value) is int
    assert scenario.devices[0].model.distance_mm == value


@pytest.mark.parametrize(
    "key,value",
    [
        ("trigger", -1),
        ("trigger", True),
        ("trigger", 28),
        ("echo", 28),
        ("echo", 25.0),
        ("echo", 13),
        ("distance_mm", 19),
        ("distance_mm", 4001),
        ("distance_mm", True),
        ("distance_mm", 20.0),
        ("pin", 13),
        ("typo", 1),
    ],
)
def test_device_errors_name_the_field_path(key, value):
    with pytest.raises(ValueError, match=re.escape(f"devices[0].{key}:")):
        parse_scenario(config(devices=[{**DEVICE, key: value}]))


@pytest.mark.parametrize("key", ["trigger", "echo"])
def test_missing_pin_reports_its_path(key):
    device = DEVICE.copy()
    del device[key]
    with pytest.raises(ValueError, match=re.escape(f"devices[0].{key}:")):
        parse_scenario(config(devices=[device]))


@pytest.mark.parametrize("key", ["trigger", "echo"])
def test_each_pin_is_reserved_against_other_devices(key):
    duplicate = {**DEVICE, "name": "second", "trigger": 3, "echo": 4, key: DEVICE[key]}
    with pytest.raises(ValueError, match=re.escape(f"devices[1].{key}: duplicate GPIO binding")):
        parse_scenario(config(devices=[DEVICE, duplicate]))
    with pytest.raises(ValueError, match=re.escape("devices[1].pin: duplicate GPIO binding")):
        parse_scenario(config(devices=[DEVICE, {"name": "led", "kind": "led", "pin": DEVICE[key]}]))
    with pytest.raises(ValueError, match=re.escape(f"devices[1].{key}: duplicate GPIO binding")):
        parse_scenario(config(devices=[{"name": "led", "kind": "led", "pin": DEVICE[key]}, DEVICE]))


@pytest.mark.parametrize("value", [19, 4001, -1, True, 20.0, "1234", float("inf"), float("nan")])
def test_set_rejects_invalid_distance_at_the_value_path(value):
    with pytest.raises(ValueError, match=re.escape("steps[0].value:")):
        parse_scenario(config(steps=[{**SET, "value": value}]))


@pytest.mark.parametrize("field", ["echo_us", "measured_mm", "distance_cm", "temperature_c"])
def test_set_accepts_only_the_distance_field(field):
    with pytest.raises(ValueError, match=re.escape("steps[0].field:")):
        parse_scenario(config(steps=[{**SET, "field": field}]))


@pytest.mark.parametrize(
    "field,value,path",
    [
        ("distance_cm", 1, "field"),
        ("echo_us", True, "value"),
        ("echo_us", float("nan"), "value"),
        ("measured_mm", "100", "value"),
    ],
)
def test_bad_reading_errors_name_the_field(field, value, path):
    with pytest.raises(ValueError, match=re.escape(f"checks[0].condition.{path}:")):
        parse_scenario(config(checks=[{"name": "bad", "kind": "eventually", "condition": reading(field, value)}]))


@pytest.mark.parametrize(
    "fault", ["clear", "noise", "drift", "stuck", "nak", "silence", "stretch", "disconnect", "bounce"]
)
def test_all_model_fault_commands_are_explicitly_unsupported(fault):
    step = {"name": "Fault", "kind": "model_fault", "device": "range", "fault": fault}
    with pytest.raises(
        ValueError, match=re.escape("steps[0].device: HC-SR04 model faults are not modeled in this version")
    ):
        parse_scenario(config(steps=[step]))


@pytest.mark.parametrize(
    "field,value",
    [
        ("distance_mm", 1234),
        ("echo_us", ECHO_US),
        ("measured_mm", ECHO_US * 0.0343 * 10 / 2),
    ],
)
def test_eventually_and_never_readings_use_target_witnesses(field, value):
    scenario = parse_scenario(
        config(
            checks=[
                {"name": kind, "kind": kind, "condition": reading(field, value)} for kind in ("eventually", "never")
            ]
        )
    )
    # Arrival gaps differ by seconds; both model displays and check witnesses stay identical.
    evidence = observations()
    assert evidence == observations(host_delay=3_000_000_000)
    timeline = Timeline(tuple(reversed(TRACE)), 0, 20 * MS, True)
    witness = 0 if field == "distance_mm" else FALL_NS
    for check, verdict in zip(scenario.checks, (Verdict.PASS, Verdict.FAIL), strict=True):
        result = evaluate_check(check, timeline, tuple(reversed(evidence)))
        assert result.verdict == verdict and result.t_ns == witness


@pytest.mark.parametrize("within_ms,verdict", [(6, Verdict.FAIL), (7, Verdict.PASS)])
def test_within_is_bounded_by_trigger_and_echo_target_marks(within_ms, verdict):
    scenario = parse_scenario(
        config(
            checks=[
                {
                    "name": "Echo latency",
                    "kind": "within",
                    "within_ms": within_ms,
                    "trigger": {"kind": "gpio_edge", "pin": 13, "edge": "falling"},
                    "condition": reading(),
                }
            ]
        )
    )
    result = evaluate_check(
        scenario.checks[0], Timeline(TRACE, 0, 20 * MS, True), observations(host_delay=5_000_000_000)
    )
    assert result.verdict == verdict
    assert result.t_ns == 2 * MS + 20_000 + (6 * MS if verdict == Verdict.FAIL else 0)


def test_incomplete_echo_cannot_satisfy_any_numeric_measurement_condition():
    evidence = observations(TRACE[:-1])
    assert len(evidence) == 1 and evidence[0].display.echo_us is None
    for field in ("echo_us", "measured_mm"):
        scenario = parse_scenario(
            config(
                checks=[
                    {
                        "name": "No invented zero",
                        "kind": "eventually",
                        "condition": reading(field, 0, op="ge"),
                    }
                ]
            )
        )
        result = evaluate_check(scenario.checks[0], Timeline(TRACE[:-1], 0, 20 * MS, True), evidence)
        assert result.verdict == Verdict.FAIL


def test_never_passes_on_covered_absence_and_live_within_is_inconclusive():
    scenario = parse_scenario(
        config(
            checks=[
                {"name": "No oversized echo", "kind": "never", "condition": reading(value=ECHO_US, op="gt")},
                {
                    "name": "Live echo",
                    "kind": "within",
                    "within_ms": 7,
                    "trigger": {"kind": "gpio_edge", "pin": 13, "edge": "falling"},
                    "condition": reading(),
                },
            ]
        )
    )
    evidence = observations()
    assert evaluate_check(scenario.checks[0], Timeline(TRACE, 0, 20 * MS, True), evidence).verdict == Verdict.PASS
    assert evaluate_check(scenario.checks[1], Timeline(TRACE, 0, 20 * MS), evidence).verdict == Verdict.INCONCLUSIVE
    assert (
        evaluate_check(scenario.checks[0], Timeline(TRACE, 0, 20 * MS, True, "disconnect"), evidence).verdict
        == Verdict.INCONCLUSIVE
    )


def test_echo_before_set_confirmation_remains_in_after_window_and_event_wait():
    check = {"name": "Echo after set", "kind": "eventually", "after": SET["name"], "condition": reading()}
    scenario = parse_scenario(
        config(
            steps=[
                SET,
                {
                    "name": "Echo applied",
                    "kind": "wait",
                    "deadline_ms": 1,
                    "condition": {"kind": "notice", "notice": "input_applied", "pin": 25, "level": "low"},
                },
                {"name": "Echo reading", "kind": "wait", "deadline_ms": 1, "condition": reading()},
            ],
            checks=[check],
        )
    )
    decision = advance(scenario, RunState(), Timeline((), 0, MS))
    assert decision.start_ns == MS and decision.step == scenario.steps[0]
    state = acknowledge(scenario, decision, 10 * MS)
    evidence = observations()
    timeline = Timeline(TRACE, 0, 10 * MS, True)
    done = advance(scenario, state, timeline, evidence)
    assert done.state.index == 3
    assert done.state.results[1].result.t_ns == FALL_NS  # Event inside dispatch/confirmation.
    assert done.state.results[2].result.t_ns == 10 * MS  # State wait enters at confirmation.
    result = evaluate_check(scenario.checks[0], timeline, evidence, steps=done.state.results)
    assert result.verdict == Verdict.PASS and result.t_ns == FALL_NS
