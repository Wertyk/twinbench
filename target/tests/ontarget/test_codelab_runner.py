"""Codelab evidence rejects wrong clients and distinguishes unavailable guests."""

import json
import tomllib
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest

from twinbench.scenario_run import read_scenario_data
from twinbench_core.scenario import parse_scenario

from . import run_scenario_checks as base
from .run_codelab_checks import ALARM, HEALTHY, READING, CodelabChecks, codelab_case, validate_codelab
from .run_gpio_checks import ROOT, ProductFailure, run_with_verdict


def evidence(case):
    text = f"RUN_STARTED name={json.dumps(case.name)} target=qemu port=1\n"
    text += "PROGRAM_OUTPUT LEVEL level_mm=1234\n"
    text += f't_ns=100 CHECK verdict=PASS name="{READING}" reason=observed\n'
    if case.path.stem.endswith("nak"):
        text += 't_ns=200 STEP verdict=PASS name="Sensor NAK" reason=acknowledged\n'
        text += f't_ns=300 CHECK verdict={case.expected} name="{ALARM}" reason=observation\n'
        if case.expected == "PASS":
            text += "PROGRAM_OUTPUT LEVEL_SENSOR_ERROR\n"
        else:
            text += "PROGRAM_OUTPUT error with devctl: test error\nPROGRAM_OUTPUT LEVEL level_mm=1234\n"
            text += 't_ns=- CHECK verdict=PASS name="Program output 3" reason=ordered stale reading\n'
    else:
        text += f't_ns=300 CHECK verdict=PASS name="{HEALTHY}" reason=complete\n'
    return text


@pytest.mark.parametrize("client", ["naive", "checked"])
@pytest.mark.parametrize("mode", ["healthy", "nak"])
def test_codelab_scenarios_parse_and_require_host_value(client, mode):
    case = codelab_case(client, mode)
    parse_scenario(read_scenario_data(case.path))
    validate_codelab([case], evidence(case), lambda _: None)
    with pytest.raises(ProductFailure, match="level"):
        validate_codelab([case], evidence(case).replace("level_mm=1234", "level_mm=1235"), lambda _: None)


@pytest.mark.parametrize("missing", [READING, ALARM, "Sensor NAK", "LEVEL_SENSOR_ERROR"])
def test_green_requires_reading_fault_and_alarm_evidence(missing):
    case = codelab_case("checked", "nak")
    text = "\n".join(line for line in evidence(case).splitlines() if missing not in line) + "\n"
    with pytest.raises(ProductFailure):
        validate_codelab([case], text, lambda _: None)


def test_fault_scenarios_change_only_program_identity_and_extra_error_output():
    first, second = (tomllib.loads(codelab_case(client, "nak").path.read_text()) for client in ("naive", "checked"))
    for scenario in (first, second):
        del scenario["name"]
        del scenario["program"]["binary"]
        del scenario["program"]["output_contains"]
    assert first == second


def fake_cli(monkeypatch, case, verdict, reason, text):
    def cli(command, **_):
        suite = ET.Element(
            "testsuite", tests="1", failures=str(int(verdict == "FAIL")), errors=str(int(verdict == "INCONCLUSIVE"))
        )
        node = ET.SubElement(suite, "testcase", name=case.name)
        if verdict != "PASS":
            ET.SubElement(node, "failure" if verdict == "FAIL" else "error", type=verdict, message=reason)
        ET.ElementTree(suite).write(Path(command[command.index("--junit") + 1]), encoding="unicode")
        Path(command[command.index("--html") + 1]).write_text("Configuration: QEMU accelerator=tcg")
        code = {"PASS": 0, "FAIL": 1, "INCONCLUSIVE": 2}[verdict]
        return SimpleNamespace(poll=lambda: code, returncode=code, communicate=lambda **_: (text.encode(), None))

    monkeypatch.setattr(base.subprocess, "Popen", cli)
    monkeypatch.setattr(
        CodelabChecks, "remote", lambda *_, **__: SimpleNamespace(returncode=0, stdout="PRODUCT_CLEANUP_CONFIRMED")
    )


def outcome(body):
    return run_with_verdict(body, lambda _: None, lambda _: None)


def test_replacing_fixed_client_with_naive_is_unexpected_fail(tmp_path, monkeypatch):
    case = codelab_case("checked", "nak")
    text = evidence(case).replace(f'CHECK verdict=PASS name="{ALARM}"', f'CHECK verdict=FAIL name="{ALARM}"')
    fake_cli(monkeypatch, case, "FAIL", f"Check '{ALARM}' at target t_ns=300: absent", text)
    assert outcome(lambda: CodelabChecks(tmp_path, 0, lambda _: None).run_cases("case", [case])) == 1


def test_unavailable_guest_cannot_be_reported_as_application_fail(tmp_path, monkeypatch):
    case = codelab_case("checked", "healthy")
    fake_cli(monkeypatch, case, "INCONCLUSIVE", "GUEST_UNAVAILABLE: SSH exit 255", "")
    assert outcome(lambda: CodelabChecks(tmp_path, 0, lambda _: None).run_cases("case", [case])) == 2


def test_cleanup_failure_is_still_fail(tmp_path, monkeypatch):
    case = codelab_case("checked", "healthy")
    fake_cli(monkeypatch, case, "INCONCLUSIVE", "GUEST_UNAVAILABLE", "")
    monkeypatch.setattr(
        CodelabChecks, "remote", lambda *_, **__: SimpleNamespace(returncode=41, stdout="PRODUCT_RESOURCE_REMAINS")
    )
    assert outcome(lambda: CodelabChecks(tmp_path, 0, lambda _: None).run_cases("case", [case])) == 1


def test_controlled_unavailable_case_needs_no_client_output(tmp_path, monkeypatch):
    case = replace(codelab_case("checked", "healthy"), expected="INCONCLUSIVE", mode="unavailable")
    text = f"RUN_STARTED name={json.dumps(case.name)} target=qemu port=1\n"
    fake_cli(monkeypatch, case, "INCONCLUSIVE", "GUEST_UNAVAILABLE", text)
    original = base.ScenarioChecks.control

    def control(self, *args):
        directory, config, access = original(self, *args)
        state = json.loads(config.read_text())
        state["operations"].append(dict(mode="unavailable", returncode=255))
        config.write_text(json.dumps(state))
        return directory, config, access

    monkeypatch.setattr(CodelabChecks, "control", control)
    assert outcome(lambda: CodelabChecks(tmp_path, 0, lambda _: None).run_cases("case", [case])) == 0


def test_codelab_model_is_small_and_uses_public_headers():
    directory = ROOT / "guide/codelab"
    assert len((directory / "level.py").read_text().splitlines()) <= 35
    for name in ("level-naive.c", "level-checked.c"):
        assert "sys/rpi_gpio.h" not in (directory / name).read_text()
