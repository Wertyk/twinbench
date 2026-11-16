"""Recorded build diagnostics and provenance/preparation controls without QNX."""

import json
import re
import subprocess
import tomllib
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from . import matrix_build as build
from . import run_matrix as runner
from .matrix_registry import Evidence, MatrixError, status, validate_registry
from .run_gpio_checks import InfrastructureError

FIXTURE = json.loads((Path(__file__).parent / "fixtures/matrix-build-diagnostics.json").read_text())


@pytest.fixture
def registry():
    return tomllib.loads(runner.REGISTRY.read_text())


@pytest.mark.parametrize("case", FIXTURE["cases"], ids=lambda case: case["name"])
def test_recorded_tool_failure_is_not_a_source_failure(case):
    assert FIXTURE["recorded"] is True
    assert bool(build.tool_failure(case["stdout"], case["returncode"])) == (case["kind"] == "tool")


@pytest.mark.parametrize("case", [c for c in FIXTURE["cases"] if c["kind"] != "healthy"], ids=lambda c: c["name"])
def test_recorded_make_result_reaches_the_program_status(tmp_path, monkeypatch, registry, case):
    program = registry["programs"][0]
    calls = []

    def command(argv, record, **_):
        calls.append(argv)
        if "make" in argv:
            return subprocess.CompletedProcess(argv, case["returncode"], case["stdout"], "")
        return SimpleNamespace(returncode=0, stdout="COMPILER_PROBE_OK")

    monkeypatch.setattr(runner, "command", command)
    try:
        evidence, _ = runner.build_program(program, lambda _: None)
        evidence = replace(evidence, clean=True)
    except InfrastructureError as error:
        evidence = Evidence(infrastructure=str(error))
    assert status(program, evidence)[0] == ("INCONCLUSIVE" if case["kind"] == "tool" else "FAIL")
    if case["kind"] == "source":
        assert calls[-1][2] == "sh"  # Source FAIL also requires a healthy post-failure compile/link.


def test_unknown_make_error_requires_a_new_healthy_compiler_probe(monkeypatch, registry):
    def command(argv, record, **_):
        return SimpleNamespace(returncode=0 if argv[-1] == "true" else 2, stdout="")

    monkeypatch.setattr(runner, "command", command)
    with pytest.raises(build.BuildInfrastructureError, match="COMPILER_PROBE_FAILED"):
        runner.build_program(registry["programs"][0], lambda _: None)


def test_truncated_make_failure_cannot_prove_a_source_defect(monkeypatch, registry):
    case = next(c for c in FIXTURE["cases"] if c["name"] == "compile-error")

    def command(argv, record, **_):
        if "make" in argv:
            return SimpleNamespace(returncode=case["returncode"], stdout=case["stdout"].splitlines()[-1])
        return SimpleNamespace(returncode=0, stdout="COMPILER_PROBE_OK")

    monkeypatch.setattr(runner, "command", command)
    with pytest.raises(build.BuildInfrastructureError, match="BUILD_FAILURE_UNCLASSIFIED"):
        runner.build_program(registry["programs"][0], lambda _: None)


@pytest.mark.parametrize(
    "code,output,ok", [(0, "COMPILER_PROBE_OK", True), (0, "", False), (129, "license check failed", False)]
)
def test_compiler_probe_needs_compile_link_and_artifact_confirmation(code, output, ok):
    calls = []

    def command(argv, record, **_):
        calls.append(argv)
        return SimpleNamespace(returncode=code, stdout=output)

    if ok:
        build.compiler_probe(command, lambda _: None)
    else:
        with pytest.raises(build.BuildInfrastructureError):
            build.compiler_probe(command, lambda _: None)
    body = calls[0][-1]
    assert "qcc -Vgcc_ntoaarch64le" in body and "-c -o" in body and "test -s" in body
    assert 'qcc -Vgcc_ntoaarch64le -o "$probe_dir/probe" "$probe_dir/p.o"' in body


def test_failed_initial_probe_invalidates_all_programs_before_any_build(tmp_path, monkeypatch):
    calls = []
    license_case = next(c for c in FIXTURE["cases"] if c["name"] == "license-unavailable")

    def command(argv, record, **_):
        calls.append(argv)
        if argv[-1] == "status":
            return SimpleNamespace(returncode=0, stdout="running (pid 1, accel=tcg)")
        return SimpleNamespace(returncode=license_case["returncode"], stdout=license_case["stdout"])

    async def clean(*_, **__):
        return None

    monkeypatch.setattr(runner, "command", command)
    monkeypatch.setattr(runner, "provenance", lambda *_: None)
    monkeypatch.setattr(runner, "verify_clean", clean)
    output = tmp_path / "matrix"
    assert runner.main(["--report-dir", str(output)]) == 2
    rows = json.loads((output / "matrix.json").read_text())["programs"]
    assert len(rows) == 21 and all(p["status"] == "INCONCLUSIVE" for p in rows)
    assert all("COMPILER_PROBE_FAILED" in p["reason"] for p in rows)
    assert len(calls) == 2 and calls[1][2:4] == ["sh", "-c"]


@pytest.mark.parametrize(
    "path",
    [
        "led-blink/c/src/helper.c",
        "led-blink/c/src/helper.h",
        "led-blink/c/Makefile.extra",
        "common/rpi_gpio/helper.c",
        "common/rpi_i2c/public/helper.h",
        "common/extra.mk",
        "led-blink/c/.cache/subdir/helper.cpp",
        "led-blink/c/build/aarch64le-debug/injected.c",
        "common/rpi_gpio/build/aarch64le-debug/Makefile",
        "common/rpi_gpio/build/aarch64le-debug/Makefile.extra",
    ],
)
@pytest.mark.parametrize("kind", ["??", "!!"])
def test_untracked_and_ignored_inputs_are_rejected_with_the_filename(monkeypatch, registry, path, kind):
    def git(argv, **_):
        assert "--untracked-files=all" in argv and "--ignored" in argv and "-z" in argv
        return SimpleNamespace(stdout=f"{kind} {path}\0")

    monkeypatch.setattr(build.subprocess, "run", git)
    with pytest.raises(InfrastructureError, match="extra file") as failure:
        build.check_extra_inputs(registry, lambda _: None)
    assert path in str(failure.value)


def test_known_build_outputs_are_allowed_but_an_arbitrary_build_directory_is_not(monkeypatch, registry):
    files = [
        "led-blink/c/build/aarch64le-debug/led-blink",
        "led-blink/c/build/aarch64le-debug/src/led-blink.o",
        "common/rpi_gpio/build/aarch64le-debug/librpi_gpio.a",
        "common/rpi_i2c/build/aarch64le-debug/rpi_i2c.d",
    ]
    result = SimpleNamespace(stdout="".join(f"!! {p}\0" for p in files))
    monkeypatch.setattr(build.subprocess, "run", lambda *_, **__: result)
    build.check_extra_inputs(registry, lambda _: None)
    result.stdout += "!! led-blink/c/other/build/artifact.o\0"
    with pytest.raises(InfrastructureError, match=r"other/build/artifact\.o"):
        build.check_extra_inputs(registry, lambda _: None)


@pytest.mark.parametrize("kind", ["directory", "symlink"])
def test_collapsed_directory_or_symlink_cannot_hide_sources_in_the_build_tree(tmp_path, monkeypatch, registry, kind):
    relative = "led-blink/c/build/aarch64le-debug/hidden"
    path = tmp_path / build.SAMPLES / relative
    path.parent.mkdir(parents=True)
    if kind == "directory":
        path.mkdir()
        (path / "extra.c").write_text("int extra(void) { return 0; }")
    else:
        target = tmp_path / "elsewhere"
        target.mkdir()
        path.symlink_to(target, target_is_directory=True)
    monkeypatch.setattr(build, "ROOT", tmp_path)
    monkeypatch.setattr(build.subprocess, "run", lambda *_, **__: SimpleNamespace(stdout=f"?? {relative}/\0"))
    with pytest.raises(InfrastructureError, match="extra file"):
        build.check_extra_inputs(registry, lambda _: None)


def test_extra_source_gets_the_same_matrix_status_as_modified_tracked_sources(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "sample_provenance", lambda *_: None)
    monkeypatch.setattr(
        build.subprocess, "run", lambda *_, **__: SimpleNamespace(stdout="?? led-blink/c/src/helper.c\0")
    )
    output = tmp_path / "matrix"
    assert runner.main(["--report-dir", str(output)]) == 2
    rows = json.loads((output / "matrix.json").read_text())["programs"]
    assert all(p["status"] == "INCONCLUSIVE" and "helper.c" in p["reason"] for p in rows)


@pytest.mark.parametrize(
    "evidence",
    [
        Evidence(clean=True, exchange=True, observed=True),
        Evidence(clean=True, built=False),
        Evidence(infrastructure="compiler unavailable"),
        Evidence(clean=True, scenario="PASS", target_stamped=True),
    ],
)
def test_build_preparation_cannot_disappear_from_any_verdict(registry, evidence):
    program = next(p for p in registry["programs"] if p["name"] == "eletromagnet-relay")
    if evidence.scenario:
        program = program.copy()
        program["scenario"] = "qemu-model.toml"
    _, reason = status(program, evidence)
    assert "Build preparation:" in reason and "build/aarch64le-debug/src" in reason
    assert program["build_preparation"]["reference"] in reason


def test_preparation_runs_before_stock_make_and_only_relay_needs_it(tmp_path, monkeypatch, registry):
    prepared = [p for p in registry["programs"] if p.get("build_preparation")]
    assert [p["name"] for p in prepared] == ["eletromagnet-relay"]
    program = prepared[0]
    binary = tmp_path / runner.SAMPLES / program["binary"]
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"stock binary")
    calls = []

    def command(argv, record, **_):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(runner, "ROOT", tmp_path)
    monkeypatch.setattr(runner, "command", command)
    assert runner.build_program(program, lambda _: None)[0].built
    assert calls[1] == [
        "tools/qnx-container.sh",
        "exec",
        "mkdir",
        "-p",
        str(runner.SAMPLES / program["directory"] / "build/aarch64le-debug/src"),
    ]
    assert calls[2][2] == "make"


@pytest.mark.parametrize("dirty_final", [False, True])
def test_published_relay_row_always_explains_preparation(tmp_path, monkeypatch, dirty_final):
    inspections = 0

    async def clean(*_, **__):
        nonlocal inspections
        inspections += 1
        if dirty_final and inspections > 1:
            raise runner.TargetError("cleanup failed")

    monkeypatch.setattr(runner, "verify_clean", clean)
    monkeypatch.setattr(runner, "provenance", lambda *_: None)
    monkeypatch.setattr(runner, "compiler_probe", lambda *_: None)
    monkeypatch.setattr(
        runner, "command", lambda *_, **__: SimpleNamespace(returncode=0, stdout="running (pid 1, accel=tcg)")
    )
    monkeypatch.setattr(
        runner.Matrix, "run_one", lambda *_: (Evidence(clean=True, scenario="PASS", target_stamped=True), "a" * 64)
    )
    output = tmp_path / "matrix"
    assert runner.main(["--report-dir", str(output), "--only", "eletromagnet-relay"]) == (2 if dirty_final else 0)
    assert "Build preparation:" in json.loads((output / "matrix.json").read_text())["programs"][0]["reason"]
    assert "Build preparation:" in (output / "matrix.md").read_text()


def test_preparation_directory_cannot_escape_the_build_tree(registry):
    program = next(p for p in registry["programs"] if p.get("build_preparation"))
    program["build_preparation"]["directories"] = ["../src"]
    sources = {p["source"] for p in [*registry["programs"], *registry["out_of_scope"]]}
    with pytest.raises(MatrixError, match="build preparation"):
        validate_registry(registry, sources)


def test_published_reasons_have_no_internal_decision_task_or_scope_jargon(registry):
    reasons = [p["reason"] for p in [*registry["out_of_scope"], *registry["excluded_languages"]]]
    reasons.append(status(registry["programs"][0], Evidence(clean=True, scenario="PASS", target_stamped=True))[1])
    for reason in reasons:
        assert not re.search(r"\b(?:TASK|D)-\d", reason) and "scoped assertions" not in reason
