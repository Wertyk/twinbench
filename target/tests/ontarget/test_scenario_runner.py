"""JUnit identities, expected failures and independent sample stdout checks."""

import json
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest

from . import run_scenario_checks as runner
from . import scenario_access
from .run_gpio_checks import run_with_verdict
from .run_scenario_checks import Case, Result, ScenarioChecks, junit_results, validate_run, validate_sensor_stdout


def verdict(action):
    lines = []
    return run_with_verdict(action, lambda _: None, lines.append), lines


@pytest.fixture(autouse=True)
def no_real_guest(monkeypatch):
    monkeypatch.setattr(
        ScenarioChecks, "remote", lambda *_, **__: SimpleNamespace(returncode=0, stdout="PRODUCT_CLEANUP_CONFIRMED")
    )


def sensor(tmp_path):
    path = tmp_path / "sensor.toml"
    path.write_text("""name = "Sensor"
[[steps]]
kind = "set"
device = "climate"
field = "temperature_c"
value = 31.25
[[steps]]
kind = "set"
device = "climate"
field = "humidity_pct"
value = 65.0
""")
    return path


def xml(path, names, verdicts):
    root = ET.Element(
        "testsuite",
        tests=str(len(names)),
        failures=str(verdicts.count("FAIL")),
        errors=str(verdicts.count("INCONCLUSIVE")),
    )
    for name, value in zip(names, verdicts, strict=True):
        case = ET.SubElement(root, "testcase", name=name)
        if value != "PASS":
            reason = "Check 'Response' at target t_ns=123: no response" if value == "FAIL" else "GUEST_UNAVAILABLE"
            ET.SubElement(case, "failure" if value == "FAIL" else "error", type=value, message=reason)
    ET.ElementTree(root).write(path, encoding="unicode")


@pytest.mark.parametrize(
    "expected,actual", [("FAIL", "INCONCLUSIVE"), ("INCONCLUSIVE", "FAIL"), ("PASS", "FAIL"), ("FAIL", "PASS")]
)
def test_verdict_substitution_is_fail_not_inconclusive(tmp_path, expected, actual):
    file = tmp_path / "result.xml"
    xml(file, ["Scenario"], [actual])
    case = Case(tmp_path / "unused.toml", "Scenario", expected, failed_check="Response")
    code = {"PASS": 0, "FAIL": 1, "INCONCLUSIVE": 2}[actual]
    assert verdict(lambda: validate_run([case], junit_results(file), code, ""))[0] == 1


def test_combined_junit_has_all_six_scenarios_and_fail_exit_precedence(tmp_path):
    names = [f"case-{i}" for i in range(6)]
    expected = ["PASS", "PASS", "FAIL", "FAIL", "INCONCLUSIVE", "INCONCLUSIVE"]
    file = tmp_path / "combined.xml"
    xml(file, names, expected)
    cases = [
        Case(tmp_path / "unused", name, value, failed_check="Response")
        for name, value in zip(names, expected, strict=True)
    ]
    assert verdict(lambda: validate_run(cases, junit_results(file), 1, ""))[0] == 0
    assert verdict(lambda: validate_run(cases, junit_results(file), 2, ""))[0] == 1


@pytest.mark.parametrize("reason", ["no response", "Check 'Response' at target t_ns=unknown: no response"])
def test_expected_failure_requires_check_name_and_numeric_target_stamp(tmp_path, reason):
    case = Case(tmp_path / "unused", "Scenario", "FAIL", failed_check="Response")
    assert verdict(lambda: validate_run([case], [Result("Scenario", "FAIL", reason)], 1, ""))[0] == 1


@pytest.mark.parametrize("mode", ["unavailable", "daemon-death", "interrupt"])
def test_expected_infrastructure_must_identify_the_requested_mechanism(tmp_path, mode):
    case = Case(tmp_path / "unused", "Scenario", "INCONCLUSIVE", mode)
    result = Result("Scenario", "INCONCLUSIVE", "an unrelated problem")
    assert verdict(lambda: validate_run([case], [result], 2, ""))[0] == 1


@pytest.mark.parametrize(
    "text", ["", "PROGRAM_OUTPUT Temp: 31.20 C, Humidity: 65.00%\n", "PROGRAM_OUTPUT Temp: 31.25 C, Humidity: 64.90%\n"]
)
def test_missing_or_wrong_program_value_is_fail(tmp_path, text):
    import tomllib

    scenario = tomllib.loads(sensor(tmp_path).read_text())
    assert verdict(lambda: validate_sensor_stdout(text, scenario))[0] == 1


def test_live_runner_actually_calls_stdout_validator_after_a_passing_junit(tmp_path, monkeypatch):
    path = sensor(tmp_path)
    output = tmp_path / "reports"
    output.mkdir()
    run = ScenarioChecks(output, 18776, lambda _: None)

    def cli(command, **_):
        xml(Path(command[command.index("--junit") + 1]), ["Sensor"], ["PASS"])
        Path(command[command.index("--html") + 1]).write_text("<p>Configuration: QEMU accelerator=tcg</p>")
        return SimpleNamespace(
            poll=lambda: 0,
            returncode=0,
            communicate=lambda **_: (
                b'RUN_STARTED name="Sensor" target=qemu port=1\nPROGRAM_OUTPUT Temp: 30.00 C, Humidity: 65.00%\n',
                None,
            ),
        )

    monkeypatch.setattr(runner.subprocess, "Popen", cli)
    assert verdict(lambda: run.run_cases("sensor", [Case(path, "Sensor", "PASS", sensor=True)]))[0] == 1


def test_malformed_junit_is_unusable_evidence_not_pass(tmp_path):
    file = tmp_path / "result.xml"
    file.write_text("<not XML")
    assert verdict(lambda: junit_results(file))[0] == 2


def test_access_interrupted_before_its_reply_is_inconclusive(tmp_path, monkeypatch):
    output = tmp_path / "reports"
    output.mkdir()
    run = ScenarioChecks(output, 18776, lambda _: None)

    def cli(command, **_):
        config = Path(command[command.index("--guest-command") + 1]).with_name("access.json")
        state = json.loads(config.read_text())
        state["operations"].append(dict(mode="normal", returncode=None))
        config.write_text(json.dumps(state))
        xml(Path(command[command.index("--junit") + 1]), ["Case"], ["PASS"])
        Path(command[command.index("--html") + 1]).write_text("Configuration: QEMU accelerator=tcg")
        return SimpleNamespace(poll=lambda: 0, returncode=0, communicate=lambda **_: (b"", None))

    monkeypatch.setattr(runner.subprocess, "Popen", cli)
    assert verdict(lambda: run.run_cases("pending", [Case(tmp_path / "unused", "Case", "PASS")]))[0] == 2


def test_test_peer_serializes_daemon_kill_before_real_health_access(tmp_path, monkeypatch):
    config = tmp_path / "proxy.json"
    config.write_text(json.dumps(dict(modes=["daemon-death"], runs={}, operations=[], bad_port=12345)))
    calls = []

    def transport(command, **kwargs):
        assert json.loads(config.read_text())["operations"][-1]["returncode"] is None
        calls.append(command)
        script = Path(command[command.index("--put") + 1]) if "--put" in command else None
        meta = json.loads(script.read_text().splitlines()[1].removeprefix("# TwinBench ")) if script else {}
        label = meta.get("label", "")
        text = f"LAUNCHED {label} child=123 supervisor=124\n" if label else "HEALTH_OK\n"
        return SimpleNamespace(returncode=0, stdout=text)

    monkeypatch.setattr(scenario_access.subprocess, "run", transport)
    for operation, label in (("launch", "twinbenchd"), ("launch", "program"), ("health", "")):
        script = tmp_path / f"{operation}-{label}.sh"
        meta = dict(operation=operation, label=label, prefix="tb-run-unit")
        script.write_text("#!/bin/sh\n# TwinBench " + json.dumps(meta) + "\ntrue\n")
        assert scenario_access.execute(config, ["--put", str(script), "--", "sh", script.name]) == 0
    assert len(calls) == 4
    assert calls[-2][-4:] == ["--", "kill", "-TERM", "123"]
    assert "--put" in calls[-1]
    assert json.loads(config.read_text())["runs"]["tb-run-unit"]["killed"]


def test_verdict_comparison_is_independent_of_combined_exit_code(tmp_path):
    cases = [
        Case(tmp_path / "unused", "First", "FAIL", failed_check="Response"),
        Case(tmp_path / "unused", "Second", "INCONCLUSIVE", failed_check="Response"),
    ]
    results = [
        Result("First", "INCONCLUSIVE", "unavailable"),
        Result("Second", "FAIL", "Check 'Response' at target t_ns=123: no response"),
    ]
    assert verdict(lambda: validate_run(cases, results, 1, ""))[0] == 1


@pytest.mark.parametrize("check", ["Response", "Unrelated"])
def test_failure_must_belong_to_the_expected_check(tmp_path, check):
    case = Case(tmp_path / "unused", "Case", "FAIL", failed_check="Response")
    result = Result("Case", "FAIL", f"Check '{check}' at target t_ns=123: failed")
    assert verdict(lambda: validate_run([case], [result], 1, ""))[0] == (0 if check == "Response" else 1)


def test_combined_output_cannot_borrow_a_reading_from_another_scenario(tmp_path):
    path = sensor(tmp_path)
    cases = [Case(path, name, "PASS", sensor=True) for name in ("First", "Second")]
    results = [Result(name, "PASS", "") for name in ("First", "Second")]
    text = 'RUN_STARTED name="First" target=qemu port=1\nPROGRAM_OUTPUT Temp: 31.25 C, Humidity: 65.00%\n'
    text += 'RUN_STARTED name="Second" target=qemu port=1\nPROGRAM_OUTPUT Temp: 30.00 C, Humidity: 65.00%\n'
    assert verdict(lambda: validate_run(cases, results, 0, text))[0] == 1


@pytest.mark.parametrize("position", ["before", "after", "absent"])
def test_nak_error_must_follow_the_host_set_reading(tmp_path, position):
    import tomllib

    reading = "PROGRAM_OUTPUT Temp: 31.25 C, Humidity: 65.00%\n"
    error = "PROGRAM_OUTPUT SHT3X: Failed to send measure command\n"
    text = error + reading if position == "before" else reading + (error if position == "after" else "")
    assert verdict(lambda: validate_sensor_stdout(text, tomllib.loads(sensor(tmp_path).read_text()), nak=True))[0] == (
        0 if position == "after" else 1
    )


def test_html_must_contain_configuration_not_a_qemu_scenario_name(tmp_path, monkeypatch):
    run = ScenarioChecks(tmp_path, 1, lambda _: None)

    def cli(command, **_):
        xml(Path(command[command.index("--junit") + 1]), ["QEMU Case"], ["PASS"])
        Path(command[command.index("--html") + 1]).write_text("QEMU Case")
        return SimpleNamespace(poll=lambda: 0, returncode=0, communicate=lambda **_: (b"", None))

    monkeypatch.setattr(runner.subprocess, "Popen", cli)
    code, lines = verdict(lambda: run.run_cases("case", [Case(tmp_path / "unused", "QEMU Case", "PASS")]))
    assert code == 1 and any("HTML report" in line for line in lines)


def test_access_wrapper_contains_no_personal_or_absolute_project_paths(tmp_path):
    run = ScenarioChecks(tmp_path, 1, lambda _: None)
    _, _, access = run.control("case", ["normal"])
    assert str(tmp_path) not in access.read_text() and str(runner.ROOT) not in access.read_text()


@pytest.mark.parametrize("resource", ["pid", "node", "file"])
def test_product_cleanup_is_checked_before_any_runner_recovery(tmp_path, monkeypatch, resource):
    guest = tmp_path / "guest"
    guest.mkdir()
    process = subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"])
    shell_popen = subprocess.Popen
    calls = []
    run = ScenarioChecks(tmp_path, 1, calls.append)
    if resource != "pid":
        (guest / ("gpio" if resource == "node" else "tb-run-leftover")).touch()

    def remote(*command, **_):
        calls.append("inspection")
        body = command[2].replace("/dev/gpio", str(guest / "gpio")).replace("/dev/i2c1", str(guest / "i2c1"))
        with shell_popen(
            ["sh", "-c", body], cwd=guest, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        ) as probe:
            stdout, stderr = probe.communicate(timeout=5)
            return subprocess.CompletedProcess(probe.args, probe.returncode, stdout, stderr)

    def cli(command, **_):
        config = Path(command[command.index("--guest-command") + 1]).with_name("access.json")
        state = json.loads(config.read_text())
        state["runs"]["tb-run-owned"] = dict(
            mode="normal", labels=["program"], pids={"program": dict(child=process.pid)} if resource == "pid" else {}
        )
        config.write_text(json.dumps(state))
        xml(Path(command[command.index("--junit") + 1]), ["Case"], ["PASS"])
        Path(command[command.index("--html") + 1]).write_text("Configuration: QEMU accelerator=tcg")
        return SimpleNamespace(poll=lambda: 0, returncode=0, communicate=lambda **_: (b"", None))

    monkeypatch.setattr(run, "remote", remote)
    monkeypatch.setattr(runner.subprocess, "Popen", cli)
    try:
        code = run_with_verdict(
            lambda: run.run_cases("case", [Case(tmp_path / "unused", "Case", "PASS")]),
            lambda _: calls.append("recovery"),
            calls.append,
        )
        assert code == 1
        assert calls.index("inspection") < calls.index("recovery")
        assert any("product did not clean" in line for line in calls)
    finally:
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=3)
