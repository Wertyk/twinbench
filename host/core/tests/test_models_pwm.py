"""PWM sample contracts, pinned to QNX samples fb1f9dfeeee15b5e1fbc0b986a141633ebe44775.

servo/c/src/servo.c: GPIO18, MS/50 Hz, 2.5..12.5%, 0..180..0 by 10 degrees.
common/rpi_gpio/rpi_gpio.c: truncate percentage * 1024 / 100 after float conversion.
motor-controller/c/src/drv8833-motor-driver.c: EN18 MS/1000 Hz, AIN1/2=10/9,
BIN1/2=8/11, reversed left wiring; ramps by 10%, reverse 50%, pivots 30%.
Fixtures below retain these commands without requiring the ignored third_party tree.
SG90 calibration: Smarthon sections 13.2-13.3 (500/1500/2500 us = 0/90/180).
DRV8833: TI SLVSAR1E table 1 (bridge truth table), sections 7.3.3/7.4 (nSLEEP).
Source URLs and the ideal command-model limits are in the model docstrings.
"""

from dataclasses import FrozenInstanceError, replace
from typing import Literal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from twinbench_core.link import GPIO_COUNT, PWM_RANGE, Frame, GpioIn, GpioOut, Payload, Pwm, decode, encode
from twinbench_core.models import (
    OUTPUT,
    PWM_BALANCED,
    PWM_MS,
    Display,
    Drv8833,
    Drv8833Display,
    Drv8833State,
    Effects,
    Model,
    ModelInput,
    MotorDrive,
    Sg90,
    Sg90Display,
    Sg90State,
    Tick,
)

# Count fixtures derived from the pinned servo expression and client float/int conversion.
SERVO_DUTIES = (25, 31, 36, 42, 48, 54, 59, 65, 71, 76, 82, 88, 93, 99, 105, 110, 116, 122, 128)
RAMP_DUTIES = (0, 102, 204, 307, 409, 512, 614, 716, 819, 921, 1024)
type Direction = Literal["coast", "forward", "reverse", "brake"]


def test_pwm_mode_constants_match_link_v1() -> None:
    assert (PWM_MS, PWM_BALANCED) == (1, 2)


def pwm(duty: int, *, pin: int = 18, frequency: int = 50, mode: int = PWM_MS) -> Pwm:
    return Pwm(pin, PWM_RANGE, duty, frequency, mode)


def observed[S](model: Model[S, ModelInput], state: S, payload: Payload, t_ns: int) -> tuple[S, Effects]:
    # Replay real codec output; expected values remain independent of the codec/model.
    event = decode(encode(Frame(t_ns, t_ns, payload)))
    return model.step(state, event, t_ns)


def test_servo_complete_official_sweep_with_integer_duty_quantization() -> None:
    model = Sg90()
    state, _ = observed(model, Sg90State(), GpioOut(18, 0, 0, 0), 1)
    state, effects = observed(model, state, pwm(0), 2)  # PWM_SETUP keeps select INPUT.
    assert state.angle_deg is None and effects == (Sg90Display(2, 18, False, None, None),)
    outward = tuple(zip(range(0, 181, 10), SERVO_DUTIES, strict=True))
    for t_ns, (intended_angle, duty) in enumerate((*outward, *reversed(outward)), start=3):
        previous_pwm = state.pwm
        state, effects = observed(model, state, pwm(duty), t_ns)
        assert state.angle_deg is not None
        # One truncated count spans 20_000/1024 us, i.e. 1.7578125 degrees.
        assert 0 <= intended_angle - state.angle_deg < 1.7578125
        if previous_pwm == state.pwm:  # The two loops both command 180 degrees.
            assert not effects
        else:
            assert effects == (Sg90Display(t_ns, 18, True, state.angle_deg, state.pulse_us),)
    assert state.angle_deg == 0


@pytest.mark.parametrize(
    "duty,frequency,pulse_us,angle",
    [
        (64, 125, 500, 0),
        (128, 125, 1000, 45),
        (192, 125, 1500, 90),
        (256, 125, 2000, 135),
        (320, 125, 2500, 180),
        (64, 50, 1250, 67.5),
        (64, 100, 625, 11.25),
        (76, 50, 1484.375, 88.59375),
    ],
)
def test_servo_pulse_width_reference_points(duty: int, frequency: int, pulse_us: float, angle: float) -> None:
    state, effects = observed(Sg90(), Sg90State(), pwm(duty, frequency=frequency), 123)
    assert state.pulse_us == pulse_us and state.angle_deg == angle
    assert effects == (Sg90Display(123, 18, True, angle, pulse_us),)
    assert isinstance(effects[0], Display) and effects[0].value is True


@pytest.mark.parametrize("duty,angle", [(1, 0), (25, 0), (128, 180), (1023, 180)])
def test_servo_clamps_pulses_outside_calibration(duty: int, angle: float) -> None:
    state, _ = observed(Sg90(), Sg90State(), pwm(duty), 1)
    assert state.angle_deg == angle


@pytest.mark.parametrize("duty,mode", [(0, PWM_MS), (1024, PWM_MS), (76, PWM_BALANCED)])
def test_servo_without_contiguous_control_pulses_clears_known_angle(duty: int, mode: int) -> None:
    model = Sg90()
    state, _ = observed(model, Sg90State(), pwm(76), 1)
    state, effects = observed(model, state, pwm(duty, mode=mode), 2)
    assert state.pwm == pwm(duty, mode=mode) and state.angle_deg is None and state.pulse_us is None
    assert effects == (Sg90Display(2, 18, False, None, None),)


@pytest.mark.parametrize("select", range(8))
def test_servo_pwm_evidence_ignores_gpio_select_and_latch(select: int) -> None:
    model = Sg90()
    state, effects = observed(model, Sg90State(), GpioOut(18, 1, select, 2), 1)
    assert state.pwm is None and not effects
    state, effects = observed(model, state, pwm(76), 2)
    assert state.angle_deg == 88.59375 and effects
    before = state
    state, effects = observed(model, state, GpioOut(18, 0, select, 0), 3)
    assert state == replace(before, t_ns=3) and not effects


def set_directions(model: Drv8833, state: Drv8833State, levels: tuple[int, int, int, int]) -> Drv8833State:
    for pin, level in zip((*model.right_pins, *model.left_pins), levels, strict=True):
        state, _ = observed(model, state, GpioOut(pin, level, OUTPUT, 0), state.t_ns + 1)
    return state


def assert_motors(
    state: Drv8833State,
    right: Direction,
    left: Direction,
    speed: float,
) -> None:
    assert state.right == MotorDrive(right, speed if right in ("forward", "reverse") else 0.0)
    assert state.left == MotorDrive(left, speed if left in ("forward", "reverse") else 0.0)


def test_motor_complete_official_command_sequence() -> None:
    model = Drv8833()
    state, _ = observed(model, Drv8833State(), GpioOut(18, 0, OUTPUT, 0), 1)
    state, _ = observed(model, state, pwm(0, frequency=1000), 2)
    state = set_directions(model, state, (0, 0, 0, 0))
    assert_motors(state, "coast", "coast", 0)
    state = set_directions(model, state, (1, 0, 0, 1))  # right_forward; left_forward
    for duty in (*RAMP_DUTIES, *reversed(RAMP_DUTIES)):
        state, _ = observed(model, state, pwm(duty, frequency=1000), state.t_ns + 1)
        assert_motors(state, "forward" if duty else "coast", "forward" if duty else "coast", duty / 1024)
    # main: reverse at 50%, stop, left pivot at 30%, stop, right pivot at 30%, stop.
    sequence: tuple[tuple[tuple[int, int, int, int], int, Direction, Direction], ...] = (
        ((0, 1, 1, 0), 512, "reverse", "reverse"),
        ((0, 0, 0, 0), 0, "coast", "coast"),
        ((1, 0, 1, 0), 307, "forward", "reverse"),
        ((0, 0, 0, 0), 0, "coast", "coast"),
        ((0, 1, 0, 1), 307, "reverse", "forward"),
        ((0, 0, 0, 0), 0, "coast", "coast"),
    )
    for levels, duty, right, left in sequence:
        state = set_directions(model, state, levels)
        state, _ = observed(model, state, pwm(duty, frequency=1000), state.t_ns + 1)
        assert_motors(state, right, left, duty / 1024)
    state, effects = observed(model, state, pwm(0, frequency=1000), state.t_ns + 1)  # motor_disable
    assert_motors(state, "coast", "coast", 0)
    assert not effects


@pytest.mark.parametrize("in1,in2,direction", [(0, 0, "coast"), (1, 0, "forward"), (0, 1, "reverse"), (1, 1, "brake")])
@pytest.mark.parametrize("duty", [0, 256, 1024])
@pytest.mark.parametrize("mode", [PWM_MS, PWM_BALANCED])
def test_motor_datasheet_truth_table(in1: int, in2: int, direction: Direction, duty: int, mode: int) -> None:
    model = Drv8833(reverse_left=False)  # Compare both raw bridges to TI table 1.
    state = set_directions(model, Drv8833State(), (in1, in2, in1, in2))
    state, effects = observed(model, state, pwm(duty, frequency=1000, mode=mode), state.t_ns + 1)
    expected = direction if duty else "coast"  # nSLEEP low disables even brake.
    assert_motors(state, expected, expected, duty / 1024)
    assert effects == (Drv8833Display(state.t_ns, 18, expected in ("forward", "reverse"), state.right, state.left),)
    assert isinstance(effects[0], Display) and type(effects[0].value) is bool


@pytest.mark.parametrize("select", range(8))
def test_motor_enable_uses_pwm_evidence_even_with_input_select(select: int) -> None:
    model = Drv8833()
    state = set_directions(model, Drv8833State(), (1, 0, 0, 1))
    state, effects = observed(model, state, GpioOut(18, 1, select, 0), state.t_ns + 1)
    assert state.pwm is None and not effects
    assert_motors(state, "coast", "coast", 0)
    state, effects = observed(model, state, pwm(512, frequency=1000), state.t_ns + 1)
    assert_motors(state, "forward", "forward", 0.5)
    assert effects == (Drv8833Display(state.t_ns, 18, True, state.right, state.left),)
    state, effects = observed(model, state, GpioOut(18, 0, select, 0), state.t_ns + 1)
    assert_motors(state, "forward", "forward", 0.5)
    assert not effects


def test_motor_direction_changes_apply_immediately_and_require_output_control_pins() -> None:
    model = Drv8833()
    state, _ = observed(model, Drv8833State(), pwm(512, frequency=1000), 1)
    state, _ = observed(model, state, GpioOut(10, 1, 0, 2), 2)  # INPUT latch/pull cannot drive AIN1.
    assert_motors(state, "coast", "coast", 0)
    state, effects = observed(model, state, GpioOut(10, 1, OUTPUT, 0), 3)
    assert_motors(state, "forward", "coast", 0.5)
    assert effects == (Drv8833Display(3, 18, True, MotorDrive("forward", 0.5), MotorDrive()),)
    state, effects = observed(model, state, GpioOut(9, 1, OUTPUT, 0), 4)
    assert_motors(state, "brake", "coast", 0)
    assert effects == (Drv8833Display(4, 18, False, MotorDrive("brake"), MotorDrive()),)


@pytest.mark.parametrize("model,state", [(Sg90(pin=12), Sg90State()), (Drv8833(pin=12), Drv8833State())])
def test_custom_enable_binding_and_duplicate_pwm[S: Sg90State | Drv8833State](
    model: Model[S, ModelInput], state: S
) -> None:
    state, effects = observed(model, state, pwm(76), 1)
    assert state.pwm is None and not effects
    state, effects = observed(model, state, pwm(76, pin=12), 2)
    assert state.pwm == pwm(76, pin=12) and isinstance(effects[0], Display) and effects[0].pin == 12
    before = state
    state, effects = observed(model, state, pwm(76, pin=12), 3)
    assert state == replace(before, t_ns=3) and not effects


def test_custom_motor_direction_bindings() -> None:
    model = Drv8833(pin=12, right_pins=(1, 2), left_pins=(3, 4), reverse_left=False)
    state, _ = observed(model, Drv8833State(), pwm(512, pin=12), 1)
    state = set_directions(model, state, (0, 1, 1, 0))
    assert_motors(state, "reverse", "forward", 0.5)


@pytest.mark.parametrize("model,state", [(Sg90(), Sg90State()), (Drv8833(), Drv8833State())])
def test_unrelated_actions_and_frames_are_silent[S: Sg90State | Drv8833State](
    model: Model[S, ModelInput], state: S
) -> None:
    for t_ns, event in enumerate((Tick(), Frame(0, 2, GpioIn(18, 1)), Frame(0, 3, pwm(76, pin=19))), start=1):
        before = state
        state, effects = model.step(state, event, t_ns)
        assert state == replace(before, t_ns=t_ns) and not effects


@pytest.mark.parametrize(
    "payload",
    [
        Pwm(18, 0, 0, 50, 1),
        Pwm(18, 512, 25, 50, 1),
        pwm(-1),
        pwm(1025),
        pwm(76, frequency=0),
        pwm(76, frequency=2**32),
        pwm(76, mode=0),
        pwm(76, mode=3),
        pwm(76, pin=-1),
        pwm(76, pin=28),
    ],
)
@pytest.mark.parametrize("model,state", [(Sg90(), Sg90State()), (Drv8833(), Drv8833State())])
def test_malformed_caller_pwm_is_ignored[S: Sg90State | Drv8833State](
    model: Model[S, ModelInput], state: S, payload: Pwm
) -> None:
    state, _ = observed(model, state, pwm(76), 1)
    assert model.step(state, Frame(0, 2, payload), 2) == (replace(state, t_ns=2), ())


@pytest.mark.parametrize("factory", [Sg90, Drv8833])
@pytest.mark.parametrize("pin", [-1, GPIO_COUNT, True])
def test_pwm_models_reject_invalid_binding(factory: type[Sg90] | type[Drv8833], pin: int) -> None:
    with pytest.raises(ValueError, match="pin"):
        factory(pin=pin)


@pytest.mark.parametrize(
    "right,left", [((18, 9), (8, 11)), ((10, 10), (8, 11)), ((10, 9), (9, 11)), ((-1, 9), (8, 11))]
)
def test_motor_rejects_invalid_direction_bindings(right: tuple[int, int], left: tuple[int, int]) -> None:
    with pytest.raises(ValueError, match="pin"):
        Drv8833(right_pins=right, left_pins=left)


@pytest.mark.parametrize("model,state", [(Sg90(), Sg90State(10)), (Drv8833(), Drv8833State(10))])
def test_pwm_timestamp_contract[S](model: Model[S, ModelInput], state: S) -> None:
    with pytest.raises(ValueError, match="backwards"):
        model.step(state, Tick(), 9)
    with pytest.raises(ValueError, match="frame's target"):
        model.step(state, Frame(0, 11, pwm(76)), 12)
    for timestamp in (-1, 2**64):
        with pytest.raises(ValueError, match="out of range"):
            model.step(state, Tick(), timestamp)


@pytest.mark.parametrize(
    "value,field",
    [
        (Sg90(), "pin"),
        (Drv8833(), "pin"),
        (Sg90State(), "t_ns"),
        (Drv8833State(), "t_ns"),
        (MotorDrive(), "speed"),
        (Sg90Display(0, 18, True, 90, 1500), "angle_deg"),
        (Drv8833Display(0, 18, False, MotorDrive(), MotorDrive()), "right"),
    ],
)
def test_pwm_states_configuration_and_effects_are_frozen_slots(value: object, field: str) -> None:
    assert not hasattr(value, "__dict__")
    with pytest.raises(FrozenInstanceError):
        setattr(value, field, None)


@given(
    payloads=st.lists(
        st.one_of(
            st.builds(
                Pwm,
                pin=st.just(18),
                range=st.just(PWM_RANGE),
                duty=st.integers(0, PWM_RANGE),
                frequency_hz=st.integers(1, 2**32 - 1),
                mode=st.sampled_from((PWM_MS, PWM_BALANCED)),
            ),
            st.builds(Pwm, *[st.integers() for _ in range(5)]),
        ),
        max_size=40,
    ),
)
def test_arbitrary_pwm_is_exception_free_deterministic_and_does_not_mutate(payloads: list[Pwm]) -> None:
    servo, motor = Sg90(), Drv8833()
    servo_state = Sg90State()
    motor_state = set_directions(motor, Drv8833State(), (1, 0, 0, 1))
    for t_ns, payload in enumerate(payloads, start=5):
        event = Frame(0, t_ns, payload)
        old_servo, old_motor = replace(servo_state), replace(motor_state)
        servo_result = servo.step(servo_state, event, t_ns)
        motor_result = motor.step(motor_state, event, t_ns)
        assert servo_result == servo.step(servo_state, event, t_ns) and servo_state == old_servo
        assert motor_result == motor.step(motor_state, event, t_ns) and motor_state == old_motor
        servo_state, servo_effects = servo_result
        motor_state, motor_effects = motor_result
        assert servo_state.angle_deg is None or 0 <= servo_state.angle_deg <= 180
        assert all(0 <= drive.speed <= 1 for drive in (motor_state.right, motor_state.left))
        assert all(isinstance(effect, Display) and effect.t_ns == t_ns for effect in (*servo_effects, *motor_effects))
