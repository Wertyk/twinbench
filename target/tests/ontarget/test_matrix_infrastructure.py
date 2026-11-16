"""Scenario and observation infrastructure survives compatibility-row aggregation."""

import json
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from twinbench_core.report import junit_report
from twinbench_core.scenario import ScenarioResult
from twinbench_core.timeline import Verdict

from . import run_matrix as runner


@pytest.mark.parametrize(
    "verdict,issue,cleanup,report_error,expected,code",
    [
        ("FAIL", "LINK_DISCONNECTED", False, False, "INCONCLUSIVE", 2),
        ("FAIL", "", False, False, "FAIL", 0),
        ("FAIL", "", True, False, "INCONCLUSIVE", 2),
        ("FAIL", "LINK_DISCONNECTED", True, False, "INCONCLUSIVE", 2),
        ("PASS", "", True, False, "INCONCLUSIVE", 2),
        ("PASS", "", False, True, "INCONCLUSIVE", 2),
        ("FAIL", "", False, True, "INCONCLUSIVE", 2),
        ("PASS", "", False, False, "PASS", 0),
    ],
)
def test_scenario_causes_reach_published_matrix(
    tmp_path, monkeypatch, verdict, issue, cleanup, report_error, expected, code
):
    program = tomllib.loads(runner.REGISTRY.read_text())["programs"][0]
    scenario = runner.parse_scenario(tomllib.loads((runner.ROOT / "scenarios" / program["scenario"]).read_text()))
    violation = f"Check '{scenario.checks[0].name}' at target t_ns=123: Forbidden event observed"
    events = []

    def command(argv, record, **_):
        if "--junit" not in argv:
            return SimpleNamespace(returncode=0, stdout="running (pid 1, accel=tcg)")
        events.append(verdict)
        reason = violation if verdict == "FAIL" else "All checks passed on a complete target timeline"
        if issue:
            events.append(issue)
            reason = f"{issue}; {reason}"
        result = ScenarioResult(scenario.name, Verdict(verdict), reason, 123, (), ())
        Path(argv[argv.index("--junit") + 1]).write_text(junit_report((result,)))
        text = "\n".join(f't_ns=123 CHECK verdict={verdict} name="{c.name}"' for c in scenario.checks)
        if report_error:
            text += "\nREPORT_WRITE_FAILED option=--html verdict=INCONCLUSIVE reason=I/O error"
        record(text)
        return SimpleNamespace(returncode=1 if verdict == "FAIL" else 2 if report_error else 0, stdout=text)

    def control(self, label, modes):
        directory = self.output / label
        directory.mkdir()
        config = directory / "access.json"
        config.write_text('{"runs": {}}')
        return directory, config, directory / "access"

    async def verify(*_, **__):
        if cleanup and events:
            raise runner.TargetError("GUEST_DEVICE_CLEANUP_FAILED")

    monkeypatch.setattr(runner, "command", command)
    monkeypatch.setattr(runner, "provenance", lambda *_: None)
    monkeypatch.setattr(runner, "load_registry", lambda *_: None)
    monkeypatch.setattr(runner, "compiler_probe", lambda *_: None)
    monkeypatch.setattr(runner, "build_program", lambda *_: (runner.Evidence(), "a" * 64))
    monkeypatch.setattr(runner.ScenarioChecks, "control", control)
    monkeypatch.setattr(runner, "verify_clean", verify)
    output = tmp_path / "report"
    assert runner.main(["--report-dir", str(output), "--only", program["name"]]) == code
    row = json.loads((output / "matrix.json").read_text())["programs"][0]
    assert row["status"] == expected
    assert row["evidence"]["scenario"] == verdict
    assert events == [verdict, *([issue] if issue else [])]
    causes = [
        *([violation] if verdict == "FAIL" else []),
        *([issue] if issue else []),
        *(["GUEST_DEVICE_CLEANUP_FAILED"] if cleanup else []),
        *(["REPORT_WRITE_FAILED"] if report_error else []),
    ]
    for artifact in (row["reason"], (output / "matrix.md").read_text(), (output / "report.txt").read_text()):
        assert all(cause in artifact for cause in causes)


@pytest.mark.parametrize("report_error,code", [(False, 2), (True, 0)])
def test_report_errors_do_not_waive_exit_code_consistency(tmp_path, monkeypatch, report_error, code):
    program = tomllib.loads(runner.REGISTRY.read_text())["programs"][0]
    scenario = runner.parse_scenario(tomllib.loads((runner.ROOT / "scenarios" / program["scenario"]).read_text()))

    def command(argv, record, **_):
        result = ScenarioResult(scenario.name, Verdict.PASS, "", 123, (), ())
        Path(argv[argv.index("--junit") + 1]).write_text(junit_report((result,)))
        return SimpleNamespace(returncode=code, stdout="REPORT_WRITE_FAILED reason=I/O error" if report_error else "")

    monkeypatch.setattr(runner, "command", command)
    monkeypatch.setattr(runner.Matrix, "scenario_cleanup", lambda self, config, access, evidence: evidence)
    with pytest.raises(runner.MatrixError, match="exit code disagrees"):
        runner.Matrix(tmp_path, lambda _: None).scenario(program)


@pytest.mark.parametrize(
    "reason",
    [
        "Check 'Contains ; separator' at target t_ns=123: Forbidden event observed; pin=16",
        "Program output missing 'Expected ; output' in order",
    ],
)
def test_behavioral_failures_remain_fail_without_stand_issues(tmp_path, monkeypatch, reason):
    program = tomllib.loads(runner.REGISTRY.read_text())["programs"][0]
    scenario = runner.parse_scenario(tomllib.loads((runner.ROOT / "scenarios" / program["scenario"]).read_text()))

    def command(argv, record, **_):
        result = ScenarioResult(scenario.name, Verdict.FAIL, reason, 123, (), ())
        Path(argv[argv.index("--junit") + 1]).write_text(junit_report((result,)))
        return SimpleNamespace(returncode=1, stdout="")

    monkeypatch.setattr(runner, "command", command)
    monkeypatch.setattr(runner.Matrix, "scenario_cleanup", lambda self, config, access, evidence: evidence)
    evidence = runner.Matrix(tmp_path, lambda _: None).scenario(program)
    assert not evidence.infrastructure
    assert runner.status(program, runner.replace(evidence, clean=True)) == ("FAIL", reason)


@pytest.mark.parametrize("exchange", [False, True])
def test_observation_cleanup_retains_prior_causes_in_row(tmp_path, monkeypatch, exchange):
    program = next(p for p in tomllib.loads(runner.REGISTRY.read_text())["programs"] if not p["scenario"])
    evidence = runner.Evidence(
        exchange=exchange,
        observed=True,
        infrastructure="MATRIX_LINK_EVIDENCE_INCOMPLETE",
        failure="Source exchange mismatch" if not exchange else "",
    )

    class Target:
        pids = (123,)

        async def close(self):
            raise runner.TargetError("OBSERVATION_CLEANUP_FAILED")

    async def complete(*_, **__):
        return None

    async def observe(self, program):
        return await self.observation_cleanup(Target(), None, complete(), program, evidence)

    monkeypatch.setattr(runner.Matrix, "observe", observe)
    monkeypatch.setattr(runner, "stop_local", complete)
    monkeypatch.setattr(runner, "verify_clean", complete)
    monkeypatch.setattr(
        runner, "command", lambda *_, **__: SimpleNamespace(returncode=0, stdout="running (pid 1, accel=tcg)")
    )
    monkeypatch.setattr(runner, "provenance", lambda *_: None)
    monkeypatch.setattr(runner, "load_registry", lambda *_: None)
    monkeypatch.setattr(runner, "compiler_probe", lambda *_: None)
    monkeypatch.setattr(runner, "build_program", lambda *_: (runner.Evidence(), "a" * 64))
    output = tmp_path / "report"
    assert runner.main(["--report-dir", str(output), "--only", program["name"]]) == 2
    row = json.loads((output / "matrix.json").read_text())["programs"][0]
    assert row["status"] == "INCONCLUSIVE"
    assert "MATRIX_LINK_EVIDENCE_INCOMPLETE" in row["reason"]
    assert "OBSERVATION_CLEANUP_FAILED" in row["reason"]
    if not exchange:
        assert "Source exchange mismatch" in row["reason"]
