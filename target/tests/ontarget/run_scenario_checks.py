"""Recorded CLI scenario evidence on QNX 8.0 / QEMU TCG; never starts the VM.

uv run python -m target.tests.ontarget.run_scenario_checks --port 18776
"""

import argparse
import asyncio
import json
import re
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from xml.etree import ElementTree as ET

from twinbench.run_targets import QemuTarget
from twinbench_core.scenario import Program

from .live_samples import sample_provenance
from .run_gpio_checks import (
    ROOT,
    InfrastructureError,
    execute_remote,
    require,
    run_with_verdict,
    runner_error,
    transcript_command,
    vm_accelerator,
    wait_for_condition,
)
from .run_i2c_sample_checks import write_record

FILES = ("run-qemu-led-button.toml", "run-qemu-sht3x.toml", "run-qemu-stuck-led.toml", "run-qemu-nak-sht3x.toml")


@dataclass(slots=True, frozen=True)
class Case:
    path: Path
    name: str
    expected: str
    mode: str = "normal"
    sensor: bool = False
    failed_check: str = ""


@dataclass(slots=True, frozen=True)
class Result:
    name: str
    verdict: str
    reason: str


def junit_results(path):
    try:
        suite = ET.fromstring(path.read_text())
    except (OSError, ET.ParseError) as error:
        raise InfrastructureError("CLI did not provide readable JUnit evidence") from error
    results = []
    for case in suite.findall("testcase"):
        failures, errors, skips = case.findall("failure"), case.findall("error"), case.findall("skipped")
        require(not skips and len(failures) + len(errors) <= 1, "invalid JUnit scenario verdict")
        detail = failures or errors
        verdict = "FAIL" if failures else "INCONCLUSIVE" if errors else "PASS"
        if detail:
            require(detail[0].get("type") == verdict, "JUnit type must match scenario verdict")
        results.append(Result(case.get("name", ""), verdict, detail[0].get("message", "") if detail else ""))
    require(suite.get("tests") == str(len(results)), "JUnit testcase count mismatch")
    require(suite.get("failures") == str(sum(r.verdict == "FAIL" for r in results)), "JUnit failure count mismatch")
    require(suite.get("errors") == str(sum(r.verdict == "INCONCLUSIVE" for r in results)), "JUnit error count mismatch")
    return results


def validate_sensor_stdout(text, scenario, *, nak=False):
    values = {
        step["field"]: float(step["value"])
        for step in scenario["steps"]
        if step["kind"] == "set" and step["device"] == "climate"
    }
    readings = [
        (float(t), float(h))
        for t, h in re.findall(r"^PROGRAM_OUTPUT Temp: ([-+0-9.]+).*?Humidity: ([-+0-9.]+)%", text, re.MULTILINE)
    ]
    # The stock sample converts 16-bit raw values and prints two decimals:
    # quantization plus printf rounding is below 0.01 in both fields.
    require(
        any(abs(t - values["temperature_c"]) <= 0.01 and abs(h - values["humidity_pct"]) <= 0.01 for t, h in readings),
        "sample stdout does not contain the host-set temperature and humidity",
    )
    if nak:
        reading = next(
            match
            for match in re.finditer(r"^PROGRAM_OUTPUT Temp: ([-+0-9.]+).*?Humidity: ([-+0-9.]+)%", text, re.MULTILINE)
            if abs(float(match[1]) - values["temperature_c"]) <= 0.01
            and abs(float(match[2]) - values["humidity_pct"]) <= 0.01
        )
        require(
            re.search(
                r"^PROGRAM_OUTPUT SHT3X: Failed to (?:send measure command|get valid reading)",
                text[reading.end() :],
                re.M,
            ),
            "NAK sample error must follow the host-set reading in that program's output",
        )
    return values


def scenario_output(cases, text):
    # RUN_STARTED delimits output only; verdicts still come exclusively from JUnit.
    starts = list(re.finditer(r'^RUN_STARTED name=("(?:[^"\\]|\\.)*") target=qemu port=\d+$', text, re.M))
    require(len(starts) == len(cases), "CLI must delimit every scenario's program output")
    output = []
    for index, (case, start) in enumerate(zip(cases, starts, strict=True)):
        require(json.loads(start[1]) == case.name, "CLI output scenario identity/order mismatch")
        end = starts[index + 1].start() if index + 1 < len(starts) else len(text)
        output.append(text[start.end() : end])
    return output


def validate_run(cases, results, code, stdout):
    require(len(results) == len(cases), "CLI did not report every requested scenario")
    sections = scenario_output(cases, stdout) if any(case.sensor for case in cases) else [""] * len(cases)
    for case, result, section in zip(cases, results, sections, strict=True):
        require(result.name == case.name, "JUnit scenario identity/order mismatch")
        require(
            result.verdict == case.expected,
            f"{case.name}: expected {case.expected}, observed {result.verdict}: {result.reason}",
        )
        if result.verdict == "FAIL":
            require(
                case.failed_check
                and re.search(rf"Check '{re.escape(case.failed_check)}' at target t_ns=\d+:", result.reason),
                f"expected FAIL must name check {case.failed_check!r} and its target timestamp",
            )
        mechanism = {
            "unavailable": "GUEST_UNAVAILABLE",
            "daemon-death": "TARGET_EXITED: twinbenchd",
            "interrupt": "INTERRUPTED",
        }.get(case.mode)
        if mechanism is not None:
            require(mechanism in result.reason, f"{case.name}: infrastructure reason does not identify {mechanism}")
        if case.sensor:
            validate_sensor_stdout(section, tomllib.loads(case.path.read_text()), nak=case.expected == "FAIL")
    expected = (
        1 if any(c.expected == "FAIL" for c in cases) else 2 if any(c.expected == "INCONCLUSIVE" for c in cases) else 0
    )
    require(code == expected, f"CLI exit {code} disagrees with JUnit/expected exit {expected}")


class ScenarioChecks:
    def __init__(self, output, port, record):
        self.output, self.port, self.record = output, port, record
        self.controls = []
        self.deployed = False

    def remote(self, *command, check=True):
        return execute_remote(
            [str(ROOT / "tools/qnx-run.sh"), "--", *command], command, self.record, check=check, infrastructure=True
        )

    def build(self):
        self.remote("uname", "-a")
        self.remote("sh", "-c", "test ! -e /dev/gpio && test ! -e /dev/i2c1")
        for command in (
            ["tools/qnx-build.sh"],
            ["tools/qnx-container.sh", "exec", "make", "-C", "third_party/qnx/rpi-hw-samples/led-button/c", "all"],
            [
                "tools/qnx-container.sh",
                "exec",
                "make",
                "-C",
                "third_party/qnx/rpi-hw-samples/temp-humidity-sht3x/c",
                "all",
            ],
        ):
            result = subprocess.run(command, cwd=ROOT, text=True, capture_output=True, timeout=120)
            self.record(f"$ {shlex.join(command)}\n{result.stdout}{result.stderr}")
            if result.returncode:
                raise InfrastructureError("required stock build failed")
        paths = [
            Path("third_party/qnx/rpi-hw-samples") / f"{sample}/c/src/{sample}.c"
            for sample in ("led-button", "temp-humidity-sht3x")
        ]
        binaries = [
            Path("target/build/qnx-aarch64le/qnx") / name
            for name in ("twinbenchd/twinbenchd", "i2c-twinbench/i2c-twinbench")
        ]
        binaries += [
            Path("third_party/qnx/rpi-hw-samples") / f"{sample}/c/build/aarch64le-debug/{sample}"
            for sample in ("led-button", "temp-humidity-sht3x")
        ]
        sample_provenance(paths, binaries, self.record)

    def control(self, label, modes):
        directory = self.output / label
        directory.mkdir()
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            bad_port = probe.getsockname()[1]
        config = directory / "access.json"
        config.write_text(json.dumps(dict(modes=modes, runs={}, operations=[], bad_port=bad_port)))
        access = directory / "access"
        access.write_text(
            "#!/bin/sh\nexec uv run python -m target.tests.ontarget.scenario_access "
            '"$(dirname "$0")/access.json" "$@"\n'
        )
        access.chmod(0o700)
        self.controls.append(config)
        return directory, config, access

    def run_cases(self, label, cases, *, interrupt=False):
        directory, config, access = self.control(label, [case.mode for case in cases])
        junit, html = directory / "junit.xml", directory / "report.html"
        command = [
            str(ROOT / ".venv/bin/twinbench"),
            "run",
            *(str(case.path) for case in cases),
            "--port",
            str(self.port),
            "--timeout",
            "60",
            "--guest-command",
            str(access),
            "--junit",
            str(junit),
            "--html",
            str(html),
        ]
        self.record(f"$ {shlex.join(command)}")
        process = subprocess.Popen(
            command, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        )
        try:
            if interrupt:
                wait_for_condition(
                    lambda: (directory / "launch-inflight").is_file() or process.poll() is not None,
                    "ongoing real guest launch operation",
                    lambda: None,
                    seconds=30,
                    infrastructure=True,
                )
                if process.poll() is not None:
                    raise InfrastructureError("CLI exited before the controlled SIGINT")
                pending = json.loads(config.read_text())
                require(pending["operations"][-1]["returncode"] is None, "SIGINT must interrupt pending guest access")
                self.record(
                    f"SIGINT: console pid={process.pid}, launch access pid={pending['inflight_access_pid']} pending"
                )
                process.send_signal(signal.SIGINT)
            try:
                output, _ = process.communicate(timeout=180 * len(cases))
            except subprocess.TimeoutExpired:
                raise InfrastructureError("scenario CLI did not terminate within its evidence deadline") from None
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGINT)
                try:
                    process.communicate(timeout=20)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate(timeout=5)
        text = output.decode("utf-8", errors="replace")
        (directory / "cli.log").write_text(text)
        self.record(text.rstrip())
        self.record(f"CLI_EXIT_CODE label={label} code={process.returncode}")
        state = json.loads(config.read_text())
        self.deployed |= any(run["mode"] != "unavailable" and run["labels"] for run in state["runs"].values())
        if any(case.mode != "unavailable" for case in cases):
            self.verify_product_cleanup(state, label)
        for op in state["operations"]:
            if op["mode"] == "normal" and op["returncode"] in (None, 24, 255):
                raise InfrastructureError("unplanned guest/SSH/service failure during scenario evidence")
        results = junit_results(junit)
        validate_run(cases, results, process.returncode, text)
        for case in cases:
            runs = [run for run in state["runs"].values() if run["mode"] == case.mode]
            if case.mode == "daemon-death":
                require(any(run["killed"] for run in runs), "daemon-death control did not stop its owned daemon PID")
            if case.mode == "unavailable":
                require(
                    any(op["mode"] == "unavailable" and op["returncode"] == 255 for op in state["operations"]),
                    "unavailable-guest control did not exercise the wrong SSH port",
                )
            if case.mode == "interrupt":
                require(any(run["interrupted"] for run in runs), "SIGINT control did not interrupt launch")
        require(
            html.is_file() and "Configuration: QEMU accelerator=tcg" in html.read_text(),
            "CLI HTML report must identify the QEMU TCG configuration",
        )
        sections = scenario_output(cases, text) if any(case.sensor for case in cases) else [""] * len(cases)
        for case, result, section in zip(cases, results, sections, strict=True):
            self.record(f"EXPECTED {case.expected}: JUnit {result.name}; reason={result.reason or 'complete scenario'}")
            if case.sensor:
                values = validate_sensor_stdout(
                    section, tomllib.loads(case.path.read_text()), nak=case.expected == "FAIL"
                )
                self.record(f"PASS: sample stdout matches host set {values}")
        self.record(junit.read_text())
        return results

    def verify_product_cleanup(self, state, label):
        pids = sorted(
            {pid for run in state["runs"].values() for group in run["pids"].values() for pid in group.values()}
        )
        body = "bad=0; for pid in " + (" ".join(map(str, pids)) or "0") + "; do "
        body += (
            'if test "$pid" != 0 && kill -0 "$pid" 2>/dev/null; then echo "PRODUCT_PID_ALIVE $pid"; bad=1; fi; done; '
        )
        body += (
            "for file in /dev/gpio /dev/i2c1 tb-run-*; do "
            'if test -e "$file"; then echo "PRODUCT_RESOURCE_REMAINS $file"; bad=1; fi; done; '
            'test "$bad" -eq 0 || exit 41; echo PRODUCT_CLEANUP_CONFIRMED'
        )
        result = self.remote("sh", "-c", body, check=False)
        if result.returncode not in (0, 41):
            raise InfrastructureError("could not inspect guest after CLI exit")
        require(
            result.returncode == 0 and "PRODUCT_CLEANUP_CONFIRMED" in result.stdout,
            f"{label}: product did not clean its guest processes, nodes or tb-run files before recovery",
        )
        self.record(f"PASS: product cleanup before runner recovery label={label} checked_pids={len(pids)}")

    def checks(self):
        self.build()
        cases = [
            Case(
                ROOT / "scenarios" / file,
                tomllib.loads((ROOT / "scenarios" / file).read_text())["name"],
                verdict,
                sensor=index in (1, 3),
                failed_check=(
                    "LED follows INPUT_APPLIED" if index == 2 else "Program continues successful sensor reads"
                )
                if index in (2, 3)
                else "",
            )
            for index, (file, verdict) in enumerate(zip(FILES, ("PASS", "PASS", "FAIL", "FAIL"), strict=True))
        ]
        extras = []
        source = cases[0].path.read_text()
        for label, mode in (("Unavailable guest", "unavailable"), ("Stopped daemon", "daemon-death")):
            path = self.output / f"{mode}.toml"
            path.write_text(source.replace(f'name = "{cases[0].name}"', f'name = "QEMU {label}"', 1))
            extras.append(Case(path, f"QEMU {label}", "INCONCLUSIVE", mode))
        for index, case in enumerate(cases):
            for repetition in range(1, 4):
                self.run_cases(f"scenario-{index + 1}-{repetition}", [case])
        for index, case in enumerate(extras):
            self.run_cases(f"infrastructure-{index + 1}", [case])
        self.run_cases("combined", [*cases, *extras])
        self.run_cases(
            "interrupted-launch", [replace(cases[0], expected="INCONCLUSIVE", mode="interrupt")], interrupt=True
        )

    def cleanup(self, attempt):
        for config in self.controls:

            def recover(config=config):
                state = json.loads(config.read_text())
                for prefix, run in state["runs"].items():
                    if run["mode"] == "unavailable" or not run["labels"]:
                        continue
                    self.deployed = True
                    target = QemuTarget(Program(None, "", (), False), config.parent / "access", self.record)
                    target.prefix, target.launches = prefix, run["labels"]
                    asyncio.run(target.close())

            attempt(recover)

        def verify():
            if not self.deployed:
                self.record("Cleanup: no confirmed guest ownership acquired")
                return
            pids = sorted(
                {
                    pid
                    for config in self.controls
                    for run in json.loads(config.read_text())["runs"].values()
                    for group in run["pids"].values()
                    for pid in group.values()
                }
            )
            body = "test ! -e /dev/gpio && test ! -e /dev/i2c1 || exit 1\n"
            body += (
                "for pid in "
                + " ".join(map(str, pids))
                + '; do if kill -0 "$pid" 2>/dev/null; then echo "OWNED_PID_ALIVE $pid"; exit 1; fi; done\n'
            )
            body += 'for file in tb-run-*; do test ! -e "$file" || exit 1; done\n'
            body += "rm -f run.sh; echo OWNED_PIDS_EXITED_DEVICE_NODES_ABSENT"
            self.remote("sh", "-c", body.replace("\n", "; "))
            self.record("Cleanup PASS: all recorded owned PIDs exited; /dev/gpio and /dev/i2c1 absent")

        attempt(verify)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--vm-status-file", type=Path)
    parser.add_argument("--report-dir", type=Path)
    args = parser.parse_args()
    if args.report_dir is None:
        output = Path(tempfile.mkdtemp(prefix="twinbench-scenarios-live-"))
        print(f"Live evidence directory: {output.name}", flush=True)
    else:
        output = args.report_dir
        try:
            output.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            raise InfrastructureError("report directory already exists; use a new directory") from None
    with (output / "report.txt").open("w", buffering=1) as report:

        def record(text):
            write_record(report, text, paths=(output, args.vm_status_file or output))

        run = ScenarioChecks(output, args.port, record)

        def checks():
            record(f"Recorded QNX scenario checks {datetime.now(UTC).isoformat(timespec='seconds')}")
            record(transcript_command("target.tests.ontarget.run_scenario_checks", sys.argv))
            status = (
                args.vm_status_file.read_text()
                if args.vm_status_file
                else subprocess.run(
                    [str(ROOT / "tools/qnx-vm.sh"), "status"], text=True, capture_output=True, timeout=10, check=True
                ).stdout
            )
            record(f"$ tools/qnx-vm.sh status\n{status.strip()}")
            if vm_accelerator(status) != "tcg":
                raise InfrastructureError("these scenario timing budgets are recorded only for QEMU TCG")
            record("Configuration: QNX 8.0 aarch64le, QEMU TCG; all timing checks use target timestamps")
            run.checks()

        return run_with_verdict(checks, run.cleanup, record)


def entrypoint():
    try:
        return main()
    except Exception as error:
        print(f"INCONCLUSIVE: {runner_error(error)}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(entrypoint())
