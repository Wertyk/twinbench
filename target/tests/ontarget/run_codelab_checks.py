"""Record the codelab on an exclusive, already running QNX 8.0 / QEMU TCG guest.

uv run python -m target.tests.ontarget.run_codelab_checks --port 0
Exit 0 verifies the expected red/green pair; unexpected behavior exits 1,
and unavailable infrastructure exits 2. The VM is never started or stopped.
"""

import argparse
import re
import shlex
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import replace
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
from .run_story_checks import entry

ALARM = "NAK raises sensor alarm"
HEALTHY = "Healthy sensor keeps alarm LOW"
READING = "Host level measured"
CODELAB = Path("guide/codelab")


def codelab_case(client, mode):
    path = ROOT / CODELAB / f"{client}-{mode}.toml"
    return Case(
        path,
        tomllib.loads(path.read_text())["name"],
        "FAIL" if (client, mode) == ("naive", "nak") else "PASS",
        failed_check=ALARM,
    )


def validate_codelab(cases, text, record):
    for case, section in zip(cases, scenario_output(cases, text), strict=True):
        if case.mode == "unavailable" or case.sensor:
            continue
        entry(section, "CHECK", READING, "PASS")
        if case.path.stem.endswith("nak"):
            entry(section, "STEP", "Sensor NAK", "PASS")
            entry(section, "CHECK", ALARM, case.expected)
            if case.expected == "PASS":
                require("PROGRAM_OUTPUT LEVEL_SENSOR_ERROR\n" in section, "fixed client did not report sensor error")
            else:
                require(
                    "PROGRAM_OUTPUT error with devctl:" in section
                    and re.search(r'^t_ns=- CHECK verdict=PASS name="Program output 3" ', section, re.M),
                    "naive client must print a stale level after the library reports a rejected transfer",
                )
        else:
            entry(section, "CHECK", HEALTHY, "PASS")
        require("PROGRAM_OUTPUT LEVEL level_mm=1234\n" in section, "client did not print host-set level 1234")
        record(f"CODELAB_VERIFIED name={case.name!r} expected={case.expected}")


class CodelabChecks(ScenarioChecks):
    def build(self):
        self.remote("uname", "-a")
        self.remote("sh", "-c", "test ! -e /dev/gpio && test ! -e /dev/i2c1")
        for command in (
            ["tools/qnx-build.sh"],
            ["tools/qnx-container.sh", "exec", "make", "-B", "-C", str(CODELAB), "all"],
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
                raise InfrastructureError("required codelab build failed; see build diagnostics")
        sources = [CODELAB / name for name in ("level.py", "level-naive.c", "level-checked.c", "Makefile")]
        sources += [CODELAB / name for name in ("bench.toml", "twin.toml")]
        sources += [
            codelab_case(client, mode).path.relative_to(ROOT)
            for client in ("naive", "checked")
            for mode in ("healthy", "nak")
        ]
        sources += [Path("third_party/qnx/rpi-hw-samples/temp-humidity-sht3x/c/src/temp-humidity-sht3x.c")]
        binaries = [CODELAB / "build/aarch64le" / f"level-{client}" for client in ("naive", "checked")]
        binaries += [
            Path("target/build/qnx-aarch64le/qnx") / name
            for name in ("twinbenchd/twinbenchd", "i2c-twinbench/i2c-twinbench")
        ]
        binaries += [
            Path("third_party/qnx/rpi-hw-samples/temp-humidity-sht3x/c/build/aarch64le-debug/temp-humidity-sht3x")
        ]
        sample_provenance(sources, binaries, self.record)

    def run_cases(self, label, cases, *, interrupt=False):
        try:
            results = super().run_cases(label, cases, interrupt=interrupt)
        except ProductFailure as error:
            results = junit_results(self.output / label / "junit.xml")
            mismatches = [
                (case, result) for case, result in zip(cases, results, strict=True) if case.expected != result.verdict
            ]
            if (
                mismatches
                and str(error).startswith(f"{mismatches[0][0].name}: expected ")
                and all(result.verdict == "INCONCLUSIVE" for _, result in mismatches)
            ):
                raise InfrastructureError(f"codelab observation unavailable: {mismatches[0][1].reason}") from None
            raise
        validate_codelab(cases, (self.output / label / "cli.log").read_text(), self.record)
        return results

    def checks(self):
        self.build()
        official = ROOT / "scenarios/run-qemu-sht3x.toml"
        self.run_cases("step-2", [Case(official, tomllib.loads(official.read_text())["name"], "PASS", sensor=True)])
        for client in ("naive", "checked"):
            self.run_cases(f"healthy-{client}", [codelab_case(client, "healthy")])
        self.record("CALIBRATION verdict=PASS both clients read host-set 1234; no latency qualification")
        for client in ("naive", "checked"):
            self.run_cases(f"nak-{client}", [codelab_case(client, "nak")])
        unavailable = replace(codelab_case("checked", "healthy"), expected="INCONCLUSIVE", mode="unavailable")
        self.run_cases("unavailable", [unavailable])
        self.record("CODELAB official=PASS healthy=PASS naive_nak=FAIL checked_nak=PASS unavailable=INCONCLUSIVE")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--vm-status-file", type=Path)
    parser.add_argument("--report-dir", type=Path)
    args = parser.parse_args()
    output = args.report_dir or Path(tempfile.mkdtemp(prefix="twinbench-codelab-"))
    if args.report_dir:
        output.mkdir(parents=True, exist_ok=False)
    print(f"Live evidence directory: {output.name}", flush=True)
    with (output / "report.txt").open("w", buffering=1) as report:

        def record(text):
            write_record(report, text, paths=(output, args.vm_status_file or output))

        run = CodelabChecks(output, args.port, record)

        def checks():
            record(f"Recorded QNX codelab {datetime.now(UTC).isoformat(timespec='seconds')}")
            record(transcript_command("target.tests.ontarget.run_codelab_checks", sys.argv))
            status = (
                args.vm_status_file.read_text()
                if args.vm_status_file
                else subprocess.run(
                    [str(ROOT / "tools/qnx-vm.sh"), "status"], text=True, capture_output=True, timeout=10, check=True
                ).stdout
            )
            record(f"$ tools/qnx-vm.sh status\n{status.strip()}")
            if vm_accelerator(status) != "tcg":
                raise InfrastructureError("codelab recorded configuration requires QEMU TCG")
            record("Configuration: QNX 8.0 aarch64le / QEMU TCG; checks use target timestamps")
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
