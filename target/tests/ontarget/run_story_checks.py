"""Record the climate monitor story on a reserved QNX 8.0 / QEMU TCG guest.

uv run python -m target.tests.ontarget.run_story_checks --port 18808
The runner never starts or stops the VM. Expected red scenarios are evidence,
so a successfully verified red/green story exits 0; unexpected results exit 1.
"""

import argparse
import json
import re
import shlex
import subprocess
import sys
import tempfile
import tomllib
from datetime import UTC, datetime
from pathlib import Path

from .live_samples import sample_provenance
from .run_gpio_checks import (
    ROOT,
    InfrastructureError,
    ProductFailure,
    require,
    run_with_verdict,
    runner_error,
    transcript_command,
    vm_accelerator,
)
from .run_i2c_sample_checks import write_record
from .run_scenario_checks import Case, ScenarioChecks, junit_results, scenario_output

PERIOD = "Heartbeat max_gap stays within 1000 ms"
CALIBRATION_PERIOD = "Heartbeat calibration stays within 300 ms"
TIMEOUT = "Silence reaches target I2C deadline"
ALARM = "Sensor alarm is raised"
ALARM_BOUND = "Sensor alarm rises within 800 ms"
HEALTHY = "Healthy sensor keeps alarm LOW"
FAULT_STEP = "Sensor stops answering"
CALIBRATION_READ_LIMIT_NS = 100_000_000
MIN_SENSOR_WAIT_MARGIN_NS = 50_000_000
FILES = tuple(f"story-{client}-{mode}.toml" for mode in ("healthy", "silence") for client in ("naive", "timeout"))


def infrastructure_mismatch(cases, results, error):
    if len(cases) != len(results):
        return False
    mismatches = [
        (case, result) for case, result in zip(cases, results, strict=True) if case.expected != result.verdict
    ]
    return (
        bool(mismatches)
        and str(error).startswith(f"{mismatches[0][0].name}: expected ")
        and all(
            result.verdict == "INCONCLUSIVE"
            and any(code in result.reason for code in ("GUEST_", "TARGET_EXITED", "LINK_", "SEQ_GAP"))
            for _, result in mismatches
        )
    )


def entry(section, label, name, verdict):
    match = re.search(rf'^t_ns=(\d+) {label} verdict={verdict} name="{re.escape(name)}" reason=(.*)$', section, re.M)
    if match is None:
        raise ProductFailure(f"missing {label} {verdict} target-time evidence: {name}")
    return int(match[1])


def read_durations(section):
    durations = [
        int(value) for value in re.findall(r"^PROGRAM_OUTPUT CLIMATE_READ valid=1 duration_ns=(\d+)$", section, re.M)
    ]
    if not durations or min(durations) <= 0:
        raise InfrastructureError("healthy sensor reads have no valid duration evidence")
    return durations


def validate_story(cases, text, record, *, period=PERIOD):
    for case, section in zip(cases, scenario_output(cases, text), strict=True):
        if case.mode == "unavailable":
            continue
        scenario = tomllib.loads(case.path.read_text())
        values = {
            step["field"]: float(step["value"])
            for step in scenario["steps"]
            if step["kind"] == "set" and step["device"] == "climate"
        }
        readings = re.findall(
            r"^PROGRAM_OUTPUT CLIMATE temperature_c=([-+0-9.]+) humidity_pct=([-+0-9.]+)$", section, re.M
        )
        require(
            any(
                abs(float(t) - values["temperature_c"]) <= 0.01 and abs(float(h) - values["humidity_pct"]) <= 0.01
                for t, h in readings
            ),
            f"{case.name}: client stdout lacks the host-set temperature and humidity",
        )
        silent = "silence" in case.path.stem
        entry(section, "CHECK", period, "FAIL" if case.expected == "FAIL" else "PASS")
        if silent:
            fault = entry(section, "STEP", FAULT_STEP, "PASS")
            entry(section, "CHECK", TIMEOUT, "PASS")
            alarm = entry(section, "CHECK", ALARM, "PASS")
            if case.expected == "PASS":
                entry(section, "CHECK", ALARM_BOUND, "PASS")
                require(alarm - fault <= 800_000_000, "sensor alarm exceeded the fault response budget")
                record(f"ALARM_AFTER_FAULT_CONFIRMATION_NS {alarm - fault}")
            else:
                entry(section, "CHECK", ALARM_BOUND, "FAIL")
        else:
            entry(section, "CHECK", HEALTHY, "PASS")
            if period == PERIOD:
                durations = read_durations(section)
                record(
                    f"HEALTHY_READ name={json.dumps(case.name)} samples={len(durations)} "
                    f"min_ns={min(durations)} max_ns={max(durations)}"
                )
        if "climate-timeout" in scenario["program"]["binary"]:
            joins = re.findall(r"^PROGRAM_OUTPUT CLIMATE_STOPPED join_ns=(\d+)$", section, re.M)
            require(len(joins) == 1, "threaded client did not confirm joining its worker on shutdown")
            # The blocked read still runs to the 2 s target I2C deadline; allow scheduling margin above it.
            require(int(joins[0]) <= 2_500_000_000, "worker join exceeded the target I2C deadline plus margin")
            record(f"WORKER_JOIN_NS {joins[0]} limit_ns=2500000000")
        record(f"PASS: {case.name}; client stdout matches host set {values}")


class StoryChecks(ScenarioChecks):
    def __init__(self, output, port, record):
        super().__init__(output, port, record)
        self.calibrated = False

    def build(self):
        self.remote("uname", "-a")
        self.remote("sh", "-c", "test ! -e /dev/gpio && test ! -e /dev/i2c1")
        for command in (
            ["tools/qnx-build.sh"],
            ["tools/qnx-container.sh", "exec", "make", "-C", "guide/examples", "all"],
        ):
            result = subprocess.run(command, cwd=ROOT, text=True, capture_output=True, timeout=120)
            self.record(f"$ {shlex.join(command)}\n{result.stdout}{result.stderr}")
            if result.returncode:
                raise InfrastructureError("required story build failed")
            require("warning:" not in result.stdout + result.stderr, "story build emitted compiler warnings")
        sources = [
            Path("guide/examples") / name
            for name in ("climate.c", "climate.h", "climate-naive.c", "climate-timeout.c", "Makefile")
        ]
        libraries = [
            Path("third_party/qnx/rpi-hw-samples/common") / name / f"build/aarch64le-debug/lib{name}.a"
            for name in ("rpi_gpio", "rpi_i2c")
        ]
        binaries = [Path("guide/examples/build/aarch64le") / f"climate-{name}" for name in ("naive", "timeout")]
        binaries += [
            Path("target/build/qnx-aarch64le/qnx") / name
            for name in ("twinbenchd/twinbenchd", "i2c-twinbench/i2c-twinbench")
        ]
        sample_provenance(sources, libraries + binaries, self.record)

    def calibrate(self):
        cases = []
        for client in ("naive", "timeout"):
            path = ROOT / "scenarios" / f"story-{client}-calibration.toml"
            scenario = tomllib.loads(path.read_text())
            period = next(check for check in scenario["checks"] if check["name"] == CALIBRATION_PERIOD)
            require(period["max_gap_ms"] == 300, "calibration must exercise the 300 ms heartbeat limit")
            cases.append(Case(path, scenario["name"], "PASS", failed_check=CALIBRATION_PERIOD))
        self.record("CALIBRATION_STARTED clients=2 heartbeat_limit_ns=300000000 observe_ns=5500000000")
        try:
            super().run_cases("calibration", cases)
        except ProductFailure as error:
            raise InfrastructureError(f"CALIBRATION_FAILED: stand timing qualification failed: {error}") from error
        text = (self.output / "calibration" / "cli.log").read_text()
        validate_story(cases, text, self.record, period=CALIBRATION_PERIOD)
        wait = re.search(r"^#define SENSOR_WAIT_MS (\d+)L$", (ROOT / "guide/examples/climate.h").read_text(), re.M)
        if wait is None:
            raise InfrastructureError("cannot read the client's sensor wait budget")
        wait_ns = int(wait[1]) * 1_000_000
        if wait_ns - CALIBRATION_READ_LIMIT_NS < MIN_SENSOR_WAIT_MARGIN_NS:
            raise InfrastructureError("sensor wait budget lacks the required 50 ms calibration margin")
        self.record(
            f"CALIBRATION_READ_LIMIT sensor_wait_ns={wait_ns} max_read_ns={CALIBRATION_READ_LIMIT_NS} "
            f"min_margin_ns={MIN_SENSOR_WAIT_MARGIN_NS}"
        )
        for client, section in zip(("naive", "timeout"), scenario_output(cases, text), strict=True):
            durations = read_durations(section)
            self.record(
                f"CALIBRATION_READ client={client} samples={len(durations)} min_ns={min(durations)} "
                f"max_ns={max(durations)} sensor_wait_ns={wait_ns} margin_ns={wait_ns - max(durations)}"
            )
            if max(durations) > CALIBRATION_READ_LIMIT_NS:
                raise InfrastructureError("healthy sensor reads exceed the 100 ms calibration limit")
        self.calibrated = True
        self.record(
            "CALIBRATION verdict=PASS clients=2 heartbeat_limit_ns=300000000 "
            "story_limit_ns=1000000000 margin_ns=700000000"
        )

    def require_calibration(self):
        require(self.calibrated, "story calibration phase did not provide verified evidence")

    def run_cases(self, label, cases, *, interrupt=False):
        try:
            results = super().run_cases(label, cases, interrupt=interrupt)
        except ProductFailure as error:
            try:
                results = junit_results(self.output / label / "junit.xml")
            except InfrastructureError:
                raise error from None
            if infrastructure_mismatch(cases, results, error):
                raise InfrastructureError("guest/link unavailable during story observation") from None
            raise
        text = (self.output / label / "cli.log").read_text()
        validate_story(cases, text, self.record)
        return results

    def checks(self):
        self.build()
        self.calibrate()
        self.require_calibration()
        cases = []
        for file, expected in zip(FILES, ("PASS", "PASS", "FAIL", "PASS"), strict=True):
            path = ROOT / "scenarios" / file
            cases.append(Case(path, tomllib.loads(path.read_text())["name"], expected, failed_check=PERIOD))
        for index, case in enumerate(cases):
            for repetition in range(1, 4):
                self.run_cases(f"case-{index + 1}-{repetition}", [case])
        # One real CLI invocation writes the four red/green cases together.
        self.run_cases("combined", cases)
        unavailable = Case(cases[0].path, cases[0].name, "INCONCLUSIVE", mode="unavailable")
        self.run_cases("unavailable", [unavailable])
        self.require_calibration()
        self.record("STORY naive healthy=PASS silence=FAIL; timeout healthy=PASS silence=PASS; repetitions=3")
        self.record("STORY_REPORTS combined/junit.xml combined/report.html; unavailable=INCONCLUSIVE")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--vm-status-file", type=Path)
    parser.add_argument("--report-dir", type=Path)
    args = parser.parse_args()
    output = args.report_dir or Path(tempfile.mkdtemp(prefix="twinbench-story-live-"))
    if args.report_dir:
        try:
            output.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            raise InfrastructureError("report directory already exists; use a new directory") from None
    print(f"Live evidence directory: {output.name}", flush=True)
    with (output / "report.txt").open("w", buffering=1) as report:

        def record(text):
            write_record(report, text, paths=(output, args.vm_status_file or output))

        run = StoryChecks(output, args.port, record)

        def checks():
            record(f"Recorded QNX climate story {datetime.now(UTC).isoformat(timespec='seconds')}")
            record(transcript_command("target.tests.ontarget.run_story_checks", sys.argv))
            status = (
                args.vm_status_file.read_text()
                if args.vm_status_file
                else subprocess.run(
                    [str(ROOT / "tools/qnx-vm.sh"), "status"], text=True, capture_output=True, timeout=10, check=True
                ).stdout
            )
            record(f"$ tools/qnx-vm.sh status\n{status.strip()}")
            if vm_accelerator(status) != "tcg":
                raise InfrastructureError("story timing budgets are recorded only for QEMU TCG")
            record("Configuration: QNX 8.0 aarch64le, QEMU TCG; timing checks use target timestamps")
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
