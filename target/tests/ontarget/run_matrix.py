"""Build and observe the 21 unchanged stock C programs on an already running QEMU guest."""

import argparse
import asyncio
import hashlib
import json
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import tomllib
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from twinbench.run_targets import QemuTarget, TargetError, stop_local
from twinbench_core.scenario import Program, parse_scenario

from .live_samples import SAMPLES, sample_provenance
from .matrix_build import (
    BuildInfrastructureError,
    check_extra_inputs,
    compiler_probe,
    prepare_build,
    source_failure,
    tool_failure,
)
from .matrix_interrupts import MatrixInterrupts, checkpoint, control, protected, run_async
from .matrix_registry import Evidence, MatrixError, exchange_matches, load_registry, status, validate_model_scenario
from .run_gpio_checks import ROOT, InfrastructureError, ProductFailure, transcript_command, vm_accelerator
from .run_i2c_sample_checks import redact
from .run_scenario_checks import ScenarioChecks, junit_results

REGISTRY = ROOT / "scenarios/compatibility.toml"


def with_infrastructure(evidence, reason):
    return replace(evidence, infrastructure="; ".join(filter(None, (evidence.infrastructure, reason))))


def command(argv, record, *, timeout=120):
    record("$ " + shlex.join(map(str, argv)))
    try:
        process = subprocess.Popen(
            argv,
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
    except OSError as error:
        raise InfrastructureError(f"COMMAND_UNAVAILABLE: {type(error).__name__}") from error
    try:
        stdout, _ = process.communicate(timeout=timeout)
    except (subprocess.TimeoutExpired, KeyboardInterrupt) as error:
        with protected():
            process.send_signal(signal.SIGINT)
            try:
                stdout, _ = process.communicate(timeout=20)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                stdout, _ = process.communicate(timeout=5)
            # The command may have exited before a redirected child. Its
            # session is owned by this invocation, even after the leader exits.
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                process.wait()
        record(stdout)
        if isinstance(error, KeyboardInterrupt):
            raise
        raise InfrastructureError("COMMAND_DEADLINE_EXCEEDED") from error
    record(stdout)
    return subprocess.CompletedProcess(argv, process.returncode, stdout, "")


def provenance(registry, record):
    sample_provenance([SAMPLES / p["source"] for p in registry["programs"]], [], record)
    check_extra_inputs(registry, record)
    pinned = re.search(r'^SAMPLES_SHA="([a-f0-9]{40})"', (ROOT / "scripts/fetch-qnx-deps.sh").read_text(), re.M)
    if pinned is None or registry["revision"] != pinned[1]:
        raise MatrixError("registry revision disagrees with fetch-qnx-deps.sh")


async def verify_clean(record, *, pids=()):
    target = QemuTarget(Program(None, "", (), False), ROOT / "tools/qnx-run.sh", record)
    current = control()
    pending = {f"{target.prefix}-verify.sh"}
    if current is not None:
        current.guest_attempted = True
        current.probes.update(pending)
        pending = set(current.probes)
    body = "rm -f run.sh " + shlex.join(sorted(pending)) + "\n"
    body += "bad=0\n"
    for pid in pids:
        if type(pid) is not int or pid <= 1:
            raise MatrixError("invalid owned PID")
        body += f"if kill -0 {pid} 2>/dev/null; then echo 'GUEST_MATRIX_PID_ALIVE {pid}'; bad=1; fi\n"
    body += (
        "for file in /dev/gpio /dev/i2c1 tb-run-*; do\n"
        '  if test -e "$file"; then echo "GUEST_MATRIX_RESOURCE_REMAINS $file"; bad=1; fi\ndone\n'
        'test "$bad" -eq 0 || exit 41\necho MATRIX_GUEST_CLEAN\n'
    )
    output = await target._operation("verify", body)
    if "MATRIX_GUEST_CLEAN" not in output.splitlines():
        raise TargetError("MATRIX_CLEANUP_UNCONFIRMED")
    if current is not None:
        current.probes.difference_update(pending)
    record(f"MATRIX_GUEST_CLEAN checked_pids={len(pids)}")


def build_program(program, record):
    ready = command(["tools/qnx-container.sh", "exec", "true"], record, timeout=30)
    if ready.returncode:
        raise BuildInfrastructureError("BUILD_CONTAINER_UNAVAILABLE")
    prepare_build(program, command, record)
    result = command(
        [
            "tools/qnx-container.sh",
            "exec",
            "make",
            "-C",
            str(SAMPLES / program["directory"]),
            "-B",
            program["make_target"],
        ],
        record,
    )
    if result.returncode:
        failure = tool_failure(result.stdout, result.returncode)
        if failure:
            raise BuildInfrastructureError(f"BUILD_TOOL_FAILED: {failure}")
        compiler_probe(command, record)
        diagnostic = source_failure(result.stdout)
        if not diagnostic:
            raise BuildInfrastructureError("BUILD_FAILURE_UNCLASSIFIED: no source compilation/link diagnostic")
        return Evidence(built=False, failure=f"Stock make failed: {diagnostic}"), ""
    binary = ROOT / SAMPLES / program["binary"]
    if not binary.is_file():
        raise MatrixError("stock make succeeded without the registered binary")
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    record(f"sha256 {SAMPLES / program['binary']} {digest}")
    return Evidence(), digest


class Matrix:
    def __init__(self, output, record):
        self.output, self.record = output, record

    def scenario(self, program):
        checks = ScenarioChecks(self.output, 0, self.record)
        directory, config, access = checks.control(program["name"], ["normal"])
        scenario_path = ROOT / "scenarios" / program["scenario"]
        scenario = parse_scenario(tomllib.loads(scenario_path.read_text()))
        validate_model_scenario(program, scenario)
        argv = [
            str(ROOT / ".venv/bin/twinbench"),
            "run",
            str(scenario_path),
            "--port",
            "0",
            "--timeout",
            "90",
            "--guest-command",
            str(access),
            "--junit",
            str(directory / "junit.xml"),
            "--html",
            str(directory / "report.html"),
        ]
        evidence = Evidence()
        try:
            result = command(argv, self.record, timeout=140)
            text = result.stdout
            (directory / "cli.log").write_text(redact(text, paths=(self.output,)))
            rows = junit_results(directory / "junit.xml")
            if len(rows) != 1 or rows[0].name != scenario.name:
                raise MatrixError("scenario report identity/count mismatch")
            verdict = rows[0].verdict
            report_errors = re.findall(r"^REPORT_WRITE_FAILED .+$", text, re.M)
            expected_code = 1 if verdict == "FAIL" else 2 if report_errors else {"PASS": 0, "INCONCLUSIVE": 2}[verdict]
            if result.returncode != expected_code:
                raise MatrixError("scenario exit code disagrees with its JUnit result")
            codes = re.findall(r"^PROGRAM_EXITED status=(\d+)$", text, re.M)
            stamped = re.findall(r"^t_ns=\d+ CHECK verdict=PASS name=", text, re.M)
            exit_code = int(codes[-1]) if codes else None
            bad_exit = exit_code is not None and exit_code not in program["exit_codes"]
            # An early client exit leaves scenario waits unfinished. Only that
            # absence can be explained by the exit; explicit stand errors remain INCONCLUSIVE.
            absence_only = bool(rows[0].reason) and all(
                re.match(r"(?:Step|Check) '.+' at target t_ns=\d+: |PROGRAM_EXITED status=\d+$", part)
                for part in rows[0].reason.split("; ")
            )
            program_failure = bad_exit and (verdict != "INCONCLUSIVE" or absence_only)
            # The scenario shell prepends stand issues to behavioral reasons,
            # including when a proven violation keeps the aggregate verdict FAIL.
            stand_issue = bool(rows[0].reason) and not re.match(
                r"(?:Step|Check) '.+' at target t_ns=(?:\d+|-): |PROGRAM_EXITED status=\d+$|Program output missing ",
                rows[0].reason,
            )
            output = "; ".join(re.findall(r"^PROGRAM_OUTPUT (.+)$", text, re.M))[-1000:]
            evidence = replace(
                evidence,
                scenario=verdict,
                target_stamped=len(stamped) == len(scenario.checks),
                exit_code=exit_code,
                infrastructure=rows[0].reason
                if stand_issue or (verdict == "INCONCLUSIVE" and not program_failure)
                else "",
                failure=(
                    f"Unexpected program exit {exit_code}; program output: {output}"
                    if program_failure
                    else rows[0].reason
                    if verdict == "FAIL"
                    else ""
                ),
            )
            for error in report_errors:
                evidence = with_infrastructure(evidence, error)
        finally:
            with protected():
                evidence = self.scenario_cleanup(config, access, evidence)
        return evidence

    def scenario_cleanup(self, config, access, evidence):
        state = json.loads(config.read_text())
        pids = [pid for run in state["runs"].values() for group in run["pids"].values() for pid in group.values()]
        try:
            run_async(verify_clean(self.record, pids=pids))
        except (TargetError, InfrastructureError) as error:
            evidence = with_infrastructure(evidence, f"GUEST_CLEANUP_UNCONFIRMED: {error}")
            # Recovery follows independent inspection; it never erases the failed inspection.
            for prefix, run in state["runs"].items():
                target = QemuTarget(Program(None, "", (), False), access, self.record)
                target.prefix, target.launches = prefix, run["labels"]
                run_async(target.close())
        else:
            evidence = replace(evidence, clean=True)
        return evidence

    async def observe(self, program):
        directory = self.output / program["name"]
        directory.mkdir()
        commands = directory / "commands.jsonl"
        commands.write_text('{"action":"i2c_mode","mode":"nak"}\n')
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        probe = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "target.tests.ontarget.link_probe",
            "--port",
            str(port),
            "--output",
            str(directory / "frames.jsonl"),
            "--commands",
            str(commands),
            cwd=ROOT,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        rows, changed = [], asyncio.Event()

        async def read():
            assert probe.stdout is not None
            while line := await probe.stdout.readline():
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    rows.append(dict(event="probe_error", detail=line.decode(errors="replace")))
                changed.set()
            changed.set()

        reader = asyncio.create_task(read())

        async def until(predicate, seconds):
            async with asyncio.timeout(seconds):
                while not predicate():
                    changed.clear()
                    if probe.returncode is not None:
                        raise TargetError("MATRIX_PROBE_EXITED")
                    await changed.wait()

        diagnostics = []

        def target_log(line):
            self.record(line)
            if line.startswith("PROGRAM_OUTPUT "):
                diagnostics.append(line.removeprefix("PROGRAM_OUTPUT "))

        target = QemuTarget(
            Program(None, str(SAMPLES / program["binary"]), (), program["bus"] == "I2C"),
            ROOT / "tools/qnx-run.sh",
            target_log,
        )
        evidence = Evidence()
        try:
            await until(lambda: any(r["event"] == "listening" for r in rows), 5)
            await target.start(port)
            await until(lambda: sum(r.get("direction") == "rx" for r in rows) >= 29, 10)
            start = len(rows)  # Exclude HELLO and the reset GPIO snapshot from program evidence.
            await target.program()
            deadline = asyncio.get_running_loop().time() + program["observe_seconds"]
            while True:
                await target.health(force=True)
                if target.program_status is not None or asyncio.get_running_loop().time() >= deadline:
                    break
                changed.clear()
                try:
                    async with asyncio.timeout(min(0.5, deadline - asyncio.get_running_loop().time())):
                        await changed.wait()
                except TimeoutError:
                    continue
            operations = rows[start:]
            if any(
                r["event"] in ("seq_gap", "disconnected", "socket_error", "probe_error", "protocol_error")
                for r in operations
            ):
                raise TargetError("MATRIX_LINK_EVIDENCE_INCOMPLETE")
            evidence = replace(
                evidence, exchange=exchange_matches(program, operations), observed=True, exit_code=target.program_status
            )
            self.record(
                f"MATRIX_EXCHANGE program={program['name']} matched={evidence.exchange} frames={len(operations)}"
            )
        except (TargetError, TimeoutError) as error:
            evidence = with_infrastructure(evidence, f"OBSERVATION_UNAVAILABLE: {type(error).__name__}: {error}")
        finally:
            with protected():
                evidence = await self.observation_cleanup(target, probe, reader, program, evidence)
        if not evidence.exchange and diagnostics and not evidence.infrastructure:
            evidence = replace(
                evidence, failure="Source exchange mismatch; program output: " + "; ".join(diagnostics)[-1000:]
            )
        return evidence

    async def observation_cleanup(self, target, probe, reader, program, evidence):
        try:
            pids = tuple(target.pids)
            await target.close()
            await verify_clean(self.record, pids=pids)
            evidence = replace(evidence, clean=True)
        except TargetError as error:
            evidence = with_infrastructure(evidence, f"GUEST_CLEANUP_UNCONFIRMED: {error}")
        finally:
            await stop_local(probe)
            await reader
            self.record(f"Recorded link exchange: {program['name']}/frames.jsonl")
        return evidence

    def run_one(self, program):
        run_async(verify_clean(self.record))
        build, digest = build_program(program, self.record)
        if not build.built:
            return replace(build, clean=True), digest
        try:
            run_async(verify_clean(self.record))
            evidence = self.scenario(program) if program["scenario"] else run_async(self.observe(program))
        except (InfrastructureError, TargetError, OSError) as error:
            evidence = Evidence(infrastructure=str(error))
        return evidence, digest


def render(report):
    def cell(value):
        return " ".join(str(value).split()).replace("|", "\\|")

    text = f"### Recorded compatibility matrix — {report['date']} — {report['configuration']}\n\n"
    text += "| Program | Bus | Status | Reason | Binary sha256 (12) |\n| --- | --- | --- | --- | --- |\n"
    for row in report["programs"]:
        text += "| " + " | ".join(cell(row[k]) for k in ("name", "bus", "status", "reason"))
        text += " | " + (row["sha256"][:12] or "unavailable") + " |\n"
    text += (
        "\n"
        + ", ".join(
            f"{s}: {sum(p['status'] == s for p in report['programs'])}"
            for s in ("PASS", "PARTIAL", "FAIL", "INCONCLUSIVE")
        )
        + ".\n\n"
    )
    for row in [*report["out_of_scope"], *report["excluded_languages"]]:
        text += f"- Outside scope: {row['name']} — {row['reason']}.\n"
    return text


def matrix_state(args):
    registry = tomllib.loads(REGISTRY.read_text())
    selected = [p for p in registry["programs"] if not args.only or p["name"] in args.only]
    if args.only and set(args.only) - {p["name"] for p in selected}:
        raise MatrixError("unknown --only program")
    report: dict[str, Any] = dict(
        date=datetime.now(UTC).isoformat(timespec="seconds"),
        configuration="QEMU (unavailable)",
        revision=registry["revision"],
        programs=[],
        out_of_scope=registry["out_of_scope"],
        excluded_languages=registry["excluded_languages"],
        interrupted=False,
    )
    current = control()
    if current is not None:
        current.report, current.selected = report, selected
    return registry, selected, report


def append_row(report, program, evidence, digest, record):
    verdict, reason = status(program, evidence)
    report["programs"].append(
        dict(
            name=program["name"],
            bus=program["bus"],
            status=verdict,
            reason=reason,
            sha256=digest,
            source=program["source"],
            evidence=asdict(evidence),
        )
    )
    record(f"MATRIX {program['name']} {program['bus']} {verdict}: {reason}; sha256={digest or 'unavailable'}")


def publish(args, report, record):
    # A signal during a write is deferred. Repeat with interrupted metadata and
    # remove our publication fragment before reporting the interrupted exit.
    while True:
        with protected():
            current = control()
            report["interrupted"] |= current is not None and current.requested
            (args.report_dir / "matrix.json").write_text(json.dumps(report, indent=2) + "\n")
            if report["interrupted"]:
                (args.report_dir / "matrix.md").unlink(missing_ok=True)
            else:
                fragment = render(report)
                (args.report_dir / "matrix.md").write_text(fragment)
                record(fragment)
        if current is not None and current.requested and not report["interrupted"]:
            continue
        break
    if report["interrupted"]:
        record("MATRIX_INTERRUPTED: interrupted; incomplete matrix is not a result")
        return 2
    checkpoint()
    return 2 if any(p["status"] == "INCONCLUSIVE" for p in report["programs"]) else 0


def interrupted_report(args, record, current):
    with protected():
        if current.report is None:
            matrix_state(args)
        report, selected = current.report, current.selected
        assert report is not None
        report["interrupted"] = True
        for program in selected[len(report["programs"]) :]:
            append_row(report, program, Evidence(infrastructure="interrupted"), "", record)
        if current.guest_attempted:
            try:
                run_async(verify_clean(record))
            except (InfrastructureError, TargetError, OSError) as error:
                report["cleanup_issue"] = f"interrupted; guest cleanup unconfirmed: {error}"
                record(report["cleanup_issue"])
        return publish(args, report, record)


def execute(args, record):
    registry, selected, report = matrix_state(args)
    record(transcript_command("target.tests.ontarget.run_matrix", sys.argv))
    infrastructure = ""
    current = control()
    try:
        try:
            provenance(registry, record)
            load_registry(REGISTRY, ROOT / SAMPLES)
            vm_status = (
                args.vm_status_file.read_text()
                if args.vm_status_file
                else command(["tools/qnx-vm.sh", "status"], record, timeout=10).stdout
            )
            report["configuration"] = f"QNX 8.0 aarch64le / QEMU accelerator={vm_accelerator(vm_status)}"
            current = control()
            if current is not None:
                current.guest_attempted = True
            run_async(verify_clean(record))
            compiler_probe(command, record)
            build = command(["tools/qnx-build.sh"], record)
            if build.returncode:
                raise InfrastructureError("STAND_BUILD_FAILED")
        except (InfrastructureError, TargetError, OSError) as error:
            infrastructure = str(error)
        checkpoint()
        run = Matrix(args.report_dir, record)
        for program in selected:
            checkpoint()
            evidence, digest = Evidence(infrastructure=infrastructure), ""
            if not infrastructure:
                try:
                    evidence, digest = run.run_one(program)
                    provenance(registry, record)
                except BuildInfrastructureError as error:
                    infrastructure = str(error)
                    evidence = with_infrastructure(evidence, infrastructure)
                except (InfrastructureError, TargetError, OSError) as error:
                    evidence = with_infrastructure(evidence, str(error))
                except MatrixError, ProductFailure:
                    raise
                except Exception as error:
                    evidence = with_infrastructure(evidence, f"MATRIX_RUNNER_ERROR: {type(error).__name__}: {error}")
            checkpoint()
            append_row(report, program, evidence, digest, record)
    finally:
        if not infrastructure and (current is None or current.guest_attempted):
            with protected():
                try:
                    run_async(verify_clean(record))
                except (TargetError, InfrastructureError, OSError) as error:
                    report["cleanup_issue"] = f"FINAL_CLEANUP_UNCONFIRMED: {error}"
                    record(report["cleanup_issue"])
                    if report["programs"] and not (current is not None and current.requested):
                        row = report["programs"][-1]
                        final = replace(
                            with_infrastructure(Evidence(**row["evidence"]), report["cleanup_issue"]), clean=False
                        )
                        verdict, reason = status(selected[len(report["programs"]) - 1], final)
                        row.update(status=verdict, reason=reason, evidence=asdict(final))
    checkpoint()
    return publish(args, report, record)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report-dir", type=Path, required=True)
    parser.add_argument("--vm-status-file", type=Path)
    parser.add_argument("--only", action="append", default=[])
    args = parser.parse_args(argv)
    args.report_dir.mkdir(parents=True, exist_ok=False)
    with (args.report_dir / "report.txt").open("w", buffering=1) as stream:

        def record(text):
            text = redact(str(text), paths=(args.report_dir, args.vm_status_file or args.report_dir))
            print(text, flush=True)
            stream.write(text.rstrip() + "\n")

        with MatrixInterrupts() as interrupts:
            try:
                return execute(args, record)
            except KeyboardInterrupt:
                return interrupted_report(args, record, interrupts)
            except (MatrixError, ProductFailure) as error:
                if interrupts.requested:
                    return interrupted_report(args, record, interrupts)
                record(f"MATRIX_CHECK_FAILED: {error}")
                return 1
            except Exception as error:
                if interrupts.requested:
                    return interrupted_report(args, record, interrupts)
                record(f"INCONCLUSIVE: MATRIX_RUNNER_ERROR: {type(error).__name__}: {error}")
                return 2


if __name__ == "__main__":
    sys.exit(main())
