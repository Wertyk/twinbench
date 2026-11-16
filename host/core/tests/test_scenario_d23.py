"""Step-mark examples and regression oracles, using target timestamps unrelated to seq."""

import re
import tomllib
from dataclasses import replace
from itertools import permutations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from twinbench_core.faults import (
    ClearBounce,
    ClearI2cFault,
    ClearSensorFault,
    SetBounce,
    SetI2cFault,
    SetSensorFault,
)
from twinbench_core.link import (
    HEADER_SIZE,
    PWM_RANGE,
    Fault,
    Frame,
    GpioOut,
    I2cRequest,
    I2cResponse,
    Notice,
    Pwm,
    decode,
    encode,
)
from twinbench_core.models import (
    INPUT_APPLIED,
    OUTPUT,
    PWM_BALANCED,
    PWM_MS,
    Display,
    I2cDisplay,
    I2cReply,
    Sg90Display,
    Sht3xDisplay,
    Sht3xState,
)
from twinbench_core.scenario import (
    DisplayObservation,
    NamedResult,
    ObserveStep,
    RunState,
    TwinStep,
    WaitStep,
    acknowledge,
    advance,
    evaluate_check,
    evaluate_scenario,
    parse_scenario,
)
from twinbench_core.timeline import CheckResult, Timeline, Verdict, max_gap

MS = 1_000_000
DEVICES = [
    {"name": "led", "kind": "led", "pin": 16},
    {"name": "button", "kind": "button", "pin": 20},
    {"name": "servo", "kind": "sg90", "pin": 18},
    {"name": "climate", "kind": "sht3x", "bus": 1, "address": 0x44},
    {"name": "lcd", "kind": "lcd1602", "bus": 1, "address": 0x27},
]
LIT = {"kind": "gpio", "pin": 16, "level": "high", "select": "output"}
EDGE = {"kind": "gpio_edge", "pin": 16, "edge": "either", "source": "out"}


def spec(condition=LIT, *, kind="eventually", steps=(), **extra):
    return parse_scenario(
        {
            "name": "Proof",
            "target": "twin",
            "devices": DEVICES,
            "steps": list(steps),
            "checks": [{"name": "check", "kind": kind, "condition": condition, **extra}],
        }
    )


def gpio(t_ms, level, *, pin=16, seq=900):
    return Frame(seq, t_ms * MS, GpioOut(pin, level, OUTPUT, 0))


def confirmations(scenario, times):
    return tuple(
        NamedResult(step.name, CheckResult(Verdict.PASS, "Confirmed target watermark", t * MS))
        for step, t in zip(scenario.steps, times, strict=True)
    )


LED_BUTTON = """
name = "A stuck LED must fail the button test"
target = "qemu"
[program]
sample = "led-button"
args = []
i2c = false
[[devices]]
name = "led"
kind = "led"
pin = 16
[[devices]]
name = "button"
kind = "button"
pin = 20
[[steps]]
name = "Sample ready"
kind = "wait"
deadline_ms = 1000
condition = {kind="gpio", pin=16, select="output"}
[[steps]]
name = "Break LED line"
kind = "target_fault"
scope = "gpio"
pin = 16
fault = "stuck_low"
[[steps]]
name = "Press button"
kind = "press"
device = "button"
[[steps]]
name = "Observe reaction"
kind = "observe"
duration_ms = 100
[[checks]]
name = "LED lights after press"
kind = "eventually"
after = "Press button"
condition = {kind="gpio", pin=16, select="output", level="high"}
"""


def test_m3_led_button_target_stuck_line_fails_without_expiring_wait():
    scenario = parse_scenario(tomllib.loads(LED_BUTTON))
    assert scenario.program.sample == "led-button"
    assert scenario.steps[1].payload == Fault(1, 16, 0, 1)
    timeline = Timeline((gpio(0, 0), gpio(30, 0), gpio(120, 0)), 0, 120 * MS, True)
    steps = confirmations(scenario, (0, 10, 20, 120))
    result = evaluate_scenario(scenario, timeline, steps=steps)
    assert result.verdict == Verdict.FAIL and result.t_ns == 120 * MS
    assert all(step.result.verdict == Verdict.PASS for step in result.steps)


SHT3X = """
name = "SHT3x follows configured climate"
target = "qemu"
[program]
sample = "temp-humidity-sht3x"
args = []
i2c = true
[[devices]]
name = "climate"
kind = "sht3x"
bus = 1
address = 0x44
[[steps]]
name = "Set temperature"
kind = "set"
device = "climate"
field = "temperature_c"
value = 30.0
[[steps]]
name = "Observe measurement"
kind = "observe"
duration_ms = 100
[[checks]]
name = "Quantized reading follows 30 C"
kind = "eventually"
after = "Set temperature"
condition = {kind="display", device="climate", field="temperature_c", op="between", min=29.99, max=30.01}
"""


def test_m3_sht3x_set_and_real_quantized_reading_in_range():
    scenario = parse_scenario(tomllib.loads(SHT3X))
    model = replace(scenario.devices[0].model, temperature_c=scenario.steps[0].value)
    request = Frame(42, 20 * MS, I2cRequest(1, 0x44, 1, 6, b"\x2c\x06"))
    _, effects = model.step(Sht3xState(), request, request.t_ns)
    display = next(effect for effect in effects if isinstance(effect, I2cDisplay))
    assert display.temperature_c != 30.0
    result = evaluate_scenario(
        scenario,
        Timeline((request,), 0, 110 * MS, True),
        (DisplayObservation("climate", display),),
        steps=confirmations(scenario, (10, 110)),
    )
    assert result.verdict == Verdict.PASS and result.checks[0].result.t_ns == 20 * MS


SILENCE = """
name = "A silent sensor must not freeze the indicator"
target = "qemu"
[program]
binary = "build/heartbeat-client"
args = ["/dev/i2c1"]
i2c = true
[[devices]]
name = "climate"
kind = "sht3x"
bus = 1
address = 0x44
[[devices]]
name = "indicator"
kind = "led"
pin = 16
[[steps]]
name = "Silence sensor"
kind = "model_fault"
device = "climate"
fault = "silence"
[[steps]]
name = "Observe heartbeat"
kind = "observe"
duration_ms = 4000
[[checks]]
name = "Indicator continues toggling"
kind = "max_gap"
max_gap_ms = 600
after = "Silence sensor"
condition = {kind="gpio_edge", pin=16, edge="either", source="out"}
"""


@pytest.mark.parametrize(
    "times,end_ms,complete,expected,witness",
    [
        ([0, 100, 600, 1100, 3300, 3800], 4000, True, Verdict.FAIL, 1100),
        ([0, 100, 600, 1100, 1600, 2100, 2600, 3100, 3600], 4000, True, Verdict.PASS, 4000),
        ([0, 100, 600, 1100, 1600, 2100, 2600, 3100, 3600], 3850, True, Verdict.PASS, 3850),
        ([0, 100, 600, 1100, 1600, 2100, 2600, 3100, 3600], 4000, False, Verdict.INCONCLUSIVE, 4000),
        ([0, 100, 600, 1100], 4000, True, Verdict.FAIL, 1100),
    ],
)
def test_m3_silence_indicator_max_gap_includes_tail(times, end_ms, complete, expected, witness):
    scenario = parse_scenario(tomllib.loads(SILENCE))
    assert scenario.steps[0].event == SetI2cFault("silence")
    frames = tuple(gpio(t, i % 2, seq=900 - i * 7) for i, t in enumerate(times))
    result = evaluate_scenario(
        scenario, Timeline(frames, 0, end_ms * MS, complete), steps=confirmations(scenario, (0, end_ms))
    )
    assert result.verdict == expected and result.checks[0].result.t_ns == witness * MS


@pytest.mark.parametrize(
    "kind,extra",
    [
        ("gpio", {"pin": 16, "select": "output"}),
        ("pwm", {"pin": 18, "mode": "ms"}),
        ("display", {"device": "led", "field": "value", "op": "eq", "value": True}),
    ],
)
def test_state_wait_uses_last_state_at_entry_after_action(kind, extra):
    scenario = spec(
        steps=[
            {"name": "action", "kind": "press", "device": "button"},
            {"name": "state", "kind": "wait", "deadline_ms": 1, "condition": {"kind": kind, **extra}},
        ]
    )
    frames = (gpio(1, 1), Frame(80, MS, Pwm(18, PWM_RANGE, 40, 50, PWM_MS)))
    observations = (DisplayObservation("led", Display(MS, 16, True)),)
    timeline = Timeline(frames, 0, 10 * MS)
    action = advance(scenario, RunState(), timeline, observations)
    done = advance(scenario, acknowledge(scenario, action, 10 * MS), timeline, observations)
    assert done.step is None and done.state.results[-1].result.t_ns == 10 * MS


def test_state_wait_uses_latest_snapshot_not_an_older_match():
    scenario = spec(steps=[{"name": "state", "kind": "wait", "deadline_ms": 1, "condition": LIT}])
    timeline = Timeline((gpio(1, 1), gpio(2, 0)), 0, 3 * MS)
    decision = advance(scenario, RunState(entered_ns=3 * MS), timeline)
    assert isinstance(decision.step, WaitStep)
    assert decision.state.results == ()


def test_wait_order_and_reconnect_snapshots_do_not_require_new_events():
    steps = [
        {
            "name": "LED output",
            "kind": "wait",
            "condition": {"kind": "gpio", "pin": 16, "select": "output"},
            "deadline_ms": 10,
        },
        {
            "name": "Button pull",
            "kind": "wait",
            "condition": {"kind": "gpio", "pin": 20, "pull": "up"},
            "deadline_ms": 10,
        },
    ]
    scenario = spec(steps=steps)
    for snapshots, start in [
        ((Frame(1, MS, GpioOut(20, 1, 0, 2)), gpio(2, 0)), 0),
        ((Frame(1, 100 * MS, GpioOut(20, 1, 0, 2)), gpio(100, 0)), 100 * MS),
    ]:
        decision = advance(scenario, RunState(), Timeline(snapshots, start, max(f.t_ns for f in snapshots)))
        assert decision.step is None and decision.state.index == 2
        assert decision.state.results[1].result.t_ns == max(f.t_ns for f in snapshots)


@pytest.mark.parametrize(
    "condition",
    [
        {"kind": "notice", "notice": "input_applied", "pin": 20},
        {"kind": "gpio_edge", "pin": 16, "edge": "rising"},
        {"kind": "i2c", "bus": 1, "address": 0x44},
    ],
)
def test_event_wait_ignores_events_before_entry(condition):
    scenario = spec(steps=[{"name": "wait", "kind": "wait", "condition": condition, "deadline_ms": 1}])
    timeline = Timeline(
        (
            gpio(0, 0),
            gpio(1, 1),
            Frame(8, MS, Notice(INPUT_APPLIED, 20, 0, 0)),
            Frame(9, MS, I2cRequest(1, 0x44, 1, 1, b"")),
        ),
        0,
        10 * MS,
    )
    decision = advance(scenario, RunState(entered_ns=10 * MS), timeline)
    assert isinstance(decision.step, WaitStep)


def test_observe_covers_target_duration_and_requires_no_shell_ack():
    scenario = spec(steps=[{"name": "watch", "kind": "observe", "duration_ms": 10}])
    waiting = advance(scenario, RunState(), Timeline((), 5 * MS, 14 * MS))
    assert isinstance(waiting.step, ObserveStep) and waiting.deadline_ns == 15 * MS
    with pytest.raises(ValueError, match="pending action"):
        acknowledge(scenario, waiting, 14 * MS)
    done = advance(scenario, waiting.state, Timeline((), 5 * MS, 15 * MS))
    assert done.step is None and done.state.results[-1].result.t_ns == 15 * MS
    early = advance(scenario, waiting.state, Timeline((), 5 * MS, 14 * MS, True))
    assert early.state.stopped and early.state.results[-1].result.verdict == Verdict.INCONCLUSIVE


def test_after_filters_old_evidence_and_requires_confirmed_step():
    scenario = spec(kind="never", after="action", steps=[{"name": "action", "kind": "press", "device": "button"}])
    timeline = Timeline((gpio(1, 1), gpio(5, 0)), 0, 10 * MS, True)
    assert evaluate_check(scenario.checks[0], timeline).verdict == Verdict.INCONCLUSIVE
    steps = confirmations(scenario, (5,))
    assert evaluate_check(scenario.checks[0], timeline, steps=steps).verdict == Verdict.PASS
    timeline = replace(timeline, frames=(*timeline.frames, gpio(7, 1)))
    assert evaluate_check(scenario.checks[0], timeline, steps=steps).t_ns == 7 * MS


def test_within_equal_predicates_are_rejected_after_canonicalization():
    for condition in (LIT, EDGE, {"kind": "gpio_edge", "pin": 16, "edge": "either"}):
        with pytest.raises(ValueError, match=r"checks\[0\]\.trigger"):
            spec(condition, kind="within", trigger=dict(reversed(list(condition.items()))), within_ms=10)


def test_max_gap_first_event_anchor_explicit_anchor_empty_and_exact_boundary():
    scenario = spec(EDGE, kind="max_gap", max_gap_ms=5)
    timeline = Timeline((gpio(10, 0), gpio(20, 1), gpio(25, 0)), 0, 30 * MS, True)
    assert evaluate_check(scenario.checks[0], timeline).verdict == Verdict.PASS
    assert evaluate_check(scenario.checks[0], replace(timeline, end_ns=30 * MS + 1)).t_ns == 25 * MS
    assert evaluate_check(scenario.checks[0], Timeline((), 0, 30 * MS, True)).verdict == Verdict.INCONCLUSIVE
    explicit = spec(
        EDGE, kind="max_gap", max_gap_ms=5, after="open", steps=[{"name": "open", "kind": "twin", "command": "NOW"}]
    )
    result = evaluate_check(explicit.checks[0], timeline, steps=confirmations(explicit, (0,)))
    assert result.verdict == Verdict.FAIL and result.t_ns == 0
    result = evaluate_check(explicit.checks[0], Timeline((), 0, 4 * MS, True), steps=confirmations(explicit, (0,)))
    assert result.verdict == Verdict.INCONCLUSIVE
    result = evaluate_check(explicit.checks[0], Timeline((), 0, 6 * MS, True), steps=confirmations(explicit, (0,)))
    assert result.verdict == Verdict.FAIL and result.t_ns == 0


@pytest.mark.parametrize("mode,expected", [("ok", 0), ("nak", 1)])
def test_host_reply_uses_request_time_even_when_reply_estimate_is_outside_coverage(mode, expected):
    scenario = spec({"kind": "i2c", "bus": 1, "address": 0x44, "status": mode})
    request = Frame(7, 2 * MS, I2cRequest(1, 0x44, 1, 0, b"x"))
    reply = I2cReply(99_999 * MS, 7, I2cResponse(expected, b""))
    result = evaluate_check(scenario.checks[0], Timeline((request,), 0, 5 * MS, True), (reply,))
    assert result.verdict == Verdict.PASS and result.t_ns == request.t_ns
    assert "Host model reply" in result.reason
    assert (
        evaluate_check(scenario.checks[0], Timeline((request,), 0, 5 * MS, True), (replace(reply, seq=8),)).verdict
        == Verdict.INCONCLUSIVE
    )


def test_timeout_is_correlated_by_related_seq_and_notice_kind():
    scenario = spec({"kind": "i2c", "bus": 1, "address": 0x44, "status": "timeout"})
    request = Frame(42, MS, I2cRequest(1, 0x44, 1, 1, b""))
    timeout = Frame(900, 3 * MS, Notice(2, 255, 0, 42))
    result = evaluate_check(scenario.checks[0], Timeline((request, timeout), 0, 5 * MS, True))
    assert result.verdict == Verdict.PASS and result.t_ns == timeout.t_ns
    for payload, expected in (
        (Notice(2, 255, 0, 41), Verdict.INCONCLUSIVE),
        (Notice(INPUT_APPLIED, 20, 0, 42), Verdict.FAIL),
    ):
        assert (
            evaluate_check(
                scenario.checks[0], Timeline((request, replace(timeout, payload=payload)), 0, 5 * MS, True)
            ).verdict
            == expected
        )


def test_missing_i2c_evidence_cannot_infect_other_checks_or_override_fail():
    data = {
        "name": "Isolation",
        "target": "twin",
        "devices": DEVICES,
        "steps": [],
        "checks": [
            {
                "name": "unknown reply",
                "kind": "eventually",
                "condition": {"kind": "i2c", "bus": 1, "address": 0x44, "status": "ok"},
            },
            {"name": "proven violation", "kind": "never", "condition": LIT},
        ],
    }
    scenario = parse_scenario(data)
    request = Frame(42, 2 * MS, I2cRequest(1, 0x44, 1, 1, b""))
    result = evaluate_scenario(scenario, Timeline((gpio(1, 1), request), 0, 5 * MS, True))
    assert [r.result.verdict for r in result.checks] == [Verdict.INCONCLUSIVE, Verdict.FAIL]
    assert result.verdict == Verdict.FAIL
    assert evaluate_check(scenario.checks[1], Timeline((gpio(1, 1),), 0, 5 * MS, True)).verdict == Verdict.FAIL


def test_empty_programmatic_checks_never_pass():
    scenario = replace(spec(), checks=())
    assert evaluate_scenario(scenario, Timeline((), 0, MS, True)).verdict == Verdict.INCONCLUSIVE


@pytest.mark.parametrize(
    "scope,fault,binding,payload",
    [
        ("gpio", "stuck_low", {"pin": 23}, Fault(1, 23, 0, 1)),
        ("gpio", "stuck_high", {"pin": 23}, Fault(1, 23, 0, 2)),
        ("gpio", "disconnect", {"pin": 23}, Fault(1, 23, 0, 3)),
        ("gpio", "clear", {"pin": 23}, Fault(1, 23, 0, 0)),
        ("i2c", "nak", {"bus": 19, "address": 68}, Fault(2, 19, 68, 4)),
        ("i2c", "disconnect", {"bus": 19, "address": 68}, Fault(2, 19, 68, 3)),
        ("i2c", "clear", {"bus": 19, "address": 68}, Fault(2, 19, 68, 0)),
    ],
)
def test_target_fault_mapping_has_independent_wire_oracle(scope, fault, binding, payload):
    scenario = spec(steps=[{"name": "fault", "kind": "target_fault", "scope": scope, "fault": fault, **binding}])
    actual = scenario.steps[0].payload
    assert actual == payload
    # Fixed LINK v1 payload order: scope, resource, address, kind.
    wire = encode(Frame(7, 123, actual))
    assert wire[HEADER_SIZE:] == bytes((payload.scope, payload.resource, payload.address, payload.kind))
    assert decode(wire).payload == payload


@pytest.mark.parametrize(
    "device,fault,params,event",
    [
        ("climate", "nak", {}, SetI2cFault("nak")),
        ("climate", "silence", {}, SetI2cFault("silence")),
        ("lcd", "disconnect", {}, SetI2cFault("disconnect")),
        ("climate", "stretch", {"delay_ms": 20}, SetI2cFault("stretch", 20 * MS)),
        ("climate", "clear", {}, ClearI2cFault()),
        ("climate", "noise", {"field": "temperature_c", "amplitude": 2}, SetSensorFault("temperature_c", "noise", 2)),
        ("climate", "drift", {"field": "humidity_pct", "rate_per_s": -2}, SetSensorFault("humidity_pct", "drift", -2)),
        ("climate", "stuck", {"field": "temperature_c", "value": 30}, SetSensorFault("temperature_c", "stuck", 30)),
        ("climate", "clear", {"field": "temperature_c"}, ClearSensorFault("temperature_c")),
        ("button", "bounce", {"offsets_ns": [1, 2]}, SetBounce((1, 2))),
        ("button", "clear", {}, ClearBounce()),
    ],
)
def test_model_faults_reuse_wrapper_events_and_clear_layers(device, fault, params, event):
    scenario = spec(steps=[{"name": "fault", "kind": "model_fault", "device": device, "fault": fault, **params}])
    assert scenario.steps[0].event == event


@pytest.mark.parametrize(
    "device,fault,params",
    [
        ("led", "clear", {}),
        ("servo", "clear", {}),
        ("button", "nak", {}),
        ("lcd", "bounce", {"offsets_ns": [1, 2]}),
        ("lcd", "noise", {"field": "temperature_c", "amplitude": 2}),
        ("climate", "bounce", {"offsets_ns": [1, 2]}),
        ("climate", "silent", {}),
        ("climate", "stuck_value", {"field": "temperature_c", "value": 30}),
        ("climate", "stretch", {"delay_ms": 60001}),
        ("climate", "noise", {"field": "temperature_c", "amplitude": 176}),
        ("button", "bounce", {"offsets_ns": []}),
    ],
)
def test_unsupported_model_faults_or_parameters_are_rejected(device, fault, params):
    with pytest.raises(ValueError, match=r"steps\[0\]\."):
        spec(steps=[{"name": "fault", "kind": "model_fault", "device": device, "fault": fault, **params}])


@pytest.mark.parametrize(
    "key,names",
    [
        ("level", ("low", "high")),
        ("select", ("input", "output", "alt0", "alt1", "alt2", "alt3", "alt4", "alt5")),
        ("pull", ("off", "down", "up")),
    ],
)
def test_gpio_names_match_public_model_constants_and_codec_values(key, names):
    for code, name in enumerate(names):
        condition = spec({"kind": "gpio", "pin": 16, key: name}).checks[0].condition
        assert condition.get(key) == code
        payload = GpioOut(
            16, code if key == "level" else 0, code if key == "select" else OUTPUT, code if key == "pull" else 0
        )
        assert decode(encode(Frame(7, 123, payload))).payload == payload
        assert (
            evaluate_check(
                spec({"kind": "gpio", "pin": 16, key: name}).checks[0],
                Timeline((Frame(7, 123, payload),), 0, 124, True),
            ).verdict
            == Verdict.PASS
        )
    assert OUTPUT == 1


@pytest.mark.parametrize("name,mode", [("ms", PWM_MS), ("balanced", PWM_BALANCED)])
def test_pwm_names_and_type_filter(name, mode):
    condition = {"kind": "pwm", "pin": 18, "mode": name, "frequency_hz": 50, "duty": 40}
    check = spec(condition).checks[0]
    payload = Pwm(18, PWM_RANGE, 40, 50, mode)
    assert decode(encode(Frame(9, 123, payload))).payload == payload
    assert evaluate_check(check, Timeline((Frame(8, 123, payload),), 0, 124, True)).verdict == Verdict.PASS
    assert (
        evaluate_check(check, Timeline((Frame(8, 123, GpioOut(18, 1, OUTPUT, 0)),), 0, 124, True)).verdict
        == Verdict.FAIL
    )


@pytest.mark.parametrize(
    "condition",
    [
        {"kind": "gpio", "pin": 16, "level": 1},
        {"kind": "gpio", "pin": 16, "select": 1},
        {"kind": "gpio", "pin": 16, "pull": 2},
        {"kind": "pwm", "pin": 18, "mode": 1},
        {"kind": "pwm", "pin": 18, "range": 1024},
        {"kind": "i2c", "bus": 1, "address": 68, "status": 0},
        {"kind": "i2c", "bus": 1, "address": 68, "stop": 1},
        {"kind": "notice", "notice_kind": 1},
        {"kind": "notice", "notice": "i2c_timeout", "pin": 255},
    ],
)
def test_wire_numbers_and_removed_keys_are_rejected(condition):
    with pytest.raises(ValueError, match=r"checks\[0\]\.condition\."):
        spec(condition)


@given(address=st.integers(128, 255))
def test_every_out_of_range_i2c_address_is_rejected(address):
    for condition in (
        {"kind": "i2c", "bus": 1, "address": address},
        {"kind": "i2c", "bus": 1, "address": address, "status": "ok"},
    ):
        with pytest.raises(ValueError, match=r"condition\.address"):
            spec(condition)
    with pytest.raises(ValueError, match=r"steps\[0\]\.address"):
        spec(
            steps=[
                {"name": "fault", "kind": "target_fault", "scope": "i2c", "bus": 1, "address": address, "fault": "nak"}
            ]
        )


@pytest.mark.parametrize("source,pin", [("out", 16), ("applied", 16), ("out", 20), ("applied", 20)])
def test_edge_filters_both_source_and_pin_with_independent_seq(source, pin):
    check = spec({"kind": "gpio_edge", "pin": pin, "source": source, "edge": "rising"}).checks[0]
    frames = (
        Frame(900, MS, GpioOut(16, 0, OUTPUT, 0)),
        Frame(12, 3 * MS, GpioOut(16, 1, OUTPUT, 0)),
        Frame(88, 2 * MS, Notice(INPUT_APPLIED, 20, 0, 0)),
        Frame(13, 4 * MS, Notice(INPUT_APPLIED, 20, 1, 0)),
    )
    for order in permutations(frames):
        result = evaluate_check(check, Timeline(order, 0, 5 * MS, True))
        expected = 3 if (source, pin) == ("out", 16) else 4 if (source, pin) == ("applied", 20) else None
        assert result.verdict == (Verdict.PASS if expected is not None else Verdict.FAIL)
        if expected is not None:
            assert result.t_ns == expected * MS


@pytest.mark.parametrize(
    "notice,payload,expected",
    [
        ("input_applied", Notice(2, 255, 0, 42), Verdict.FAIL),
        ("i2c_timeout", Notice(INPUT_APPLIED, 20, 0, 42), Verdict.FAIL),
        ("input_applied", Notice(INPUT_APPLIED, 20, 0, 42), Verdict.PASS),
        ("i2c_timeout", Notice(2, 255, 0, 42), Verdict.PASS),
    ],
)
def test_notice_always_checks_its_kind(notice, payload, expected):
    check = spec({"kind": "notice", "notice": notice, "related_seq": 42}).checks[0]
    assert evaluate_check(check, Timeline((Frame(3, MS, payload),), 0, 2 * MS, True)).verdict == expected


@pytest.mark.parametrize(
    "op,values",
    [
        ("eq", (False, True, False)),
        ("ne", (True, False, True)),
        ("lt", (True, False, False)),
        ("le", (True, True, False)),
        ("gt", (False, False, True)),
        ("ge", (False, True, True)),
    ],
)
def test_all_numeric_display_operators_at_both_sides_and_equality(op, values):
    check = spec({"kind": "display", "device": "climate", "field": "temperature_c", "op": op, "value": 30}).checks[0]
    for actual, expected in zip((29.0, 30.0, 31.0), values, strict=True):
        observation = DisplayObservation("climate", Sht3xDisplay(MS, 1, 68, True, actual, 50))
        result = evaluate_check(check, Timeline((), 0, 2 * MS, True), (observation,))
        assert result.verdict == (Verdict.PASS if expected else Verdict.FAIL)


@pytest.mark.parametrize("op", ["eq", "ne"])
def test_tolerance_includes_its_boundary_and_range_is_inclusive(op):
    check = spec(
        {"kind": "display", "device": "servo", "field": "angle_deg", "op": op, "value": 30, "tolerance": 0.25}
    ).checks[0]
    for actual, equal in ((29.75, True), (30.25, True), (29.5, False), (30.5, False)):
        obs = (DisplayObservation("servo", Sg90Display(MS, 18, True, actual, 1500)),)
        expected = equal if op == "eq" else not equal
        assert evaluate_check(check, Timeline((), 0, 2 * MS, True), obs).verdict == (
            Verdict.PASS if expected else Verdict.FAIL
        )
    check = spec(
        {"kind": "display", "device": "climate", "field": "temperature_c", "op": "between", "min": 29.75, "max": 30.25}
    ).checks[0]
    for actual, expected in ((29.75, True), (30.25, True), (29.5, False), (30.5, False)):
        obs = (DisplayObservation("climate", Sht3xDisplay(MS, 1, 68, True, actual, 50)),)
        assert evaluate_check(check, Timeline((), 0, 2 * MS, True), obs).verdict == (
            Verdict.PASS if expected else Verdict.FAIL
        )


@pytest.mark.parametrize(
    "row,path",
    [
        ({"min": 5, "max": 4}, "max"),
        ({"min": 0, "max": float("inf")}, "max"),
        ({"min": False, "max": 1}, "min"),
        ({"min": 0, "max": 1, "value": 0.5}, "value"),
    ],
)
def test_display_range_is_strict(row, path):
    with pytest.raises(ValueError, match=r"condition\." + path):
        spec({"kind": "display", "device": "climate", "field": "temperature_c", "op": "between", **row})


@pytest.mark.parametrize(
    "step,field,bad",
    [
        ({"name": "watch", "kind": "observe", "duration_ms": 10}, "duration_ms", 0),
        ({"name": "command", "kind": "twin", "command": "NOW"}, "command", "NOW\nQUIT"),
    ],
)
@pytest.mark.parametrize("problem", ["unknown", "type", "bounds"])
def test_new_steps_reject_unknown_keys_types_and_out_of_domain(step, field, bad, problem):
    row = dict(step)
    key, value = ("extra", 1) if problem == "unknown" else ("name", 1) if problem == "type" else (field, bad)
    row[key] = value
    with pytest.raises(ValueError, match=re.escape("steps[0]." + key)):
        spec(steps=[row])


@pytest.mark.parametrize(
    "extra,path",
    [
        ({"max_gap_ms": -1}, "max_gap_ms"),
        ({"max_gap_ms": True}, "max_gap_ms"),
        ({"max_gap_ms": 5, "extra": 1}, "extra"),
        ({"max_gap_ms": 5, "after": "unknown"}, "after"),
    ],
)
def test_max_gap_and_after_strict_input(extra, path):
    with pytest.raises(ValueError, match=re.escape("checks[0]." + path)):
        spec(EDGE, kind="max_gap", **extra)


def test_program_and_twin_step_return_only_frozen_decisions():
    scenario = parse_scenario(tomllib.loads(SHT3X))
    assert scenario.program.i2c is True and scenario.program.args == ()
    twin = spec(steps=[{"name": "set output", "kind": "twin", "command": "SELECT 16 1"}])
    decision = advance(twin, RunState(), Timeline((), 0, MS))
    assert isinstance(decision.step, TwinStep) and decision.step.command == "SELECT 16 1"
    assert acknowledge(twin, decision, MS).index == 1


@pytest.mark.parametrize(
    "program,path",
    [
        ({}, "program.i2c"),
        ({"sample": "led-button", "binary": "foo", "i2c": False}, "program"),
        ({"sample": 1, "i2c": False}, "program.sample"),
        ({"sample": "../bad", "i2c": False}, "program.sample"),
        ({"binary": "", "i2c": False}, "program.binary"),
        ({"binary": "bad\0", "i2c": False}, "program.binary"),
        ({"sample": "led-button", "i2c": 0}, "program.i2c"),
        ({"sample": "led-button", "i2c": False, "extra": 1}, "program.extra"),
        ({"sample": "led-button", "i2c": False, "args": "--help"}, "program.args"),
        ({"sample": "led-button", "i2c": False, "args": [1]}, "program.args[0]"),
    ],
)
def test_program_input_is_strict(program, path):
    data = tomllib.loads(LED_BUTTON)
    data["program"] = program
    with pytest.raises(ValueError, match=re.escape(path)):
        parse_scenario(data)


def test_program_target_and_twin_target_are_mutually_exclusive():
    data = tomllib.loads(LED_BUTTON)
    del data["program"]
    with pytest.raises(ValueError, match="program"):
        parse_scenario(data)
    data = tomllib.loads(LED_BUTTON)
    data["target"] = "twin"
    with pytest.raises(ValueError, match="program"):
        parse_scenario(data)
    data = tomllib.loads(LED_BUTTON)
    data["steps"] = [{"name": "command", "kind": "twin", "command": "NOW"}]
    with pytest.raises(ValueError, match=r"steps\[0\]\.kind"):
        parse_scenario(data)


@given(offset=st.integers(0, 10**9), gap=st.integers(0, 1000), tail=st.integers(0, 2000), complete=st.booleans())
def test_max_gap_property_checks_covered_tail_and_completion(offset, gap, tail, complete):
    timeline = Timeline((Frame(99, offset, GpioOut(16, 1, OUTPUT, 0)),), offset, offset + tail, complete)
    result = max_gap(timeline, lambda frame: True, gap)
    expected = Verdict.FAIL if tail > gap else Verdict.PASS if complete else Verdict.INCONCLUSIVE
    assert result.verdict == expected
    if tail > gap:
        assert result.t_ns == offset


def test_absent_timeout_on_covered_request_is_decidable_without_host_completion_time():
    condition = {"kind": "i2c", "bus": 1, "address": 0x44, "status": "timeout"}
    request = Frame(42, MS, I2cRequest(1, 0x44, 1, 1, b""))
    timeline = Timeline((request,), 0, 5 * MS, True)
    assert evaluate_check(spec(condition).checks[0], timeline).verdict == Verdict.FAIL
    assert evaluate_check(spec(condition, kind="never").checks[0], timeline).verdict == Verdict.PASS
    assert evaluate_check(spec(condition).checks[0], replace(timeline, complete=False)).verdict == Verdict.INCONCLUSIVE


def test_after_does_not_hide_missing_i2c_correlation_evidence():
    scenario = spec(
        {"kind": "i2c", "bus": 1, "address": 0x44, "status": "ok"},
        after="open",
        steps=[{"name": "open", "kind": "twin", "command": "NOW"}],
    )
    request = Frame(42, 6 * MS, I2cRequest(1, 0x44, 1, 1, b""))
    timeline = Timeline((request,), 0, 10 * MS, True)
    assert (
        evaluate_check(scenario.checks[0], timeline, steps=confirmations(scenario, (5,))).verdict
        == Verdict.INCONCLUSIVE
    )


def test_within_zero_tolerance_is_canonicalized_before_identity_check():
    condition = {"kind": "display", "device": "climate", "field": "temperature_c", "op": "eq", "value": 30}
    with pytest.raises(ValueError, match=r"checks\[0\]\.trigger"):
        spec(condition, kind="within", trigger={**condition, "tolerance": 0}, within_ms=1)
