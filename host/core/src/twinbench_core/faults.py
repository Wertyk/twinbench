"""Pure model fault wrappers; all deadlines and activation times are target ns.

The shell owns each wrapper's immutable state, exactly as for ordinary models.
Fault events are additive inputs to these wrappers, not wire FAULT packets.
Use ``I2cFaultState(inner_state)`` for any I2cModel, ``SensorFaults.initial_state``
for a supported sensor, and ``ButtonFaultState()`` for a button. For example::

    sensor = SensorFaults(Sht3x())
    model = I2cFaults(sensor)
    state = I2cFaultState(sensor.initial_state(seed=42))

I2cFaults forwards sensor fault events, so the wrappers can be composed in this
order. No wrapper changes the configured model, codec, or transport session.
"""

from dataclasses import dataclass, field, replace
from math import isfinite
from typing import Final, Literal

from twinbench_core.link import Frame, GpioIn, I2cRequest, I2cResponse
from twinbench_core.models import (
    RELEASE,
    Bh1750,
    Bh1750State,
    Button,
    ButtonState,
    CustomI2c,
    Effects,
    Hcsr04,
    I2cModel,
    I2cReply,
    ModelInput,
    Pcf8591,
    Send,
    Sht3x,
    Sht3xState,
    Sn3218a,
    Tick,
    WakeAt,
)

MAX_STRETCH_NS: Final = 60_000_000_000


def _timestamp(t_ns: int) -> None:
    if type(t_ns) is not int or not 0 <= t_ns < 2**64:
        raise ValueError("fault: target timestamp out of range")


def _step_time(previous_ns: int, event: object, t_ns: int) -> None:
    _timestamp(t_ns)
    if t_ns < previous_ns:
        raise ValueError("fault: target time moved backwards")
    if isinstance(event, Frame) and event.t_ns != t_ns:
        raise ValueError("fault: use the frame's target timestamp")


def _finite(value: float) -> None:
    if type(value) not in (int, float):
        raise ValueError("fault: value must be a finite physical number")
    try:
        finite = isfinite(value)
    except OverflowError as error:
        raise ValueError("fault: value is too large; expected a finite physical number") from error
    if not finite:
        raise ValueError("fault: value must be a finite physical number")


@dataclass(slots=True, frozen=True)
class SplitMix64:
    """Reproducible integer PRNG; seed/state is an unsigned 64-bit integer.

    next_u64 adds 0x9E3779B97F4A7C15 modulo 2**64, then mixes z using
    (z xor z>>30)*0xBF58476D1CE4E5B9, (z xor z>>27)*0x94D049BB133111EB
    (each modulo 2**64), finally z xor z>>31. Returns (new state, output).
    Noise consumes one output per enabled field per accepted measurement,
    in temperature/humidity/lux order, and scales its upper 32 bits by
    2**31 to [-1, 1). No hashes or platform RNG participate.
    """

    state: int = 0

    def __post_init__(self) -> None:
        if type(self.state) is not int or not 0 <= self.state < 2**64:
            raise ValueError("fault: seed must be an unsigned 64-bit integer")

    def next_u64(self) -> tuple[SplitMix64, int]:
        mask = (1 << 64) - 1
        state = (self.state + 0x9E3779B97F4A7C15) & mask
        z = ((state ^ (state >> 30)) * 0xBF58476D1CE4E5B9) & mask
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & mask
        return SplitMix64(state), z ^ (z >> 31)


@dataclass(slots=True, frozen=True)
class SetI2cFault:
    """Replace the active bus-model fault; stretch requires 0 < delay_ns <= 60s.

    NAK and silence reject new requests without stepping the device; silence
    discards queued replies and emits none, including on later Tick. Disconnect NAKs all queued
    stretched replies immediately, without resetting the device. Other mode
    changes retain queued replies at their existing deadlines.
    """

    kind: Literal["nak", "silence", "stretch", "disconnect"]
    delay_ns: int = 0

    def __post_init__(self) -> None:
        if type(self.delay_ns) is not int or not 0 <= self.delay_ns <= MAX_STRETCH_NS:
            raise ValueError(f"fault: delay_ns must be an integer in 0..{MAX_STRETCH_NS}")
        if self.kind not in ("nak", "silence", "stretch", "disconnect"):
            raise ValueError("fault: unknown I2C fault")
        if (self.kind == "stretch") != (self.delay_ns > 0):
            raise ValueError("fault: positive delay_ns is required only for stretch")


@dataclass(slots=True, frozen=True)
class ClearI2cFault:
    """Remove the bus-model fault; release queued stretched replies immediately."""


type SensorField = Literal["temperature_c", "humidity_pct", "illuminance_lux"]


def _field_range(field: SensorField) -> tuple[float, float]:
    if field == "temperature_c":
        return -45, 130
    if field == "humidity_pct":
        return 0, 100
    return 0, 65535 / 1.2


@dataclass(slots=True, frozen=True)
class SetSensorFault:
    """Set noise amplitude, drift units/second, or an explicit stuck value.

    Each field has one active fault; setting it replaces the previous one.
    Drift is relative to configuration at measurement time, with elapsed time
    since activation. Stuck holds value, independent of later configuration.
    Noise amplitude value is in 0..one full field range (175 C, 100 %RH,
    65535/1.2 lux); drift can have either sign. Physical results clamp to the
    sensor's encodable range before model quantization.

    Optional seed is valid only for noise and restarts the device's PRNG.
    Omitting it preserves the stream. Stuck, drift and clear never reseed it,
    so deterministic faults on another field do not change existing noise.
    """

    field: SensorField
    kind: Literal["noise", "drift", "stuck"]
    value: float
    seed: int | None = None

    def __post_init__(self) -> None:
        _finite(self.value)
        if self.field not in ("temperature_c", "humidity_pct", "illuminance_lux"):
            raise ValueError("fault: unknown sensor field")
        if self.kind not in ("noise", "drift", "stuck") or (self.kind == "noise" and self.value < 0):
            raise ValueError("fault: invalid sensor fault kind or value")
        if self.seed is not None:
            if self.kind != "noise":
                raise ValueError("fault: seed is allowed only for noise")
            SplitMix64(self.seed)
        low, high = _field_range(self.field)
        if self.kind == "noise" and self.value > high - low:
            raise ValueError(f"fault: noise amplitude value for {self.field} must be in 0..{high - low}")


@dataclass(slots=True, frozen=True)
class ClearSensorFault:
    """Remove the fault on this field; the configured physical value resumes."""

    field: SensorField

    def __post_init__(self) -> None:
        if self.field not in ("temperature_c", "humidity_pct", "illuminance_lux"):
            raise ValueError("fault: unknown sensor field")


type SensorInput = ModelInput | SetSensorFault | ClearSensorFault
type I2cFaultInput = SensorInput | SetI2cFault | ClearI2cFault


@dataclass(slots=True, frozen=True)
class I2cFaultState[State]:
    """Device state and queued (deadline, reply) pairs in deadline/FIFO order."""

    inner: State
    t_ns: int = 0
    fault: SetI2cFault | None = None
    pending: tuple[tuple[int, I2cReply], ...] = ()


@dataclass(slots=True, frozen=True)
class I2cFaults[State]:
    """Preserve I2cModel binding/effects/seq while injecting bus-model faults.

    Requests during stretch step the device immediately; only I2cReply is
    delayed. Displays and device WakeAt pass through. Every step services due
    replies before its input; late service emits at actual step time, as Model
    requires. Clearing, silence or disconnect supersedes due service at that time.
    At the end of the u64 target timeline, deadlines saturate at 2**64-1
    rather than wrapping or raising; representable deadlines retain exact delay.
    Sensor control events require a SensorFaults inner model. Other models
    reject them explicitly. Unknown bindings are delegated and stay silent.
    """

    model: I2cModel[State, ModelInput]

    def __post_init__(self) -> None:
        if isinstance(self.model, (CustomI2c, Pcf8591, Sn3218a)):
            raise ValueError("fault: model faults are not modeled in this version")

    @property
    def bus(self) -> int:
        return self.model.bus

    @property
    def address(self) -> int:
        return self.model.address

    def step(
        self, state: I2cFaultState[State], event: I2cFaultInput, t_ns: int
    ) -> tuple[I2cFaultState[State], Effects]:
        _step_time(state.t_ns, event if isinstance(event, Frame) else Tick(), t_ns)
        disconnect = isinstance(event, SetI2cFault) and event.kind == "disconnect"
        mute = isinstance(event, SetI2cFault) and event.kind == "silence"
        flush = isinstance(event, ClearI2cFault) or disconnect
        effects: Effects = tuple(
            replace(reply, t_ns=t_ns, payload=I2cResponse(1, b"")) if disconnect else replace(reply, t_ns=t_ns)
            for due, reply in state.pending
            if not mute and (flush or due <= t_ns)
        )
        pending = tuple((due, reply) for due, reply in state.pending if not mute and not flush and due > t_ns)
        updated = replace(state, t_ns=t_ns, pending=pending)
        if isinstance(event, (SetI2cFault, ClearI2cFault)):
            updated = replace(updated, fault=event if isinstance(event, SetI2cFault) else None)
        else:
            request = (
                isinstance(event, Frame)
                and isinstance(event.payload, I2cRequest)
                and (event.payload.bus, event.payload.address) == (self.bus, self.address)
            )
            fault = state.fault
            if request and fault is not None and fault.kind != "stretch":
                assert isinstance(event, Frame)
                if fault.kind != "silence":
                    effects += (I2cReply(t_ns, event.seq, I2cResponse(1, b"")),)
            else:
                delay = fault.delay_ns if request and fault is not None else 0
                due_ns = min(t_ns + delay, 2**64 - 1)
                if isinstance(event, (SetSensorFault, ClearSensorFault)):
                    if not isinstance(self.model, SensorFaults):
                        raise ValueError("fault: sensor control requires SensorFaults")
                    assert isinstance(state.inner, SensorFaultState)
                    inner, produced = self.model.step(state.inner, event, t_ns)
                    updated = replace(updated, inner=inner)
                else:
                    inner, produced = self.model.step(state.inner, event, t_ns)
                    updated = replace(updated, inner=inner)
                for effect in produced:
                    if fault is not None and fault.kind == "silence" and isinstance(effect, I2cReply):
                        continue
                    if delay and isinstance(effect, I2cReply):
                        pending += ((due_ns, effect),)
                    else:
                        effects += (effect,)
                updated = replace(updated, pending=tuple(sorted(pending, key=lambda entry: entry[0])))
        if updated.pending:
            effects += (WakeAt(t_ns, updated.pending[0][0]),)
        return updated, effects


@dataclass(slots=True, frozen=True)
class SensorFaultState:
    """Immutable sensor state, activation times and per-instance PRNG stream."""

    inner: Sht3xState | Bh1750State
    rng: SplitMix64 = SplitMix64()
    t_ns: int = 0
    active: tuple[tuple[SetSensorFault, int], ...] = ()


def _require_sensor_model(model: object) -> None:
    if isinstance(model, (Pcf8591, Sn3218a)):
        raise ValueError("fault: model faults are not modeled in this version")
    if isinstance(model, Hcsr04):
        raise ValueError("fault: HC-SR04 model faults are not modeled in this version")
    if not isinstance(model, (Sht3x, Bh1750)):
        raise ValueError("fault: model must be Sht3x or Bh1750")


@dataclass(slots=True, frozen=True)
class SensorFaults:
    """Fault physical readings before delegating all encoding/CRC to the model.

    SHT3x samples only on valid 2C06 measurement commands (not separate read6);
    BH1750 samples only on valid read2 in H mode (including combined 10/read2).
    Ticks, unrelated bindings, invalid requests and writes consume no PRNG.
    A latched SHT3x result survives fault changes until its next measurement.
    """

    model: Sht3x | Bh1750

    def __post_init__(self) -> None:
        _require_sensor_model(self.model)

    @property
    def bus(self) -> int:
        return self.model.bus

    @property
    def address(self) -> int:
        return self.model.address

    def initial_state(self, seed: int = 0) -> SensorFaultState:
        return SensorFaultState(Sht3xState() if isinstance(self.model, Sht3x) else Bh1750State(), SplitMix64(seed))

    def _range(self, field: SensorField) -> tuple[float, float]:
        if (isinstance(self.model, Sht3x) and field in ("temperature_c", "humidity_pct")) or (
            isinstance(self.model, Bh1750) and field == "illuminance_lux"
        ):
            return _field_range(field)
        raise ValueError("fault: field does not belong to this sensor")

    def _value(self, state: SensorFaultState, field: SensorField, base: float, t_ns: int) -> tuple[SplitMix64, float]:
        rng = state.rng
        value = base
        for fault, start_ns in state.active:
            if fault.field != field:
                continue
            if fault.kind == "noise":
                rng, word = rng.next_u64()
                value += fault.value * ((word >> 32) / 2**31 - 1)
            elif fault.kind == "drift":
                value += fault.value * ((t_ns - start_ns) / 1_000_000_000)
            else:
                value = fault.value
        low, high = self._range(field)
        return rng, min(high, max(low, value))

    def step(self, state: SensorFaultState, event: SensorInput, t_ns: int) -> tuple[SensorFaultState, Effects]:
        _step_time(state.t_ns, event if isinstance(event, Frame) else Tick(), t_ns)
        updated = replace(state, t_ns=t_ns)
        if isinstance(event, (SetSensorFault, ClearSensorFault)):
            low, high = self._range(event.field)
            active = tuple(entry for entry in state.active if entry[0].field != event.field)
            if isinstance(event, SetSensorFault):
                if event.kind == "stuck" and not low <= event.value <= high:
                    raise ValueError("fault: stuck value out of sensor range")
                active += ((event, t_ns),)
                if event.seed is not None:
                    updated = replace(updated, rng=SplitMix64(event.seed))
            return replace(updated, active=active), ()
        # Probe the original model to reuse its complete command validation.
        if isinstance(self.model, Sht3x) and isinstance(state.inner, Sht3xState):
            inner, effects = self.model.step(state.inner, event, t_ns)
            if any(isinstance(effect, I2cReply) and effect.payload.status == 0 for effect in effects) and (
                isinstance(event, Frame) and isinstance(event.payload, I2cRequest) and event.payload.data == b"\x2c\x06"
            ):
                rng, temperature = self._value(updated, "temperature_c", self.model.temperature_c, t_ns)
                rng, humidity = self._value(replace(updated, rng=rng), "humidity_pct", self.model.humidity_pct, t_ns)
                model = replace(self.model, temperature_c=temperature, humidity_pct=humidity)
                inner, effects = model.step(state.inner, event, t_ns)
                updated = replace(updated, rng=rng)
        elif isinstance(self.model, Bh1750) and isinstance(state.inner, Bh1750State):
            inner, effects = self.model.step(state.inner, event, t_ns)
            if any(
                isinstance(effect, I2cReply) and effect.payload.status == 0 and effect.payload.data
                for effect in effects
            ):
                rng, lux = self._value(updated, "illuminance_lux", self.model.illuminance_lux, t_ns)
                inner, effects = replace(self.model, illuminance_lux=lux).step(state.inner, event, t_ns)
                updated = replace(updated, rng=rng)
        else:
            raise ValueError("fault: sensor state does not match model")
        return replace(updated, inner=inner), effects


@dataclass(slots=True, frozen=True)
class SetBounce:
    """Enable nonempty, even, strictly increasing positive bounce offsets (ns)."""

    offsets_ns: tuple[int, ...]

    def __post_init__(self) -> None:
        if not self.offsets_ns:
            raise ValueError("fault: offsets_ns must be nonempty; use ClearBounce to remove bounce")
        try:
            Button(bounce_ns=self.offsets_ns)
        except ValueError as error:
            raise ValueError(f"fault: invalid offsets_ns: {error}") from error


@dataclass(slots=True, frozen=True)
class ClearBounce:
    """Disable injected bounce and settle any current bounce at contact intent."""


type ButtonFaultInput = ModelInput | SetBounce | ClearBounce


@dataclass(slots=True, frozen=True)
class ButtonFaultState:
    """Button state plus optional injected offsets; None uses original config."""

    inner: ButtonState = field(default_factory=ButtonState)
    offsets_ns: tuple[int, ...] | None = None


@dataclass(slots=True, frozen=True)
class ButtonFaults:
    """Delegate edge scheduling and evidence to Button, preserving pin binding.

    SetBounce affects subsequent contact actions. ClearBounce restores the
    original Button configuration and settles existing pending edges now;
    stale wakeups are harmless. With a default Button this disables bounce.
    """

    model: Button = field(default_factory=Button)

    @property
    def pin(self) -> int:
        return self.model.pin

    def step(self, state: ButtonFaultState, event: ButtonFaultInput, t_ns: int) -> tuple[ButtonFaultState, Effects]:
        _step_time(state.inner.t_ns, event if isinstance(event, Frame) else Tick(), t_ns)
        if isinstance(event, SetBounce):
            inner, effects = self.model.step(state.inner, Tick(), t_ns)
            return ButtonFaultState(inner, event.offsets_ns), effects
        if isinstance(event, ClearBounce):
            desired = self.model.contact_level if state.inner.pressed else RELEASE
            effects: Effects = (Send(t_ns, GpioIn(self.pin, desired)),) if state.inner.drive != desired else ()
            return ButtonFaultState(replace(state.inner, t_ns=t_ns, drive=desired, pending=())), effects
        model = self.model if state.offsets_ns is None else replace(self.model, bounce_ns=state.offsets_ns)
        inner, effects = model.step(state.inner, event, t_ns)
        return replace(state, inner=inner), effects
