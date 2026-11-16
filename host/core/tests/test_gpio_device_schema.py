"""Strict paths, pin conflicts, rotation parameters and unsupported model faults."""

import copy

import pytest

from twinbench_core.scenario import parse_scenario
from twinbench_core.scenario_schema import parse_device

ROWS = [
    dict(name="relay", kind="relay", pin=17),
    dict(name="digit", kind="seven_segment", a=19, b=26, c=25, d=20, e=21, f=13, g=6, dp=12),
    dict(name="rgb", kind="rgb_led", red=17, green=27, blue=22),
    dict(name="encoder", kind="rotary_encoder", a=17, b=18, button=27),
]


def scenario(device, steps=None):
    return dict(
        name="schema",
        target="twin",
        devices=[device],
        steps=steps or [],
        checks=[dict(name="Observed", kind="eventually", condition=dict(kind="gpio", pin=0, level="low"))],
    )


@pytest.mark.parametrize("row", ROWS)
def test_devices_parse_and_reject_extra_fields(row):
    model = parse_device(row, "devices[0]").model
    assert model is not None
    with pytest.raises(ValueError, match=r"devices\[0\]\.wrong:"):
        parse_device(dict(row, wrong=1), "devices[0]")


@pytest.mark.parametrize(
    "index,key,value",
    [
        (0, "pin", 28),
        (0, "active_level", True),
        (1, "a", -1),
        (1, "dp", "12"),
        (1, "settle_ns", 0),
        (2, "blue", 1.5),
        (2, "common_anode", 1),
        (3, "a", True),
        (3, "edge_ns", 0),
        (3, "lead_ns", -1),
    ],
)
def test_error_names_field(index, key, value):
    with pytest.raises(ValueError) as error:
        parse_device(dict(ROWS[index], **{key: value}), "devices[2]")
    assert str(error.value).startswith(f"devices[2].{key}:")


@pytest.mark.parametrize("row", ROWS)
def test_conflicts_across_devices(row):
    data = scenario(row)
    pin = row.get("pin", row.get("a", row.get("red")))
    data["devices"].insert(0, dict(name="other", kind="led", pin=pin))
    with pytest.raises(ValueError) as error:
        parse_scenario(data)
    assert str(error.value).startswith("devices[1].") and "duplicate GPIO" in str(error.value)


@pytest.mark.parametrize("row,key", [(ROWS[1], "b"), (ROWS[2], "blue"), (ROWS[3], "button")])
def test_internal_pin_conflicts(row, key):
    with pytest.raises(ValueError) as error:
        parse_device(dict(row, **{key: next(row[k] for k in ("a", "red") if k in row)}), "devices[0]")
    assert str(error.value).startswith(f"devices[0].{key}:")


def test_rotate_step_preserves_count_direction_and_button_actions():
    data = scenario(
        ROWS[3],
        [
            dict(name="Turn", kind="rotate", device="encoder", steps=7, direction="ccw"),
            dict(name="Press", kind="press", device="encoder"),
            dict(name="Release", kind="release", device="encoder"),
        ],
    )
    parsed = parse_scenario(data)
    assert (parsed.steps[0].steps, parsed.steps[0].direction) == (7, "ccw")
    for key, value in [
        ("steps", 0),
        ("steps", True),
        ("steps", 2.0),
        ("steps", 17),
        ("direction", "left"),
        ("extra", 1),
    ]:
        changed = copy.deepcopy(data)
        changed["steps"][0][key] = value
        with pytest.raises(ValueError) as error:
            parse_scenario(changed)
        assert str(error.value).startswith(f"steps[0].{key}:")


@pytest.mark.parametrize("row", ROWS)
def test_model_faults_rejected_with_explanation(row):
    data = scenario(row, [dict(name="Fault", kind="model_fault", device=row["name"], fault="bounce")])
    with pytest.raises(ValueError, match=r"steps\[0\]\.device: model faults are not modeled"):
        parse_scenario(data)
