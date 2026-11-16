"""Strict scenario input: parsed TOML values in, frozen configuration out.

This module performs no TOML or file I/O. See scenario for a complete example.
"""

import re
from dataclasses import dataclass, replace
from itertools import pairwise
from math import isfinite
from typing import Literal, cast

from twinbench_core.faults import (
    MAX_STRETCH_NS,
    ClearBounce,
    ClearI2cFault,
    ClearSensorFault,
    SensorField,
    SetBounce,
    SetI2cFault,
    SetSensorFault,
)
from twinbench_core.link import GPIO_COUNT, I2C_MAX_DATA, PWM_RANGE, Fault
from twinbench_core.models import (
    HCSR04_MAX_MM,
    HCSR04_MIN_MM,
    INPUT_APPLIED,
    OUTPUT,
    PWM_BALANCED,
    PWM_MS,
    Bh1750,
    Button,
    CustomI2c,
    Drv8833,
    Hcsr04,
    Lcd1602,
    Led,
    Pcf8591,
    Pir,
    Reading,
    Relay,
    RgbLed,
    RotaryEncoder,
    SevenSegment,
    Sg90,
    Sht3x,
    Sn3218a,
    custom_value,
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
    | RgbLed
    | RotaryEncoder
    | SevenSegment
)
type Value = str | int | float | bool | bytes | tuple[int, ...]
type FaultEvent = SetI2cFault | ClearI2cFault | SetSensorFault | ClearSensorFault | SetBounce | ClearBounce

# Wire values absent from the public codec constants are pinned by encode/decode tests.
LEVELS = (("low", 0), ("high", 1))
SELECTS = (("input", 0), ("output", OUTPUT), *((f"alt{i}", i + 2) for i in range(6)))
PULLS = (("off", 0), ("down", 1), ("up", 2))
PWM_MODES = (("ms", PWM_MS), ("balanced", PWM_BALANCED))
I2C_STATUSES = (("ok", 0), ("nak", 1), ("timeout", 2))
NOTICES = (("input_applied", INPUT_APPLIED), ("i2c_timeout", 2))


@dataclass(slots=True, frozen=True)
class Device:
    name: str
    model: DeviceModel


@dataclass(slots=True, frozen=True)
class Condition:
    kind: str
    fields: tuple[tuple[str, Value], ...]

    def get(self, key: str, default: Value | None = None) -> Value | None:
        return dict(self.fields).get(key, default)


@dataclass(slots=True, frozen=True)
class WaitStep:
    name: str
    condition: Condition
    deadline_ns: int


@dataclass(slots=True, frozen=True)
class ObserveStep:
    name: str
    duration_ns: int


@dataclass(slots=True, frozen=True)
class TwinStep:
    name: str
    command: str


@dataclass(slots=True, frozen=True)
class ActionStep:
    name: str
    device: str
    action: str
    field: str | None = None
    value: Reading | None = None
    steps: int | None = None
    direction: Literal["cw", "ccw"] | None = None


@dataclass(slots=True, frozen=True)
class ModelFaultStep:
    name: str
    device: str
    event: FaultEvent
    seed: int | None = None


@dataclass(slots=True, frozen=True)
class TargetFaultStep:
    name: str
    payload: Fault


type Step = WaitStep | ObserveStep | TwinStep | ActionStep | ModelFaultStep | TargetFaultStep


@dataclass(slots=True, frozen=True)
class Check:
    name: str
    kind: str
    condition: Condition
    trigger: Condition | None = None
    delta_ns: int = 0
    after: str | None = None


@dataclass(slots=True, frozen=True)
class Program:
    """An argv description; resolving the sample/binary belongs to the shell."""

    sample: str | None
    binary: str | None
    args: tuple[str, ...]
    i2c: bool
    output_contains: tuple[str, ...] = ()
    stop_signal: str = "TERM"


@dataclass(slots=True, frozen=True)
class Scenario:
    name: str
    target: str
    devices: tuple[Device, ...]
    steps: tuple[Step, ...]
    checks: tuple[Check, ...]
    program: Program | None = None


def _error(path: str, message: str) -> ValueError:
    return ValueError(f"{path}: {message}")


def _table(value: object, path: str) -> dict[str, object]:
    if type(value) is not dict:
        raise _error(path, "expected a table")
    row = cast(dict[object, object], value)
    if any(type(key) is not str for key in row):
        raise _error(path, "expected string keys")
    return cast(dict[str, object], value)


def _keys(row: dict[str, object], allowed: set[str], required: set[str], path: str) -> None:
    for key in sorted(set(row) - allowed):
        raise _error(f"{path}.{key}" if path else key, "unknown key")
    for key in sorted(required - set(row)):
        raise _error(f"{path}.{key}" if path else key, "required field")


def _array(value: object, path: str, *, nonempty: bool = False) -> list[object]:
    if type(value) is not list:
        raise _error(path, "expected an array")
    result = cast(list[object], value)
    if nonempty and not result:
        raise _error(path, "expected a nonempty array")
    return result


def _text(value: object, path: str) -> str:
    if type(value) is not str or not value.strip():
        raise _error(path, "expected a nonempty string")
    return value


def _choice(value: object, choices: tuple[str, ...], path: str) -> str:
    if not choices:
        raise _error(path, "device has no supported sensor fields")
    result = _text(value, path)
    if result not in choices:
        raise _error(path, f"expected one of {', '.join(choices)}")
    return result


def _named(value: object, mapping: tuple[tuple[str, int], ...], path: str) -> int:
    return dict(mapping)[_choice(value, tuple(name for name, _ in mapping), path)]


def _int(value: object, low: int, high: int, path: str) -> int:
    if type(value) is not int or not low <= value <= high:
        raise _error(path, f"expected an integer in [{low}, {high}]")
    return value


def _number(value: object, low: float, high: float, path: str) -> float:
    if type(value) not in (int, float):
        raise _error(path, "expected a finite number")
    number = cast(int | float, value)
    if not low <= number <= high or not isfinite(number):
        raise _error(path, f"expected a finite number in [{low}, {high}]")
    return float(number)


def _bool(value: object, path: str) -> bool:
    if type(value) is not bool:
        raise _error(path, "expected a boolean")
    return value


def _ms(value: object, path: str, *, positive: bool = False) -> int:
    # Integer milliseconds keep conversions exact, including at uint64 limits.
    return _int(value, 1 if positive else 0, (2**64 - 1) // 1_000_000, path) * 1_000_000


def _offsets(value: object, path: str) -> tuple[int, ...]:
    offsets = tuple(_int(item, 1, 2**64 - 1, f"{path}[{i}]") for i, item in enumerate(_array(value, path)))
    if len(offsets) % 2 or any(a >= b for a, b in pairwise(offsets)):
        raise _error(path, "expected an even number of strictly increasing positive offsets")
    return offsets


def _sensor_fields(model: DeviceModel) -> dict[str, tuple[float, float]]:
    if isinstance(model, Pcf8591):
        return dict.fromkeys(("ain0", "ain1", "ain2", "ain3"), (0, 255))
    if isinstance(model, Hcsr04):
        return {"distance_mm": (HCSR04_MIN_MM, HCSR04_MAX_MM)}
    if isinstance(model, Sht3x):
        return {"temperature_c": (-45, 130), "humidity_pct": (0, 100)}
    if isinstance(model, Bh1750):
        return {"illuminance_lux": (0, 65535 / 1.2)}
    return {}


def parse_device(value: object, path: str) -> Device:
    """Parse one model configuration with field paths shared by bench and scenario."""
    row = _table(value, path)
    name = _text(row.get("name"), f"{path}.name")
    if row.get("kind") == "custom":
        _keys(row, {"name", "kind", "model", "bus", "address"}, {"name", "kind", "model"}, path)
        custom = row["model"]
        if not isinstance(custom, CustomI2c):
            raise _error(f"{path}.model", "expected a loaded CustomI2c instance (shell resolves module:Class)")
        try:
            custom.validate()
        except (ValueError, TypeError) as error:
            raise _error(f"{path}.model", str(error)) from error
        for key, high in (("bus", 255), ("address", 127)):
            if key in row and _int(row[key], 0, high, f"{path}.{key}") != getattr(custom, key):
                raise _error(f"{path}.{key}", "binding differs from model instance")
        return Device(name, custom)
    kind = _choice(
        row.get("kind"),
        (
            "led",
            "button",
            "pir",
            "sg90",
            "drv8833",
            "sht3x",
            "bh1750",
            "lcd1602",
            "hcsr04",
            "pcf8591",
            "sn3218a",
            "relay",
            "seven_segment",
            "rgb_led",
            "rotary_encoder",
            "custom",
        ),
        f"{path}.kind",
    )
    extras: dict[str, set[str]] = {
        "led": set(),
        "button": {"contact_level", "bounce_ns"},
        "pir": {"hold_ns"},
        "sg90": set(),
        "drv8833": {"right_pins", "left_pins", "reverse_left"},
        "sht3x": {"temperature_c", "humidity_pct"},
        "bh1750": {"illuminance_lux"},
        "lcd1602": set(),
        "pcf8591": {"ain0", "ain1", "ain2", "ain3"},
        "sn3218a": set(),
        "hcsr04": {"distance_mm"},
        "relay": {"active_level"},
        "seven_segment": {"dp", "settle_ns"},
        "rgb_led": {"common_anode"},
        "rotary_encoder": {"edge_ns", "lead_ns"},
    }
    extra = extras[kind]
    i2c = kind in ("sht3x", "bh1750", "lcd1602", "pcf8591", "sn3218a")
    multi = {
        "seven_segment": ("a", "b", "c", "d", "e", "f", "g"),
        "rgb_led": ("red", "green", "blue"),
        "rotary_encoder": ("a", "b", "button"),
    }
    binding = (
        set(multi[kind])
        if kind in multi
        else {"bus", "address"}
        if i2c
        else {"trigger", "echo"}
        if kind == "hcsr04"
        else {"pin"}
    )
    _keys(row, {"name", "kind"} | binding | extra, {"name", "kind"} | binding, path)
    model: DeviceModel
    if kind in multi:
        pins = {key: _int(row[key], 0, GPIO_COUNT - 1, f"{path}.{key}") for key in multi[kind]}
        if kind == "seven_segment" and "dp" in row:
            pins["dp"] = _int(row["dp"], 0, GPIO_COUNT - 1, f"{path}.dp")
        seen: set[int] = set()
        for key, pin in pins.items():
            if pin in seen:
                raise _error(f"{path}.{key}", "duplicate GPIO binding")
            seen.add(pin)
        if kind == "seven_segment":
            model = SevenSegment(
                **{k: pins[k] for k in multi[kind]},
                dp=pins.get("dp"),
                settle_ns=_int(row.get("settle_ns", SevenSegment().settle_ns), 1, 2**64 - 1, f"{path}.settle_ns"),
            )
        elif kind == "rgb_led":
            model = RgbLed(**pins, common_anode=_bool(row.get("common_anode", False), f"{path}.common_anode"))
        else:
            defaults = RotaryEncoder()
            model = RotaryEncoder(
                **pins,
                edge_ns=_int(row.get("edge_ns", defaults.edge_ns), 1, 2**64 - 1, f"{path}.edge_ns"),
                lead_ns=_int(row.get("lead_ns", defaults.lead_ns), 1, 2**64 - 1, f"{path}.lead_ns"),
            )
    elif kind == "hcsr04":
        trigger = _int(row["trigger"], 0, GPIO_COUNT - 1, f"{path}.trigger")
        echo = _int(row["echo"], 0, GPIO_COUNT - 1, f"{path}.echo")
        if trigger == echo:
            raise _error(f"{path}.echo", "trigger and echo pins must be distinct")
        model = Hcsr04(
            trigger,
            echo,
            _int(row.get("distance_mm", Hcsr04().distance_mm), HCSR04_MIN_MM, HCSR04_MAX_MM, f"{path}.distance_mm"),
        )
    elif i2c:
        bus = _int(row["bus"], 0, 255, f"{path}.bus")
        address = _int(row["address"], 0, 127, f"{path}.address")
        if kind == "pcf8591":
            address = _int(row["address"], 0x48, 0x4F, f"{path}.address")
            model = Pcf8591(bus, address, *(_int(row.get(f"ain{i}", 0), 0, 255, f"{path}.ain{i}") for i in range(4)))
        elif kind == "sn3218a":
            model = Sn3218a(bus, _int(row["address"], 0x54, 0x54, f"{path}.address"))
        elif kind == "sht3x":
            defaults = Sht3x()
            model = Sht3x(
                bus,
                address,
                _number(row.get("temperature_c", defaults.temperature_c), -45, 130, f"{path}.temperature_c"),
                _number(row.get("humidity_pct", defaults.humidity_pct), 0, 100, f"{path}.humidity_pct"),
            )
        elif kind == "bh1750":
            model = Bh1750(
                bus,
                address,
                _number(
                    row.get("illuminance_lux", Bh1750().illuminance_lux), 0, 65535 / 1.2, f"{path}.illuminance_lux"
                ),
            )
        else:
            model = Lcd1602(bus, address)
    else:
        pin = _int(row["pin"], 0, GPIO_COUNT - 1, f"{path}.pin")
        if kind == "led":
            model = Led(pin)
        elif kind == "relay":
            model = Relay(pin, _int(row.get("active_level", 1), 0, 1, f"{path}.active_level"))
        elif kind == "button":
            model = Button(
                pin,
                _int(row.get("contact_level", 0), 0, 1, f"{path}.contact_level"),
                _offsets(row.get("bounce_ns", []), f"{path}.bounce_ns"),
            )
        elif kind == "pir":
            model = Pir(pin, _int(row.get("hold_ns", Pir().hold_ns), 1, 2**64 - 1, f"{path}.hold_ns"))
        elif kind == "sg90":
            model = Sg90(pin)
        else:
            pairs: list[tuple[int, int]] = []
            for key, default in (("right_pins", Drv8833().right_pins), ("left_pins", Drv8833().left_pins)):
                items = _array(row.get(key, list(default)), f"{path}.{key}")
                if len(items) != 2:
                    raise _error(f"{path}.{key}", "expected two pins")
                pairs.append(
                    (
                        _int(items[0], 0, GPIO_COUNT - 1, f"{path}.{key}[0]"),
                        _int(items[1], 0, GPIO_COUNT - 1, f"{path}.{key}[1]"),
                    )
                )
            if len({pin, *pairs[0], *pairs[1]}) != 5:
                raise _error(path, "motor pin bindings must be distinct")
            model = Drv8833(pin, pairs[0], pairs[1], _bool(row.get("reverse_left", True), f"{path}.reverse_left"))
    return Device(name, model)


def _bound_device(value: object, devices: tuple[Device, ...], path: str) -> Device:
    name = _text(value, path)
    for device in devices:
        if device.name == name:
            return device
    raise _error(path, f"unknown device {name!r}")


def _reading_fields(model: DeviceModel) -> dict[str, str]:
    result = {"value": "bool"}
    if isinstance(model, CustomI2c):
        result.update(
            {
                name: "bool" if annotation is bool else "text" if annotation is str else "number"
                for name, annotation in model.reading_types
            }
        )
    elif isinstance(model, Relay):
        result.update(closed="bool")
    elif isinstance(model, SevenSegment):
        result.update(mask="number", digit="number", symbol="text", transitional="bool", decimal_point="bool")
    elif isinstance(model, RgbLed):
        result.update(red="bool", green="bool", blue="bool", color="text")
    elif isinstance(model, RotaryEncoder):
        result.update(position="number", a="number", b="number", pressed="bool")
    elif isinstance(model, (Sht3x, Bh1750)):
        result.update(dict.fromkeys(_sensor_fields(model), "number"))
    elif isinstance(model, Pcf8591):
        result.update({"analog_output": "number", "output_enabled": "bool", "adc": "number"})
    elif isinstance(model, Sn3218a):
        result.update(
            {"channels": "array", "shutdown": "bool", **dict.fromkeys((f"channels[{i}]" for i in range(18)), "number")}
        )
    elif isinstance(model, Hcsr04):
        result.update(dict.fromkeys(("distance_mm", "echo_us", "measured_mm"), "number"))
    elif isinstance(model, Sg90):
        result.update({"angle_deg": "number", "pulse_us": "number"})
    elif isinstance(model, Lcd1602):
        result.update({"lines[0]": "text", "lines[1]": "text", "backlight": "bool"})
    elif isinstance(model, Drv8833):
        result.update(
            {"right.direction": "text", "right.speed": "number", "left.direction": "text", "left.speed": "number"}
        )
    return result


def _condition(value: object, devices: tuple[Device, ...], path: str) -> Condition:
    row = _table(value, path)
    kind = _choice(row.get("kind"), ("gpio", "gpio_edge", "pwm", "i2c", "notice", "display"), f"{path}.kind")
    fields: dict[str, Value] = {}
    required: set[str]
    allowed: set[str]
    if kind in ("gpio", "gpio_edge"):
        required = {"pin"} | ({"edge"} if kind == "gpio_edge" else set())
        allowed = required | ({"source"} if kind == "gpio_edge" else {"level", "select", "pull"})
        fields["pin"] = _int(row.get("pin"), 0, GPIO_COUNT - 1, f"{path}.pin")
        if kind == "gpio_edge":
            fields["edge"] = _choice(row.get("edge"), ("rising", "falling", "either"), f"{path}.edge")
            fields["source"] = _choice(row.get("source", "out"), ("out", "applied"), f"{path}.source")
        else:
            for key, mapping in (("level", LEVELS), ("select", SELECTS), ("pull", PULLS)):
                if key in row:
                    fields[key] = _named(row[key], mapping, f"{path}.{key}")
    elif kind == "pwm":
        required, allowed = {"pin"}, {"pin", "duty", "frequency_hz", "mode"}
        limits = {
            "pin": (0, GPIO_COUNT - 1),
            "duty": (0, PWM_RANGE),
            "frequency_hz": (1, 2**32 - 1),
        }
        for key in limits.keys() & row.keys():
            fields[key] = _int(row[key], *limits[key], f"{path}.{key}")
        if "mode" in row:
            fields["mode"] = _named(row["mode"], PWM_MODES, f"{path}.mode")
    elif kind == "i2c":
        required, allowed = {"bus", "address"}, {"bus", "address", "status", "read_len", "data", "stop"}
        for key, high in (("bus", 255), ("address", 127), ("read_len", I2C_MAX_DATA)):
            if key in row:
                fields[key] = _int(row[key], 0, high, f"{path}.{key}")
        if "status" in row:
            fields["status"] = _named(row["status"], I2C_STATUSES, f"{path}.status")
        if "stop" in row:
            fields["stop"] = _bool(row["stop"], f"{path}.stop")
        if "data" in row:
            data = _array(row["data"], f"{path}.data")
            if len(data) > I2C_MAX_DATA:
                raise _error(f"{path}.data", "I2C data exceeds maximum length")
            fields["data"] = bytes(_int(byte, 0, 255, f"{path}.data[{i}]") for i, byte in enumerate(data))
    elif kind == "notice":
        notice_kind = _named(row.get("notice"), NOTICES, f"{path}.notice")
        required, allowed = {"notice"}, {"notice", "related_seq"}
        fields["notice"] = notice_kind
        if notice_kind == INPUT_APPLIED:
            allowed |= {"pin", "level"}
            if "pin" in row:
                fields["pin"] = _int(row["pin"], 0, GPIO_COUNT - 1, f"{path}.pin")
            if "level" in row:
                fields["level"] = _named(row["level"], LEVELS, f"{path}.level")
        if "related_seq" in row:
            fields["related_seq"] = _int(row["related_seq"], 0, 2**32 - 1, f"{path}.related_seq")
    else:
        required = allowed = {"device", "field", "op", "value"}
        device = _bound_device(row.get("device"), devices, f"{path}.device")
        field = _text(row.get("field"), f"{path}.field")
        field_type = _reading_fields(device.model).get(field)
        if field_type is None:
            raise _error(f"{path}.field", "unknown reading field")
        ops = (
            ("eq", "ne", "lt", "le", "gt", "ge", "between")
            if field_type == "number"
            else ("eq", "ne", "contains")
            if field_type == "text"
            else ("eq", "ne")
        )
        fields.update(device=device.name, field=field, op=_choice(row.get("op"), ops, f"{path}.op"))
        if field_type == "number":
            if fields["op"] == "between":
                required = allowed = {"device", "field", "op", "min", "max"}
                for key in ("min", "max"):
                    fields[key] = _number(
                        row.get(key), -1.7976931348623157e308, 1.7976931348623157e308, f"{path}.{key}"
                    )
                if cast(float, fields["min"]) > cast(float, fields["max"]):
                    raise _error(f"{path}.max", "must be greater than or equal to min")
            else:
                fields["value"] = _number(
                    row.get("value"), -1.7976931348623157e308, 1.7976931348623157e308, f"{path}.value"
                )
                if fields["op"] in ("eq", "ne"):
                    allowed = allowed | {"tolerance"}
                    fields["tolerance"] = _number(
                        row.get("tolerance", 0), 0, 1.7976931348623157e308, f"{path}.tolerance"
                    )
        elif field_type == "array":
            items = _array(row.get("value"), f"{path}.value")
            if len(items) != 18:
                raise _error(f"{path}.value", "expected 18 channel values")
            fields["value"] = tuple(_int(item, 0, 255, f"{path}.value[{i}]") for i, item in enumerate(items))
        elif field_type == "bool":
            fields["value"] = _bool(row.get("value"), f"{path}.value")
        else:
            if type(row.get("value")) is not str:
                raise _error(f"{path}.value", "expected a string")
            fields["value"] = cast(str, row["value"])
    _keys(row, allowed | {"kind"}, required | {"kind"}, path)
    return Condition(kind, tuple(sorted(fields.items())))


def _step(value: object, devices: tuple[Device, ...], path: str) -> Step:
    row = _table(value, path)
    name = _text(row.get("name"), f"{path}.name")
    kind = _choice(
        row.get("kind"),
        ("wait", "observe", "twin", "press", "release", "motion", "set", "model_fault", "target_fault", "rotate"),
        f"{path}.kind",
    )
    base = {"name", "kind"}
    if kind == "wait":
        _keys(row, base | {"condition", "deadline_ms"}, base | {"condition", "deadline_ms"}, path)
        return WaitStep(
            name,
            _condition(row["condition"], devices, f"{path}.condition"),
            _ms(row["deadline_ms"], f"{path}.deadline_ms", positive=True),
        )
    if kind == "observe":
        _keys(row, base | {"duration_ms"}, base | {"duration_ms"}, path)
        return ObserveStep(name, _ms(row["duration_ms"], f"{path}.duration_ms", positive=True))
    if kind == "twin":
        _keys(row, base | {"command"}, base | {"command"}, path)
        command = _text(row["command"], f"{path}.command")
        if any(not 0x20 <= ord(char) <= 0x7E for char in command):
            raise _error(f"{path}.command", "expected one line of printable ASCII characters and spaces")
        return TwinStep(name, command)
    if kind == "target_fault":
        scope = _choice(row.get("scope"), ("gpio", "i2c"), f"{path}.scope")
        binding = {"pin"} if scope == "gpio" else {"bus", "address"}
        _keys(row, base | {"scope", "fault"} | binding, base | {"scope", "fault"} | binding, path)
        fault = _choice(
            row["fault"],
            ("clear", "stuck_low", "stuck_high", "disconnect") if scope == "gpio" else ("clear", "disconnect", "nak"),
            f"{path}.fault",
        )
        resource = _int(
            row["pin" if scope == "gpio" else "bus"],
            0,
            GPIO_COUNT - 1 if scope == "gpio" else 255,
            f"{path}.{'pin' if scope == 'gpio' else 'bus'}",
        )
        address = 0 if scope == "gpio" else _int(row["address"], 0, 127, f"{path}.address")
        return TargetFaultStep(
            name,
            Fault(
                1 if scope == "gpio" else 2,
                resource,
                address,
                {"clear": 0, "stuck_low": 1, "stuck_high": 2, "disconnect": 3, "nak": 4}[fault],
            ),
        )
    device = _bound_device(row.get("device"), devices, f"{path}.device")
    if kind == "rotate":
        _keys(row, base | {"device", "steps", "direction"}, base | {"device", "steps", "direction"}, path)
        if not isinstance(device.model, RotaryEncoder):
            raise _error(f"{path}.device", "rotate requires a rotary_encoder")
        return ActionStep(
            name,
            device.name,
            kind,
            steps=_int(row["steps"], 1, 16, f"{path}.steps"),
            direction=cast(Literal["cw", "ccw"], _choice(row["direction"], ("cw", "ccw"), f"{path}.direction")),
        )
    if kind == "model_fault":
        return _model_fault(row, device, path)
    _keys(
        row,
        base | {"device"} | ({"field", "value"} if kind == "set" else set()),
        base | {"device"} | ({"field", "value"} if kind == "set" else set()),
        path,
    )
    if kind == "set":
        if isinstance(device.model, CustomI2c):
            field = _choice(row["field"], tuple(device.model.config_types()), f"{path}.field")
            try:
                setting = custom_value(row["value"], device.model.config_types()[field])
                replace(device.model, **{field: setting})
            except ValueError as error:
                raise _error(f"{path}.value", str(error)) from error
            return ActionStep(name, device.name, kind, field, setting)
        fields = _sensor_fields(device.model)
        field = _choice(row["field"], tuple(fields), f"{path}.field")
        if isinstance(device.model, Pcf8591):
            return ActionStep(name, device.name, kind, field, _int(row["value"], 0, 255, f"{path}.value"))
        if isinstance(device.model, Hcsr04):
            return ActionStep(
                name, device.name, kind, field, _int(row["value"], HCSR04_MIN_MM, HCSR04_MAX_MM, f"{path}.value")
            )
        return ActionStep(name, device.name, kind, field, _number(row["value"], *fields[field], f"{path}.value"))
    if not isinstance(device.model, (Button, RotaryEncoder) if kind in ("press", "release") else Pir):
        raise _error(f"{path}.device", f"device does not support {kind}")
    return ActionStep(name, device.name, kind)


def _model_fault(row: dict[str, object], device: Device, path: str) -> ModelFaultStep:
    """Use the wrapper's own events; clear+field clears that sensor field only."""
    if isinstance(device.model, (CustomI2c, Pcf8591, Sn3218a, Relay, SevenSegment, RgbLed, RotaryEncoder)):
        raise _error(f"{path}.device", "model faults are not modeled in this version")
    if isinstance(device.model, Hcsr04):
        raise _error(f"{path}.device", "HC-SR04 model faults are not modeled in this version")
    fault = _choice(
        row.get("fault"),
        ("clear", "nak", "silence", "stretch", "disconnect", "noise", "drift", "stuck", "bounce"),
        f"{path}.fault",
    )
    base = {"name", "kind", "device", "fault"}
    fields = _sensor_fields(device.model)
    event: FaultEvent
    seed: int | None = None
    if fault in ("noise", "drift", "stuck") or (fault == "clear" and "field" in row):
        field = cast(SensorField, _choice(row.get("field"), tuple(fields), f"{path}.field"))
        value_key = {"noise": "amplitude", "drift": "rate_per_s", "stuck": "value"}.get(fault)
        required: set[str] = base | {"field"}
        if value_key is not None:
            required.add(value_key)
        _keys(row, required | ({"seed"} if fault == "noise" else set()), required, path)
        if value_key is None:
            event = ClearSensorFault(field)
        else:
            low, high = fields[field]
            bounds = (
                (0, high - low)
                if fault == "noise"
                else (low, high)
                if fault == "stuck"
                else (-1.7976931348623157e308, 1.7976931348623157e308)
            )
            amount = _number(row[value_key], *bounds, f"{path}.{value_key}")
            event = SetSensorFault(field, cast("Literal['noise', 'drift', 'stuck']", fault), amount)
            if "seed" in row:
                seed = _int(row["seed"], 0, 2**64 - 1, f"{path}.seed")
    elif fault == "bounce" or (fault == "clear" and isinstance(device.model, Button)):
        if not isinstance(device.model, Button):
            raise _error(f"{path}.device", "bounce requires a button")
        keys: set[str] = base | ({"offsets_ns"} if fault == "bounce" else set())
        _keys(row, keys, keys, path)
        if fault == "bounce":
            offsets = _offsets(row["offsets_ns"], f"{path}.offsets_ns")
            if not offsets:
                raise _error(f"{path}.offsets_ns", "use clear to disable bounce")
            event = SetBounce(offsets)
        else:
            event = ClearBounce()
    else:
        if not isinstance(device.model, (Sht3x, Bh1750, Lcd1602)):
            raise _error(f"{path}.device", "device has no I2C-model faults")
        keys = base.copy()
        if fault == "stretch":
            keys.add("delay_ms")
        _keys(row, keys, keys, path)
        if fault == "clear":
            event = ClearI2cFault()
        else:
            delay = _ms(row["delay_ms"], f"{path}.delay_ms", positive=True) if fault == "stretch" else 0
            if delay > MAX_STRETCH_NS:
                raise _error(f"{path}.delay_ms", "stretch exceeds the model limit")
            event = SetI2cFault(cast("Literal['nak', 'silence', 'stretch', 'disconnect']", fault), delay)
    return ModelFaultStep(_text(row["name"], f"{path}.name"), device.name, event, seed)


def _implies(trigger: Condition, condition: Condition) -> bool:
    if trigger.kind != condition.kind:
        return False
    for key, value in condition.fields:
        if (
            trigger.kind == "gpio_edge"
            and key == "edge"
            and value == "either"
            and trigger.get(key) in ("rising", "falling", "either")
        ):
            continue
        if trigger.get(key) != value:
            return False
    return True


def _check(value: object, devices: tuple[Device, ...], path: str) -> Check:
    row = _table(value, path)
    name = _text(row.get("name"), f"{path}.name")
    kind = _choice(row.get("kind"), ("eventually", "never", "within", "max_gap"), f"{path}.kind")
    keys: set[str] = {"name", "kind", "condition"}
    if kind == "within":
        keys |= {"trigger", "within_ms"}
    elif kind == "max_gap":
        keys |= {"max_gap_ms"}
    _keys(row, keys | {"after"}, keys, path)
    condition = _condition(row["condition"], devices, f"{path}.condition")
    trigger = _condition(row["trigger"], devices, f"{path}.trigger") if kind == "within" else None
    if trigger is not None and _implies(trigger, condition):
        raise _error(f"{path}.trigger", "within trigger must not imply condition; use max_gap for a period")
    duration = (
        _ms(row["within_ms"], f"{path}.within_ms")
        if kind == "within"
        else _ms(row["max_gap_ms"], f"{path}.max_gap_ms")
        if kind == "max_gap"
        else 0
    )
    return Check(
        name,
        kind,
        condition,
        trigger,
        duration,
        _text(row["after"], f"{path}.after") if "after" in row else None,
    )


def _program(value: object) -> Program:
    row = _table(value, "program")
    _keys(row, {"sample", "binary", "args", "i2c", "output_contains", "stop_signal"}, {"i2c"}, "program")
    if ("sample" in row) == ("binary" in row):
        raise _error("program", "expected exactly one of sample or binary")
    key = "sample" if "sample" in row else "binary"
    source = _text(row[key], f"program.{key}")
    if "\0" in source or (key == "sample" and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", source) is None):
        raise _error(f"program.{key}", "expected a sample name or a binary path")
    args: list[str] = []
    for i, arg in enumerate(_array(row.get("args", []), "program.args")):
        if type(arg) is not str or "\0" in arg:
            raise _error(f"program.args[{i}]", "expected a string without NUL")
        args.append(arg)
    return Program(
        source if key == "sample" else None,
        source if key == "binary" else None,
        tuple(args),
        _bool(row["i2c"], "program.i2c"),
        tuple(
            _text(item, f"program.output_contains[{i}]")
            for i, item in enumerate(_array(row.get("output_contains", []), "program.output_contains"))
        ),
        _choice(row.get("stop_signal", "TERM"), ("TERM", "INT"), "program.stop_signal"),
    )


def parse_scenario(value: object) -> Scenario:
    """Reject unknown keys, coercions and invalid ranges, naming the input path."""
    row = _table(value, "scenario")
    _keys(
        row,
        {"name", "target", "devices", "steps", "checks", "program"},
        {"name", "target", "devices", "steps", "checks"},
        "",
    )
    target = _choice(row["target"], ("twin", "qemu"), "target")
    if target == "qemu" and "program" not in row:
        raise _error("program", "qemu requires a program")
    if target == "twin" and "program" in row:
        raise _error("program", "program is only supported for qemu; use twin steps")
    devices = tuple(
        parse_device(item, f"devices[{i}]") for i, item in enumerate(_array(row["devices"], "devices", nonempty=True))
    )
    names: set[str] = set()
    pins: set[int] = set()
    addresses: set[tuple[int, int]] = set()
    for i, device in enumerate(devices):
        path = f"devices[{i}]"
        if device.name in names:
            raise _error(f"{path}.name", "duplicate device name")
        names.add(device.name)
        model = device.model
        if isinstance(model, (CustomI2c, Sht3x, Bh1750, Lcd1602, Pcf8591, Sn3218a)):
            address = (model.bus, model.address)
            if address in addresses:
                raise _error(f"{path}.address", "duplicate I2C binding")
            addresses.add(address)
        else:
            if isinstance(model, (SevenSegment, RgbLed, RotaryEncoder)):
                for pin in model.pins:
                    if pin in pins:
                        key = next(
                            k
                            for k in ("a", "b", "c", "d", "e", "f", "g", "dp", "red", "green", "blue", "button")
                            if getattr(model, k, None) == pin
                        )
                        raise _error(f"{path}.{key}", "duplicate GPIO binding")
                pins.update(model.pins)
                continue
            if isinstance(model, Hcsr04):
                for key, pin in (("trigger", model.trigger), ("echo", model.echo)):
                    if pin in pins:
                        raise _error(f"{path}.{key}", "duplicate GPIO binding")
                pins.update((model.trigger, model.echo))
                continue
            bound: set[int] = {model.pin}
            if isinstance(model, Drv8833):
                bound.update((*model.right_pins, *model.left_pins))
            if bound & pins:
                raise _error(f"{path}.pin", "duplicate GPIO binding")
            pins.update(bound)
    steps = tuple(_step(item, devices, f"steps[{i}]") for i, item in enumerate(_array(row["steps"], "steps")))
    checks = tuple(
        _check(item, devices, f"checks[{i}]") for i, item in enumerate(_array(row["checks"], "checks", nonempty=True))
    )
    for label, entries in (("steps", steps), ("checks", checks)):
        seen: set[str] = set()
        for i, entry in enumerate(entries):
            if entry.name in seen:
                raise _error(f"{label}[{i}].name", "duplicate name")
            seen.add(entry.name)
    for i, step in enumerate(steps):
        if isinstance(step, TwinStep) and target != "twin":
            raise _error(f"steps[{i}].kind", "twin commands require target twin")
    for i, check in enumerate(checks):
        if check.after is not None and check.after not in {step.name for step in steps}:
            raise _error(f"checks[{i}].after", "unknown step name")
    return Scenario(
        _text(row["name"], "name"),
        target,
        devices,
        steps,
        checks,
        _program(row["program"]) if "program" in row else None,
    )
