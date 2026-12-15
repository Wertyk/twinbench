"""Compatibility claims, stock coverage and bounded runner controls without QNX."""

import asyncio
import copy
import json
import signal
import subprocess
import sys
import tomllib
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest

from twinbench_core.link import Frame, GpioOut, Hello, encode

from . import live_samples
from . import run_matrix as runner
from .matrix_registry import Evidence, MatrixError, discover_programs, exchange_matches, status, validate_registry
from .run_gpio_checks import InfrastructureError


@pytest.fixture
def plain(registry):
    return next(p for p in registry["programs"] if p["name"] == "keypad-numeric")


@pytest.fixture
def model(registry):
    return registry["programs"][0]


def traffic(program):
    rows = []
    for kind, key in (("GPIO_OUT", "gpio"), ("I2C_XFER_REQ", "i2c"), ("PWM", "pwm")):
        for item in program[key]:
            seq = len(rows)
            rows.append(dict(event="frame", type=kind, direction="rx", seq=seq, t_ns=123, fields=item.copy()))
            if key == "i2c":
                rows.append(dict(event="frame", type="I2C_XFER_RESP", direction="tx", seq=seq, fields=dict(status=1)))
    return rows


def test_registry_covers_the_source_tree_including_library_entry_points(registry, matrix_samples):
    validate_registry(registry, discover_programs(matrix_samples))
    extra = matrix_samples / "unlisted/c/src/extra.c"
    extra.parent.mkdir(parents=True)
    extra.write_text("int main(void) {return 0;}")
    with pytest.raises(MatrixError, match="registry/tree mismatch"):
        validate_registry(registry, discover_programs(matrix_samples))
    sources = {p["source"] for p in [*registry["programs"], *registry["out_of_scope"]]}
    with pytest.raises(MatrixError):
        validate_registry(registry, sources - {registry["programs"][0]["source"]})


def test_checked_out_samples_match_registry_when_present(registry):
    samples = runner.ROOT / runner.SAMPLES
    if not samples.is_dir():
        pytest.skip("stock checkout is optional on a host-only checkout")
    validate_registry(registry, discover_programs(samples))


def test_recorded_exchange_from_every_launched_model_less_program(registry):
    fixture = json.loads((Path(__file__).parent / "fixtures/matrix-exchanges.json").read_text())
    assert fixture["recorded"] is True and fixture["revision"] == registry["revision"]
    assert len(fixture["programs"]) == 11  # Relay's stock make failed; no exchange was fabricated.
    for entry in fixture["programs"]:
        program = next(p for p in registry["programs"] if p["name"] == entry["name"])
        # This trace predates the added I2C and GPIO model scenarios.
        assert not program["scenario"] or program["name"] in (
            "pcf8591-10kpot",
            "pcf8591-10kpot-led-control",
            "pcf8591-ggboard",
            "sn3218a-rgb-led",
            "7-segment-display",
            "led-rgb-4-wire",
            "rotary-encoder",
        )
        assert exchange_matches(program, entry["frames"])
        assert all(r["t_ns"] > 0 for r in entry["frames"] if r["direction"] == "rx")


def test_every_model_scenario_is_qemu_and_has_target_model_assertions(registry):
    for program in registry["programs"]:
        if not program["scenario"]:
            continue
        path = runner.ROOT / "scenarios" / program["scenario"]
        parsed = runner.parse_scenario(tomllib.loads(path.read_text()))
        assert parsed.target == "qemu" and parsed.devices and parsed.checks
        assert (
            parsed.program is not None
            and parsed.program.sample == program["directory"].removesuffix("/c").rsplit("/", 1)[-1]
        )
        assert all(c.condition.kind != "twin" for c in parsed.checks)


@pytest.mark.parametrize(
    "changes,expected",
    [
        ({}, "PARTIAL"),
        ({"exchange": False}, "FAIL"),
        ({"observed": False}, "INCONCLUSIVE"),
        ({"built": False}, "FAIL"),
        ({"exit_code": 139}, "FAIL"),
        ({"exit_code": -11}, "FAIL"),
        ({"exit_code": 0}, "FAIL"),
        ({"exit_code": 7}, "FAIL"),
        ({"infrastructure": "SSH unavailable"}, "INCONCLUSIVE"),
        ({"infrastructure": "SSH unavailable", "failure": "wrong pin"}, "INCONCLUSIVE"),
        ({"clean": False}, "INCONCLUSIVE"),
    ],
)
def test_no_model_never_passes(plain, changes, expected):
    evidence = replace(Evidence(exchange=True, observed=True, clean=True), **changes)
    assert status(plain, evidence)[0] == expected
    if expected == "PARTIAL":
        assert plain["missing_model"] in status(plain, evidence)[1]


def test_model_is_required_even_when_a_passing_scenario_is_injected(plain):
    with pytest.raises(MatrixError):
        status(plain, Evidence(clean=True, scenario="PASS", target_stamped=True))


@pytest.mark.parametrize(
    "verdict,stamped,expected",
    [("PASS", True, "PASS"), ("PASS", False, "INCONCLUSIVE"), ("FAIL", True, "FAIL"), ("", True, "INCONCLUSIVE")],
)
def test_pass_requires_complete_model_assertions_with_target_timestamps(model, verdict, stamped, expected):
    assert status(model, Evidence(scenario=verdict, target_stamped=stamped, clean=True))[0] == expected


def test_new_model_nak_exit_and_signal_are_failures(registry):
    p = next(p for p in registry["programs"] if p["name"] == "pcf8591-10kpot")
    e = Evidence(exchange=True, observed=True, exit_code=1, clean=True)
    verdict, reason = status(p, e)
    assert verdict == "FAIL" and "Unexpected program exit 1" in reason
    assert status(p, replace(e, exit_code=139))[0] == "FAIL"


@pytest.mark.parametrize("index", range(21))
def test_each_expected_operation_matters(registry, index):
    p = registry["programs"][index]
    rows = traffic(p)
    assert exchange_matches(p, rows)
    assert not exchange_matches(p, [])
    for i, row in enumerate(rows):
        if row["direction"] != "rx":
            continue
        removed = rows[:i] + rows[i + 1 :]
        assert not exchange_matches(p, removed)
        for key in row["fields"]:
            mutated = copy.deepcopy(rows)
            value = mutated[i]["fields"][key]
            mutated[i]["fields"][key] = value + 1 if type(value) is int else value + "ff"
            assert not exchange_matches(p, mutated)


def test_no_model_i2c_requires_its_matching_nak_response(registry):
    p = next(p for p in registry["programs"] if p["name"] == "pcf8591-10kpot")
    rows = traffic(p)
    for key, value in (("seq", 999), ("direction", "rx"), ("type", "HELLO")):
        mutated = copy.deepcopy(rows)
        mutated[1][key] = value
        assert not exchange_matches(p, mutated)
    assert not exchange_matches(p, rows[:1])
    extra = copy.deepcopy(rows)
    extra[0]["fields"]["data"] = "ff"
    assert not exchange_matches(p, rows + extra)


@pytest.mark.parametrize("changed", ["diff", "revision"])
def test_source_modification_and_wrong_revision_are_rejected(monkeypatch, registry, changed):
    def git(argv, **_):
        text = (
            ("modified sample" if changed == "diff" else "")
            if "diff" in argv
            else (registry["revision"] if changed == "diff" else "0" * 40)
        )
        return SimpleNamespace(stdout=text)

    monkeypatch.setattr(live_samples.subprocess, "run", git)
    with pytest.raises(InfrastructureError, match="unchanged at the pinned revision"):
        runner.provenance(registry, lambda _: None)


@pytest.mark.parametrize("container,make,expected", [(1, 0, "infrastructure"), (0, 1, "fail"), (0, 0, "built")])
def test_build_uses_stock_make_and_separates_container_failure(tmp_path, monkeypatch, plain, container, make, expected):
    calls = []
    cases = json.loads((Path(__file__).parent / "fixtures/matrix-build-diagnostics.json").read_text())["cases"]
    diagnostic = next(case["stdout"] for case in cases if case["name"] == "compile-error")
    binary = tmp_path / runner.SAMPLES / plain["binary"]
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"stock binary")
    monkeypatch.setattr(runner, "ROOT", tmp_path)

    def fake(argv, record, **_):
        calls.append(argv)
        if argv[2] == "sh":
            return SimpleNamespace(returncode=0, stdout="COMPILER_PROBE_OK")
        return SimpleNamespace(returncode=container if argv[-1] == "true" else make, stdout=diagnostic)

    monkeypatch.setattr(runner, "command", fake)
    if expected == "infrastructure":
        with pytest.raises(InfrastructureError):
            runner.build_program(plain, lambda _: None)
    else:
        evidence, digest = runner.build_program(plain, lambda _: None)
        assert evidence.built == (expected == "built")
        assert bool(digest) == evidence.built
        if expected == "fail":
            assert "missing" in evidence.failure
        assert calls[1] == [
            "tools/qnx-container.sh",
            "exec",
            "make",
            "-C",
            str(runner.SAMPLES / plain["directory"]),
            "-B",
            plain["make_target"],
        ]


@pytest.mark.parametrize(
    "infrastructure,verdict,code", [(False, "PARTIAL", 0), (False, "FAIL", 0), (True, "INCONCLUSIVE", 2)]
)
@pytest.mark.usefixtures("matrix_samples")
def test_command_builds_reports_and_matrix_exit_is_not_a_program_verdict(
    tmp_path, monkeypatch, infrastructure, verdict, code
):
    monkeypatch.setattr(runner, "provenance", lambda *_: None)
    monkeypatch.setattr(runner, "compiler_probe", lambda *_: None)
    monkeypatch.setattr(
        runner, "command", lambda *_, **__: SimpleNamespace(returncode=0, stdout="running (pid 1, accel=tcg)")
    )

    async def verify(*_, **__):
        if infrastructure:
            raise runner.TargetError("GUEST_UNAVAILABLE")

    monkeypatch.setattr(runner, "verify_clean", verify)
    called = []

    def run(self, program):
        called.append(program["name"])
        return Evidence(clean=True, observed=True, exchange=verdict == "PARTIAL"), "a" * 64

    monkeypatch.setattr(runner.Matrix, "run_one", run)
    output = tmp_path / "report"
    result = runner.main(["--report-dir", str(output), "--only", "keypad-numeric"])
    assert result == code
    report = json.loads((output / "matrix.json").read_text())
    assert report["programs"][0]["status"] == verdict
    assert called == ([] if infrastructure else ["keypad-numeric"])
    assert "Outside scope" in (output / "matrix.md").read_text()
    assert str(Path.home()) not in (output / "report.txt").read_text()


def test_unknown_program_is_matrix_check_error(tmp_path):
    assert runner.main(["--report-dir", str(tmp_path / "report"), "--only", "not-a-program"]) == 1


@pytest.mark.parametrize("tree", ["missing", "incomplete", "extra"])
def test_tree_mismatch_after_provenance_is_matrix_check_error(tmp_path, monkeypatch, registry, matrix_samples, tree):
    # Excluded programs participate in discovery but have no source references to fail later.
    source = registry["out_of_scope"][0]["source"]
    if tree == "missing":
        monkeypatch.setattr(runner, "SAMPLES", tmp_path / "missing-samples")
    elif tree == "incomplete":
        (matrix_samples / source).unlink()
    else:
        source = "unlisted/c/extra.c"
        extra = matrix_samples / source
        extra.parent.mkdir(parents=True)
        extra.write_text("int main(void) { return 0; }\n")

    def unexpected(*_, **__):
        pytest.fail("Invalid sample tree must be rejected before guest or build commands")

    monkeypatch.setattr(runner, "provenance", lambda *_: None)
    monkeypatch.setattr(runner, "command", unexpected)
    monkeypatch.setattr(runner, "verify_clean", unexpected)
    output = tmp_path / "report"
    assert runner.main(["--report-dir", str(output), "--only", "keypad-numeric"]) == 1
    report = (output / "report.txt").read_text()
    assert "MATRIX_CHECK_FAILED: registry/tree mismatch:" in report
    assert source in report
    assert not (output / "matrix.json").exists()


def test_command_deadline_interrupts_its_child_and_waits_for_cleanup(monkeypatch):
    calls = []

    class Process:
        returncode = None
        pid = 123

        def communicate(self, *, timeout):
            calls.append(("wait", timeout))
            if len(calls) == 1:
                raise subprocess.TimeoutExpired("stand-in", timeout)
            self.returncode = 2
            return "cleanup completed", None

        def send_signal(self, number):
            calls.append(("signal", number))

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *_, **__: Process())
    monkeypatch.setattr(runner.os, "killpg", lambda pid, number: calls.append(("group", number)))
    with pytest.raises(InfrastructureError, match="COMMAND_DEADLINE_EXCEEDED"):
        runner.command(["stand-in"], lambda _: None, timeout=5)
    assert calls == [("wait", 5), ("signal", signal.SIGINT), ("wait", 20), ("group", signal.SIGTERM)]


@pytest.mark.parametrize("dirty", [False, True])
def test_guest_cleanup_probe_runs_through_an_executable_access_command(tmp_path, monkeypatch, dirty):
    guest = tmp_path / "guest"
    guest.mkdir()
    (tmp_path / "tools").mkdir()
    access = tmp_path / "tools/qnx-run.sh"
    # Execute the actual inspection shell script; no QNX or real SSH is involved.
    access.write_text(
        f"#!{sys.executable}\n"
        + r"""
import os, shutil, subprocess, sys
from pathlib import Path
assert os.read(0, 1) == b''
args = sys.argv[1:]
source = Path(args[1])
guest = Path(__file__).parent.parent / 'guest'
dest = guest / source.name
body = source.read_text().replace('/dev/gpio', str(guest/'gpio')).replace('/dev/i2c1', str(guest/'i2c1'))
dest.write_text(body)
result = subprocess.run(['sh', dest.name], cwd=guest)
sys.exit(result.returncode)
"""
    )
    access.chmod(0o700)
    if dirty:
        (guest / "gpio").touch()
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    if dirty:
        with pytest.raises(runner.TargetError):
            asyncio.run(runner.verify_clean(lambda _: None))
    else:
        asyncio.run(runner.verify_clean(lambda _: None))
        assert not list(guest.glob("tb-run-*"))


def test_partial_cannot_ignore_a_live_owned_pid(tmp_path, monkeypatch):
    operations = []

    async def access(self, operation, body, **_):
        operations.append(body)
        assert "kill -0 123" in body
        raise runner.TargetError("MATRIX_PID_ALIVE 123")

    monkeypatch.setattr(runner.QemuTarget, "_operation", access)
    with pytest.raises(runner.TargetError):
        asyncio.run(runner.verify_clean(lambda _: None, pids=[123]))
    assert operations


@pytest.mark.parametrize("dirty", [False, True])
def test_model_runner_checks_cleanup_before_recovery(tmp_path, monkeypatch, model, dirty):
    def cli(argv, record, **_):
        path = Path(argv[argv.index("--junit") + 1])
        scenario = runner.parse_scenario(tomllib.loads((runner.ROOT / "scenarios" / model["scenario"]).read_text()))
        suite = ET.Element("testsuite", tests="1", failures="0", errors="0")
        ET.SubElement(suite, "testcase", name=scenario.name)
        ET.ElementTree(suite).write(path)
        return SimpleNamespace(
            returncode=0, stdout="\n".join(f't_ns=123 CHECK verdict=PASS name="{c.name}"' for c in scenario.checks)
        )

    order = []

    async def inspect(*_, **__):
        order.append("inspection")
        if dirty:
            raise runner.TargetError("GUEST_DEVICE_CLEANUP_FAILED")

    async def close(*_):
        order.append("recovery")

    monkeypatch.setattr(runner, "command", cli)
    monkeypatch.setattr(runner, "verify_clean", inspect)
    monkeypatch.setattr(runner.QemuTarget, "close", close)
    e = runner.Matrix(tmp_path, lambda _: None).scenario(model)
    assert order[0] == "inspection"
    assert status(model, e)[0] == ("INCONCLUSIVE" if dirty else "PASS")


@pytest.mark.parametrize(
    "exit_code,stand,expected", [(139, False, "FAIL"), (1, False, "FAIL"), (139, True, "INCONCLUSIVE")]
)
def test_model_program_exit_is_failure_but_does_not_hide_a_stand_error(
    tmp_path, monkeypatch, model, exit_code, stand, expected
):
    def cli(argv, record, **_):
        scenario = runner.parse_scenario(tomllib.loads((runner.ROOT / "scenarios" / model["scenario"]).read_text()))
        suite = ET.Element("testsuite", tests="1", failures="0", errors="1")
        case = ET.SubElement(suite, "testcase", name=scenario.name)
        reason = "GUEST_UNAVAILABLE" if stand else "Step 'Ready' at target t_ns=123: Wait deadline expired"
        reason += f"; PROGRAM_EXITED status={exit_code}"
        ET.SubElement(case, "error", type="INCONCLUSIVE", message=reason)
        ET.ElementTree(suite).write(Path(argv[argv.index("--junit") + 1]))
        return SimpleNamespace(
            returncode=2,
            stdout=f"PROGRAM_EXITED status={exit_code}\n"
            "PROGRAM_OUTPUT open /dev/unsupported: No such file or directory\n",
        )

    async def verify(*_, **__):
        return None

    monkeypatch.setattr(runner, "command", cli)
    monkeypatch.setattr(runner, "verify_clean", verify)
    evidence = runner.Matrix(tmp_path, lambda _: None).scenario(model)
    verdict, reason = status(model, evidence)
    assert verdict == expected
    if exit_code == 1:
        assert "/dev/unsupported" in reason


@pytest.mark.parametrize(
    "mode,expected",
    [
        ("normal", "PARTIAL"),
        ("wrong-pin", "FAIL"),
        ("crash", "FAIL"),
        ("stand-down", "INCONCLUSIVE"),
        ("dirty", "INCONCLUSIVE"),
    ],
)
def test_observation_runner_uses_the_real_link_peer_and_checks_lifetime_and_cleanup(
    tmp_path, monkeypatch, plain, mode, expected
):
    program = plain.copy()
    program["observe_seconds"] = 0.01
    calls = []

    class Target:
        def __init__(self, *_):
            self.pids = [123]
            self.program_status = None
            self.writer = None

        async def start(self, port):
            calls.append("start")
            if mode == "stand-down":
                raise runner.TargetError("GUEST_UNAVAILABLE")
            _, self.writer = await asyncio.open_connection("127.0.0.1", port)
            self.writer.write(encode(Frame(0, 1, Hello(1, 28, 1024, 31))))
            for pin in range(28):
                self.writer.write(encode(Frame(pin + 1, 1, GpioOut(pin, 0, 0, 0))))
            await self.writer.drain()

        async def program(self):
            calls.append("program")
            assert self.writer is not None
            for seq, item in enumerate(program["gpio"], 29):
                values = dict(item, level=0)
                if mode == "wrong-pin":
                    values["pin"] = 0
                self.writer.write(encode(Frame(seq, seq, GpioOut(**values))))
            await self.writer.drain()

        async def health(self, **_):
            if mode == "crash":
                self.program_status = 139

        async def close(self):
            calls.append("close")
            if self.writer is not None:
                self.writer.close()
                await self.writer.wait_closed()

    async def verify(*_, **__):
        calls.append("verify")
        if mode == "dirty":
            raise runner.TargetError("MATRIX_RESOURCE_REMAINS /dev/gpio")

    monkeypatch.setattr(runner, "QemuTarget", Target)
    monkeypatch.setattr(runner, "verify_clean", verify)
    evidence = asyncio.run(runner.Matrix(tmp_path, lambda _: None).observe(program))
    assert status(program, evidence)[0] == expected
    assert calls[-2:] == ["close", "verify"]
    assert (tmp_path / program["name"] / "frames.jsonl").exists()


@pytest.mark.parametrize("name", ["pcf8591-10kpot", "pcf8591-10kpot-led-control", "pcf8591-ggboard", "sn3218a-rgb-led"])
def test_new_rows_require_their_model_scenario_and_output_evidence(registry, name):
    from twinbench_core.models import Led
    from twinbench_core.scenario_schema import Device

    from .matrix_registry import validate_model_scenario

    program = next(p for p in registry["programs"] if p["name"] == name)
    assert program["scenario"] and not program["missing_model"]
    scenario = runner.parse_scenario(tomllib.loads((runner.ROOT / "scenarios" / program["scenario"]).read_text()))
    validate_model_scenario(program, scenario)
    assert scenario.program is not None
    for changed in [
        replace(scenario, devices=()),
        replace(scenario, devices=(Device("other", Led(16)),)),
        replace(scenario, checks=()),
        replace(scenario, program=replace(scenario.program, output_contains=())),
    ]:
        with pytest.raises(MatrixError):
            validate_model_scenario(program, changed)
    no_scenario = dict(program, scenario="", missing_model="device")
    with pytest.raises(MatrixError):
        status(no_scenario, Evidence(scenario="PASS", target_stamped=True, clean=True))
