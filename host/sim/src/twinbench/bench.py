"""TOML input and routing adapters for the existing pure device models."""

import math
import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from functools import singledispatch
from pathlib import Path
from typing import Protocol, cast

from twinbench.custom import resolve_devices
from twinbench_core.faults import (
    ButtonFaults,
    ButtonFaultState,
    ClearBounce,
    ClearI2cFault,
    ClearSensorFault,
    I2cFaults,
    I2cFaultState,
    SensorFaults,
    SensorFaultState,
    SetBounce,
    SetI2cFault,
    SetSensorFault,
)
from twinbench_core.link import GpioIn, GpioOut, I2cRequest, Notice, Payload, Pwm
from twinbench_core.models import (
    Bh1750,
    Bh1750State,
    Button,
    ButtonState,
    CustomI2c,
    CustomI2cState,
    Drv8833,
    Drv8833State,
    Effects,
    Hcsr04,
    Hcsr04State,
    I2cModel,
    Lcd1602,
    Lcd1602State,
    Led,
    LedState,
    ModelInput,
    Pcf8591,
    Pcf8591State,
    Pir,
    PirState,
    Relay,
    RelayState,
    RgbLed,
    RgbLedState,
    RotaryEncoder,
    RotaryEncoderState,
    SevenSegment,
    SevenSegmentState,
    Sg90,
    Sg90State,
    Sht3x,
    Sht3xState,
    Sn3218a,
    Sn3218aState,
)

type DeviceModel = (
    CustomI2c
    | Led
    | Button
    | Pir
    | Sg90
    | Drv8833
    | Sht3x
    | Bh1750
    | Lcd1602
    | Hcsr04
    | Pcf8591
    | Sn3218a
    | Relay
    | SevenSegment
    | RgbLed
    | RotaryEncoder
)
type DeviceState = (
    CustomI2cState
    | LedState
    | ButtonState
    | PirState
    | Sg90State
    | Drv8833State
    | Sht3xState
    | Bh1750State
    | Lcd1602State
    | Hcsr04State
    | Pcf8591State
    | Sn3218aState
    | RelayState
    | SevenSegmentState
    | RgbLedState
    | RotaryEncoderState
)
type FaultInput = SetI2cFault | ClearI2cFault | SetSensorFault | ClearSensorFault | SetBounce | ClearBounce


class ModelStep[State](Protocol):
    def step(self, state: State, event: ModelInput, t_ns: int) -> tuple[State, Effects]: ...


class RunningModel(Protocol):
    @property
    def state(self) -> DeviceState: ...

    def step(self, event: ModelInput, t_ns: int) -> Effects: ...

    def configure(self, model: DeviceModel) -> None: ...

    def fault(self, event: FaultInput, t_ns: int, seed: int) -> Effects: ...

    def permits_missing_reply(self, seq: int) -> bool: ...

    @property
    def deferred_replies(self) -> frozenset[int]: ...


@dataclass(slots=True)
class _RunningModel[State: DeviceState]:
    model: ModelStep[State]
    state: State

    def step(self, event: ModelInput, t_ns: int) -> Effects:
        self.state, effects = self.model.step(self.state, event, t_ns)
        return effects

    def configure(self, model: DeviceModel) -> None:
        if type(model) is not type(self.model):
            raise ValueError("Cannot change a running model's type")
        # Same model type keeps the state type and any latched transaction data.
        self.model = cast(ModelStep[State], model)

    def fault(self, event: FaultInput, t_ns: int, seed: int) -> Effects:
        if isinstance(self.model, (Pcf8591, Sn3218a, Relay, SevenSegment, RgbLed, RotaryEncoder)):
            raise ValueError("Model faults are not modeled in this version")
        raise ValueError("Model does not support faults")

    def permits_missing_reply(self, seq: int) -> bool:
        return False

    @property
    def deferred_replies(self) -> frozenset[int]:
        return frozenset()


class _FaultStep[State](Protocol):
    def step(self, state: State, event: ModelInput | FaultInput, t_ns: int) -> tuple[State, Effects]: ...


@dataclass(slots=True)
class _FaultRunning:
    model: DeviceModel
    inner: RunningModel
    wrapped_state: object | None = None

    @property
    def state(self) -> DeviceState:
        state = self.wrapped_state
        while isinstance(state, (I2cFaultState, SensorFaultState, ButtonFaultState)):
            state = state.inner
        return self.inner.state if state is None else cast(DeviceState, state)

    def _wrapper(self) -> _FaultStep[object]:
        if isinstance(self.model, Button):
            wrapper = ButtonFaults(self.model)
        elif isinstance(self.model, (Sht3x, Bh1750)):
            wrapper = I2cFaults(SensorFaults(self.model))
        else:
            assert isinstance(self.model, Lcd1602)
            wrapper = I2cFaults(self.model)
        return cast(_FaultStep[object], wrapper)

    def step(self, event: ModelInput, t_ns: int) -> Effects:
        if self.wrapped_state is None:
            return self.inner.step(event, t_ns)
        self.wrapped_state, effects = self._wrapper().step(self.wrapped_state, event, t_ns)
        return effects

    def configure(self, model: DeviceModel) -> None:
        self.inner.configure(model)
        self.model = model

    def fault(self, event: FaultInput, t_ns: int, seed: int) -> Effects:
        if self.wrapped_state is None:
            if isinstance(self.model, Button):
                self.wrapped_state = ButtonFaultState(cast(ButtonState, self.inner.state))
            elif isinstance(self.model, (Sht3x, Bh1750)):
                self.wrapped_state = I2cFaultState(SensorFaultState(cast(Sht3xState | Bh1750State, self.inner.state)))
            else:
                self.wrapped_state = I2cFaultState(self.inner.state)
        self.wrapped_state, effects = self._wrapper().step(self.wrapped_state, event, t_ns)
        return effects

    def permits_missing_reply(self, seq: int) -> bool:
        state = self.wrapped_state
        return isinstance(state, I2cFaultState) and (
            (state.fault is not None and state.fault.kind == "silence")
            or any(reply.seq == seq for _, reply in state.pending)
        )

    @property
    def deferred_replies(self) -> frozenset[int]:
        state = self.wrapped_state
        return frozenset(reply.seq for _, reply in state.pending) if isinstance(state, I2cFaultState) else frozenset()


def _with_faults(model: object, running: RunningModel) -> RunningModel:
    return _FaultRunning(model, running) if isinstance(model, (Button, Sht3x, Bh1750, Lcd1602)) else running


class HostModel(Protocol):
    """Shell registration owns construction and routing, never device logic.

    accepts() is the routing boundary: bus/address models can implement it
    without changing Connection or its per-device FIFO.
    """

    @property
    def pins(self) -> frozenset[int]: ...

    def start(self) -> RunningModel: ...

    def accepts(self, payload: Payload) -> bool: ...


@dataclass(slots=True, frozen=True)
class _GpioModel[State: DeviceState]:
    model: ModelStep[State]
    initial_state: Callable[[], State]
    pins: frozenset[int]

    def start(self) -> RunningModel:
        return _with_faults(self.model, _RunningModel(self.model, self.initial_state()))

    def accepts(self, payload: Payload) -> bool:
        return isinstance(payload, (GpioOut, GpioIn, Pwm, Notice)) and payload.pin in self.pins


@singledispatch
def host_model(model: object) -> HostModel:
    """Pair a pure model with its state factory and complete GPIO binding."""
    raise ValueError(f"bench: unregistered model {type(model).__name__}")


@host_model.register
def _(model: Led) -> HostModel:
    return _GpioModel(model, LedState, frozenset({model.pin}))


@host_model.register
def _(model: Button) -> HostModel:
    return _GpioModel(model, ButtonState, frozenset({model.pin}))


@host_model.register
def _(model: Pir) -> HostModel:
    return _GpioModel(model, PirState, frozenset({model.pin}))


@host_model.register
def _(model: Relay) -> HostModel:
    return _GpioModel(model, RelayState, frozenset({model.pin}))


@host_model.register
def _(model: SevenSegment) -> HostModel:
    return _GpioModel(model, SevenSegmentState, frozenset(model.pins))


@host_model.register
def _(model: RgbLed) -> HostModel:
    return _GpioModel(model, RgbLedState, frozenset(model.pins))


@host_model.register
def _(model: RotaryEncoder) -> HostModel:
    return _GpioModel(model, RotaryEncoderState, frozenset(model.pins))


@host_model.register
def _(model: Sg90) -> HostModel:
    return _GpioModel(model, Sg90State, frozenset({model.pin}))


@host_model.register
def _(model: Hcsr04) -> HostModel:
    return _GpioModel(model, Hcsr04State, frozenset({model.trigger, model.echo}))


@host_model.register
def _(model: Drv8833) -> HostModel:
    return _GpioModel(model, Drv8833State, frozenset({model.pin, *model.right_pins, *model.left_pins}))


@dataclass(slots=True, frozen=True)
class _I2cModel[State: DeviceState]:
    model: I2cModel[State, ModelInput]
    initial_state: Callable[[], State]

    @property
    def pins(self) -> frozenset[int]:
        return frozenset()

    def start(self) -> RunningModel:
        return _with_faults(self.model, _RunningModel(self.model, self.initial_state()))

    def accepts(self, payload: Payload) -> bool:
        return isinstance(payload, I2cRequest) and (payload.bus, payload.address) == (
            self.model.bus,
            self.model.address,
        )


@host_model.register
def _(model: Sht3x) -> HostModel:
    return _I2cModel(model, Sht3xState)


@host_model.register
def _(model: Bh1750) -> HostModel:
    return _I2cModel(model, Bh1750State)


@host_model.register
def _(model: Lcd1602) -> HostModel:
    return _I2cModel(model, Lcd1602State)


@host_model.register
def _(model: Pcf8591) -> HostModel:
    return _I2cModel(model, Pcf8591State)


@host_model.register
def _(model: Sn3218a) -> HostModel:
    return _I2cModel(model, Sn3218aState)


@host_model.register
def _(model: CustomI2c) -> HostModel:
    model.validate()
    return _I2cModel(model, model.start)


def sensor_value(value: object) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
        raise ValueError("Sensor value must be a finite number")
    return float(value)


@dataclass(slots=True, frozen=True)
class Device:
    name: str
    model: DeviceModel

    @property
    def adapter(self) -> HostModel:
        return host_model(self.model)

    @property
    def pins(self) -> frozenset[int]:
        return self.adapter.pins


def load_bench(path: Path) -> tuple[Device, ...]:
    """Read strict [[devices]] tables; model constructors validate parameters."""
    with path.open("rb") as source:
        config = tomllib.load(source)
    config = resolve_devices(config, path.parent)
    if set(config) != {"devices"} or not isinstance(config["devices"], list) or not config["devices"]:
        raise ValueError("bench: expected nonempty [[devices]] tables")
    devices: list[Device] = []
    names: set[str] = set()
    pins: set[int] = set()
    addresses: set[tuple[int, int]] = set()
    for index, row in enumerate(config["devices"]):
        if not isinstance(row, dict):
            raise ValueError("bench: each device must be a table")
        if row.get("kind") in ("custom", "relay", "seven_segment", "rgb_led", "rotary_encoder"):
            from twinbench_core.scenario_schema import parse_device

            parsed = parse_device(row, f"devices[{index}]")
            if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", parsed.name) is None:
                raise ValueError(f"devices[{index}].name: device name must be an identifier")
            device = Device(parsed.name, parsed.model)
            if isinstance(parsed.model, CustomI2c):
                key = (parsed.model.bus, parsed.model.address)
                if key in addresses:
                    raise ValueError(f"devices[{index}].address: duplicate I2C binding")
                addresses.add(key)
            if parsed.name in names:
                raise ValueError(f"devices[{index}].name: duplicate device name")
            for key in ("pin", "a", "b", "c", "d", "e", "f", "g", "dp", "red", "green", "blue", "button"):
                if key not in row:
                    continue
                bound = getattr(parsed.model, key, None)
                if bound in pins:
                    raise ValueError(f"devices[{index}].{key}: duplicate GPIO binding")
            devices.append(device)
            names.add(device.name)
            pins.update(device.pins)
            continue
        name, kind, pin = row.get("name"), row.get("kind"), row.get("pin")
        if not isinstance(name, str) or re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", name) is None:
            raise ValueError("bench: device name must be an identifier")
        if not isinstance(kind, str):
            raise ValueError("bench: device requires string kind")
        i2c = kind in ("sht3x", "bh1750", "lcd1602", "pcf8591", "sn3218a")
        if not i2c and kind != "hcsr04" and type(pin) is not int:
            raise ValueError("bench: device requires integer pin and string kind")
        pin = cast(int, pin)
        allowed = {"name", "kind"} | (
            {"bus", "address"} if i2c else {"trigger", "echo", "distance_mm"} if kind == "hcsr04" else {"pin"}
        )
        model: DeviceModel
        if kind == "hcsr04":
            defaults = Hcsr04()
            trigger, echo = row.get("trigger"), row.get("echo")
            if type(trigger) is not int or type(echo) is not int:
                raise ValueError("bench: HC-SR04 requires integer trigger and echo pins")
            model = Hcsr04(trigger, echo, row.get("distance_mm", defaults.distance_mm))
        elif kind in ("pcf8591", "sn3218a"):
            from twinbench_core.scenario_schema import parse_device

            model = parse_device(row, f"devices[{index}]").model
            allowed |= {"ain0", "ain1", "ain2", "ain3"} if kind == "pcf8591" else set()
        elif i2c:
            bus, address = row.get("bus"), row.get("address")
            if type(bus) is not int or type(address) is not int:
                raise ValueError("bench: I2C device requires integer bus and address")
            if kind == "sht3x":
                allowed |= {"temperature_c", "humidity_pct"}
                defaults = Sht3x()
                model = Sht3x(
                    bus,
                    address,
                    sensor_value(row.get("temperature_c", defaults.temperature_c)),
                    sensor_value(row.get("humidity_pct", defaults.humidity_pct)),
                )
            elif kind == "bh1750":
                allowed.add("illuminance_lux")
                model = Bh1750(bus, address, sensor_value(row.get("illuminance_lux", Bh1750().illuminance_lux)))
            else:
                model = Lcd1602(bus, address)
        elif kind == "led":
            model = Led(pin)
        elif kind == "button":
            allowed |= {"contact_level", "bounce_ns"}
            bounce = row.get("bounce_ns", [])
            if not isinstance(bounce, list):
                raise ValueError("bench: bounce_ns must be an array of integers")
            model = Button(pin, row.get("contact_level", 0), tuple(bounce))
        elif kind == "pir":
            allowed |= {"hold_ns"}
            model = Pir(pin, row.get("hold_ns", 1_000_000_000))
        elif kind == "sg90":
            model = Sg90(pin)
        elif kind == "drv8833":
            allowed |= {"right_pins", "left_pins", "reverse_left"}
            defaults = Drv8833()
            right = row.get("right_pins", list(defaults.right_pins))
            left = row.get("left_pins", list(defaults.left_pins))
            if not isinstance(right, list) or not isinstance(left, list) or len(right) != 2 or len(left) != 2:
                raise ValueError("bench: motor direction bindings must be arrays of two integer pins")
            model = Drv8833(
                pin, (right[0], right[1]), (left[0], left[1]), row.get("reverse_left", defaults.reverse_left)
            )
        else:
            raise ValueError(f"bench: unknown device kind {kind!r}")
        if set(row) - allowed:
            raise ValueError(f"bench: unknown fields for {name}")
        device = Device(name, model)
        bound_pins = device.pins
        if name in names:
            raise ValueError(f"devices[{index}].name: duplicate device name or pin")
        if pins & bound_pins:
            raise ValueError(f"devices[{index}].pin: duplicate device name or pin")
        if isinstance(model, (Sht3x, Bh1750, Lcd1602, Pcf8591, Sn3218a)):
            address_key = (model.bus, model.address)
            if address_key in addresses:
                raise ValueError(f"devices[{index}].address: duplicate I2C bus and address")
            addresses.add(address_key)
        devices.append(device)
        names.add(name)
        pins.update(bound_pins)
    return tuple(devices)
