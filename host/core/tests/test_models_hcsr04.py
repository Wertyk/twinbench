"""HC-SR04 oracles: LINK.md PHYS/NOTICE, golden vector and pinned Ultrasonic.c.

Range 20..4000 mm: ElecFreaks datasheet p.1, hosted at
https://cdn.sparkfun.com/datasheets/Sensors/Proximity/HCSR04.pdf.
Measured distance: hc-sr04_ultrasonic_sensor/c/src/Ultrasonic.c,
SPEED_OF_SOUND_CM_PER_US=0.0343 and check_distance's round-trip division by 2.
These are contract sequences, not a recorded target run.
"""

from dataclasses import FrozenInstanceError, replace
from pathlib import Path

import pytest

from twinbench_core.faults import (
    ClearBounce,
    ClearI2cFault,
    ClearSensorFault,
    SensorFaults,
    SetBounce,
    SetI2cFault,
    SetSensorFault,
)
from twinbench_core.link import Frame, GpioOut, Notice, Phys, encode
from twinbench_core.models import (
    Effects,
    Hcsr04,
    Hcsr04Display,
    Hcsr04State,
    Model,
    Send,
    SetDistance,
    Tick,
)


def trigger(model=None, state=None, start=100_000):
    model = Hcsr04() if model is None else model
    state = Hcsr04State() if state is None else state
    # LINK.md: output snapshots carry the trigger; measurement starts on its falling edge.
    for frame in (
        Frame(1, start, GpioOut(model.trigger, 0, 1, 0)),
        Frame(2, start + 10_000, GpioOut(model.trigger, 1, 1, 0)),
        Frame(3, start + 20_000, GpioOut(model.trigger, 0, 1, 0)),
    ):
        state, _ = model.step(state, frame, frame.t_ns)
    return state


def echo(model, state, level, t_ns, *, seq=4, pin=None, related_seq=0):
    frame = Frame(seq, t_ns, Notice(1, model.echo if pin is None else pin, level, related_seq))
    return model.step(state, frame, frame.t_ns)


def test_start_and_changes_send_phys_only_for_trigger_and_match_golden_bytes():
    path = Path(__file__).resolve().parents[3] / "protocol/vectors/link-v1.txt"
    row = next(line.split() for line in path.read_text().splitlines() if line.startswith("phys_distance "))
    _, error, kind, seq, timestamp, pin, phys_kind, millimetres, *_ = row
    assert (int(error), int(kind)) == (0, 7)
    model = Hcsr04(trigger=int(pin), echo=25, distance_mm=int(millimetres))
    state, effects = model.step(Hcsr04State(), Tick(), int(timestamp))
    assert isinstance(effects[0], Send)
    assert effects[0].payload == Phys(model.trigger, int(phys_kind), int(millimetres))
    assert encode(Frame(int(seq), effects[0].t_ns, effects[0].payload)) == bytes.fromhex(row[-1])
    assert state.distance_mm == int(millimetres)
    state, effects = model.step(state, Tick(), state.t_ns + 1)
    assert effects == ()
    state, effects = model.step(state, SetDistance(20), state.t_ns + 1)
    assert effects[0] == Send(state.t_ns, Phys(model.trigger, 1, 20))
    assert state.distance_mm == 20
    state, effects = model.step(state, Tick(), state.t_ns + 1)
    assert state.distance_mm == 20 and effects == ()
    state, effects = model.step(state, SetDistance(20), state.t_ns + 1)
    assert effects == ()
    configured = replace(model, distance_mm=4000)
    state, effects = configured.step(state, Tick(), state.t_ns + 1)
    assert effects[0] == Send(state.t_ns, Phys(model.trigger, 1, 4000))
    # A new session must resend even when the configured distance did not change.
    _, effects = configured.step(Hcsr04State(), Tick(), state.t_ns + 1)
    assert isinstance(effects[0], Send) and effects[0].payload == Phys(model.trigger, 1, 4000)


@pytest.mark.parametrize("value", [19, 4001, -1, True, 20.0, 1234.5, "100", None, float("nan"), float("inf")])
def test_distance_type_and_datasheet_range_are_strict(value):
    for make in (lambda: Hcsr04(distance_mm=value), lambda: SetDistance(value)):
        with pytest.raises(ValueError, match=r"distance_mm.*integer.*\[20, 4000\]"):
            make()


@pytest.mark.parametrize("trigger_pin,echo_pin", [(-1, 25), (13, 28), (True, 25), (13, 25.0), (13, 13)])
def test_bindings_are_distinct_legal_gpio_pins(trigger_pin, echo_pin):
    with pytest.raises(ValueError, match="pin"):
        Hcsr04(trigger_pin, echo_pin)


def test_complete_pair_uses_target_timestamps_and_sample_formula():
    model = Hcsr04()
    state = trigger(model)
    rise = 321_000
    fall = rise + 5_830_125  # Fractional microseconds must not be truncated.
    state, effects = echo(model, state, 1, rise)
    assert effects == () and state.echo_us is None
    state, effects = echo(model, state, 0, fall, seq=5)
    assert state.echo_us == (fall - rise) / 1000
    assert state.measured_mm == pytest.approx(state.echo_us * 0.0343 * 10 / 2)
    assert effects == (Hcsr04Display(fall, model.trigger, True, model.distance_mm, state.echo_us, state.measured_mm),)
    assert not state.pending and state.rise_ns is None
    assert not any(isinstance(effect, Send) for effect in effects)


def test_incomplete_pair_has_no_measured_display():
    model = Hcsr04()
    state, effects = echo(model, trigger(model), 1, 300_000)
    state, later = model.step(state, Tick(), 50_000_000)
    assert not effects and not later
    assert state.echo_us is None and state.measured_mm is None


def test_repeated_rise_does_not_form_a_pair():
    model = Hcsr04()
    state = trigger(model)
    for level, t_ns in ((1, 300_000), (1, 400_000), (0, 6_000_000)):
        state, effects = echo(model, state, level, t_ns)
        assert effects == ()
    assert state.echo_us is None and state.measured_mm is None


def test_fall_before_rise_does_not_form_a_pair():
    model = Hcsr04()
    state = trigger(model)
    for level, t_ns in ((0, 300_000), (1, 400_000), (0, 6_000_000)):
        state, effects = echo(model, state, level, t_ns)
        assert effects == ()
    assert state.echo_us is None


def test_reversed_frame_time_is_rejected_instead_of_using_delivery_order():
    model = Hcsr04()
    state, _ = echo(model, trigger(model), 1, 400_000)
    with pytest.raises(ValueError, match="time moved backwards"):
        echo(model, state, 0, 300_000)
    assert state.echo_us is None
    frame = Frame(5, 6_000_000, Notice(1, model.echo, 0, 0))
    with pytest.raises(ValueError, match="frame's target timestamp"):
        model.step(state, frame, 99_000_000)  # A host delivery time is not evidence.


def test_tied_edges_do_not_form_a_positive_width():
    model = Hcsr04()
    state, _ = echo(model, trigger(model), 1, 400_000)
    state, effects = echo(model, state, 0, 400_000)
    assert effects == () and state.echo_us is None


def test_duplicate_completed_pair_is_not_a_second_measurement():
    model = Hcsr04()
    state = trigger(model)
    for level, t_ns in ((1, 300_000), (0, 6_000_000)):
        state, _ = echo(model, state, level, t_ns)
    measured = state.echo_us
    for level, t_ns in ((0, 6_000_001), (1, 7_000_000), (0, 8_000_000)):
        state, effects = echo(model, state, level, t_ns)
        assert effects == () and state.echo_us == measured


@pytest.mark.parametrize("wrong", ["pin", "kind", "correlation", "trigger"])
def test_unrelated_notice_or_absent_trigger_cannot_create_a_measurement(wrong):
    model = Hcsr04()
    state = Hcsr04State() if wrong == "trigger" else trigger(model)
    state, _ = model.step(state, Tick(), 200_000)
    for level, t_ns in ((1, 300_000), (0, 6_000_000)):
        payload = (
            Notice(2, 255, 0, 42)
            if wrong == "kind"
            else Notice(1, 12 if wrong == "pin" else model.echo, level, 42 if wrong == "correlation" else 0)
        )
        frame = Frame(5, t_ns, payload)
        state, effects = model.step(state, frame, t_ns)
        assert effects == ()
    assert state.echo_us is None


def test_retrigger_during_echo_keeps_first_rise_and_next_trigger_can_measure_again():
    model = Hcsr04()
    state, _ = echo(model, trigger(model), 1, 300_000)
    state = trigger(model, state, 400_000)
    state, _ = echo(model, state, 0, 6_000_000)
    assert state.echo_us == (6_000_000 - 300_000) / 1000
    state = trigger(model, state, 70_000_000)
    state, _ = echo(model, state, 1, 70_300_000)
    state, effects = echo(model, state, 0, 71_300_000)
    assert state.echo_us == 1000 and len(effects) == 1


@pytest.mark.parametrize(
    "event",
    [
        SetSensorFault("temperature_c", "noise", 1),
        ClearSensorFault("temperature_c"),
        SetI2cFault("nak"),
        ClearI2cFault(),
        SetBounce((1, 2)),
        ClearBounce(),
    ],
)
def test_model_fault_commands_are_explicitly_rejected(event):
    with pytest.raises(ValueError, match="model faults are not modeled in this version"):
        Hcsr04().step(Hcsr04State(), event, 0)


def test_sensor_fault_wrapper_rejects_hcsr04_explicitly():
    with pytest.raises(ValueError, match="HC-SR04 model faults are not modeled in this version"):
        SensorFaults(Hcsr04())


def test_model_obeys_frozen_structural_boundary():
    model: Model[Hcsr04State, object] = Hcsr04()
    state, effects = model.step(Hcsr04State(), Tick(), 0)
    typed_effects: Effects = effects
    assert typed_effects and model.pin == model.trigger
    for value in (model, state, effects[-1], SetDistance(20)):
        assert not hasattr(value, "__dict__")
        with pytest.raises(FrozenInstanceError):
            value.t_ns = 1
