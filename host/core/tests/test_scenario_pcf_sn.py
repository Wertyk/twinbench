"""Strict input paths, readings and output assertions for ADC and LED programs."""

from dataclasses import replace

import pytest

from twinbench_core.scenario import ProgramOutputLine, ScenarioResult, evaluate_program_output, parse_scenario
from twinbench_core.scenario_schema import Program, parse_device
from twinbench_core.timeline import Verdict


def spec(kind="pcf8591"):
    return dict(
        name="Devices",
        target="twin",
        devices=[dict(name="device", kind=kind, bus=1, address=72 if kind == "pcf8591" else 84)],
        steps=[],
        checks=[
            dict(
                name="Read",
                kind="eventually",
                condition=dict(kind="display", device="device", field="value", op="eq", value=True),
            )
        ],
    )


@pytest.mark.parametrize(
    "kind,field,value,path",
    [
        ("pcf8591", "address", 71, "devices[0].address"),
        ("pcf8591", "address", 80, "devices[0].address"),
        ("sn3218a", "address", 85, "devices[0].address"),
        ("sn3218a", "address", True, "devices[0].address"),
        ("pcf8591", "ain0", 256, "devices[0].ain0"),
        ("pcf8591", "ain1", -1, "devices[0].ain1"),
        ("pcf8591", "ain2", 1.0, "devices[0].ain2"),
        ("pcf8591", "ain3", False, "devices[0].ain3"),
        ("sn3218a", "ain0", 1, "devices[0].ain0"),
        ("pcf8591", "bus", 256, "devices[0].bus"),
        ("pcf8591", "unknown", 0, "devices[0].unknown"),
    ],
)
def test_bad_device_has_exact_field_path(kind, field, value, path):
    value_spec = spec(kind)
    value_spec["devices"][0][field] = value
    with pytest.raises(ValueError) as error:
        parse_scenario(value_spec)
    assert str(error.value).startswith(path + ":")


@pytest.mark.parametrize("field", ["ain0", "ain1", "ain2", "ain3"])
@pytest.mark.parametrize("value", [0, 255])
def test_channels_configure_and_set_with_integer_endpoints(field, value):
    value_spec = spec()
    value_spec["devices"][0][field] = value
    value_spec["steps"] = [dict(name="Set", kind="set", device="device", field=field, value=value)]
    parsed = parse_scenario(value_spec)
    assert getattr(parsed.devices[0].model, field) == value and parsed.steps[0].value == value
    assert type(parsed.steps[0].value) is int


@pytest.mark.parametrize("value", [-1, 256, 1.0, True, "1"])
def test_set_invalid_value_path(value):
    value_spec = spec()
    value_spec["steps"] = [dict(name="Set", kind="set", device="device", field="ain0", value=value)]
    with pytest.raises(ValueError, match=r"steps\[0\].value:"):
        parse_scenario(value_spec)


@pytest.mark.parametrize("kind", ["pcf8591", "sn3218a"])
@pytest.mark.parametrize("fault", ["noise", "clear", "nak", "disconnect", "stuck"])
def test_model_faults_rejected_explicitly(kind, fault):
    value_spec = spec(kind)
    value_spec["steps"] = [dict(name="Fault", kind="model_fault", device="device", fault=fault)]
    with pytest.raises(ValueError, match=r"steps\[0\].device:.*not modeled"):
        parse_scenario(value_spec)


@pytest.mark.parametrize(
    "kind,fields",
    [
        ("pcf8591", ["adc", "analog_output", "output_enabled"]),
        ("sn3218a", ["shutdown", *[f"channels[{i}]" for i in range(18)]]),
    ],
)
def test_reading_field_catalog(kind, fields):
    for field in fields:
        value_spec = spec(kind)
        value_spec["checks"][0]["condition"].update(
            field=field, value=True if field in ("shutdown", "output_enabled") else 42
        )
        assert parse_scenario(value_spec).checks[0].condition.get("field") == field
    value_spec = spec(kind)
    value_spec["checks"][0]["condition"]["field"] = "channels[18]"
    with pytest.raises(ValueError, match=r"checks\[0\].condition.field:"):
        parse_scenario(value_spec)


def test_duplicate_i2c_binding_and_shared_parser():
    value_spec = spec()
    value_spec["devices"].append(dict(value_spec["devices"][0], name="other"))
    with pytest.raises(ValueError, match=r"devices\[1\].address: duplicate"):
        parse_scenario(value_spec)
    assert parse_device(spec()["devices"][0], "bench[0]").model.address == 72


def test_ordered_output_checks_have_no_target_timestamp_and_absence_needs_complete_capture():
    result = ScenarioResult("sample", Verdict.PASS, "model passed", 123, (), ())
    program = Program("sample", None, (), True, ("initial=17", "changed=222"))
    passed = evaluate_program_output(
        result, program, (ProgramOutputLine("initial=17", True), ProgramOutputLine("changed=222", True)), complete=True
    )
    assert passed.verdict == Verdict.PASS and all(c.result.t_ns is None for c in passed.checks)
    for text in [("changed=222", "initial=17"), ("initial=17", "changed=223")]:
        lines = tuple(ProgramOutputLine(line, True) for line in text)
        assert evaluate_program_output(result, program, lines, complete=True).verdict == Verdict.FAIL
        assert evaluate_program_output(result, program, lines, complete=False).verdict == Verdict.INCONCLUSIVE
    failed = replace(result, verdict=Verdict.FAIL)
    assert evaluate_program_output(failed, program, (), complete=False).verdict == Verdict.FAIL


@pytest.mark.parametrize("values", [[0] * 17, [0] * 19, [0] * 17 + [256], [0] * 17 + [True], [0] * 17 + [1.0]])
def test_channel_vector_invalid_shape_or_count_has_field_path(values):
    value_spec = spec("sn3218a")
    value_spec["checks"][0]["condition"].update(field="channels", value=values)
    with pytest.raises(ValueError, match=r"checks\[0\].condition.value"):
        parse_scenario(value_spec)


def test_channel_vector_requires_simultaneous_pattern():
    from twinbench_core.models import Sn3218aDisplay
    from twinbench_core.scenario import DisplayObservation, evaluate_scenario
    from twinbench_core.timeline import Timeline

    value_spec = spec("sn3218a")
    value_spec["checks"][0]["condition"].update(field="channels", value=[255, 0, 0] * 6)
    scenario = parse_scenario(value_spec)
    timeline = Timeline(start_ns=1, end_ns=10, complete=True)
    green = DisplayObservation("device", Sn3218aDisplay(2, 1, 84, True, (0, 255, 0) * 6, False))
    mixed = DisplayObservation("device", Sn3218aDisplay(3, 1, 84, True, (255, 0, 0, 0, 255, 0) * 3, False))
    red = DisplayObservation("device", Sn3218aDisplay(4, 1, 84, True, (255, 0, 0) * 6, False))
    assert evaluate_scenario(scenario, timeline, (green, mixed)).verdict == Verdict.FAIL
    assert evaluate_scenario(scenario, timeline, (green, mixed, red)).verdict == Verdict.PASS


def test_unfinished_steps_make_missing_program_output_inconclusive_even_with_complete_file():
    from twinbench_core.scenario import NamedResult
    from twinbench_core.timeline import CheckResult

    program = Program("sample", None, (), True, ("changed=222",))
    unfinished = NamedResult("Set channel", CheckResult(Verdict.INCONCLUSIVE, "Step has not completed", 123))
    result = ScenarioResult("sample", Verdict.INCONCLUSIVE, "unfinished", 123, (unfinished,), ())
    checked = evaluate_program_output(result, program, (), complete=True)
    assert checked.verdict == Verdict.INCONCLUSIVE
    assert checked.checks[0].result.verdict == Verdict.INCONCLUSIVE
    proven_failure = replace(result, verdict=Verdict.FAIL)
    assert evaluate_program_output(proven_failure, program, (), complete=True).verdict == Verdict.FAIL


@pytest.mark.parametrize(
    "output,complete,expected",
    [
        ((ProgramOutputLine("value: 222", False),), False, Verdict.INCONCLUSIVE),
        ((ProgramOutputLine("value: 222", False),), True, Verdict.FAIL),
        ((ProgramOutputLine("value: 222", True),), False, Verdict.PASS),
        ((), False, Verdict.INCONCLUSIVE),
        ((), True, Verdict.FAIL),
    ],
)
@pytest.mark.parametrize("fragment", ["value: 222", "value: 222\n"])
def test_only_terminated_lines_can_certify_output_fragments(output, complete, expected, fragment):
    result = ScenarioResult("program", Verdict.PASS, "model passed", 123, (), ())
    program = Program("sample", None, (), True, (fragment,))
    checked = evaluate_program_output(result, program, output, complete=complete)
    assert checked.verdict == expected
    assert checked.checks[0].result.t_ns is None


def test_unknown_dac_does_not_match_a_numeric_zero_condition():
    from twinbench_core.models import Pcf8591Display
    from twinbench_core.scenario import DisplayObservation, evaluate_scenario
    from twinbench_core.timeline import Timeline

    value_spec = spec()
    value_spec["checks"][0]["condition"].update(field="analog_output", value=0)
    scenario = parse_scenario(value_spec)
    timeline = Timeline(start_ns=1, end_ns=10, complete=True)
    unknown = DisplayObservation("device", Pcf8591Display(2, 1, 72, True, None, True, None))
    known = DisplayObservation("device", Pcf8591Display(3, 1, 72, True, 0, True, None))
    assert evaluate_scenario(scenario, timeline, (unknown,)).verdict == Verdict.FAIL
    assert evaluate_scenario(scenario, timeline, (unknown, known)).verdict == Verdict.PASS
