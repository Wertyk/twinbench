"""Execute cleanup scripts with bounded captures and a program-specific signal."""

import asyncio
import json
import sys
from pathlib import Path

import pytest

from twinbench.bench import Device
from twinbench.run_targets import QemuTarget
from twinbench.runtime import LinkServer
from twinbench_core.models import Led
from twinbench_core.scenario import ScenarioResult, evaluate_program_output
from twinbench_core.scenario_schema import Program
from twinbench_core.timeline import Verdict

from .test_run_qemu_shell import assert_nodes_absent
from .test_run_qemu_shell import shell_guest as shell_guest
from .test_scenario_run import bounded


@pytest.mark.parametrize("size,complete,verdict", [(12000, True, Verdict.PASS), (70000, False, Verdict.INCONCLUSIVE)])
def test_prefix_capture_preserves_initial_output_and_reports_truncation(shell_guest, size, complete, verdict):
    path = shell_guest.root / "program"
    path.write_text(f"""#!{sys.executable}
import signal, sys
from pathlib import Path

def stop(signum, frame):
    print("INT cleanup", flush=True)
    sys.exit(0)

signal.signal(signal.SIGINT, stop)
print("initial=17", flush=True)
print("x" * {size}, flush=True)
print("changed=222", flush=True)
signal.pause()
""")
    path.chmod(0o755)
    program = Program(None, "program", (), False, ("initial=17", "changed=222", "INT cleanup"), "INT")
    logs = []

    async def scenario():
        target = QemuTarget(program, shell_guest.access, logs.append)
        async with LinkServer((Device("led", Led(16)),), host="127.0.0.1", port=0) as server:
            try:
                await target.start(server.port)
                connection = await server.next_connection()
                await connection.wait_ready()
                await target.program()
                async with asyncio.timeout(3):
                    while (
                        not (shell_guest.guest / f"{target.prefix}-program.log").exists()
                        or "changed=222" not in (shell_guest.guest / f"{target.prefix}-program.log").read_text()
                    ):
                        await target.health(force=True)
            finally:
                await target.close()
        assert target.output_complete is complete
        result = ScenarioResult("program", Verdict.PASS, "model passed", 123, (), ())
        checked = evaluate_program_output(result, program, tuple(target.output), complete=target.output_complete)
        assert checked.verdict == verdict, checked
        assert len(target.output[1].text) <= 65536
        assert all("x" * 100 not in line for line in logs)

    bounded(scenario(), timeout=20)
    assert_nodes_absent(shell_guest)
    assert not list(shell_guest.guest.glob("tb-run-*"))
    state = json.loads(shell_guest.config.read_text())
    assert state["pids"]


def test_nested_official_sample_resolution_keeps_named_program(tmp_path, monkeypatch):
    import twinbench.run_targets as targets

    monkeypatch.setattr(targets, "ROOT", tmp_path)
    for path in [
        targets.QNX_BUILD / "twinbenchd/twinbenchd",
        targets.QNX_BUILD / "i2c-twinbench/i2c-twinbench",
        Path("third_party/qnx/rpi-hw-samples/pcf8591/pcf8591-ggboard/c/build/aarch64le-debug/pcf8591-ggboard"),
    ]:
        binary = tmp_path / path
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_text("stand-in")
        binary.chmod(0o755)
    target = QemuTarget(Program("pcf8591-ggboard", None, (), True), tmp_path / "unused", lambda _: None)
    target._resolve()
    assert (
        target._binaries["program"]
        .as_posix()
        .endswith("pcf8591/pcf8591-ggboard/c/build/aarch64le-debug/pcf8591-ggboard")
    )


def test_unfinished_qemu_steps_do_not_fail_on_missing_output(shell_guest):
    from twinbench.scenario_run import run_scenario
    from twinbench.signals import ShutdownSignals
    from twinbench_core.scenario import parse_scenario

    scenario = parse_scenario(
        {
            "name": "Unfinished output phase",
            "target": "qemu",
            "program": {"binary": "program", "i2c": False, "output_contains": ["changed=222"]},
            "devices": [{"name": "led", "kind": "led", "pin": 16}],
            "steps": [
                {
                    "name": "Never ready",
                    "kind": "wait",
                    "deadline_ms": 10,
                    "condition": {"kind": "gpio", "pin": 27, "level": "high"},
                }
            ],
            "checks": [
                {
                    "name": "Initial snapshot",
                    "kind": "eventually",
                    "condition": {"kind": "gpio", "pin": 27, "level": "low"},
                }
            ],
        }
    )
    result = bounded(
        run_scenario(
            scenario, port=0, timeout=5, access=shell_guest.access, signals=ShutdownSignals(), log=lambda _: None
        ),
        timeout=20,
    )
    assert result.verdict == Verdict.INCONCLUSIVE, result
    assert result.checks[-1].name == "Program output 1"
    assert result.checks[-1].result.verdict == Verdict.INCONCLUSIVE
    assert_nodes_absent(shell_guest)


@pytest.mark.parametrize(
    "data,expected_complete,expected_verdict",
    [
        ("x" * (65536 - len("\nvalue: 222")) + "\nvalue: 2220\n", False, Verdict.INCONCLUSIVE),
        ("x" * (65536 - len("\nvalue: 222\n")) + "\nvalue: 222\nextra\n", False, Verdict.PASS),
        ("value: 222", True, Verdict.FAIL),
        ("", True, Verdict.FAIL),
    ],
    ids=["cut-inside-number", "cut-at-line-boundary", "exit-without-newline", "empty-output"],
)
def test_exact_capture_preserves_line_termination(shell_guest, data, expected_complete, expected_verdict):
    path = shell_guest.root / "program"
    path.write_text(
        f"#!{sys.executable}\n"
        "import sys\nfrom pathlib import Path\n"
        f"sys.stdout.write({data!r})\nsys.stdout.flush()\n"
        "Path(__file__).with_suffix('.ready').write_text('ready')\n"
    )
    path.chmod(0o755)
    program = Program(None, "program", (), False, ("value: 222\n",))

    async def scenario():
        target = QemuTarget(program, shell_guest.access, lambda _: None)
        async with LinkServer((Device("led", Led(16)),), host="127.0.0.1", port=0) as server:
            try:
                await target.start(server.port)
                connection = await server.next_connection()
                await connection.wait_ready()
                await target.program()
                async with asyncio.timeout(3):
                    while not (shell_guest.guest / f"{target.prefix}-program.ready").exists():
                        await target.health(force=True)
            finally:
                await target.close()
        assert target.output_complete is expected_complete
        result = ScenarioResult("program", Verdict.PASS, "model passed", 123, (), ())
        checked = evaluate_program_output(result, program, tuple(target.output), complete=target.output_complete)
        assert checked.verdict == expected_verdict, checked
        return target.output

    captured = bounded(scenario(), timeout=20)
    assert "".join(line.text + ("\n" if line.terminated else "") for line in captured) == data[:65536]
    assert_nodes_absent(shell_guest)
