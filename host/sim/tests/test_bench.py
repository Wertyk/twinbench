"""Bench validation is isolated from networking and model behavior."""

from pathlib import Path

import pytest

from twinbench.bench import Device, load_bench
from twinbench_core.models import Button, Drv8833, Led, Pir, Sg90


def test_all_supported_devices_and_parameters(tmp_path: Path) -> None:
    path = tmp_path / "bench.toml"
    path.write_text(
        '[[devices]]\nname="led"\nkind="led"\npin=16\n'
        '[[devices]]\nname="button"\nkind="button"\npin=20\ncontact_level=1\nbounce_ns=[10,20]\n'
        '[[devices]]\nname="pir"\nkind="pir"\npin=21\nhold_ns=50\n',
        encoding="utf-8",
    )
    assert load_bench(path) == (
        Device("led", Led(16)),
        Device("button", Button(20, 1, (10, 20))),
        Device("pir", Pir(21, 50)),
    )


@pytest.mark.parametrize(
    "source",
    [
        "",
        "devices=[]",
        "devices=1",
        'devices=["led"]',
        '[[devices]]\nname="led"\nkind="led"',
        '[[devices]]\nname="bad name"\nkind="led"\npin=16',
        '[[devices]]\nname="led"\nkind="led"\npin=true',
        '[[devices]]\nname="led"\nkind="led"\npin=28',
        '[[devices]]\nname="led"\nkind="unknown"\npin=16',
        '[[devices]]\nname="led"\nkind="led"\npin=16\nhold_ns=1',
        '[[devices]]\nname="button"\nkind="button"\npin=20\nbounce_ns=5',
        '[[devices]]\nname="button"\nkind="button"\npin=20\nbounce_ns=[1]',
        '[[devices]]\nname="button"\nkind="button"\npin=20\nbounce_ns=[2,1]',
        '[[devices]]\nname="button"\nkind="button"\npin=20\ncontact_level=2',
        '[[devices]]\nname="pir"\nkind="pir"\npin=21\nhold_ns=0',
        'extra=1\n[[devices]]\nname="led"\nkind="led"\npin=16',
        '[[devices]]\nname="led"\nkind="led"\npin=16\n[[devices]]\nname="other"\nkind="led"\npin=16',
        '[[devices]]\nname="led"\nkind="led"\npin=16\n[[devices]]\nname="led"\nkind="led"\npin=17',
    ],
)
def test_invalid_benches_fail_before_listening(tmp_path: Path, source: str) -> None:
    path = tmp_path / "invalid.toml"
    path.write_text(source, encoding="utf-8")
    with pytest.raises(ValueError):
        load_bench(path)


@pytest.mark.parametrize("kind,model", [("sg90", Sg90()), ("drv8833", Drv8833())])
def test_pwm_defaults(tmp_path: Path, kind: str, model: Sg90 | Drv8833) -> None:
    path = tmp_path / "pwm.toml"
    path.write_text(f'[[devices]]\nname="device"\nkind="{kind}"\npin=18\n', encoding="utf-8")
    assert load_bench(path) == (Device("device", model),)


def test_custom_motor_bindings(tmp_path: Path) -> None:
    path = tmp_path / "motor.toml"
    path.write_text(
        '[[devices]]\nname="motor"\nkind="drv8833"\npin=12\nright_pins=[1,2]\nleft_pins=[3,4]\nreverse_left=false\n',
        encoding="utf-8",
    )
    assert load_bench(path) == (Device("motor", Drv8833(12, (1, 2), (3, 4), False)),)


@pytest.mark.parametrize("kind", ["sg90", "drv8833"])
@pytest.mark.parametrize("pin", ["true", "28", "-1", '"18"', "18.0"])
def test_pwm_invalid_enable_pin(tmp_path: Path, kind: str, pin: str) -> None:
    path = tmp_path / "invalid.toml"
    path.write_text(f'[[devices]]\nname="device"\nkind="{kind}"\npin={pin}\n', encoding="utf-8")
    with pytest.raises(ValueError):
        load_bench(path)


@pytest.mark.parametrize(
    "kind,options",
    [
        ("sg90", "hold_ns=1"),
        ("sg90", "right_pins=[10,9]"),
        ("drv8833", "bounce_ns=[]"),
        ("drv8833", "right_pins=10"),
        ("drv8833", "left_pins='8,11'"),
        ("drv8833", "right_pins=[]"),
        ("drv8833", "left_pins=[8]"),
        ("drv8833", "right_pins=[10,9,7]"),
        ("drv8833", "right_pins=[true,9]"),
        ("drv8833", "left_pins=[8.0,11]"),
        ("drv8833", "right_pins=[28,9]"),
        ("drv8833", "left_pins=[8,-1]"),
        ("drv8833", "right_pins=[10,10]"),
        ("drv8833", "right_pins=[18,9]"),
        ("drv8833", "left_pins=[10,11]"),
        ("drv8833", "reverse_left=1"),
        ("drv8833", "reverse_left='true'"),
    ],
)
def test_pwm_invalid_options(tmp_path: Path, kind: str, options: str) -> None:
    path = tmp_path / "invalid.toml"
    path.write_text(f'[[devices]]\nname="device"\nkind="{kind}"\npin=18\n{options}\n', encoding="utf-8")
    with pytest.raises(ValueError):
        load_bench(path)


@pytest.mark.parametrize("pin", [18, 10, 9, 8, 11])
@pytest.mark.parametrize("motor_first", [True, False])
def test_motor_reserves_every_pin(tmp_path: Path, pin: int, motor_first: bool) -> None:
    motor = '[[devices]]\nname="motor"\nkind="drv8833"\npin=18\n'
    led = f'[[devices]]\nname="led"\nkind="led"\npin={pin}\n'
    path = tmp_path / "overlap.toml"
    path.write_text(motor + led if motor_first else led + motor, encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        load_bench(path)


def test_official_pwm_benches() -> None:
    scenarios = Path(__file__).resolve().parents[3] / "scenarios"
    assert load_bench(scenarios / "servo.toml") == (Device("servo", Sg90()),)
    assert load_bench(scenarios / "motor.toml") == (Device("motor", Drv8833()),)
