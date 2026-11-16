"""Electrical truth tables from the pinned C samples and target-only evidence."""

from dataclasses import FrozenInstanceError, replace

import pytest

from twinbench_core.link import Frame, GpioIn, GpioOut, Notice
from twinbench_core.models import (
    Press,
    Relay,
    RelayState,
    Release,
    RgbLed,
    RgbLedState,
    RotaryEncoder,
    RotaryEncoderState,
    Rotate,
    ScheduledInput,
    SevenSegment,
    SevenSegmentState,
    Tick,
)

# 7-segment-display.c:25-46; bit order a,b,c,d,e,f,g,dp.
PINS = (19, 26, 25, 20, 21, 13, 6, 12)
PATTERNS = (0x3F, 0x06, 0x5B, 0x4F, 0x66, 0x6D, 0x7D, 0x07, 0x7F, 0xEF)


def write_pattern(model, state, pattern, t):
    for i, pin in enumerate(PINS):
        state, effects = model.step(state, Frame(i, t + i, GpioOut(pin, (pattern >> i) & 1, 1, 0)), t + i)
        assert all(getattr(e, "symbol", None) is None for e in effects)
    return state


def test_relay_high_closes_low_opens_and_input_is_unknown():
    model, state = Relay(), RelayState()
    for t, (level, select, expected) in enumerate(((0, 1, False), (1, 1, True), (0, 1, False), (1, 0, None)), 1):
        state, effects = model.step(state, Frame(t, t, GpioOut(17, level, select, 0)), t)
        assert state.closed is expected and effects[0].closed is expected
        assert effects[0].t_ns == t
    state, effects = Relay(active_level=0).step(RelayState(), Frame(0, 1, GpioOut(17, 0, 1, 0)), 1)
    assert state.closed and effects[0].closed


def test_all_sample_digits_exact_pin_map_and_standard_nine():
    model, state = SevenSegment(settle_ns=100), SevenSegmentState()
    assert model.pins == PINS
    for digit, mask in enumerate(PATTERNS):
        t = digit * 1000
        state = write_pattern(model, state, mask, t)
        state, effects = model.step(state, Tick(), t + 107)
        display = effects[0]
        assert (display.mask, display.digit, display.symbol) == (mask, digit, str(digit) + ("." if digit == 9 else ""))
        assert not display.transitional
    state = write_pattern(model, state, 0x6F, 11000)
    state, effects = model.step(state, Tick(), 11107)
    assert effects[0].symbol == "9"


def test_known_intermediate_mask_is_never_declared_a_digit():
    model = SevenSegment(settle_ns=100)
    state = write_pattern(model, SevenSegmentState(), 0x7D, 0)
    state, _ = model.step(state, Tick(), 107)
    # During 6 -> 3, setting B first produces the valid mask for 8.
    state, effects = model.step(state, Frame(0, 200, GpioOut(26, 1, 1, 0)), 200)
    assert state.mask == 0x7F and state.digit is None and state.symbol is None and state.transitional
    assert effects[0].symbol is None and effects[0].digit is None
    state, effects = model.step(state, Tick(), 299)
    assert state.symbol is None and all(getattr(e, "symbol", None) is None for e in effects)
    state, _ = model.step(state, Frame(1, 299, GpioOut(21, 0, 1, 0)), 299)
    state, _ = model.step(state, Frame(2, 300, GpioOut(13, 0, 1, 0)), 300)
    state, effects = model.step(state, Tick(), 400)
    assert effects[0].symbol == "3"


def test_unknown_blank_and_incomplete_output_are_distinct():
    model = SevenSegment(settle_ns=100)
    for mask, symbol in ((1, "unknown"), (0, "blank")):
        state = write_pattern(model, SevenSegmentState(), mask, 0)
        state, effects = model.step(state, Tick(), 107)
        assert effects[0].symbol == symbol and effects[0].digit is None
    state = write_pattern(model, SevenSegmentState(), 0x3F, 0)
    state, _ = model.step(state, Frame(1, 10, GpioOut(6, 0, 0, 0)), 10)
    state, effects = model.step(state, Tick(), 200)
    assert state.transitional and state.symbol is None and not effects


@pytest.mark.parametrize("common_anode", [False, True])
def test_rgb_all_eight_colors_and_independent_channels(common_anode):
    model, state = RgbLed(common_anode=common_anode), RgbLedState()
    for code, color in enumerate(("black", "blue", "green", "cyan", "red", "magenta", "yellow", "white")):
        for i, pin in enumerate((17, 27, 22)):
            t = code * 10 + i
            level = ((code >> (2 - i)) & 1) ^ common_anode
            state, effects = model.step(state, Frame(t, t, GpioOut(pin, int(level), 1, 0)), t)
        display = effects[0]
        assert display.color == color
        assert (display.red, display.green, display.blue) == (bool(code & 4), bool(code & 2), bool(code & 1))


@pytest.mark.parametrize("direction,sign,first", [("cw", 1, 18), ("ccw", -1, 17)])
def test_encoder_schedules_whole_cycles_and_only_notices_change_position(direction, sign, first):
    model, state = RotaryEncoder(edge_ns=10, lead_ns=100), RotaryEncoderState()
    state, effects = model.step(state, Rotate(3, direction), 1000)
    assert state.position == 0 and len(effects) == 12
    assert all(isinstance(e, ScheduledInput) and e.t_ns == 1000 for e in effects)
    assert effects[0].payload == GpioIn(first, 0)
    assert [e.due_ns for e in effects] == list(range(1100, 1220, 10))
    phase = {17: 1, 18: 1}
    for i, effect in enumerate(effects):
        before = phase.copy()
        phase[effect.payload.pin] = effect.payload.level
        assert sum(phase[p] != before[p] for p in phase) == 1
        actual = effect.due_ns + 5  # Late application retains actual target time.
        frame = Frame(i, actual, Notice(1, effect.payload.pin, effect.payload.level, i))
        state, displayed = model.step(state, frame, actual)
        assert displayed[0].t_ns == actual
        assert state.position == sign * ((i + 1) // 4)
    assert phase == {17: 1, 18: 1}
    # A duplicate notice or intent is not another step.
    repeated = Frame(99, 2000, Notice(1, 17, 1, 99))
    state, _ = model.step(state, repeated, 2000)
    assert state.position == sign * 3
    state, next_effects = model.step(state, Rotate(2, "ccw" if direction == "cw" else "cw"), 2000)
    for i, effect in enumerate(next_effects):
        state, _ = model.step(
            state, Frame(i, effect.due_ns, Notice(1, effect.payload.pin, effect.payload.level, i)), effect.due_ns
        )
    assert state.position == sign


def test_queued_rotations_do_not_overlap_and_button_reuses_existing_model():
    model, state = RotaryEncoder(edge_ns=10, lead_ns=100), RotaryEncoderState()
    state, a = model.step(state, Rotate(2, "cw"), 10)
    state, b = model.step(state, Rotate(1, "ccw"), 11)
    assert b[0].due_ns == a[-1].due_ns + model.edge_ns
    state, effects = model.step(state, Press(), 12)
    assert effects[0].payload == GpioIn(27, 0) and effects[1].pressed
    state, effects = model.step(state, Release(), 13)
    assert effects[0].payload == GpioIn(27, 2) and not effects[1].pressed


@pytest.mark.parametrize("steps", [0, -1, 17, True, 1.0, None])
def test_invalid_rotation_count(steps):
    with pytest.raises(ValueError, match=r"rotate\.steps"):
        Rotate(steps, "cw")


def test_invalid_time_and_immutable_config():
    with pytest.raises(ValueError, match="direction"):
        Rotate(1, "left")
    with pytest.raises(ValueError, match="timestamp"):
        RotaryEncoder().step(RotaryEncoderState(), Rotate(1, "cw"), 2**64 - 1)
    with pytest.raises(ValueError, match="backwards"):
        Relay().step(RelayState(t_ns=10), Tick(), 9)
    with pytest.raises(FrozenInstanceError):
        Relay().pin = 1
    with pytest.raises(ValueError, match="distinct"):
        replace(RgbLed(), blue=17)
