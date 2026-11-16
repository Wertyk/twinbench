"""I2C bench bindings share the shell registration and reserve bus/address pairs."""

from pathlib import Path

import pytest

from twinbench.bench import Device, host_model, load_bench
from twinbench.runtime import Binding
from twinbench_core.link import GpioOut, I2cRequest, Notice
from twinbench_core.models import Bh1750, Bh1750State, Lcd1602, Lcd1602State, Sht3x, Sht3xState


@pytest.mark.parametrize("model,state", [(Sht3x(), Sht3xState), (Bh1750(), Bh1750State), (Lcd1602(), Lcd1602State)])
def test_i2c_registration_routes_only_its_bus_address(model, state):
    device = Device("sensor", model)
    first, second = Binding.create(device), Binding.create(device)
    assert type(first.state) is state and first.state == second.state and first.state is not second.state
    assert not device.pins
    for bus, address in ((model.bus, model.address), (2, model.address), (model.bus, model.address + 1)):
        assert first.adapter.accepts(I2cRequest(bus, address, 1, 2, b"")) == (
            bus == model.bus and address == model.address
        )
    assert not first.adapter.accepts(GpioOut(0, 0, 0, 0))
    assert not first.adapter.accepts(Notice(2, 255, 0, 17))


def test_unregistered_model_has_precise_error():
    with pytest.raises(ValueError, match=r"^bench: unregistered model object$"):
        host_model(object())


def test_i2c_examples_use_the_existing_model_defaults():
    scenarios = Path(__file__).resolve().parents[3] / "scenarios"
    for name, kind, model in (
        ("climate", "sht3x", Sht3x()),
        ("light", "bh1750", Bh1750()),
        ("lcd", "lcd1602", Lcd1602()),
    ):
        assert load_bench(scenarios / f"{kind}.toml") == (Device(name, model),)


def test_custom_i2c_parameters_and_same_address_on_different_buses(tmp_path):
    path = tmp_path / "bench.toml"
    path.write_text(
        '[[devices]]\nname="climate"\nkind="sht3x"\nbus=2\naddress=69\n'
        "temperature_c=-10\nhumidity_pct=80\n"
        '[[devices]]\nname="light"\nkind="bh1750"\nbus=3\naddress=69\nilluminance_lux=250\n'
        '[[devices]]\nname="lcd"\nkind="lcd1602"\nbus=4\naddress=38\n',
        encoding="utf-8",
    )
    assert load_bench(path) == (
        Device("climate", Sht3x(2, 69, -10, 80)),
        Device("light", Bh1750(3, 69, 250)),
        Device("lcd", Lcd1602(4, 38)),
    )


@pytest.mark.parametrize("kind", ["sht3x", "bh1750", "lcd1602"])
@pytest.mark.parametrize(
    "binding",
    [
        "bus=1",
        "address=68",
        "bus=true\naddress=68",
        "bus=1\naddress=128",
        "bus=256\naddress=68",
        "bus=-1\naddress=68",
        "bus=1.0\naddress=68",
        "bus=1\naddress=-1",
        "bus=1\naddress=true",
    ],
)
def test_invalid_or_missing_i2c_binding_is_rejected(tmp_path, kind, binding):
    path = tmp_path / "invalid.toml"
    path.write_text(f'[[devices]]\nname="device"\nkind="{kind}"\n{binding}\n', encoding="utf-8")
    with pytest.raises(ValueError):
        load_bench(path)


@pytest.mark.parametrize(
    "kind,options",
    [
        ("sht3x", "pin=0"),
        ("sht3x", "temperature_c=nan"),
        ("sht3x", "temperature_c=true"),
        ("sht3x", "temperature_c=131"),
        ("sht3x", "humidity_pct=-1"),
        ("sht3x", "humidity_pct='50'"),
        ("bh1750", "illuminance_lux=inf"),
        ("bh1750", "illuminance_lux=-1"),
        ("bh1750", "illuminance_lux=55000"),
        ("bh1750", "temperature_c=25"),
        ("lcd1602", "lines=['a','b']"),
    ],
)
def test_i2c_fields_are_strict(tmp_path, kind, options):
    path = tmp_path / "invalid.toml"
    path.write_text(f'[[devices]]\nname="device"\nkind="{kind}"\nbus=1\naddress=68\n{options}\n', encoding="utf-8")
    with pytest.raises(ValueError):
        load_bench(path)


@pytest.mark.parametrize("kind", ["sht3x", "bh1750", "lcd1602"])
def test_duplicate_i2c_pair_is_rejected_across_model_types(tmp_path, kind):
    path = tmp_path / "duplicate.toml"
    path.write_text(
        '[[devices]]\nname="one"\nkind="sht3x"\nbus=1\naddress=68\n'
        f'[[devices]]\nname="two"\nkind="{kind}"\nbus=1\naddress=68\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="duplicate I2C bus and address"):
        load_bench(path)
