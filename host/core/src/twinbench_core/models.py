"""Pure GPIO devices and the contract for user-written models.

A model is immutable configuration with a ``pin`` binding and a pure
``step(state, event, t_ns) -> (new_state, effects)`` method (see ``Model``).
State must be a frozen, slots dataclass; no instance stores mutable state.
Use target nanoseconds, in nondecreasing order. For a received ``Frame``, pass
its own ``t_ns``. Actions use an explicitly supplied estimate of target time.

The shell interprets effects in tuple order: ``Send`` becomes a link ``Frame``
with a shell-assigned seq; ``Display`` updates the board; ``WakeAt`` requests
a ``Tick`` at its due_ns. Every effect's t_ns is the step time, so effect
timestamps stay nondecreasing across steps; a wakeup's due_ns is >= t_ns.
Keep future transitions in state and emit Send only when due. A late Tick
emits at its supplied time, never backdates an input. Old wakeups are harmless;
the shell may coalesce them, but must service the earliest outstanding wakeup.
GPIO_IN tie order is effect order, as required by LINK.md. Display is model
intent, not proof of target application: use INPUT_APPLIED for that evidence.
ScheduledInput is an additive exception for target-scheduled waveforms: queue
it with due_ns as the frame timestamp, retaining t_ns as decision time. The
session sends future inputs within its INPUT_APPLIED window. It does not
change Send or require a host wakeup for each future edge.

Minimal custom sensor (no registration or inheritance needed)::

    @dataclass(slots=True, frozen=True)
    class SensorState:
        high: bool = False

    @dataclass(slots=True, frozen=True)
    class Sensor:
        pin: int

        def step(self, state: SensorState, event: bool, t_ns: int
                 ) -> tuple[SensorState, Effects]:
            if event == state.high:
                return state, ()
            return SensorState(event), (
                Send(t_ns, GpioIn(self.pin, int(event))),
                Display(t_ns, self.pin, event),
            )

``sensor: Model[SensorState, bool] = Sensor(21)`` satisfies the protocol.
Import dataclass from dataclasses, GpioIn from twinbench_core.link, and
Model/Effects/Send/Display from this module. The shell owns state, clocks,
transport, session/seq checks and scheduling; a model owns only device logic.

I2C devices use the additive I2cModel protocol with bus/address instead of pin.
They reuse Frame/I2cRequest/I2cResponse and Effects. I2cReply preserves request
seq; I2cDisplay observations carry a bus binding instead of a GPIO pin.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, fields, is_dataclass, replace
from math import ceil, isfinite
from typing import ClassVar, Final, Literal, Protocol, cast, get_type_hints

from twinbench_core.link import (
    GPIO_COUNT,
    I2C_MAX_DATA,
    PWM_RANGE,
    Frame,
    GpioIn,
    GpioOut,
    I2cRequest,
    I2cResponse,
    Notice,
    Payload,
    Phys,
    Pwm,
)

# Wire values from protocol/LINK.md: GPIO_IN, NOTICE, GPIO_OUT and PWM modes.
RELEASE: Final = 2
INPUT_APPLIED: Final = 1
OUTPUT: Final = 1
PWM_MS: Final = 1
PWM_BALANCED: Final = 2


@dataclass(slots=True, frozen=True)
class Press:
    """Close a button contact."""


@dataclass(slots=True, frozen=True)
class Release:
    """Open a button contact, returning the input to the target's pull."""


@dataclass(slots=True, frozen=True)
class Motion:
    """Trigger or retrigger a PIR hold interval."""


@dataclass(slots=True, frozen=True)
class Tick:
    """Service due transitions at the explicitly supplied target time."""


@dataclass(slots=True, frozen=True)
class Rotate:
    """Turn by complete quadrature cycles, positive clockwise in the sample."""

    steps: int
    direction: Literal["cw", "ccw"]

    def __post_init__(self) -> None:
        if type(self.steps) is not int or not 1 <= self.steps <= 16:
            raise ValueError("rotate.steps: expected an integer in [1, 16]")
        if self.direction not in ("cw", "ccw"):
            raise ValueError("rotate.direction: expected cw or ccw")


type ModelInput = Frame | Press | Release | Motion | Tick | Rotate


@dataclass(slots=True, frozen=True)
class Send:
    """Send this existing link payload at t_ns; the shell assigns seq/version."""

    t_ns: int
    payload: Payload


@dataclass(slots=True, frozen=True)
class ScheduledInput:
    """Queue with due_ns in the frame header; the target schedules the edge.

    t_ns is the model decision time. Unlike Send, due_ns may be in the future.
    Arrival order breaks equal-time ties. No host wakeup drives these edges.
    """

    t_ns: int
    due_ns: int
    payload: GpioIn


@dataclass(slots=True, frozen=True)
class Display:
    """Show a device's boolean state (lit, pressed or motion-active) on its pin."""

    t_ns: int
    pin: int
    value: bool


@dataclass(slots=True, frozen=True)
class WakeAt:
    """At t_ns, ask the shell to call step with Tick at target due_ns.

    t_ns records when the request was made; due_ns is the future deadline.
    This separates the monotonic effect timeline from scheduled target time.
    """

    t_ns: int
    due_ns: int


@dataclass(slots=True, frozen=True)
class I2cReply:
    """Reply with an existing link payload, echoing the request seq (not Send).

    The shell sends Frame(seq, t_ns, payload) on the requesting connection;
    it must not allocate a new outgoing seq. OK data has exactly read_len
    bytes; NAK has none. These immediate models complete at the step time.
    """

    t_ns: int
    seq: int
    payload: I2cResponse


@dataclass(slots=True, frozen=True)
class I2cDisplay:
    """Board observation bound to a bus/address, without a fictitious GPIO pin.

    Subclasses add numeric readings or text, like GPIO Display subclasses.
    value means a valid reading or an enabled LCD; it is not bus evidence.
    """

    t_ns: int
    bus: int
    address: int
    value: bool


type Effect = Send | Display | WakeAt | I2cReply | I2cDisplay | ScheduledInput
type Effects = tuple[Effect, ...]


class Model[State, Event](Protocol):
    """Structural boundary for GPIO devices; State is a frozen slots dataclass.

    Implement a read-only GPIO pin binding (0 <= pin < GPIO_COUNT) and step.
    Return a new state and an ordered immutable effect tuple, without I/O,
    clocks, randomness or mutation. Ignore irrelevant inputs. Inputs and
    effects may reuse any link Payload, so future bus devices need no codec
    copies. Event is generic to allow custom device actions.
    """

    @property
    def pin(self) -> int: ...

    def step(self, state: State, event: Event, t_ns: int) -> tuple[State, Effects]: ...


class I2cModel[State, Event](Protocol):
    """Additive bus counterpart to Model; immutable config and frozen slots state.

    bus is 0..255, address is an unshifted 7-bit value (0..127). step consumes
    a Frame containing I2cRequest and returns Effects, including I2cReply.
    Other inputs and bindings are ignored. The router alone sends NAK when
    no binding exists. Use frame.t_ns and nondecreasing target time, as for
    Model. Malformed caller-built requests at this binding get NAK without
    device changes (apart from t_ns); invalid time still raises ValueError.
    Both stop=0/1 are accepted; device state persists across STOP boundaries.
    No codec, transport, clock or mutable device state belongs in a model.

    Example: device: I2cModel[Sht3xState, ModelInput] = Sht3x(bus=1, address=0x44).
    The shell owns Sht3xState() and handles I2cReply before sending a frame.
    """

    @property
    def bus(self) -> int: ...

    @property
    def address(self) -> int: ...

    def step(self, state: State, event: Event, t_ns: int) -> tuple[State, Effects]: ...


def _pin(pin: int) -> None:
    if type(pin) is not int or not 0 <= pin < GPIO_COUNT:
        raise ValueError("model: pin out of range")


def _timestamp(t_ns: int) -> None:
    if type(t_ns) is not int or not 0 <= t_ns < 2**64:
        raise ValueError("model: target timestamp out of range")


def _step_time(previous_ns: int, event: ModelInput, t_ns: int) -> None:
    _timestamp(t_ns)
    if t_ns < previous_ns:
        raise ValueError("model: target time moved backwards")
    if isinstance(event, Frame) and event.t_ns != t_ns:
        raise ValueError("model: use the frame's target timestamp")


HCSR04_MIN_MM: Final = 20
HCSR04_MAX_MM: Final = 4000
DISTANCE_MM: Final = 1


def _distance_mm(value: int) -> None:
    if type(value) is not int or not HCSR04_MIN_MM <= value <= HCSR04_MAX_MM:
        raise ValueError("hcsr04: distance_mm must be an integer in [20, 4000]")


@dataclass(slots=True, frozen=True)
class SetDistance:
    """Set the HC-SR04's slow physical state in integer millimetres."""

    distance_mm: int

    def __post_init__(self) -> None:
        _distance_mm(self.distance_mm)


@dataclass(slots=True, frozen=True)
class Hcsr04State:
    """Session-local distance and target echo evidence; reset on reconnect."""

    t_ns: int = 0
    distance_mm: int | None = None
    configured_mm: int | None = None
    trigger_snapshot: GpioOut | None = None
    pending: bool = False
    rise_ns: int | None = None
    echo_us: float | None = None
    measured_mm: float | None = None


@dataclass(slots=True, frozen=True)
class Hcsr04Display(Display):
    """Requested distance and last complete target echo, None until measured."""

    distance_mm: int
    echo_us: float | None
    measured_mm: float | None


@dataclass(slots=True, frozen=True)
class Hcsr04:
    """Slow PHYS state; the target alone generates echo edges.

    Pins match the pinned ultrasonic sample. Range 20..4000 mm comes from
    the ElecFreaks HC-SR04 datasheet, p.1:
    https://cdn.sparkfun.com/datasheets/Sensors/Proximity/HCSR04.pdf
    measured_mm uses the sample's 0.0343 cm/us, not the datasheet's 340 m/s.

    Start each connection with Hcsr04State() and step at target time after
    PHYS negotiation; the first step emits PHYS. SetDistance changes state;
    replacing the configuration's distance_mm also applies on the next step.
    Repeating a value emits nothing. No host timers or GPIO_IN are needed.

    Consume GPIO_OUT on trigger, then local INPUT_APPLIED (related_seq=0)
    on echo. A HIGH-to-LOW OUTPUT transition opens one measurement. Only a
    strictly later rise/fall pair completes it. Repeated HIGH, premature LOW
    or tied edges discard the pending pair. Retriggers while pending are
    ignored, as on the target. Incomplete pairs retain the last measurement.
    Frame timestamps must be nondecreasing, as for every Model; reversed
    target time raises ValueError. Host arrival times are never accepted.
    """

    trigger: int = 13
    echo: int = 25
    distance_mm: int = 1000

    @property
    def pin(self) -> int:
        return self.trigger

    def __post_init__(self) -> None:
        _pin(self.trigger)
        _pin(self.echo)
        if self.trigger == self.echo:
            raise ValueError("hcsr04: trigger and echo pins must be distinct")
        _distance_mm(self.distance_mm)

    def step(self, state: Hcsr04State, event: object, t_ns: int) -> tuple[Hcsr04State, Effects]:
        if not isinstance(event, (Frame, Press, Release, Motion, Tick, SetDistance)):
            raise ValueError("hcsr04: unsupported control event; model faults are not modeled in this version")
        _step_time(state.t_ns, event if isinstance(event, Frame) else Tick(), t_ns)
        distance = self.distance_mm if state.configured_mm != self.distance_mm else state.distance_mm
        if isinstance(event, SetDistance):
            distance = event.distance_mm
        assert distance is not None
        updated = replace(state, t_ns=t_ns, distance_mm=distance, configured_mm=self.distance_mm)
        effects: Effects = ()
        changed = distance != state.distance_mm
        if changed:
            effects = (Send(t_ns, Phys(self.trigger, DISTANCE_MM, distance)),)
        measured = False
        if isinstance(event, Frame):
            payload = event.payload
            if isinstance(payload, GpioOut) and payload.pin == self.trigger:
                previous = state.trigger_snapshot
                falling = (
                    previous is not None
                    and previous.select == payload.select == OUTPUT
                    and previous.level == 1
                    and payload.level == 0
                )
                updated = replace(updated, trigger_snapshot=payload)
                if falling and not state.pending:
                    updated = replace(updated, pending=True, rise_ns=None)
            elif (
                isinstance(payload, Notice)
                and payload.kind == INPUT_APPLIED
                and payload.pin == self.echo
                and payload.related_seq == 0
                and state.pending
            ):
                if payload.level == 1 and state.rise_ns is None:
                    updated = replace(updated, rise_ns=event.t_ns)
                else:
                    updated = replace(updated, pending=False, rise_ns=None)
                    if payload.level == 0 and state.rise_ns is not None and event.t_ns > state.rise_ns:
                        echo_us = (event.t_ns - state.rise_ns) / 1000
                        updated = replace(updated, echo_us=echo_us, measured_mm=echo_us * 0.0343 * 10 / 2)
                        measured = True
        if changed or measured:
            effects += (
                Hcsr04Display(
                    t_ns, self.trigger, updated.echo_us is not None, distance, updated.echo_us, updated.measured_mm
                ),
            )
        return updated, effects


@dataclass(slots=True, frozen=True)
class LedState:
    """Last target GPIO_OUT snapshot; None means no observation yet."""

    t_ns: int = 0
    snapshot: GpioOut | None = None

    @property
    def lit(self) -> bool:
        """An active-high LED lights only on a HIGH pin selected as OUTPUT."""
        return self.snapshot is not None and self.snapshot.select == OUTPUT and self.snapshot.level == 1


@dataclass(slots=True, frozen=True)
class Led:
    """Active-high GPIO LED; pin 16 matches the official led-button sample.

    Consume complete GPIO_OUT snapshots, preserving level/select/pull. Other
    pins and payloads (including PWM) are ignored; PWM devices are separate.
    """

    pin: int = 16

    def __post_init__(self) -> None:
        _pin(self.pin)

    def step(self, state: LedState, event: ModelInput, t_ns: int) -> tuple[LedState, Effects]:
        _step_time(state.t_ns, event, t_ns)
        updated = replace(state, t_ns=t_ns)
        if isinstance(event, Frame) and isinstance(event.payload, GpioOut) and event.payload.pin == self.pin:
            updated = LedState(t_ns, event.payload)
            if updated.snapshot != state.snapshot:
                return updated, (Display(t_ns, self.pin, updated.lit),)
        return updated, ()


@dataclass(slots=True, frozen=True)
class ButtonState:
    """Contact intent, requested drive and pending (target time, level) edges.

    snapshot retains the complete target GPIO_OUT, including its pull.
    applied retains the latest INPUT_APPLIED evidence; drive is only intent.
    """

    t_ns: int = 0
    pressed: bool = False
    drive: int = RELEASE
    pending: tuple[tuple[int, int], ...] = ()
    snapshot: GpioOut | None = None
    applied: Frame | None = None


@dataclass(slots=True, frozen=True)
class Button:
    """Button to GND (contact_level=0) or 3V3 (1); release always sends RELEASE.

    Pin 20 and a GND contact match led-button, which configures pull UP.
    A 3V3 contact normally uses target pull DOWN. Do not hardcode the released
    voltage: GPIO_IN RELEASE lets target pull changes take effect immediately.
    Repeated Press/Release is idempotent. The application owns debouncing.

    bounce_ns is an even-length tuple of strictly increasing positive offsets,
    e.g. (1_000_000, 2_000_000). The first edge occurs immediately; subsequent
    edges alternate old/new stable intentions, ending at the desired drive. Default ()
    disables bounce. An opposite action cancels pending edges and starts from
    the previous stable intention (contact_level if pressed, RELEASE otherwise).
    Each bounce edge is emitted only when due via WakeAt -> Tick. LINK.md allows
    deferred GPIO_IN with future t_ns; this model does not use that mechanism.
    """

    pin: int = 20
    contact_level: int = 0
    bounce_ns: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        _pin(self.pin)
        if type(self.contact_level) is not int or self.contact_level not in (0, 1):
            raise ValueError("button: contact level must be LOW or HIGH")
        if type(self.bounce_ns) is not tuple or len(self.bounce_ns) % 2:
            raise ValueError("button: bounce offsets must be an even-length tuple")
        previous = 0
        for offset in self.bounce_ns:
            _timestamp(offset)
            if offset <= previous:
                raise ValueError("button: bounce offsets must increase strictly")
            previous = offset

    def step(self, state: ButtonState, event: ModelInput, t_ns: int) -> tuple[ButtonState, Effects]:
        _step_time(state.t_ns, event, t_ns)
        effects: list[Effect] = []
        drive = state.drive
        pending: list[tuple[int, int]] = []
        for due_ns, level in state.pending:
            if due_ns <= t_ns:
                drive = level
                effects.append(Send(t_ns, GpioIn(self.pin, level)))
            else:
                pending.append((due_ns, level))
        updated = replace(state, t_ns=t_ns, drive=drive, pending=tuple(pending))
        if isinstance(event, Frame):
            payload = event.payload
            if isinstance(payload, GpioOut) and payload.pin == self.pin:
                updated = replace(updated, snapshot=payload)
            elif isinstance(payload, Notice) and payload.kind == INPUT_APPLIED and payload.pin == self.pin:
                updated = replace(updated, applied=event)
        elif isinstance(event, (Press, Release)):
            pressed = isinstance(event, Press)
            if pressed != state.pressed:
                previous = self.contact_level if state.pressed else RELEASE
                desired = self.contact_level if pressed else RELEASE
                edges = tuple(
                    (t_ns + offset, previous if index % 2 == 0 else desired)
                    for index, offset in enumerate(self.bounce_ns)
                )
                if edges:
                    _timestamp(edges[-1][0])
                updated = replace(updated, pressed=pressed, drive=desired, pending=edges)
                effects.extend((Send(t_ns, GpioIn(self.pin, desired)), Display(t_ns, self.pin, pressed)))
        if updated.pending:
            effects.append(WakeAt(t_ns, updated.pending[0][0]))
        return updated, tuple(effects)


@dataclass(slots=True, frozen=True)
class PirState:
    """Requested PIR HIGH interval; until_ns=None means LOW/inactive."""

    t_ns: int = 0
    until_ns: int | None = None
    applied: Frame | None = None

    @property
    def active(self) -> bool:
        return self.until_ns is not None


@dataclass(slots=True, frozen=True)
class Pir:
    """Actively driven PIR on pin 21 (official pir-sensor sample).

    Motion sends HIGH and holds for hold_ns (>0, default one second).
    Motion during a hold extends it to t_ns + hold_ns. Expiration sends LOW,
    never RELEASE: the sensor drives its line without a target pull. Every
    step services expiration before its input, so Motion exactly at expiration
    produces LOW then HIGH at that same timestamp. A late wakeup uses its actual
    step time. INPUT_APPLIED is retained as actual target evidence.
    """

    pin: int = 21
    hold_ns: int = 1_000_000_000

    def __post_init__(self) -> None:
        _pin(self.pin)
        _timestamp(self.hold_ns)
        if self.hold_ns == 0:
            raise ValueError("pir: hold must be positive")

    def step(self, state: PirState, event: ModelInput, t_ns: int) -> tuple[PirState, Effects]:
        _step_time(state.t_ns, event, t_ns)
        effects: list[Effect] = []
        updated = replace(state, t_ns=t_ns)
        if updated.until_ns is not None and updated.until_ns <= t_ns:
            updated = replace(updated, until_ns=None)
            effects.extend((Send(t_ns, GpioIn(self.pin, 0)), Display(t_ns, self.pin, False)))
        if isinstance(event, Motion):
            deadline = t_ns + self.hold_ns
            _timestamp(deadline)
            if not updated.active:
                effects.extend((Send(t_ns, GpioIn(self.pin, 1)), Display(t_ns, self.pin, True)))
            updated = replace(updated, until_ns=deadline)
        elif isinstance(event, Frame) and isinstance(event.payload, Notice):
            if event.payload.kind == INPUT_APPLIED and event.payload.pin == self.pin:
                updated = replace(updated, applied=event)
        if updated.until_ns is not None:
            effects.append(WakeAt(t_ns, updated.until_ns))
        return updated, tuple(effects)


def _valid_pwm(pwm: Pwm) -> bool:
    return (
        0 <= pwm.pin < GPIO_COUNT
        and pwm.range == PWM_RANGE
        and 0 <= pwm.duty <= pwm.range
        and 0 < pwm.frequency_hz < 2**32
        and pwm.mode in (PWM_MS, PWM_BALANCED)
    )


@dataclass(slots=True, frozen=True)
class Sg90State:
    """Last PWM observation; GPIO select is not evidence of PWM setup."""

    t_ns: int = 0
    pwm: Pwm | None = None

    @property
    def pulse_us(self) -> float | None:
        """Contiguous HIGH pulse in microseconds; None for off/full/BALANCED."""
        pwm = self.pwm
        if pwm is None or not _valid_pwm(pwm) or pwm.mode != PWM_MS or pwm.duty in (0, pwm.range):
            return None
        return pwm.duty * 1_000_000 / (pwm.range * pwm.frequency_hz)

    @property
    def angle_deg(self) -> float | None:
        """Commanded 0..180 degrees, clamped for pulses outside 500..2500 us."""
        pulse = self.pulse_us
        return None if pulse is None else min(180.0, max(0.0, (pulse - 500) * 180 / 2000))


@dataclass(slots=True, frozen=True)
class Sg90Display(Display):
    """Display extension: value means known angle; numeric fields carry intent."""

    angle_deg: float | None
    pulse_us: float | None


@dataclass(slots=True, frozen=True)
class Sg90:
    """180-degree SG90 on GPIO18, calibrated for the official servo sample.

    The sample uses MS at 50 Hz, with 2.5..12.5% duty for 0..180 degrees.
    The 500/1500/2500 us calibration is documented by Smarthon, sections
    13.2-13.3: https://smarthon-docs-en.readthedocs.io/en/latest/Sensors_and_actuators/Servo.html
    It describes this 180-degree variant, not every servo sold as SG90.
    Angle is instantaneous command intent, without inertia or travel time.
    Out-of-range pulses clamp; off, full-on and BALANCED have no known angle.
    Consume only valid link-v1 PWM on pin; ignore GPIO_OUT, other events and
    malformed caller-built PWM. A changed PWM emits Sg90Display (a Display);
    duplicate PWM is silent. Time follows Model's target timestamp contract.
    """

    pin: int = 18

    def __post_init__(self) -> None:
        _pin(self.pin)

    def step(self, state: Sg90State, event: ModelInput, t_ns: int) -> tuple[Sg90State, Effects]:
        _step_time(state.t_ns, event, t_ns)
        updated = replace(state, t_ns=t_ns)
        if isinstance(event, Frame) and isinstance(event.payload, Pwm):
            pwm = event.payload
            if pwm.pin == self.pin and _valid_pwm(pwm) and pwm != state.pwm:
                updated = Sg90State(t_ns, pwm)
                return updated, (
                    Sg90Display(t_ns, self.pin, updated.angle_deg is not None, updated.angle_deg, updated.pulse_us),
                )
        return updated, ()


@dataclass(slots=True, frozen=True)
class MotorDrive:
    """Chassis direction and normalized drive command (0..1), not shaft RPM.

    Coast and brake have speed=0. No inertia, load or nSLEEP wake-up is modeled.
    """

    direction: Literal["coast", "forward", "reverse", "brake"] = "coast"
    speed: float = 0.0


@dataclass(slots=True, frozen=True)
class Drv8833State:
    """Enable PWM, observed direction GPIOs and derived right/left commands."""

    t_ns: int = 0
    pwm: Pwm | None = None
    gpio: tuple[GpioOut, ...] = ()
    right: MotorDrive = MotorDrive()
    left: MotorDrive = MotorDrive()


@dataclass(slots=True, frozen=True)
class Drv8833Display(Display):
    """Display extension: value means either motor is driven; fields give commands."""

    right: MotorDrive
    left: MotorDrive


def _motor_drive(in1: bool, in2: bool, enable: float, reverse: bool) -> MotorDrive:
    if enable == 0 or not (in1 or in2):
        return MotorDrive()
    if in1 and in2:
        return MotorDrive("brake")
    return MotorDrive("forward" if in1 != reverse else "reverse", enable)


@dataclass(slots=True, frozen=True)
class Drv8833:
    """Dual motor command model for the official motor-controller wiring.

    pin is the common enable/nSLEEP PWM18, right_pins are AIN1/2 (10,9),
    left_pins are BIN1/2 (8,11). reverse_left accounts for reversed left wiring.
    Direction uses TI DRV8833 Rev.E table 1 (00 coast, 10 forward, 01 reverse,
    11 brake): https://www.ti.com/lit/ds/symlink/drv8833.pdf
    Missing/non-OUTPUT control pins are LOW (internal pulldowns). Enable is
    taken only from PWM, independent of GPIO_OUT select or latch on pin.
    duty/range scales drive; zero/unknown enable gives coast, even with 11.
    Both MS and BALANCED have the same mean drive command. This ideal command
    model does not predict physical speed or the nSLEEP wake-up delay (up to
    1 ms per the datasheet); PWM on nSLEEP is the sample's wiring, not table 2's
    PWM on xIN1/2. No carrier edges are synthesized.
    Changed relevant snapshots emit Drv8833Display (a Display); duplicates,
    unrelated events and malformed caller-built PWM are silent. Use target
    timestamps as for Model. State and effects are immutable and perform no I/O.
    """

    pin: int = 18
    right_pins: tuple[int, int] = (10, 9)
    left_pins: tuple[int, int] = (8, 11)
    reverse_left: bool = True

    def __post_init__(self) -> None:
        if (
            type(self.right_pins) is not tuple
            or type(self.left_pins) is not tuple
            or len(self.right_pins) != 2
            or len(self.left_pins) != 2
            or type(self.reverse_left) is not bool
        ):
            raise ValueError("drv8833: expected two pin pairs and a boolean orientation")
        pins = (self.pin, *self.right_pins, *self.left_pins)
        for pin in pins:
            _pin(pin)
        if len(set(pins)) != len(pins):
            raise ValueError("drv8833: pin bindings must be distinct")

    def step(self, state: Drv8833State, event: ModelInput, t_ns: int) -> tuple[Drv8833State, Effects]:
        _step_time(state.t_ns, event, t_ns)
        updated = replace(state, t_ns=t_ns)
        if not isinstance(event, Frame):
            return updated, ()
        payload = event.payload
        if isinstance(payload, Pwm) and payload.pin == self.pin and _valid_pwm(payload):
            updated = replace(updated, pwm=payload)
        elif isinstance(payload, GpioOut) and payload.pin in (*self.right_pins, *self.left_pins):
            gpio = [snapshot for snapshot in state.gpio if snapshot.pin != payload.pin]
            gpio.append(payload)
            updated = replace(updated, gpio=tuple(sorted(gpio, key=lambda snapshot: snapshot.pin)))
        if (updated.pwm, updated.gpio) == (state.pwm, state.gpio):
            return updated, ()
        enable = 0.0 if updated.pwm is None else updated.pwm.duty / updated.pwm.range
        high = {snapshot.pin for snapshot in updated.gpio if snapshot.select == OUTPUT and snapshot.level == 1}
        updated = replace(
            updated,
            right=_motor_drive(self.right_pins[0] in high, self.right_pins[1] in high, enable, False),
            left=_motor_drive(self.left_pins[0] in high, self.left_pins[1] in high, enable, self.reverse_left),
        )
        return updated, (
            Drv8833Display(
                t_ns, self.pin, updated.right.speed > 0 or updated.left.speed > 0, updated.right, updated.left
            ),
        )


def _i2c_binding(bus: int, address: int) -> None:
    if type(bus) is not int or not 0 <= bus <= 255:
        raise ValueError("model: I2C bus out of range")
    if type(address) is not int or not 0 <= address <= 127:
        raise ValueError("model: I2C address out of range")


def _i2c_request(event: ModelInput, bus: int, address: int) -> I2cRequest | None:
    if (
        isinstance(event, Frame)
        and isinstance(event.payload, I2cRequest)
        and event.payload.bus == bus
        and event.payload.address == address
    ):
        return event.payload
    return None


def _valid_i2c(request: I2cRequest) -> bool:
    return (
        type(request.bus) is int
        and type(request.address) is int
        and type(request.stop) is int
        and request.stop in (0, 1)
        and type(request.read_len) is int
        and 0 <= request.read_len <= I2C_MAX_DATA
        and type(request.data) is bytes
        and len(request.data) <= I2C_MAX_DATA
        and (request.read_len > 0 or bool(request.data))
    )


def _i2c_reply(event: ModelInput, t_ns: int, data: bytes | None = None) -> I2cReply:
    assert isinstance(event, Frame)
    # LINK.md: status 0=OK, 1=NAK; None distinguishes NAK from a write ACK.
    return I2cReply(t_ns, event.seq, I2cResponse(1 if data is None else 0, b"" if data is None else data))


type Reading = int | float | bool | str
type ReadingType = type[int] | type[float] | type[bool] | type[str]


class ModelError(ValueError):
    """Invalid user model execution, distinct from an intentional device NAK."""


class _DataclassParams(Protocol):
    frozen: bool


class _Dataclass(Protocol):
    __dataclass_params__: _DataclassParams


def _frozen_slots(value: object) -> bool:
    params = cast(_Dataclass, value).__dataclass_params__
    return params.frozen and not hasattr(value, "__dict__")


def _immutable(value: object) -> bool:
    if value is None or type(value) in (int, float, bool, str, bytes):
        return True
    if isinstance(value, (tuple, frozenset)):
        return all(_immutable(item) for item in cast(tuple[object, ...] | frozenset[object], value))
    if is_dataclass(value) and not isinstance(value, type):
        return _frozen_slots(value) and all(_immutable(getattr(value, field.name)) for field in fields(value))
    return False


def custom_value(value: object, expected: ReadingType) -> Reading:
    """Validate a simple configuration/reading value without coercing bool to int."""
    if type(value) is not expected and not (expected is float and type(value) is int):
        raise ValueError(f"expected {expected.__name__}")
    if isinstance(value, float) and not isfinite(value):
        raise ValueError("expected a finite number")
    return value


@dataclass(slots=True, frozen=True)
class I2cTransaction:
    """reply=None means NAK; b'' acknowledges a write. State must be immutable."""

    reply: bytes | None
    state: object
    readings: dict[str, Reading]


@dataclass(slots=True, frozen=True)
class CustomI2cState:
    t_ns: int = 0
    user: object = None


@dataclass(slots=True, frozen=True)
class CustomI2cDisplay(I2cDisplay):
    readings: tuple[tuple[str, Reading], ...]


@dataclass(slots=True, frozen=True)
class CustomI2c(ABC):
    """Pure extension point: frozen slots configuration and one transaction method.

    Declare initial_state and reading_types as ClassVars. reading_types contains
    (name, int/float/bool/str) pairs; omitted readings remain missing evidence.
    Configuration fields may only use those same four simple annotations.
    """

    bus: int
    address: int
    initial_state: ClassVar[object] = None
    reading_types: ClassVar[tuple[tuple[str, ReadingType], ...]] = ()

    def __post_init__(self) -> None:
        self.validate()

    def config_types(self) -> dict[str, ReadingType]:
        hints = get_type_hints(type(self))
        result: dict[str, ReadingType] = {}
        for field in fields(self):
            if field.name in ("bus", "address"):
                continue
            annotation = hints.get(field.name)
            if annotation not in (int, float, bool, str) or not field.init:
                raise ValueError(f"{field.name}: configuration requires int, float, bool or str")
            result[field.name] = annotation
        return result

    def validate(self) -> None:
        _i2c_binding(self.bus, self.address)
        if not _frozen_slots(self):
            raise ValueError("custom model requires a frozen slots dataclass")
        for name, annotation in self.config_types().items():
            try:
                custom_value(getattr(self, name), annotation)
            except ValueError as error:
                raise ValueError(f"{name}: {error}") from error
        names: set[str] = set()
        if type(self.reading_types) is not tuple:
            raise ValueError("reading_types: expected an immutable tuple of (name, type) pairs")
        for name, annotation in self.reading_types:
            if type(name) is not str or not name.isidentifier() or name == "value" or name in names:
                raise ValueError("reading_types: expected unique reading identifiers other than value")
            if annotation not in (int, float, bool, str):
                raise ValueError("reading_types: expected int, float, bool or str")
            names.add(name)
        if not _immutable(self.initial_state):
            raise ValueError("initial_state: expected an immutable value")

    def start(self) -> CustomI2cState:
        self.validate()
        return CustomI2cState(user=self.initial_state)

    @abstractmethod
    def transact(self, written: bytes, read_len: int, t_ns: int, state: object) -> I2cTransaction:
        """Return reply, new immutable state and declared readings; perform no I/O."""
        raise NotImplementedError

    def step(self, state: CustomI2cState, event: object, t_ns: int) -> tuple[CustomI2cState, Effects]:
        if not isinstance(event, (Frame, Press, Release, Motion, Tick, Rotate)):
            raise ValueError("custom: model faults are not modeled in this version")
        _step_time(state.t_ns, event, t_ns)
        updated = replace(state, t_ns=t_ns)
        request = _i2c_request(event, self.bus, self.address)
        if request is None:
            return updated, ()
        if not _valid_i2c(request):
            return updated, (_i2c_reply(event, t_ns),)
        try:
            result: object = self.transact(request.data, request.read_len, t_ns, state.user)
            if type(result) is not I2cTransaction:
                raise ValueError("transact must return I2cTransaction")
            if result.reply is not None and (type(result.reply) is not bytes or len(result.reply) != request.read_len):
                raise ValueError(f"reply must contain exactly {request.read_len} bytes or be None (NAK)")
            if not _immutable(result.state):
                raise ValueError("state must be immutable")
            if type(result.readings) is not dict:
                raise ValueError("readings must be a dict")
            declared = dict(self.reading_types)
            for name, value in result.readings.items():
                if name not in declared:
                    raise ValueError(f"unknown reading {name!r}")
                custom_value(value, declared[name])
            readings = tuple(sorted(result.readings.items()))
        except Exception as error:
            raise ModelError(f"{type(self).__name__}: {type(error).__name__}: {error}") from error
        effects: Effects = (_i2c_reply(event, t_ns, result.reply),)
        if readings:
            effects += (CustomI2cDisplay(t_ns, self.bus, self.address, True, readings),)
        return CustomI2cState(t_ns, result.state), effects


def sht3x_crc(data: bytes) -> int:
    """Sensirion SHT3x-DIS v7 table 20: CRC-8/31, init FF, no reflection/XOR.

    Each measurement word uses a separate CRC over its two big-endian bytes.
    Datasheet reference vector: BE EF -> 92.
    """
    crc = 0xFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ (0x31 if crc & 0x80 else 0)) & 0xFF
    return crc


@dataclass(slots=True, frozen=True)
class Sht3xState:
    """Single-shot result latched at the measurement command, consumed by read."""

    t_ns: int = 0
    pending: bytes = b""


@dataclass(slots=True, frozen=True)
class Sht3xDisplay(I2cDisplay):
    """Quantized temperature (C) and relative humidity (%RH)."""

    temperature_c: float
    humidity_pct: float


@dataclass(slots=True, frozen=True)
class Sht3x:
    """Ideal single-shot SHT3x, matching the official temp-humidity-sht3x sample.

    Accept write 30 93 (break), 30 A2 (reset), 2C 06 (measure), then read6.
    A combined 2C 06/read6 also works. Reset/break discard an unread result.
    Other commands, lengths or reads without a result NAK, leaving the device
    unchanged. Conversion is immediate; clock stretching, reset/conversion
    delays, noise and periodic modes are not simulated. Values are latched
    from this immutable host configuration when the command is accepted.

    Raw words are big-endian, each followed by CRC. Round to nearest count:
    T=-45+175*raw/65535, RH=100*raw/65535, so quantization error is at most
    175/(2*65535) C and 100/(2*65535) %RH (apart from floating-point rounding).
    Config ranges are the encodable -45..130 C and 0..100 %RH.
    Source: pinned sample and Sensirion SHT3x-DIS v7 sections 4.4/4.12/4.13:
    https://admin.sensirion.com/media/documents/213E6A3B/63A5A569/Datasheet_SHT3x_DIS.pdf
    2C06 enables clock stretching despite the sample's contrary comment.
    """

    bus: int = 1
    address: int = 0x44
    temperature_c: float = 25.0
    humidity_pct: float = 50.0

    def __post_init__(self) -> None:
        _i2c_binding(self.bus, self.address)
        if not -45 <= self.temperature_c <= 130 or not 0 <= self.humidity_pct <= 100:
            raise ValueError("sht3x: physical value out of range")

    def step(self, state: Sht3xState, event: ModelInput, t_ns: int) -> tuple[Sht3xState, Effects]:
        _step_time(state.t_ns, event, t_ns)
        updated = replace(state, t_ns=t_ns)
        request = _i2c_request(event, self.bus, self.address)
        if request is None:
            return updated, ()
        if not _valid_i2c(request):
            return updated, (_i2c_reply(event, t_ns),)
        if request.data in (b"\x30\x93", b"\x30\xa2") and request.read_len == 0:
            return Sht3xState(t_ns), (_i2c_reply(event, t_ns, b""),)
        effects: Effects = ()
        if request.data == b"\x2c\x06" and request.read_len in (0, 6):
            raw_t = round((self.temperature_c + 45) * 65535 / 175)
            raw_rh = round(self.humidity_pct * 65535 / 100)
            temp = raw_t.to_bytes(2, "big")
            humidity = raw_rh.to_bytes(2, "big")
            updated = Sht3xState(t_ns, temp + bytes((sht3x_crc(temp),)) + humidity + bytes((sht3x_crc(humidity),)))
            effects = (
                Sht3xDisplay(t_ns, self.bus, self.address, True, -45 + 175 * raw_t / 65535, 100 * raw_rh / 65535),
            )
        elif request.data or request.read_len != 6 or not state.pending:
            return updated, (_i2c_reply(event, t_ns),)
        data = updated.pending if request.read_len else b""
        if request.read_len:
            updated = replace(updated, pending=b"")
        return updated, (_i2c_reply(event, t_ns, data), *effects)


@dataclass(slots=True, frozen=True)
class Bh1750State:
    """Power and continuous high-resolution mode, independent of GPIO state."""

    t_ns: int = 0
    powered: bool = False
    measuring: bool = False


@dataclass(slots=True, frozen=True)
class Bh1750Display(I2cDisplay):
    """Quantized illuminance in lux, before the C sample's integer truncation."""

    illuminance_lux: float


@dataclass(slots=True, frozen=True)
class Bh1750:
    """Ideal BH1750 at default MTreg=69 for light-sensor-bh-1750.

    Accept one-byte 00 (power down), 01 (power on), 10 (continuous H mode).
    10 also powers on: the sample omits 01, as allowed by ROHM's measurement
    procedure. read2 is allowed only in continuous H mode; combined 10/read2
    works too. Other commands/lengths NAK without changing the device.
    No conversion latency/noise is modeled. Each read samples host lux anew.
    Encode ceil(lux*1.2), capped at 65535, as a big-endian word. Decoded lux
    rounds upward by less than 1/1.2 lux (apart from floating-point rounding).
    Config spans 0..65535/1.2 lux; the sample's int(raw/1.2) prints every
    integer host value 0..54612 exactly. Other modes/MTreg are omitted.
    Source: pinned sample and ROHM BH1750FVI Rev.D pp.4/5/7/11:
    https://www.mouser.com/datasheet/2/348/bh1750fvi-e-186247.pdf
    """

    bus: int = 1
    address: int = 0x23
    illuminance_lux: float = 100.0

    def __post_init__(self) -> None:
        _i2c_binding(self.bus, self.address)
        if not 0 <= self.illuminance_lux <= 65535 / 1.2:
            raise ValueError("bh1750: illuminance out of range")

    def step(self, state: Bh1750State, event: ModelInput, t_ns: int) -> tuple[Bh1750State, Effects]:
        _step_time(state.t_ns, event, t_ns)
        updated = replace(state, t_ns=t_ns)
        request = _i2c_request(event, self.bus, self.address)
        if request is None:
            return updated, ()
        if not _valid_i2c(request):
            return updated, (_i2c_reply(event, t_ns),)
        if request.data in (b"\x00", b"\x01") and request.read_len == 0:
            return Bh1750State(t_ns, request.data == b"\x01"), (_i2c_reply(event, t_ns, b""),)
        if request.data == b"\x10" and request.read_len in (0, 2):
            updated = Bh1750State(t_ns, True, True)
        elif request.data or request.read_len != 2 or not state.measuring:
            return updated, (_i2c_reply(event, t_ns),)
        if not request.read_len:
            return updated, (_i2c_reply(event, t_ns, b""),)
        raw = min(65535, ceil(self.illuminance_lux * 1.2))
        return updated, (
            _i2c_reply(event, t_ns, raw.to_bytes(2, "big")),
            Bh1750Display(t_ns, self.bus, self.address, True, raw / 1.2),
        )


@dataclass(slots=True, frozen=True)
class Lcd1602State:
    """PCF8574 output latch, HD44780 interface phase and 80-byte DDRAM.

    lines shows the two visible ASCII rows (blank when display_on=False);
    unsupported ROM/custom glyphs render as replacement characters. Backlight
    is independent of DDRAM/display enable. ddram_address is the LCD address
    counter, separate from the model's I2C address. high holds the first
    nibble's port value so RS cannot be mixed between halves of a byte.
    """

    t_ns: int = 0
    port: int = 0xFF
    four_bit: bool = False
    high: int | None = None
    ddram_address: int = 0
    increment: bool = True
    display_on: bool = False
    ddram: bytes = b" " * 80

    @property
    def backlight(self) -> bool:
        return bool(self.port & 0x08)

    @property
    def lines(self) -> tuple[str, str]:
        if not self.display_on:
            return " " * 16, " " * 16
        first = "".join(chr(byte) if 32 <= byte < 127 else "\ufffd" for byte in self.ddram[:16])
        second = "".join(chr(byte) if 32 <= byte < 127 else "\ufffd" for byte in self.ddram[40:56])
        return first, second


@dataclass(slots=True, frozen=True)
class Lcd1602Display(I2cDisplay):
    """Two fixed-width visible rows, display enable and separate backlight."""

    lines: tuple[str, str]
    backlight: bool


def _lcd_byte(state: Lcd1602State, byte: int, data: bool) -> Lcd1602State:
    if data:
        address = state.ddram_address
        if 0 <= address < 40 or 0x40 <= address < 0x68:
            index = address if address < 40 else address - 24
            ddram = state.ddram[:index] + bytes((byte,)) + state.ddram[index + 1 :]
            next_address = (address + (1 if state.increment else -1)) & 0x7F
            next_address = {0x28: 0x40, 0x68: 0, 0x7F: 0x67, 0x3F: 0x27}.get(next_address, next_address)
            return replace(state, ddram=ddram, ddram_address=next_address)
        return state
    if byte == 1:
        return replace(state, ddram=b" " * 80, ddram_address=0, increment=True)
    if byte in (2, 3):
        return replace(state, ddram_address=0)
    if byte & 0x80:
        return replace(state, ddram_address=byte & 0x7F)
    if byte & 0xE0 == 0x20:
        return replace(state, four_bit=not bool(byte & 0x10), high=None)
    if byte & 0xF8 == 8:
        return replace(state, display_on=bool(byte & 4))
    if byte & 0xFC == 4:
        return replace(state, increment=bool(byte & 2))
    return state


def _lcd_port(state: Lcd1602State, port: int) -> Lcd1602State:
    previous = state.port
    updated = replace(state, port=port)
    if not previous & 4 or port & 4 or previous & 2:
        return updated
    # Complete a write pulse using its high-phase data; electrical setup/hold is not simulated.
    if not state.four_bit:
        return _lcd_byte(updated, previous & 0xF0, bool(previous & 1))
    if state.high is None:
        return replace(updated, high=previous)
    updated = replace(updated, high=None)
    if (state.high & 1) != (previous & 1):
        return updated
    return _lcd_byte(updated, (state.high & 0xF0) | (previous >> 4), bool(previous & 1))


@dataclass(slots=True, frozen=True)
class Lcd1602:
    """Write-only LCD1602 on the sample's PCF8574 backpack, bus1/address27.

    P0=RS, P1=R/W, P2=E, P3=backlight, P4..7=DB4..7. Every I2C data byte
    changes the port, including the 00 prefix from smbus_write_byte_data.
    On E falling, use the preceding high-phase port value. No electrical
    setup/hold, busy times or delays are modeled. Reset starts in 8-bit mode;
    the sample's 3,3,3,2 nibbles enter 4-bit mode. Pair high then low nibble
    across transactions, requiring equal RS; R/W read pulses are ignored.

    Implement clear/home, increment/decrement entry mode, display on/off,
    function set and DDRAM writes (rows start at 00/40, 40 bytes per row).
    Other HD44780 instructions are ACKed and ignored; CGRAM, display/cursor
    shifts and glyph bitmaps are omitted. PCF writes of 1..512 bytes ACK;
    read phases, empty or oversized transfers and bad stop values NAK before
    any port change. No PCF register-address byte is stripped from writes.
    Sources: pinned lcd-1602 sample, NXP PCF8574 Rev.5 section 8.2 and Hitachi
    HD44780U Rev.0 table 6, figures 9/24 (high nibble first, 8->4-bit init):
    https://www.nxp.com/docs/en/data-sheet/PCF8574_PCF8574A.pdf
    https://www.sparkfun.com/datasheets/LCD/HD44780.pdf
    """

    bus: int = 1
    address: int = 0x27

    def __post_init__(self) -> None:
        _i2c_binding(self.bus, self.address)

    def step(self, state: Lcd1602State, event: ModelInput, t_ns: int) -> tuple[Lcd1602State, Effects]:
        _step_time(state.t_ns, event, t_ns)
        updated = replace(state, t_ns=t_ns)
        request = _i2c_request(event, self.bus, self.address)
        if request is None:
            return updated, ()
        if not _valid_i2c(request) or request.read_len:
            return updated, (_i2c_reply(event, t_ns),)
        for port in request.data:
            updated = _lcd_port(updated, port)
        effects: Effects = (_i2c_reply(event, t_ns, b""),)
        if (updated.lines, updated.backlight, updated.display_on) != (state.lines, state.backlight, state.display_on):
            effects += (
                Lcd1602Display(t_ns, self.bus, self.address, updated.display_on, updated.lines, updated.backlight),
            )
        return updated, effects


@dataclass(slots=True, frozen=True)
class Pcf8591State:
    """ADC pipeline survives STOP; DAC latch is separate from output enable."""

    t_ns: int = 0
    control: int = 0
    channel: int = 0
    previous: int = 0x80
    dac: int | None = None
    adc: int | None = None


@dataclass(slots=True, frozen=True)
class Pcf8591Display(I2cDisplay):
    analog_output: int | None
    output_enabled: bool
    adc: int | None


@dataclass(slots=True, frozen=True)
class Pcf8591:
    """Ideal single-ended ADC/DAC, NXP PCF8591 Rev.7 sections 8.1-8.4.

    https://www.nxp.com/docs/en/data-sheet/PCF8591.pdf
    A read first returns the previous conversion (POR: 0x80), then converts
    the selected channel while transmitting each byte. Auto-increment wraps
    3->0 after each conversion, including the last byte. A control write
    selects the channel anew without clearing the pipeline. Subsequent data
    bytes replace the DAC latch; bit 6 gates its visible output. It is None
    before the first DAC data write or while the output is disabled.
    Differential/mixed modes and reserved control bits NAK atomically. No
    voltage, noise, oscillator start-up or conversion latency is simulated.
    """

    bus: int = 1
    address: int = 0x48
    ain0: int = 0
    ain1: int = 0
    ain2: int = 0
    ain3: int = 0

    def __post_init__(self) -> None:
        _i2c_binding(self.bus, self.address)
        if not 0x48 <= self.address <= 0x4F:
            raise ValueError("pcf8591: address must be in [0x48, 0x4f]")
        for field in ("ain0", "ain1", "ain2", "ain3"):
            value = getattr(self, field)
            if type(value) is not int or not 0 <= value <= 255:
                raise ValueError(f"pcf8591: {field} must be an integer in [0, 255]")

    def step(self, state: Pcf8591State, event: object, t_ns: int) -> tuple[Pcf8591State, Effects]:
        if not isinstance(event, (Frame, Press, Release, Motion, Tick)):
            raise ValueError("pcf8591: model faults are not modeled in this version")
        _step_time(state.t_ns, event, t_ns)
        updated = replace(state, t_ns=t_ns)
        request = _i2c_request(event, self.bus, self.address)
        if request is None:
            return updated, ()
        if not _valid_i2c(request) or (request.data and request.data[0] & 0xB8):
            return updated, (_i2c_reply(event, t_ns),)
        if request.data:
            control = request.data[0]
            updated = replace(updated, control=control, channel=control & 3)
            if len(request.data) > 1:
                updated = replace(updated, dac=request.data[-1])
        data = bytearray()
        inputs = (self.ain0, self.ain1, self.ain2, self.ain3)
        for _ in range(request.read_len):
            data.append(updated.previous)
            updated = replace(
                updated,
                previous=inputs[updated.channel],
                channel=(updated.channel + 1) % 4 if updated.control & 4 else updated.channel,
            )
        if data:
            updated = replace(updated, adc=data[-1])
        enabled = bool(updated.control & 0x40)
        return updated, (
            _i2c_reply(event, t_ns, bytes(data)),
            Pcf8591Display(
                t_ns,
                self.bus,
                self.address,
                True,
                updated.dac if enabled else None,
                enabled,
                updated.adc,
            ),
        )


@dataclass(slots=True, frozen=True)
class Sn3218aState:
    t_ns: int = 0
    shutdown: bool = True
    pending: tuple[int, ...] = (0,) * 21
    latched: tuple[int, ...] = (0,) * 21

    @property
    def channels(self) -> tuple[int, ...]:
        return tuple(
            self.latched[i] if not self.shutdown and self.latched[18 + i // 6] & (1 << (i % 6)) else 0
            for i in range(18)
        )


@dataclass(slots=True, frozen=True)
class Sn3218aDisplay(I2cDisplay):
    channels: tuple[int, ...]
    shutdown: bool


@dataclass(slots=True, frozen=True)
class Sn3218a:
    """SI-EN SN3218 pp.6-8, using the stock SN3218A sample's register map.

    Write-only 00 shutdown (bit0), 01..12 PWM, 13..15 enable (bits0..5),
    16 UPDATE, 17 RESET. PWM and enable are staged until UPDATE (any byte).
    RESET (any byte) restores POR, including shutdown. Sequential writes
    auto-increment; reads, missing data and addresses outside 00..17 NAK
    atomically. channels are effective latched PWM, gated by enable/shutdown;
    they describe commands, not measured light or current. Model faults and
    electrical timing are not modeled in this version.
    """

    bus: int = 1
    address: int = 0x54

    def __post_init__(self) -> None:
        _i2c_binding(self.bus, self.address)
        if self.address != 0x54:
            raise ValueError("sn3218a: address must be 0x54")

    def step(self, state: Sn3218aState, event: object, t_ns: int) -> tuple[Sn3218aState, Effects]:
        if not isinstance(event, (Frame, Press, Release, Motion, Tick)):
            raise ValueError("sn3218a: model faults are not modeled in this version")
        _step_time(state.t_ns, event, t_ns)
        updated = replace(state, t_ns=t_ns)
        request = _i2c_request(event, self.bus, self.address)
        if request is None:
            return updated, ()
        if (
            not _valid_i2c(request)
            or request.read_len
            or len(request.data) < 2
            or request.data[0] + len(request.data) - 2 > 0x17
        ):
            return updated, (_i2c_reply(event, t_ns),)
        for register, value in enumerate(request.data[1:], request.data[0]):
            if register == 0:
                updated = replace(updated, shutdown=not bool(value & 1))
            elif register <= 0x15:
                values = list(updated.pending)
                values[register - 1] = value if register <= 0x12 else value & 0x3F
                updated = replace(updated, pending=tuple(values))
            elif register == 0x16:
                updated = replace(updated, latched=updated.pending)
            else:
                updated = Sn3218aState(t_ns)
        return updated, (
            _i2c_reply(event, t_ns, b""),
            Sn3218aDisplay(t_ns, self.bus, self.address, not updated.shutdown, updated.channels, updated.shutdown),
        )


@dataclass(slots=True, frozen=True)
class RelayState:
    t_ns: int = 0
    closed: bool | None = None


@dataclass(slots=True, frozen=True)
class RelayDisplay(Display):
    closed: bool | None


@dataclass(slots=True, frozen=True)
class Relay:
    """Contact intent: HIGH activates the stock electromagnet relay sample.

    No contact travel time or load is simulated. INPUT/ALT pins are unknown.
    """

    pin: int = 17
    active_level: int = 1

    def __post_init__(self) -> None:
        _pin(self.pin)
        if type(self.active_level) is not int or self.active_level not in (0, 1):
            raise ValueError("relay.active_level: expected 0 or 1")

    def step(self, state: RelayState, event: ModelInput, t_ns: int) -> tuple[RelayState, Effects]:
        _step_time(state.t_ns, event, t_ns)
        updated = replace(state, t_ns=t_ns)
        if isinstance(event, Frame) and isinstance(event.payload, GpioOut) and event.payload.pin == self.pin:
            p = event.payload
            closed = (p.level == self.active_level) if p.select == OUTPUT else None
            updated = RelayState(t_ns, closed)
            return updated, (RelayDisplay(t_ns, self.pin, closed is True, closed),)
        return updated, ()


# Bit 0..7 = a,b,c,d,e,f,g,dp; the sample adds DP to its final digit.
SEVEN_SEGMENT_DIGITS: Final = (0x3F, 0x06, 0x5B, 0x4F, 0x66, 0x6D, 0x7D, 0x07, 0x7F, 0x6F)


@dataclass(slots=True, frozen=True)
class SevenSegmentState:
    t_ns: int = 0
    gpio: tuple[GpioOut, ...] = ()
    mask: int = 0
    changed_ns: int = 0
    transitional: bool = True
    digit: int | None = None
    symbol: str | None = None


@dataclass(slots=True, frozen=True)
class SevenSegmentDisplay(Display):
    mask: int
    digit: int | None
    symbol: str | None
    transitional: bool
    decimal_point: bool


@dataclass(slots=True, frozen=True)
class SevenSegment:
    """Common cathode a..g/optional DP, using the stock program's GPIO map.

    GPIO_OUT omits unchanged writes, so there is no observable end-of-write
    marker. A sign is decoded only after settle_ns of unchanged target state.
    While settling, even a known intermediate mask has no digit or symbol.
    A stable unknown mask has symbol='unknown'; zero is 'blank'. DP is also
    reported separately. This is a stable electrical pattern, not optical QA.
    """

    a: int = 19
    b: int = 26
    c: int = 25
    d: int = 20
    e: int = 21
    f: int = 13
    g: int = 6
    dp: int | None = 12
    settle_ns: int = 100_000_000

    @property
    def pin(self) -> int:
        return self.a

    @property
    def pins(self) -> tuple[int, ...]:
        return (self.a, self.b, self.c, self.d, self.e, self.f, self.g) + (() if self.dp is None else (self.dp,))

    def __post_init__(self) -> None:
        for pin in self.pins:
            _pin(pin)
        if len(set(self.pins)) != len(self.pins):
            raise ValueError("seven_segment: pins must be distinct")
        _timestamp(self.settle_ns)
        if not self.settle_ns:
            raise ValueError("seven_segment.settle_ns: must be positive")

    def step(self, state: SevenSegmentState, event: ModelInput, t_ns: int) -> tuple[SevenSegmentState, Effects]:
        _step_time(state.t_ns, event, t_ns)
        updated = replace(state, t_ns=t_ns)
        if isinstance(event, Frame) and isinstance(event.payload, GpioOut) and event.payload.pin in self.pins:
            p = event.payload
            gpio = tuple(sorted((*(s for s in state.gpio if s.pin != p.pin), p), key=lambda s: s.pin))
            if gpio != state.gpio:
                levels = {s.pin: s.level for s in gpio if s.select == OUTPUT}
                mask = sum((levels.get(pin, 0) << i) for i, pin in enumerate(self.pins))
                updated = SevenSegmentState(t_ns, gpio, mask, t_ns)
                _timestamp(t_ns + self.settle_ns)
                effects: Effects = (
                    SevenSegmentDisplay(t_ns, self.pin, False, mask, None, None, True, bool(mask & 0x80)),
                )
                if len(levels) == len(self.pins):
                    effects += (WakeAt(t_ns, t_ns + self.settle_ns),)
                return updated, effects
        ready = len(updated.gpio) == len(self.pins) and all(s.select == OUTPUT for s in updated.gpio)
        due = updated.changed_ns + self.settle_ns
        if updated.transitional and ready:
            if t_ns < due:
                return updated, (WakeAt(t_ns, due),)
            base = updated.mask & 0x7F
            digit = SEVEN_SEGMENT_DIGITS.index(base) if base in SEVEN_SEGMENT_DIGITS else None
            symbol = (
                (str(digit) + ("." if updated.mask & 0x80 else ""))
                if digit is not None
                else ("blank" if updated.mask == 0 else "unknown")
            )
            updated = replace(updated, transitional=False, digit=digit, symbol=symbol)
            return updated, (
                SevenSegmentDisplay(
                    t_ns, self.pin, True, updated.mask, digit, symbol, False, bool(updated.mask & 0x80)
                ),
            )
        return updated, ()


RGB_COLORS: Final = ("black", "blue", "green", "cyan", "red", "magenta", "yellow", "white")


@dataclass(slots=True, frozen=True)
class RgbLedState:
    t_ns: int = 0
    gpio: tuple[GpioOut, ...] = ()


@dataclass(slots=True, frozen=True)
class RgbLedDisplay(Display):
    red: bool | None
    green: bool | None
    blue: bool | None
    color: str | None


@dataclass(slots=True, frozen=True)
class RgbLed:
    """Three digital channels; common cathode (HIGH=on) in the stock sample."""

    red: int = 17
    green: int = 27
    blue: int = 22
    common_anode: bool = False

    @property
    def pin(self) -> int:
        return self.red

    @property
    def pins(self) -> tuple[int, ...]:
        return (self.red, self.green, self.blue)

    def __post_init__(self) -> None:
        for pin in self.pins:
            _pin(pin)
        if len(set(self.pins)) != 3:
            raise ValueError("rgb_led: pins must be distinct")
        if type(self.common_anode) is not bool:
            raise ValueError("rgb_led.common_anode: expected a boolean")

    def step(self, state: RgbLedState, event: ModelInput, t_ns: int) -> tuple[RgbLedState, Effects]:
        _step_time(state.t_ns, event, t_ns)
        updated = replace(state, t_ns=t_ns)
        if isinstance(event, Frame) and isinstance(event.payload, GpioOut) and event.payload.pin in self.pins:
            p = event.payload
            gpio = tuple(sorted((*(s for s in state.gpio if s.pin != p.pin), p), key=lambda s: s.pin))
            updated = RgbLedState(t_ns, gpio)
            levels = {s.pin: bool(s.level) != self.common_anode for s in gpio if s.select == OUTPUT}
            red, green, blue = (levels.get(pin) for pin in self.pins)
            color = (
                RGB_COLORS[(int(bool(red)) << 2) | (int(bool(green)) << 1) | int(bool(blue))]
                if len(levels) == 3
                else None
            )
            return updated, (RgbLedDisplay(t_ns, self.pin, color is not None, red, green, blue, color),)
        return updated, ()


@dataclass(slots=True, frozen=True)
class RotaryEncoderState:
    t_ns: int = 0
    scheduled_until_ns: int = 0
    phase: int = 3
    quarters: int = 0
    position: int = 0
    button: ButtonState = ButtonState()


@dataclass(slots=True, frozen=True)
class RotaryEncoderDisplay(Display):
    position: int
    a: int
    b: int
    pressed: bool


@dataclass(slots=True, frozen=True)
class RotaryEncoder:
    """Full quadrature cycles at target deadlines; one cycle equals one step.

    CW: 11 -> 10 -> 00 -> 01 -> 11 (A falls with B LOW). CCW reverses
    this sequence. Position is decoded from actual INPUT_APPLIED notices,
    never from requested steps. Repeated levels do not advance position.
    Pin faults therefore affect observed motion through the ordinary path.
    Button behavior delegates to Button, with the sample's active LOW contact.
    """

    a: int = 17
    b: int = 18
    button: int = 27
    edge_ns: int = 50_000_000
    lead_ns: int = 250_000_000

    @property
    def pin(self) -> int:
        return self.a

    @property
    def pins(self) -> tuple[int, ...]:
        return (self.a, self.b, self.button)

    def __post_init__(self) -> None:
        for pin in self.pins:
            _pin(pin)
        if len(set(self.pins)) != 3:
            raise ValueError("rotary_encoder: pins must be distinct")
        for name, value in (("edge_ns", self.edge_ns), ("lead_ns", self.lead_ns)):
            _timestamp(value)
            if value == 0:
                raise ValueError(f"rotary_encoder.{name}: must be positive")

    def step(self, state: RotaryEncoderState, event: ModelInput, t_ns: int) -> tuple[RotaryEncoderState, Effects]:
        _step_time(state.t_ns, event, t_ns)
        updated = replace(state, t_ns=t_ns)
        effects: Effects = ()
        if isinstance(event, Rotate):
            due = max(t_ns + self.lead_ns, state.scheduled_until_ns + self.edge_ns)
            sequence = (
                ((self.b, 0), (self.a, 0), (self.b, 1), (self.a, 1))
                if event.direction == "cw"
                else ((self.a, 0), (self.b, 0), (self.a, 1), (self.b, 1))
            )
            final = due + (event.steps * 4 - 1) * self.edge_ns
            _timestamp(final)
            effects = tuple(
                ScheduledInput(t_ns, due + i * self.edge_ns, GpioIn(pin, level))
                for i, (pin, level) in enumerate(sequence * event.steps)
            )
            updated = replace(updated, scheduled_until_ns=final)
        elif isinstance(event, Frame) and isinstance(event.payload, Notice):
            p = event.payload
            if p.kind == INPUT_APPLIED and p.pin in (self.a, self.b) and p.level in (0, 1):
                bit = 2 if p.pin == self.a else 1
                phase = (state.phase & ~bit) | (p.level * bit)
                quarters = state.quarters
                if phase != state.phase:
                    cw = (3, 2, 0, 1)
                    delta = (cw.index(phase) - cw.index(state.phase)) % 4
                    quarters = quarters + (1 if delta == 1 else -1) if delta in (1, 3) else 0
                move = 1 if quarters == 4 else -1 if quarters == -4 else 0
                updated = replace(
                    updated, phase=phase, quarters=0 if move else quarters, position=state.position + move
                )
                effects = (
                    RotaryEncoderDisplay(
                        t_ns, self.pin, True, updated.position, phase >> 1, phase & 1, state.button.pressed
                    ),
                )
        if not isinstance(event, Rotate):
            button, button_effects = Button(self.button).step(state.button, event, t_ns)
            updated = replace(updated, button=button)
            for effect in button_effects:
                if isinstance(effect, Display):
                    effects += (
                        RotaryEncoderDisplay(
                            t_ns,
                            self.pin,
                            True,
                            updated.position,
                            updated.phase >> 1,
                            updated.phase & 1,
                            button.pressed,
                        ),
                    )
                else:
                    effects += (effect,)
        return updated, effects
