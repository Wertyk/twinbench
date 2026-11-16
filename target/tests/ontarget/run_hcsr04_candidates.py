"""Collect a labelled HC-SR04 diagnostic series from the current daemon build."""

import argparse
import bisect
import json
import re
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from .live_samples import start_sample
from .run_gpio_checks import (
    ROOT,
    InfrastructureError,
    ProductFailure,
    run_with_verdict,
    runner_error,
    transcript_command,
)
from .run_hcsr04_checks import (
    DISTANCES,
    ECHO_TOLERANCE_US,
    MEASUREMENTS,
    RISE_DELAY_US,
    Hcsr04Checks,
    expected_echo_us,
    summary,
)


def observe(run, distance, child):
    if distance != 2500:
        return
    daemon = run.pids[0]
    # Bounded snapshots after selection: pidin does not perturb selected data.
    script = (
        f"for i in {' '.join(str(i) for i in range(100))}; do "
        f"pidin -p {child} -F '%a %b %p %J %l'; "
        f"pidin -p {daemon} -F '%a %b %p %J %l'; done"
    )
    run.remote("sh", "-c", script)
    run.remote("pidin", "-p", str(child), "rmasks")
    run.remote("pidin", "-p", str(daemon), "rmasks")


class DiagnosticChecks(Hcsr04Checks):
    sample_cpu: int | None = None
    diagnostic_owned = False

    def start_program(self):
        if self.sample_cpu is None:
            return super().start_program()
        self.remote("rm", "-f", "hcsr04-diagnostic.pid")
        self.diagnostic_owned = True
        with tempfile.TemporaryDirectory(prefix="hcsr04-diagnostic-") as directory:
            outer = Path(directory) / "hcsr04-diagnostic.sh"
            inner = Path(directory) / "hcsr04-diagnostic-child.sh"
            outer.write_text(f"#!/bin/sh\nexec /proc/boot/on -C {self.sample_cpu} sh ./hcsr04-diagnostic-child.sh\n")
            inner.write_text("echo $$ >hcsr04-diagnostic.pid\nexec ./Ultrasonic\n")
            self.remote("chmod", "+x", outer.name, put=[outer, inner])
        try:
            _, supervisor = start_sample(
                self.remote, "sample", "hcsr04-diagnostic.sh", self.pids, self.record, prefix="hcsr04"
            )
        finally:
            self.recover_diagnostic_pid()
        child = int(self.remote("cat", "hcsr04-diagnostic.pid").stdout.strip())
        self.record(f"DIAGNOSTIC_ONLY sample_cpu={self.sample_cpu} pid={child}; final program command unchanged")
        return child, supervisor

    def recover_diagnostic_pid(self):
        result = self.remote("cat", "hcsr04-diagnostic.pid", check=False)
        if result.returncode == 0:
            pid = int(result.stdout.strip())
            if pid not in self.pids:
                self.pids.append(pid)

    def cleanup(self, attempt):
        if self.diagnostic_owned:
            attempt(self.recover_diagnostic_pid)
        super().cleanup(attempt)
        if self.diagnostic_owned:
            attempt(
                lambda: self.remote(
                    "rm", "-f", "hcsr04-diagnostic.pid", "hcsr04-diagnostic.sh", "hcsr04-diagnostic-child.sh"
                )
            )


def analyse(output, *, rise_delay_us=RISE_DELAY_US, require_complete=False):
    text = (output / "report.txt").read_text()
    groups = {}
    for line in text.splitlines():
        if not line.startswith("MEASUREMENT "):
            continue
        prefix, raw = line.split(" {", 1)
        matched = re.search(r"distance_mm=(\d+) sample_mm=([0-9.]+)", prefix)
        if matched is None:
            raise InfrastructureError("malformed measurement record")
        distance, sample = int(matched[1]), float(matched[2])
        pair = json.loads("{" + raw)
        groups.setdefault(distance, []).append((sample, pair))
    if require_complete and (
        set(groups) != set(DISTANCES) or any(len(rows) != MEASUREMENTS for rows in groups.values())
    ):
        raise InfrastructureError("diagnostic analysis lacks complete recorded measurement series")
    lines = [
        "| Distance mm | Distance error mm: p05 / median / p95 | "
        "NOTICE width error us: p05 / median / p95 | Reception bias us: p05 / median / p95 |",
        "|---:|---|---|---|",
    ]
    data, late = {}, {}
    for distance, rows in groups.items():
        quantities = [
            [sample - distance for sample, _ in rows],
            [p["echo_us"] - expected_echo_us(distance) for _, p in rows],
            [sample / 0.1715 - p["echo_us"] for sample, p in rows],
        ]
        stats = [summary(v)[1:4] for v in quantities]
        data[distance] = stats
        rises = [(p["rise_ns"] - p["trigger_ns"]) / 1000 - rise_delay_us for _, p in rows]
        late[distance] = dict(
            rise_us=summary(rises),
            fall_us=summary(quantities[1]),
            fall_over_400us=sum(value > ECHO_TOLERANCE_US for value in quantities[1]),
            rise_over_400us=sum(value > ECHO_TOLERANCE_US for value in rises),
        )
        fields = [" / ".join(f"{value:.3f}" for value in values) for values in stats]
        lines.append(f"| {distance} | " + " | ".join(fields) + " |")
    traces = [
        (int(a), int(b), int(c))
        for a, b, c in re.findall(r"TB_TRIGGER_REPLY applied_ns=(\d+) before_reply_ns=(\d+) after_reply_ns=(\d+)", text)
    ]
    sim_path = output / "sim.log"
    sim_text = sim_path.read_text() if sim_path.exists() else ""
    triggers = sorted(
        {
            int(t)
            for t in re.findall(
                r"t_ns=(\d+) RX GPIO_OUT seq=\d+ GpioOut\(pin=13, (?:select=1, level=0|level=0, select=1), pull=0\)",
                sim_text,
            )
        }
    )
    full_delays = []
    for applied, before, _ in traces:
        position = bisect.bisect_right(triggers, applied)
        if position:
            full_delays.append((before - triggers[position - 1]) / 1000)
    result = dict(
        distances=data,
        target_lateness=late,
        trigger_reply_delay_us=summary([(b - a) / 1000 for a, b, _ in traces]) if traces else [],
        gpio_timestamp_to_reply_us=summary(full_delays) if full_delays else [],
        captured_reply_interval_us=summary([(c - b) / 1000 for _, b, c in traces]) if traces else [],
    )
    (output / "analysis.json").write_text(json.dumps(result, indent=2))
    (output / "candidate-table.md").write_text("\n".join(lines) + "\n")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report-dir", type=Path, required=True)
    parser.add_argument("--observe", action="store_true")
    parser.add_argument(
        "--rise-delay-us", type=int, default=int(RISE_DELAY_US), help="Turnaround of this measurement build"
    )
    parser.add_argument(
        "--sample-cpu", type=int, choices=(0, 1), help="Diagnostic only: launch stock sample with on -C"
    )
    args = parser.parse_args()
    args.report_dir.mkdir(exist_ok=True)
    with (args.report_dir / "report.txt").open("w", buffering=1) as report:

        def record(text):
            text = str(text).replace(str(ROOT), "<repo>").replace(str(Path.home()), "<home>")
            report.write(text + "\n")

        record(f"HC-SR04 diagnostic series, recorded {datetime.now(UTC).isoformat(timespec='seconds')}")
        record(transcript_command("target.tests.ontarget.run_hcsr04_candidates", sys.argv))
        run = DiagnosticChecks(args.report_dir, record, observe=observe if args.observe else None)
        run.sample_cpu = args.sample_cpu
        code = run_with_verdict(run.checks, run.cleanup, record)
        try:
            result = analyse(args.report_dir, rise_delay_us=args.rise_delay_us, require_complete=code == 0)
        except Exception as error:
            failure = runner_error(error)
            record(f"{'FAIL' if isinstance(failure, ProductFailure) else 'INCONCLUSIVE'}: {failure}")
            code, result = (1 if code == 1 or isinstance(failure, ProductFailure) else 2), {}
        verdict = {0: "PASS", 1: "FAIL", 2: "INCONCLUSIVE"}[code]
        record(f"{verdict}: diagnostic series completed")
    print(json.dumps(dict(code=code, **result)))
    return code


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        print(f"INCONCLUSIVE: {runner_error(error)}", file=sys.stderr)
        sys.exit(2)
