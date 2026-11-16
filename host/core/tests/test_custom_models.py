"""Public I2C extension contract, independent of imports, transport and clocks."""

import ast
import sys
from dataclasses import FrozenInstanceError, dataclass, replace
from pathlib import Path
from typing import ClassVar

import pytest

from twinbench_core.faults import I2cFaults, SetI2cFault
from twinbench_core.link import Frame, I2cRequest
from twinbench_core.models import (
    CustomI2c,
    CustomI2cDisplay,
    CustomI2cState,
    I2cReply,
    I2cTransaction,
    ModelError,
    ReadingType,
    Tick,
)
from twinbench_core.scenario_schema import parse_scenario


@dataclass(slots=True, frozen=True)
class Sensor(CustomI2c):
    count: int = 7
    label: str = "ok"
    enabled: bool = True
    scale: float = 1.0
    initial_state: ClassVar[object] = (False,)
    reading_types: ClassVar[tuple[tuple[str, ReadingType], ...]] = (("count", int), ("label", str), ("enabled", bool))

    def transact(self, written, read_len, t_ns, state):
        return I2cTransaction(bytes([self.count]) * read_len, (t_ns,), {"count": self.count, "label": self.label})


def request(*, data=b"\x10", read_len=1, stop=1, bus=1, address=35, t_ns=100):
    return Frame(42, t_ns, I2cRequest(bus, address, stop, read_len, data))


def test_reply_display_state_and_irrelevant_events():
    model = Sensor(1, 35)
    state = model.start()
    frame = request()
    updated, effects = model.step(state, frame, frame.t_ns)
    reply, display = effects
    assert isinstance(reply, I2cReply) and isinstance(display, CustomI2cDisplay)
    assert (reply.seq, reply.t_ns, reply.payload.status, reply.payload.data) == (42, 100, 0, b"\x07")
    assert (display.t_ns, display.bus, display.address, dict(display.readings)) == (
        100,
        1,
        35,
        {"count": 7, "label": "ok"},
    )
    assert updated == CustomI2cState(100, (100,)) and state.user == (False,)
    for event in (request(bus=2, t_ns=101), Tick()):
        next_state, effects = model.step(updated, event, 101)
        assert not effects and next_state.user == updated.user
    with pytest.raises(FrozenInstanceError):
        model.address = 36


@pytest.mark.parametrize(
    "changes", [{"stop": 2}, {"read_len": -1}, {"read_len": 513}, {"data": b"x" * 513}, {"data": b"", "read_len": 0}]
)
def test_invalid_request_naks_without_calling_user(changes, monkeypatch):
    def unexpected(*args):
        raise AssertionError("invalid request reached user code")

    monkeypatch.setattr(Sensor, "transact", unexpected)
    model = Sensor(1, 35)
    state, effects = model.step(model.start(), request(**changes), 100)
    assert state.user == model.initial_state
    assert len(effects) == 1 and effects[0].payload.status == 1


@pytest.mark.parametrize(
    "result,reason",
    [
        (None, "I2cTransaction"),
        (I2cTransaction(b"xx", (), {}), "exactly 1 bytes"),
        (I2cTransaction(bytearray(b"x"), (), {}), "exactly 1 bytes"),
        (I2cTransaction(b"x", [], {}), "state must be immutable"),
        (I2cTransaction(b"x", ([],), {}), "state must be immutable"),
        (I2cTransaction(b"x", (), []), "readings must be a dict"),
        (I2cTransaction(b"x", (), {"count": True}), "expected int"),
        (I2cTransaction(b"x", (), {"extra": 1}), "unknown reading"),
    ],
)
def test_invalid_results_are_model_errors_not_nak(result, reason, monkeypatch):
    monkeypatch.setattr(Sensor, "transact", lambda *args: result)
    model = Sensor(1, 35)
    with pytest.raises(ModelError, match=reason) as error:
        model.step(model.start(), request(), 100)
    assert "Sensor" in str(error.value)


def test_exception_is_explicit_and_intentional_nak_is_allowed(monkeypatch):
    def broken(*args):
        raise RuntimeError("bad calibration")

    model = Sensor(1, 35)
    monkeypatch.setattr(Sensor, "transact", broken)
    with pytest.raises(ModelError, match="Sensor: RuntimeError: bad calibration"):
        model.step(model.start(), request(), 100)
    monkeypatch.setattr(Sensor, "transact", lambda *args: I2cTransaction(None, (1,), {}))
    state, effects = model.step(model.start(), request(), 100)
    assert state.user == (1,) and effects[0].payload.status == 1


@pytest.mark.parametrize(
    "annotation,value",
    [(int, True), (int, "7"), (bool, 1), (str, b"text"), (float, float("nan")), (float, float("inf")), (float, None)],
)
def test_reading_types_are_checked_before_any_reply_or_display(annotation, value, monkeypatch):
    monkeypatch.setattr(Sensor, "reading_types", (("reading", annotation),))
    monkeypatch.setattr(Sensor, "transact", lambda *args: I2cTransaction(b"x", (), {"reading": value}))
    model = Sensor(1, 35)
    with pytest.raises(ModelError, match="expected"):
        model.step(model.start(), request(), 100)


@pytest.mark.parametrize("bus,address", [(-1, 35), (256, 35), (True, 35), (1, -1), (1, 128)])
def test_binding_ranges(bus, address):
    with pytest.raises(ValueError, match="out of range"):
        Sensor(bus, address)


def test_step_time_contract_is_shared():
    model = Sensor(1, 35)
    with pytest.raises(ValueError):
        model.step(CustomI2cState(101), request(), 100)
    with pytest.raises(ValueError):
        model.step(model.start(), request(), 101)


def test_core_rejects_custom_model_faults_without_a_shell():
    model = Sensor(1, 35)
    with pytest.raises(ValueError, match="model faults are not modeled"):
        I2cFaults(model)
    with pytest.raises(ValueError, match="model faults are not modeled"):
        model.step(model.start(), SetI2cFault("nak"), 100)


def draft():
    return dict(
        name="Custom",
        target="twin",
        devices=[dict(name="sensor", kind="custom", model=Sensor(1, 35))],
        steps=[],
        checks=[
            dict(
                name="Reading",
                kind="eventually",
                condition=dict(kind="display", device="sensor", field="count", op="eq", value=7),
            )
        ],
    )


@pytest.mark.parametrize(
    "field,value,valid",
    [
        ("count", 8, True),
        ("count", True, False),
        ("label", "new", True),
        ("enabled", False, True),
        ("scale", 2, True),
        ("scale", "2", False),
        ("bus", 2, False),
        ("address", 36, False),
    ],
)
def test_set_uses_configuration_annotations_and_never_changes_binding(field, value, valid):
    data = draft()
    data["steps"] = [dict(name="Set", kind="set", device="sensor", field=field, value=value)]
    if valid:
        assert parse_scenario(data).steps[0].value == value
    else:
        with pytest.raises(ValueError, match=r"steps\[0\]\.(field|value)"):
            parse_scenario(data)


def test_unknown_reading_model_fault_and_duplicate_address_are_schema_errors():
    data = draft()
    data["checks"][0]["condition"]["field"] = "typo"
    with pytest.raises(ValueError, match=r"checks\[0\].condition.field: unknown reading"):
        parse_scenario(data)
    data = draft()
    data["steps"] = [dict(name="Fault", kind="model_fault", device="sensor", fault="nak")]
    with pytest.raises(ValueError, match="model faults are not modeled"):
        parse_scenario(data)
    data = draft()
    data["devices"].append(dict(name="other", kind="bh1750", bus=1, address=35))
    with pytest.raises(ValueError, match=r"devices\[1\].address: duplicate"):
        parse_scenario(data)


def test_core_never_imports_external_user_modules_or_dynamic_loaders():
    root = Path(__file__).parents[1] / "src/twinbench_core"
    for path in root.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                modules = [n.name for n in node.names] if isinstance(node, ast.Import) else [node.module or ""]
                for module in modules:
                    first = module.split(".")[0]
                    assert first in sys.stdlib_module_names | {"twinbench_core"}, (path, module)
                    assert first not in {"importlib", "pkgutil", "builtins"}
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id != "__import__"


def test_simple_config_values_are_checked_by_constructor():
    model = Sensor(1, 35)
    for changes in ({"count": True}, {"label": 1}, {"enabled": 1}, {"scale": float("nan")}):
        with pytest.raises(ValueError):
            replace(model, **changes)
