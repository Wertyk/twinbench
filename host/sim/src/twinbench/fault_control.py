"""Validate shell fault commands using the core's fault events and codec."""

import json
from dataclasses import dataclass
from typing import Literal, cast

from twinbench.bench import Device, FaultInput
from twinbench_core.faults import (
    ClearBounce,
    ClearI2cFault,
    ClearSensorFault,
    SensorFaults,
    SensorField,
    SetBounce,
    SetI2cFault,
    SetSensorFault,
    SplitMix64,
)
from twinbench_core.link import Fault, Frame, encode
from twinbench_core.models import (
    Bh1750,
    Button,
    CustomI2c,
    Drv8833,
    Hcsr04,
    Lcd1602,
    Pcf8591,
    Relay,
    RgbLed,
    RotaryEncoder,
    SevenSegment,
    Sg90,
    Sht3x,
    Sn3218a,
)
from twinbench_core.scenario import ModelFaultStep, TargetFaultStep

GPIO_FAULTS = {"clear": 0, "stuck_low": 1, "stuck_high": 2, "disconnect": 3}
I2C_FAULTS = {"clear": 0, "disconnect": 3, "nak": 4}
type FaultCommand = tuple[str, str, str, int | None, dict[str, object]]


@dataclass(slots=True, frozen=True)
class FaultChange:
    device: str
    scope: str
    kind: str
    seed: int
    parameters: dict[str, object]
    event: FaultInput | None = None
    payload: Fault | None = None


@dataclass(slots=True, frozen=True)
class FaultRecord:
    device: str
    scope: str
    kind: str
    seed: int
    parameters: dict[str, object]
    t_ns: int
    lower_ns: int
    upper_ns: int
    resource: int | None = None
    address: int | None = None


def validate_fault(
    device: Device, scope: str, kind: str, seed: int | None, parameters: dict[str, object]
) -> FaultChange:
    initial_seed = 0 if seed is None else seed
    SplitMix64(initial_seed)
    model = device.model
    event: FaultInput | None = None
    payload = None
    allowed: set[str] = set()
    if scope == "gpio":
        allowed = {"pin"}
        pin = parameters.get("pin", getattr(model, "pin", None))
        if type(pin) is not int or pin not in device.pins:
            raise ValueError("fault: GPIO pin must belong to the device")
        if isinstance(model, (Sg90, Drv8833)) and pin == model.pin:
            raise ValueError("fault: GPIO faults on PWM device pins are not modeled in v1")
        if kind not in GPIO_FAULTS:
            raise ValueError("fault: unknown GPIO fault")
        payload = Fault(1, pin, 0, GPIO_FAULTS[kind])
    elif scope == "i2c":
        if not isinstance(model, (CustomI2c, Sht3x, Bh1750, Lcd1602, Pcf8591, Sn3218a)):
            raise ValueError("fault: target I2C fault requires an I2C device")
        if kind not in I2C_FAULTS:
            raise ValueError("fault: unknown target I2C fault")
        payload = Fault(2, model.bus, model.address, I2C_FAULTS[kind])
    elif scope == "model":
        if isinstance(model, (CustomI2c, Pcf8591, Sn3218a, Relay, RgbLed, RotaryEncoder, SevenSegment)):
            raise ValueError("fault: model faults are not modeled in this version")
        if isinstance(model, Hcsr04):
            raise ValueError("fault: HC-SR04 model faults are not modeled in this version")
        if kind == "bounce" or (kind == "clear" and isinstance(model, Button)):
            if not isinstance(model, Button):
                raise ValueError("fault: bounce requires a button")
            if kind == "clear":
                event = ClearBounce()
            else:
                allowed = {"offsets_ns"}
                offsets = parameters.get("offsets_ns")
                if not isinstance(offsets, (list, tuple)):
                    raise ValueError("fault: offsets_ns must be an array")
                event = SetBounce(tuple(offsets))
        elif kind in ("noise", "drift", "stuck") or (kind == "clear" and "field" in parameters):
            if not isinstance(model, (Sht3x, Bh1750)):
                raise ValueError("fault: sensor fault requires a sensor")
            allowed = {"field"} if kind == "clear" else {"field", "value"}
            field = cast(SensorField, parameters.get("field"))
            event = (
                ClearSensorFault(field)
                if kind == "clear"
                else SetSensorFault(
                    field,
                    cast(Literal["noise", "drift", "stuck"], kind),
                    cast(float, parameters.get("value")),
                    seed if kind == "noise" else None,
                )
            )
            sensor = SensorFaults(model)
            sensor.step(sensor.initial_state(initial_seed), event, 0)
        else:
            if not isinstance(model, (Sht3x, Bh1750, Lcd1602)):
                raise ValueError("fault: I2C model fault requires an I2C device")
            if kind == "clear":
                event = ClearI2cFault()
            else:
                allowed = {"delay_ns"}
                event = SetI2cFault(
                    cast(Literal["nak", "silence", "stretch", "disconnect"], kind),
                    cast(int, parameters.get("delay_ns", 0)),
                )
    else:
        raise ValueError("fault: scope must be model, gpio or i2c")
    if set(parameters) - allowed:
        raise ValueError("fault: unknown parameters")
    if payload is not None:
        encode(Frame(0, 0, payload))
    return FaultChange(device.name, scope, kind, initial_seed, dict(parameters), event, payload)


def scenario_fault(step: ModelFaultStep | TargetFaultStep, devices: tuple[Device, ...]) -> FaultCommand:
    """Adapt a parsed step to the same named command used by CLI and WebSocket."""
    parameters: dict[str, object] = {}
    if isinstance(step, ModelFaultStep):
        event = step.event
        if isinstance(event, (ClearBounce, ClearI2cFault, ClearSensorFault)):
            kind = "clear"
            if isinstance(event, ClearSensorFault):
                parameters["field"] = event.field
        elif isinstance(event, SetBounce):
            kind = "bounce"
            parameters["offsets_ns"] = event.offsets_ns
        elif isinstance(event, SetSensorFault):
            kind = event.kind
            parameters.update(field=event.field, value=event.value)
        else:
            kind = event.kind
            if kind == "stretch":
                parameters["delay_ns"] = event.delay_ns
        name, scope, seed = step.device, "model", step.seed
        device = next(device for device in devices if device.name == name)
    else:
        payload = step.payload
        scope, kinds = ("gpio", GPIO_FAULTS) if payload.scope == 1 else ("i2c", I2C_FAULTS)
        candidates = [
            device
            for device in devices
            if (scope == "gpio" and payload.resource in device.pins)
            or (
                scope == "i2c"
                and getattr(device.model, "bus", None) == payload.resource
                and getattr(device.model, "address", None) == payload.address
            )
        ]
        if not candidates:
            raise ValueError("no bench device binds this target resource")
        device = candidates[0]
        kind = next(name for name, wire in kinds.items() if wire == payload.kind)
        name, seed = device.name, 0
        if scope == "gpio":
            parameters["pin"] = payload.resource
    validate_fault(device, scope, kind, seed, parameters)
    return name, scope, kind, seed, parameters


def parse_fault_command(command: list[str]) -> tuple[str, str, str, int, dict[str, object]]:
    if len(command) < 5:
        raise ValueError("Expected: fault NAME SCOPE KIND SEED [KEY=JSON ...]")
    parameters: dict[str, object] = {}
    for entry in command[5:]:
        key, separator, raw = entry.partition("=")
        if not separator or key in parameters:
            raise ValueError("fault: expected unique KEY=JSON parameters")
        try:
            parameters[key] = json.loads(raw)
        except (ValueError, RecursionError, OverflowError) as error:
            raise ValueError(f"fault: invalid JSON for parameter {key!r}; use a simple JSON value") from error
    try:
        seed = int(command[4])
    except ValueError as error:
        raise ValueError("fault: seed must be an unsigned 64-bit decimal integer") from error
    return command[1], command[2], command[3], seed, parameters
