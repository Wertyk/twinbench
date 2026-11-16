"""Strict parsed-value boundary, covering every scenario variant and error path."""

import re
import tomllib
from copy import deepcopy
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from twinbench_core.scenario import ActionStep, ModelFaultStep, TargetFaultStep, WaitStep, parse_scenario

DEVICES = [
    {"name": "led", "kind": "led", "pin": 16},
    {"name": "button", "kind": "button", "pin": 20},
    {"name": "pir", "kind": "pir", "pin": 21},
    {"name": "servo", "kind": "sg90", "pin": 18},
    {"name": "climate", "kind": "sht3x", "bus": 1, "address": 0x44},
    {"name": "light", "kind": "bh1750", "bus": 1, "address": 0x23},
    {"name": "lcd", "kind": "lcd1602", "bus": 1, "address": 0x27},
    {"name": "motor", "kind": "drv8833", "pin": 17},
]
CONDITIONS = [
    {"kind": "gpio", "pin": 16, "level": "high", "select": "output", "pull": "off"},
    {"kind": "gpio_edge", "pin": 20, "edge": "falling", "source": "applied"},
    {"kind": "pwm", "pin": 18, "duty": 25, "frequency_hz": 50, "mode": "ms"},
    {"kind": "i2c", "bus": 1, "address": 0x44, "status": "ok", "read_len": 6, "data": [44, 6], "stop": True},
    {"kind": "notice", "notice": "input_applied", "pin": 20, "level": "low", "related_seq": 42},
    {"kind": "display", "device": "lcd", "field": "lines[0]", "op": "contains", "value": "Hello"},
]
STEPS = [
    {"name": "ready", "kind": "wait", "condition": CONDITIONS[0], "deadline_ms": 3000},
    {"name": "press", "kind": "press", "device": "button"},
    {"name": "release", "kind": "release", "device": "button"},
    {"name": "motion", "kind": "motion", "device": "pir"},
    {"name": "set", "kind": "set", "device": "climate", "field": "temperature_c", "value": 22.5},
    *[
        {"name": fault, "kind": "model_fault", "device": "climate", "fault": fault}
        for fault in ("nak", "silence", "disconnect", "clear")
    ],
    {"name": "stretch", "kind": "model_fault", "device": "climate", "fault": "stretch", "delay_ms": 20},
    {
        "name": "noise",
        "kind": "model_fault",
        "device": "climate",
        "fault": "noise",
        "field": "temperature_c",
        "amplitude": 2,
        "seed": 42,
    },
    {
        "name": "drift",
        "kind": "model_fault",
        "device": "light",
        "fault": "drift",
        "field": "illuminance_lux",
        "rate_per_s": -2,
    },
    {
        "name": "stuck",
        "kind": "model_fault",
        "device": "climate",
        "fault": "stuck",
        "field": "temperature_c",
        "value": -45,
    },
    {"name": "bounce", "kind": "model_fault", "device": "button", "fault": "bounce", "offsets_ns": [1, 2]},
    *[
        {"name": f"gpio-{fault}", "kind": "target_fault", "scope": "gpio", "pin": 16, "fault": fault}
        for fault in ("stuck_low", "stuck_high", "disconnect", "clear")
    ],
    *[
        {"name": f"i2c-{fault}", "kind": "target_fault", "scope": "i2c", "bus": 1, "address": 0x44, "fault": fault}
        for fault in ("nak", "disconnect", "clear")
    ],
]
CHECKS = [
    {
        "name": kind,
        "kind": kind,
        "condition": CONDITIONS[0],
        **({"trigger": CONDITIONS[4], "within_ms": 20} if kind == "within" else {}),
    }
    for kind in ("eventually", "never", "within")
]


def config(*, steps=None, checks=None):
    return deepcopy(
        {
            "name": "M3",
            "target": "twin",
            "devices": DEVICES,
            "steps": steps or [],
            "checks": CHECKS if checks is None else checks,
        }
    )


def rejects(data, path):
    with pytest.raises(ValueError, match=re.escape(path) + ":"):
        parse_scenario(data)


def test_all_steps_and_deeply_immutable_results():
    data = config(steps=STEPS)
    scenario = parse_scenario(data)
    assert len(scenario.steps) == len(STEPS)
    assert isinstance(scenario.steps[0], WaitStep)
    assert isinstance(scenario.steps[1], ActionStep)
    assert isinstance(scenario.steps[5], ModelFaultStep)
    assert isinstance(scenario.steps[-1], TargetFaultStep)
    assert scenario.steps[-1].payload.kind == 0
    assert scenario.steps[-2].payload.kind == 3
    assert scenario.steps[-3].payload.kind == 4
    with pytest.raises(FrozenInstanceError):
        scenario.name = "changed"
    data["steps"][0]["condition"]["pin"] = 27
    data["devices"][0]["pin"] = 27
    assert scenario.steps[0].condition.get("pin") == 16
    assert scenario.devices[0].model.pin == 16
    assert not hasattr(scenario, "__dict__")


@pytest.mark.parametrize("step", STEPS, ids=lambda row: row["name"])
@pytest.mark.parametrize("problem", ["unknown", "type", "bounds"])
def test_every_step_rejects_unknown_key_type_and_out_of_domain(step, problem):
    data = config(steps=[step])
    row = data["steps"][0]
    if problem == "unknown":
        row["surprise"] = 1
        path = "surprise"
    elif problem == "type":
        row["name"] = 42
        path = "name"
    elif row["kind"] == "wait":
        row["deadline_ms"] = -1
        path = "deadline_ms"
    elif row["kind"] == "target_fault":
        path = "pin" if row["scope"] == "gpio" else "address"
        row[path] = 256
    else:
        row["device"] = "unknown"
        path = "device"
    rejects(data, "steps[0]." + path)


@pytest.mark.parametrize("condition", CONDITIONS, ids=lambda row: row["kind"])
@pytest.mark.parametrize("problem", ["unknown", "type", "bounds"])
def test_every_condition_rejects_unknown_key_type_and_out_of_domain(condition, problem):
    data = config(checks=[{"name": "check", "kind": "eventually", "condition": condition}])
    row = data["checks"][0]["condition"]
    key = (
        "device"
        if row["kind"] == "display"
        else "bus"
        if row["kind"] == "i2c"
        else "notice"
        if row["kind"] == "notice"
        else "pin"
    )
    if problem == "unknown":
        key, value = "surprise", True
    elif problem == "type":
        value = 42 if key == "device" else "1"
    else:
        value = "unknown" if key == "device" else 256
    row[key] = value
    rejects(data, "checks[0].condition." + key)


@pytest.mark.parametrize("check", CHECKS, ids=lambda row: row["kind"])
@pytest.mark.parametrize("problem", ["unknown", "type", "bounds"])
def test_every_check_rejects_unknown_key_type_and_out_of_domain(check, problem):
    data = config(checks=[check])
    row = data["checks"][0]
    key, value = (
        ("extra", 1)
        if problem == "unknown"
        else ("name", 3)
        if problem == "type"
        else ("within_ms", -1)
        if row["kind"] == "within"
        else ("name", "")
    )
    row[key] = value
    rejects(data, "checks[0]." + key)


@pytest.mark.parametrize("section", ["steps", "checks"])
def test_unknown_kind(section):
    data = config(steps=[STEPS[0]])
    data[section][0]["kind"] = "unknown"
    rejects(data, section + "[0].kind")


def test_unknown_condition_kind_and_nested_wait_path():
    data = config(steps=[STEPS[0]])
    data["steps"][0]["condition"]["kind"] = "unknown"
    rejects(data, "steps[0].condition.kind")
    data = config(steps=[STEPS[0], STEPS[1], {**STEPS[0], "name": "later", "deadline_ms": True}])
    rejects(data, "steps[2].deadline_ms")


@pytest.mark.parametrize("kind", ["led", "button", "pir", "sg90", "drv8833", "sht3x", "bh1750", "lcd1602"])
@pytest.mark.parametrize("problem", ["unknown", "type", "bounds"])
def test_every_device_variant_is_strict(kind, problem):
    data = config()
    row = next(d for d in data["devices"] if d["kind"] == kind)
    i = data["devices"].index(row)
    key = "bus" if "bus" in row else "pin"
    if problem == "unknown":
        key, value = "typo", 1
    else:
        value = True if problem == "type" else -1
    row[key] = value
    rejects(data, f"devices[{i}].{key}")


@pytest.mark.parametrize(
    "key,value",
    [("target", "hvf"), ("target", True), ("steps", ()), ("checks", []), ("devices", []), ("name", ""), ("typo", 1)],
)
def test_top_level_is_strict(key, value):
    data = config()
    data[key] = value
    rejects(data, key)


@pytest.mark.parametrize("key", ["name", "target", "devices", "steps", "checks"])
def test_missing_top_level_fields(key):
    data = config()
    del data[key]
    rejects(data, key)


@pytest.mark.parametrize("value", [None, [], True, 2])
def test_not_a_table(value):
    rejects(value, "scenario")


@pytest.mark.parametrize(
    "kind,field,value",
    [
        ("wait", "deadline_ms", 0),
        ("wait", "deadline_ms", 2**64),
        ("set", "value", float("nan")),
        ("set", "value", 131),
        ("set", "value", True),
        ("noise", "seed", -1),
        ("noise", "amplitude", -1),
        ("noise", "amplitude", float("inf")),
        ("drift", "rate_per_s", float("-inf")),
        ("stuck", "value", -46),
        ("stretch", "delay_ms", 0),
        ("bounce", "offsets_ns", [1]),
        ("bounce", "offsets_ns", [2, 1]),
        ("bounce", "offsets_ns", [1, True]),
    ],
)
def test_fault_and_action_parameter_bounds(kind, field, value):
    row = next(s for s in STEPS if s["name"] == ("ready" if kind == "wait" else kind))
    data = config(steps=[row])
    data["steps"][0][field] = value
    suffix = "[1]" if kind == "bounce" and value == [1, True] else ""
    rejects(data, "steps[0]." + field + suffix)


@pytest.mark.parametrize(
    "index,key,value",
    [
        (0, "level", 2),
        (0, "select", 8),
        (0, "pull", 3),
        (1, "edge", "high"),
        (1, "source", "in"),
        (2, "range", 1023),
        (2, "duty", 1025),
        (2, "frequency_hz", 0),
        (2, "mode", 3),
        (3, "status", 3),
        (3, "read_len", 513),
        (3, "data", [256]),
        (3, "data", [0] * 513),
        (4, "related_seq", 2**32),
        (4, "level", 2),
        (5, "field", "unknown"),
        (5, "op", "lt"),
        (5, "value", 3),
    ],
)
def test_condition_parameter_bounds(index, key, value):
    condition = deepcopy(CONDITIONS[index])
    condition[key] = value
    suffix = "[0]" if key == "data" and value == [256] else ""
    rejects(
        config(checks=[{"name": "c", "kind": "eventually", "condition": condition}]),
        "checks[0].condition." + key + suffix,
    )


def test_duplicate_names_bindings_and_action_device_compatibility():
    for change, path in [({"name": "led"}, "name"), ({"pin": 16}, "pin")]:
        data = config()
        data["devices"][1].update(change)
        rejects(data, "devices[1]." + path)
    data = config()
    data["devices"][5]["address"] = 0x44
    rejects(data, "devices[5].address")
    rejects(config(steps=[STEPS[1], STEPS[1]]), "steps[1].name")
    rejects(config(checks=[CHECKS[0], CHECKS[0]]), "checks[1].name")
    for kind, device in [("press", "led"), ("release", "pir"), ("motion", "button")]:
        rejects(config(steps=[{"name": "bad", "kind": kind, "device": device}]), "steps[0].device")
    for scope, fault in [("gpio", "nak"), ("i2c", "stuck_low")]:
        row = {
            "name": "bad",
            "kind": "target_fault",
            "scope": scope,
            "fault": fault,
            **({"pin": 1} if scope == "gpio" else {"bus": 1, "address": 2}),
        }
        rejects(config(steps=[row]), "steps[0].fault")


@pytest.mark.parametrize("bench", ["led-button", "sht3x", "bh1750", "lcd1602", "servo"])
def test_existing_m3_bench_configuration_is_representable(bench):
    path = Path(__file__).resolve().parents[3] / "scenarios" / (bench + ".toml")
    data = config()
    data["devices"] = tomllib.loads(path.read_text())["devices"]
    assert parse_scenario(data).devices


@given(
    pin=st.one_of(st.integers(max_value=-1), st.integers(min_value=28)),
    key=st.text(min_size=1).filter(lambda x: x not in {"kind", "pin", "level", "select", "pull"}),
)
def test_invalid_pin_and_arbitrary_unknown_keys_are_never_ignored(pin, key):
    data = config()
    data["checks"][0]["condition"]["pin"] = pin
    rejects(data, "checks[0].condition.pin")
    data = config()
    data["checks"][0]["condition"][key] = 0
    with pytest.raises(ValueError, match="unknown key"):
        parse_scenario(data)
