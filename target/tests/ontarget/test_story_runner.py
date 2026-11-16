"""Story evidence must distinguish application defects from infrastructure gaps."""

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from . import run_scenario_checks as base
from .run_gpio_checks import ROOT, ProductFailure, run_with_verdict
from .run_scenario_checks import Case, Result
from .run_story_checks import (
    ALARM,
    ALARM_BOUND,
    CALIBRATION_PERIOD,
    FILES,
    HEALTHY,
    PERIOD,
    TIMEOUT,
    StoryChecks,
    infrastructure_mismatch,
    validate_story,
)


def verdict(action):
    return run_with_verdict(action, lambda _: None, lambda _: None)


def case(index):
    import tomllib

    path = ROOT / "scenarios" / FILES[index]
    return Case(path, tomllib.loads(path.read_text())["name"], "FAIL" if index == 2 else "PASS", failed_check=PERIOD)


def evidence(item):
    text = f"RUN_STARTED name={json.dumps(item.name)} target=qemu port=1\n"
    text += "PROGRAM_OUTPUT CLIMATE temperature_c=31.25 humidity_pct=65.00\n"
    text += f't_ns=1000000 CHECK verdict={item.expected} name="{PERIOD}" reason=period evidence\n'
    if "silence" in item.path.stem:
        text += 't_ns=1000000000 STEP verdict=PASS name="Sensor stops answering" reason=acknowledged\n'
        for name in (TIMEOUT, ALARM, ALARM_BOUND):
            result = "FAIL" if name == ALARM_BOUND and item.expected == "FAIL" else "PASS"
            text += f't_ns=1200000000 CHECK verdict={result} name="{name}" reason=observed\n'
    else:
        text += f't_ns=1000000 CHECK verdict=PASS name="{HEALTHY}" reason=complete\n'
    text += "PROGRAM_OUTPUT CLIMATE_READ valid=1 duration_ns=20000000\n"
    if "timeout" in item.path.stem:
        text += "PROGRAM_OUTPUT CLIMATE_STOPPED join_ns=30000000\n"
    return text


def test_four_cases_match_the_actual_schema_and_fault_scenarios_are_identical():
    import tomllib

    from twinbench_core.scenario import parse_scenario

    for index in range(4):
        parse_scenario(tomllib.loads(case(index).path.read_text()))
    first, second = (tomllib.loads(case(index).path.read_text()) for index in (2, 3))
    for scenario in (first, second):
        del scenario["name"]
        del scenario["program"]["binary"]
    assert first == second


@pytest.mark.parametrize("index", range(4))
def test_complete_story_evidence_is_accepted(index):
    item = case(index)
    assert verdict(lambda: validate_story([item], evidence(item), lambda _: None)) == 0


def test_red_period_weakened_to_pass_is_rejected_even_if_other_checks_fail():
    item = case(2)
    text = evidence(item).replace(f'CHECK verdict=FAIL name="{PERIOD}"', f'CHECK verdict=PASS name="{PERIOD}"')
    assert verdict(lambda: validate_story([item], text, lambda _: None)) == 1


def test_red_alarm_bound_must_fail_independently_of_the_period():
    item = case(2)
    text = evidence(item).replace(
        f'CHECK verdict=FAIL name="{ALARM_BOUND}"', f'CHECK verdict=PASS name="{ALARM_BOUND}"'
    )
    assert verdict(lambda: validate_story([item], text, lambda _: None)) == 1


@pytest.mark.parametrize("join", ["", "PROGRAM_OUTPUT CLIMATE_STOPPED join_ns=2600000000\n"])
def test_threaded_client_must_confirm_bounded_worker_join(join):
    item = case(3)
    text = evidence(item).replace("PROGRAM_OUTPUT CLIMATE_STOPPED join_ns=30000000\n", join)
    assert verdict(lambda: validate_story([item], text, lambda _: None)) == 1


@pytest.mark.parametrize("missing", [ALARM, ALARM_BOUND, TIMEOUT])
def test_green_cannot_pass_after_removing_alarm_or_silence_assertions(missing):
    item = case(3)
    text = "\n".join(line for line in evidence(item).splitlines() if f'name="{missing}"' not in line)
    assert verdict(lambda: validate_story([item], text, lambda _: None)) == 1


def test_removing_fault_and_preserving_green_verdict_has_no_timeout_evidence():
    item = case(3)
    text = evidence(item).replace(f'CHECK verdict=PASS name="{TIMEOUT}"', f'CHECK verdict=FAIL name="{TIMEOUT}"')
    assert verdict(lambda: validate_story([item], text, lambda _: None)) == 1


@pytest.mark.parametrize(
    "reading", ["", "temperature_c=30.00 humidity_pct=65.00", "temperature_c=31.25 humidity_pct=64.00"]
)
def test_passing_healthy_scenario_requires_the_client_to_print_both_host_values(reading):
    item = case(0)
    text = evidence(item).replace("temperature_c=31.25 humidity_pct=65.00", reading)
    assert verdict(lambda: validate_story([item], text, lambda _: None)) == 1


def test_combined_run_cannot_borrow_another_clients_value():
    first, second = case(0), case(1)
    text = evidence(first) + evidence(second).replace("temperature_c=31.25", "temperature_c=30.00")
    assert verdict(lambda: validate_story([first, second], text, lambda _: None)) == 1


def test_late_alarm_is_rejected_even_if_scenario_claims_pass():
    item = case(3)
    text = evidence(item).replace(
        f't_ns=1200000000 CHECK verdict=PASS name="{ALARM}"', f't_ns=1900000000 CHECK verdict=PASS name="{ALARM}"'
    )
    assert verdict(lambda: validate_story([item], text, lambda _: None)) == 1


def fake_cli(monkeypatch, item, text, result="PASS", reason=""):
    from xml.etree import ElementTree as ET

    def cli(command, **_):
        root = ET.Element(
            "testsuite", tests="1", failures=str(int(result == "FAIL")), errors=str(int(result == "INCONCLUSIVE"))
        )
        node = ET.SubElement(root, "testcase", name=item.name)
        if result != "PASS":
            ET.SubElement(node, "failure" if result == "FAIL" else "error", type=result, message=reason)
        ET.ElementTree(root).write(Path(command[command.index("--junit") + 1]), encoding="unicode")
        Path(command[command.index("--html") + 1]).write_text("Configuration: QEMU accelerator=tcg")
        code = {"PASS": 0, "FAIL": 1, "INCONCLUSIVE": 2}[result]
        return SimpleNamespace(poll=lambda: code, returncode=code, communicate=lambda **_: (text.encode(), None))

    monkeypatch.setattr(base.subprocess, "Popen", cli)
    monkeypatch.setattr(
        StoryChecks, "remote", lambda *_, **__: SimpleNamespace(returncode=0, stdout="PRODUCT_CLEANUP_CONFIRMED")
    )


def test_real_runner_validates_stdout_after_passing_junit(tmp_path, monkeypatch):
    item = case(0)
    fake_cli(monkeypatch, item, evidence(item).replace("temperature_c=31.25", "temperature_c=30.00"))
    assert verdict(lambda: StoryChecks(tmp_path, 1, lambda _: None).run_cases("case", [item])) == 1


def test_unreachable_guest_is_inconclusive_instead_of_unexpected_red(tmp_path, monkeypatch):
    item = case(0)
    fake_cli(monkeypatch, item, "", "INCONCLUSIVE", "GUEST_UNAVAILABLE: SSH exit 255")
    assert verdict(lambda: StoryChecks(tmp_path, 1, lambda _: None).run_cases("case", [item])) == 2


def test_infrastructure_in_another_case_cannot_hide_an_unexpected_green():
    cases = [case(0), case(2)]
    results = [Result(cases[0].name, "INCONCLUSIVE", "GUEST_UNAVAILABLE"), Result(cases[1].name, "PASS", "")]
    error = ProductFailure(f"{cases[0].name}: expected PASS, observed INCONCLUSIVE: GUEST_UNAVAILABLE")
    assert not infrastructure_mismatch(cases, results, error)


def test_cleanup_failure_retains_fail_when_junit_also_contains_infrastructure_error():
    item = case(0)
    assert not infrastructure_mismatch(
        [item], [Result(item.name, "INCONCLUSIVE", "GUEST_UNAVAILABLE")], ProductFailure("product did not clean")
    )


def test_controlled_unavailable_guest_requires_no_application_output(tmp_path, monkeypatch):
    item = replace(case(0), expected="INCONCLUSIVE", mode="unavailable")
    fake_cli(
        monkeypatch,
        item,
        f"RUN_STARTED name={json.dumps(item.name)} target=qemu port=1\n",
        "INCONCLUSIVE",
        "GUEST_UNAVAILABLE",
    )
    original = base.ScenarioChecks.control

    def control(self, *args):
        directory, config, access = original(self, *args)
        state = json.loads(config.read_text())
        state["operations"].append(dict(mode="unavailable", returncode=255))
        config.write_text(json.dumps(state))
        return directory, config, access

    monkeypatch.setattr(StoryChecks, "control", control)
    assert verdict(lambda: StoryChecks(tmp_path, 1, lambda _: None).run_cases("case", [item])) == 0


def test_skipping_calibration_cannot_print_a_successful_story(tmp_path, monkeypatch):
    records = []
    run = StoryChecks(tmp_path, 1, records.append)
    monkeypatch.setattr(run, "build", lambda: None)
    monkeypatch.setattr(run, "calibrate", lambda: records.append("CALIBRATION verdict=PASS clients=2"))
    monkeypatch.setattr(run, "run_cases", lambda *_, **__: None)
    assert verdict(run.checks) == 1
    assert not any(line.startswith("STORY ") for line in records)


def calibration_cli(
    monkeypatch, *, missing_client=False, gap_failure=False, duration_ns=20_000_000, wrong_values=False
):
    import tomllib
    from xml.etree import ElementTree as ET

    def cli(command, **_):
        paths = [Path(value) for value in command[2 : command.index("--port")]]
        if missing_client:
            paths = paths[:1]
        root = ET.Element("testsuite", tests=str(len(paths)), failures=str(int(gap_failure)), errors="0")
        text = ""
        for index, path in enumerate(paths):
            name = tomllib.loads(path.read_text())["name"]
            item = Case(path, name, "PASS")
            node = ET.SubElement(root, "testcase", name=name)
            section = evidence(item).replace(PERIOD, CALIBRATION_PERIOD)
            if gap_failure and index == 0:
                reason = f"Check '{CALIBRATION_PERIOD}' at target t_ns=100: gap exceeded"
                ET.SubElement(node, "failure", type="FAIL", message=reason)
                section = section.replace(
                    f'CHECK verdict=PASS name="{CALIBRATION_PERIOD}"', f'CHECK verdict=FAIL name="{CALIBRATION_PERIOD}"'
                )
            if wrong_values:
                section = section.replace("temperature_c=31.25", "temperature_c=30.00")
            text += section.replace("duration_ns=20000000", f"duration_ns={duration_ns}")
        ET.ElementTree(root).write(Path(command[command.index("--junit") + 1]), encoding="unicode")
        Path(command[command.index("--html") + 1]).write_text("Configuration: QEMU accelerator=tcg")
        code = int(gap_failure)
        return SimpleNamespace(poll=lambda: code, returncode=code, communicate=lambda **_: (text.encode(), None))

    monkeypatch.setattr(base.subprocess, "Popen", cli)
    monkeypatch.setattr(
        StoryChecks, "remote", lambda *_, **__: SimpleNamespace(returncode=0, stdout="PRODUCT_CLEANUP_CONFIRMED")
    )


def test_calibration_executes_two_cases_and_records_measured_margin(tmp_path, monkeypatch):
    calibration_cli(monkeypatch)
    lines = []
    run = StoryChecks(tmp_path, 1, lines.append)
    assert verdict(run.calibrate) == 0
    run.require_calibration()
    assert sum(line.startswith("CALIBRATION_READ ") for line in lines) == 2
    assert any("max_ns=20000000 sensor_wait_ns=150000000 margin_ns=130000000" in line for line in lines)
    assert lines[-1].startswith("CALIBRATION verdict=PASS clients=2")


@pytest.mark.parametrize(
    "options",
    [
        {"missing_client": True},
        {"gap_failure": True},
        {"duration_ns": 0},
        {"duration_ns": 100_000_001},
        {"duration_ns": 160_000_000},
    ],
)
def test_bad_or_incomplete_stand_calibration_is_inconclusive(tmp_path, monkeypatch, options):
    calibration_cli(monkeypatch, **options)
    run = StoryChecks(tmp_path, 1, lambda _: None)
    assert verdict(run.calibrate) == 2
    assert verdict(run.require_calibration) == 1


def test_interrupted_launch_still_verifies_guest_after_recovery(tmp_path, monkeypatch):
    run = StoryChecks(tmp_path, 1, lambda _: None)
    _, config, _ = run.control("interrupted", ["normal"])
    state = json.loads(config.read_text())
    state["runs"]["tb-run-owned"] = dict(mode="normal", labels=["program"], pids={})
    config.write_text(json.dumps(state))
    calls = []

    class Target:
        def __init__(self, *args):
            pass

        async def close(self):
            calls.append("recovered")

    monkeypatch.setattr(base, "QemuTarget", Target)
    monkeypatch.setattr(run, "remote", lambda *args, **kwargs: calls.append("guest-verified"))
    assert not run.deployed
    run.cleanup(lambda action: action())
    assert run.deployed
    assert calls == ["recovered", "guest-verified"]


def test_wrong_client_values_are_fail_even_in_calibration(tmp_path, monkeypatch):
    calibration_cli(monkeypatch, wrong_values=True)
    assert verdict(StoryChecks(tmp_path, 1, lambda _: None).calibrate) == 1


@pytest.mark.parametrize("duration_ns", [60_190_000, 100_000_000])
def test_calibration_accepts_slower_reads_up_to_the_new_limit(tmp_path, monkeypatch, duration_ns):
    calibration_cli(monkeypatch, duration_ns=duration_ns)
    lines = []
    run = StoryChecks(tmp_path, 1, lines.append)
    assert verdict(run.calibrate) == 0
    run.require_calibration()
    assert "CALIBRATION_READ_LIMIT sensor_wait_ns=150000000 max_read_ns=100000000 min_margin_ns=50000000" in lines
    assert any(
        f"max_ns={duration_ns} sensor_wait_ns=150000000 margin_ns={150_000_000 - duration_ns}" in line for line in lines
    )


@pytest.mark.parametrize("index", [0, 1])
def test_each_healthy_case_records_maximum_without_applying_the_calibration_limit(index):
    item = case(index)
    text = evidence(item) + "PROGRAM_OUTPUT CLIMATE_READ valid=1 duration_ns=110000000\n"
    lines = []
    assert verdict(lambda: validate_story([item], text, lines.append)) == 0
    assert f"HEALTHY_READ name={json.dumps(item.name)} samples=2 min_ns=20000000 max_ns=110000000" in lines
