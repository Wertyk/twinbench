"""GPIO behavior from the official led-button/pir-sensor C samples and LINK.md.

led-button uses LED 16, button 20, pull UP, rising|falling and a 100 ms
application debounce. pir-sensor uses LED 20, input 21, no pull and a 100 ms
READ loop. Model bounce is electrical behavior, separate from app debounce.
Wire values (INPUT=0, OUTPUT=1, UP=2, RELEASE=2) come from LINK.md.
"""

from dataclasses import FrozenInstanceError, dataclass, replace

import pytest
from hypothesis import given
from hypothesis import strategies as st

from twinbench_core.link import (
    GPIO_COUNT,
    PWM_RANGE,
    Frame,
    GpioIn,
    GpioOut,
    Notice,
    Payload,
    Pwm,
    Type,
    decode,
    encode,
)
from twinbench_core.models import (
    INPUT_APPLIED,
    OUTPUT,
    RELEASE,
    Button,
    ButtonState,
    Display,
    Effects,
    Led,
    LedState,
    Model,
    ModelInput,
    Motion,
    Pir,
    PirState,
    Press,
    Release,
    Send,
    Tick,
    WakeAt,
)

MS = 1_000_000


def inputs(effects: Effects) -> tuple[Send, ...]:
    return tuple(effect for effect in effects if isinstance(effect, Send))


def test_named_gpio_constants_match_link_v1() -> None:
    assert (RELEASE, INPUT_APPLIED, OUTPUT) == (2, 1, 1)  # LINK.md GPIO_IN, NOTICE, GPIO_OUT.


def test_led_uses_complete_snapshot_and_output_select() -> None:
    led = Led()
    state = LedState()
    assert state.snapshot is None and not state.lit
    for t_ns, snapshot in enumerate(
        (GpioOut(16, 1, OUTPUT, 0), GpioOut(16, 0, OUTPUT, 0), GpioOut(16, 1, 0, 2), GpioOut(16, 1, OUTPUT, 2)), 1
    ):
        state, effects = led.step(state, Frame(0, t_ns, snapshot), t_ns)
        assert state.snapshot == snapshot
        assert state.lit == (snapshot.level == 1 and snapshot.select == OUTPUT)
        assert effects == (Display(t_ns, 16, state.lit),)
    assert state.snapshot is not None
    assert led.step(state, Frame(0, 4, state.snapshot), 4) == (state, ())


@pytest.mark.parametrize(
    "payload",
    [GpioOut(17, 1, OUTPUT, 0), GpioIn(16, 1), Pwm(16, PWM_RANGE, PWM_RANGE, 100, 1), Notice(INPUT_APPLIED, 16, 1, 0)],
)
def test_led_ignores_unrelated_observations(payload: Payload) -> None:
    frame = Frame(0, 0, payload)
    assert Led().step(LedState(), frame, 0) == (LedState(), ())


@pytest.mark.parametrize("pull, contact", [(2, 0), (1, 1), (0, 0)])
def test_button_contact_and_release_leave_pull_to_target(pull: int, contact: int) -> None:
    button = Button(contact_level=contact)
    snapshot = GpioOut(20, 1, 0, pull)
    state, effects = button.step(ButtonState(), Frame(0, 0, snapshot), 0)
    assert state.snapshot == snapshot and not effects
    state, effects = button.step(state, Press(), 200 * MS)
    assert state.pressed and inputs(effects) == (Send(200 * MS, GpioIn(20, contact)),)
    assert button.step(state, Press(), 200 * MS) == (state, ())
    state, effects = button.step(state, Release(), 210 * MS)
    assert not state.pressed and state.drive == RELEASE
    assert effects == (Send(210 * MS, GpioIn(20, RELEASE)), Display(210 * MS, 20, False))
    assert button.step(state, Release(), 210 * MS) == (state, ())
    # RELEASE is unchanged even when a target pull changes while contact is open.
    changed = GpioOut(20, 0, 0, 2 if pull != 2 else 1)
    state, effects = button.step(state, Frame(1, 211 * MS, changed), 211 * MS)
    assert state.snapshot == changed and state.drive == RELEASE and not effects


def test_button_does_not_apply_the_samples_100_ms_debounce() -> None:
    button = Button()
    state = ButtonState()
    observed: list[Send] = []
    for t_ns, event in [(200 * MS, Press()), (201 * MS, Release()), (202 * MS, Press())]:
        state, effects = button.step(state, event, t_ns)
        observed.extend(inputs(effects))
    assert observed == [
        Send(200 * MS, GpioIn(20, 0)),
        Send(201 * MS, GpioIn(20, RELEASE)),
        Send(202 * MS, GpioIn(20, 0)),
    ]


def test_bounce_edges_and_early_release_cancel_unissued_edges() -> None:
    button = Button(bounce_ns=(MS, 2 * MS, 3 * MS, 4 * MS))
    state, effects = button.step(ButtonState(), Press(), 0)
    assert effects == (Send(0, GpioIn(20, 0)), Display(0, 20, True), WakeAt(0, MS))
    observed = list(inputs(effects))
    for offset, level in [(MS, RELEASE), (2 * MS, 0), (3 * MS, RELEASE), (4 * MS, 0)]:
        state, effects = button.step(state, Tick(), offset)
        assert inputs(effects) == (Send(offset, GpioIn(20, level)),)
        observed.extend(inputs(effects))
    assert not state.pending and state.drive == 0
    assert [effect.t_ns for effect in observed] == [0, MS, 2 * MS, 3 * MS, 4 * MS]
    state, _ = button.step(state, Release(), 5 * MS)
    assert [level for _, level in state.pending] == [0, RELEASE, 0, RELEASE]
    # Opposite action replaces the pending release bounce, including its future times.
    state, effects = button.step(state, Press(), 5 * MS + 1)
    assert inputs(effects) == (Send(5 * MS + 1, GpioIn(20, 0)),)
    assert state.pending == tuple(
        (5 * MS + 1 + offset, level) for offset, level in [(MS, RELEASE), (2 * MS, 0), (3 * MS, RELEASE), (4 * MS, 0)]
    )


def test_late_button_tick_is_not_backdated() -> None:
    button = Button(bounce_ns=(10, 20))
    state, _ = button.step(ButtonState(), Press(), 100)
    state, effects = button.step(state, Tick(), 150)
    assert effects == (Send(150, GpioIn(20, RELEASE)), Send(150, GpioIn(20, 0)))
    assert not state.pending and state.drive == 0


@pytest.mark.parametrize("contact", [0, 1])
def test_release_during_press_bounce_alternates_stable_intentions(contact: int) -> None:
    button = Button(contact_level=contact, bounce_ns=(10, 20, 30, 40))
    state, _ = button.step(ButtonState(), Press(), 0)
    state, effects = button.step(state, Tick(), 10)
    assert state.pressed and state.drive == RELEASE
    assert inputs(effects) == (Send(10, GpioIn(20, RELEASE)),)
    state, effects = button.step(state, Release(), 15)
    assert inputs(effects) == (Send(15, GpioIn(20, RELEASE)),)
    state, effects = button.step(state, Tick(), 20)
    assert not inputs(effects)  # The superseded press bounce must not fire.
    levels: list[int] = []
    for t_ns in (25, 35, 45, 55):
        state, effects = button.step(state, Tick(), t_ns)
        assert len(inputs(effects)) == 1
        payload = inputs(effects)[0].payload
        assert isinstance(payload, GpioIn)
        levels.append(payload.level)
    assert levels == [contact, RELEASE, contact, RELEASE]
    assert not state.pressed and not state.pending and state.drive == RELEASE


@pytest.mark.parametrize("model,state", [(Button(), ButtonState()), (Pir(), PirState())])
def test_input_applied_retains_actual_target_time[S: ButtonState | PirState](
    model: Model[S, ModelInput], state: S
) -> None:
    actual = Frame(4, 123, Notice(INPUT_APPLIED, model.pin, 1, 2))
    state, effects = model.step(state, actual, actual.t_ns)
    assert state.applied == actual and not effects
    state, _ = model.step(state, Tick(), 200)
    assert state.applied == actual  # The actual application time is still 123, not 200.
    for payload in (Notice(INPUT_APPLIED, 19, 0, 0), Notice(2, 255, 0, 0)):
        state, _ = model.step(state, Frame(5, 201, payload), 201)
        assert state.applied == actual


def test_pir_holds_drives_low_and_retrigger_extends_deadline() -> None:
    pir = Pir(hold_ns=300 * MS)
    state, effects = pir.step(PirState(), Motion(), 100 * MS)
    assert state.active and state.until_ns == 400 * MS
    assert effects == (Send(100 * MS, GpioIn(21, 1)), Display(100 * MS, 21, True), WakeAt(100 * MS, 400 * MS))
    state, effects = pir.step(state, Motion(), 250 * MS)
    assert effects == (WakeAt(250 * MS, 550 * MS),)
    # The first timer has become stale, and must not lower the line.
    state, effects = pir.step(state, Tick(), 400 * MS)
    assert state.active and effects == (WakeAt(400 * MS, 550 * MS),)
    state, effects = pir.step(state, Tick(), 550 * MS)
    assert not state.active and effects == (Send(550 * MS, GpioIn(21, 0)), Display(550 * MS, 21, False))
    assert pir.step(state, Tick(), 550 * MS) == (state, ())


@pytest.mark.parametrize("tick_ns", [110, 150])
def test_pir_expiry_ties_and_late_ticks(tick_ns: int) -> None:
    pir = Pir(hold_ns=10)
    state, _ = pir.step(PirState(), Motion(), 100)
    state, effects = pir.step(state, Motion(), tick_ns)
    assert inputs(effects) == (Send(tick_ns, GpioIn(21, 0)), Send(tick_ns, GpioIn(21, 1)))
    assert state.until_ns == tick_ns + 10


@pytest.mark.parametrize("factory", [Led, Button, Pir])
@pytest.mark.parametrize("pin", [-1, GPIO_COUNT, True])
def test_invalid_gpio_bindings(factory: type[Led] | type[Button] | type[Pir], pin: int) -> None:
    with pytest.raises(ValueError, match="pin"):
        factory(pin=pin)


@pytest.mark.parametrize("offsets", [(1,), (0, 1), (2, 1), (1, 1), (-2, -1), (1, 2**64)])
def test_invalid_bounce(offsets: tuple[int, ...]) -> None:
    with pytest.raises(ValueError):
        Button(bounce_ns=offsets)


@pytest.mark.parametrize("hold", [0, -1, 2**64])
def test_invalid_pir_hold(hold: int) -> None:
    with pytest.raises(ValueError):
        Pir(hold_ns=hold)


def test_invalid_contact_and_deadline_overflow() -> None:
    with pytest.raises(ValueError):
        Button(contact_level=RELEASE)
    with pytest.raises(ValueError):
        Button(bounce_ns=(1, 2)).step(ButtonState(), Press(), 2**64 - 2)
    with pytest.raises(ValueError):
        Pir(hold_ns=10).step(PirState(), Motion(), 2**64 - 10)


@pytest.mark.parametrize("model,state", [(Led(), LedState(10)), (Button(), ButtonState(10)), (Pir(), PirState(10))])
def test_timestamp_contract[S](model: Model[S, ModelInput], state: S) -> None:
    with pytest.raises(ValueError, match="backwards"):
        model.step(state, Tick(), 9)
    with pytest.raises(ValueError, match="frame's target"):
        model.step(state, Frame(0, 11, GpioOut(0, 0, 0, 0)), 12)
    for timestamp in (-1, 2**64):
        with pytest.raises(ValueError, match="out of range"):
            model.step(state, Tick(), timestamp)


def test_custom_sensor_from_docstring_uses_contract_without_registration() -> None:
    @dataclass(slots=True, frozen=True)
    class SensorState:
        high: bool = False

    @dataclass(slots=True, frozen=True)
    class Sensor:
        pin: int

        def step(self, state: SensorState, event: bool, t_ns: int) -> tuple[SensorState, Effects]:
            if event == state.high:
                return state, ()
            return SensorState(event), (Send(t_ns, GpioIn(self.pin, int(event))), Display(t_ns, self.pin, event))

    sensor: Model[SensorState, bool] = Sensor(21)
    state, effects = sensor.step(SensorState(), True, 123)
    assert state.high and effects == (Send(123, GpioIn(21, 1)), Display(123, 21, True))
    assert sensor.step(state, True, 124) == (state, ())


@pytest.mark.parametrize(
    "state", [LedState(), ButtonState(), PirState(), Led(), Button(), Pir(), Send(0, GpioIn(0, 1))]
)
def test_states_and_configuration_are_immutable_and_slotted(state: object) -> None:
    assert not hasattr(state, "__dict__")
    field = next(name for name in ("t_ns", "pin") if hasattr(state, name))
    with pytest.raises(FrozenInstanceError):
        setattr(state, field, None)


@given(
    pin=st.integers(0, GPIO_COUNT - 1),
    level=st.integers(0, 1),
    select=st.integers(0, 7),
    pull=st.integers(0, 2),
    t_ns=st.integers(0, 2**64 - 1),
)
def test_led_determinism(pin: int, level: int, select: int, pull: int, t_ns: int) -> None:
    model = Led(pin)
    state = LedState()
    before = replace(state)
    event = Frame(0, t_ns, GpioOut(pin, level, select, pull))
    result = model.step(state, event, t_ns)
    assert result == model.step(state, event, t_ns) and state == before
    assert all(effect.t_ns == t_ns for effect in result[1])


@given(
    actions=st.lists(st.tuples(st.integers(0, 10_000), st.sampled_from([Press(), Release(), Tick()])), max_size=50),
    bounce_unit=st.integers(0, 100),
    contact=st.integers(0, 1),
    pin=st.integers(0, GPIO_COUNT - 1),
)
def test_button_determinism_and_effect_time(
    actions: list[tuple[int, ModelInput]], bounce_unit: int, contact: int, pin: int
) -> None:
    bounce = (bounce_unit, 2 * bounce_unit) if bounce_unit else ()
    model = Button(pin, contact, bounce)
    state = ButtonState()
    effect_times: list[int] = []
    for t_ns, action in sorted(actions, key=lambda item: item[0]):
        before = replace(state)
        result = model.step(state, action, t_ns)
        assert result == model.step(state, action, t_ns) and state == before
        state, effects = result
        assert [effect.t_ns for effect in effects] == sorted(effect.t_ns for effect in effects)
        assert all(effect.t_ns == t_ns for effect in effects)
        assert all(effect.due_ns > t_ns for effect in effects if isinstance(effect, WakeAt))
        effect_times.extend(effect.t_ns for effect in effects)
        for effect in inputs(effects):
            frame = decode(encode(Frame(0, effect.t_ns, effect.payload)))
            assert frame.type == Type.GPIO_IN and frame.payload == effect.payload
    assert effect_times == sorted(effect_times)


@given(
    actions=st.lists(st.tuples(st.integers(0, 10_000), st.sampled_from([Motion(), Tick()])), max_size=50),
    hold_ns=st.integers(1, 1000),
)
def test_pir_determinism_and_effect_time(actions: list[tuple[int, ModelInput]], hold_ns: int) -> None:
    model = Pir(hold_ns=hold_ns)
    state = PirState()
    times: list[int] = []
    for t_ns, event in sorted(actions, key=lambda item: item[0]):
        before = replace(state)
        result = model.step(state, event, t_ns)
        assert result == model.step(state, event, t_ns) and state == before
        state, effects = result
        assert [effect.t_ns for effect in effects] == sorted(effect.t_ns for effect in effects)
        assert all(effect.t_ns == t_ns for effect in effects)
        assert all(effect.due_ns > t_ns for effect in effects if isinstance(effect, WakeAt))
        times.extend(effect.t_ns for effect in effects)
        assert all(effect.payload in (GpioIn(21, 0), GpioIn(21, 1)) for effect in inputs(effects))
    assert times == sorted(times)
