"""Recorded stock HC-SR04 measurements on the running QNX guest (never boots it).

uv run python -m target.tests.ontarget.run_hcsr04_checks --report-dir /tmp/hcsr04
"""

import argparse
import hashlib
import json
import math
import os
import re
import shlex
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .live_samples import SAMPLES, SimLog, sample_provenance, start_sample
from .run_gpio_checks import (
    ROOT,
    InfrastructureError,
    ProductFailure,
    execute_remote,
    require,
    run_with_verdict,
    runner_error,
    rx,
    tap_count,
    transcript_command,
    vm_accelerator,
    wait_for_condition,
)

SAMPLE = SAMPLES / "hc-sr04_ultrasonic_sensor/c"
BINARY = SAMPLE / "build/aarch64le-debug/Ultrasonic"
DAEMON = Path("target/build/qnx-aarch64le/qnx/twinbenchd/twinbenchd")
SHELL_CONTROL = DAEMON.with_name("test_hcsr04_shell")
WAIT_CONTROL = DAEMON.with_name("test_hcsr04_wait")
DISTANCES = (20, 1000, 2500, 4000)
MEASUREMENTS = 30
# Target limits retained from the precise-fall measurements.
ECHO_TOLERANCE_US = 400.0
MEDIAN_FALL_LATENESS_US = 25.0
RISE_DELAY_US = 5000.0
# Twelve recorded 4x30 series, SHA f752aef3...b644fe93, plus the verifier's
# loaded-host scatter observation; fixtures/hcsr04-final-calibration.json.
# Limit = ceil(2 * worst * 10) / 10 mm: reserve >= 50% of the limit.
# PRODUCT median maxima: 14.85 / 21.65 / 22.80 mm -> 29.7 / 43.3 / 45.6.
# MEASUREMENT_CONDITIONS p05-p95 endpoint maxima: 105.8 / 80.7 / 101.1 mm
# -> 211.6 / 161.4 / 202.2. The 20 mm row is a resolution probe only.
SAMPLE_LIMITS_MM = {1000: (29.7, 211.6), 2500: (43.3, 161.4), 4000: (45.6, 202.2)}
# Rise median limit = worst + across-series range + one measured 1000 us tick,
# rounded outward to 1 us. No upper limit on an individual coarse rise.
# 20: 1674.496+47.496+1000; 1000: 1654+243+1000;
# 2500: 1699.496+309.992+1000; 4000: 1782+358+1000.
MEDIAN_RISE_LATENESS_US = {20: 2722.0, 1000: 2897.0, 2500: 3010.0, 4000: 3140.0}


def expected_echo_us(distance):
    return round(distance * 2_000_000 / 343) / 1000


def echo_pairs(rows):
    """Only target NOTICE t_ns is a clock; host arrival fields are irrelevant."""
    pairs = []
    rising = None
    trigger = None
    for row in rx(rows):
        fields = row["fields"]
        if row["type"] == "GPIO_OUT" and fields["pin"] == 13 and fields["select"] == 1 and fields["level"] == 0:
            trigger = row["t_ns"]
        if row["type"] != "NOTICE" or fields.get("kind") != 1 or fields.get("pin") != 25:
            continue
        require(fields["related_seq"] == 0, "echo NOTICE must be locally generated (related_seq=0)")
        if fields["level"] == 1:
            require(rising is None and trigger is not None, "echo rise without a unique trigger")
            rising = row["t_ns"]
        elif rising is not None:
            pairs.append(
                dict(trigger_ns=trigger, rise_ns=rising, fall_ns=row["t_ns"], echo_us=(row["t_ns"] - rising) / 1000)
            )
            rising = None
    return pairs


def summary(values):
    ordered = sorted(values)
    # Nearest rank percentiles: defined for any nonempty measured series.
    return [
        min(ordered),
        ordered[math.ceil(len(ordered) * 0.05) - 1],
        statistics.median(ordered),
        ordered[math.ceil(len(ordered) * 0.95) - 1],
        max(ordered),
    ]


def timing_table(series):
    lines = [
        "| Set distance (mm) | n | Expected echo (us) | "
        "Sample distance mm: min / p05 / median / p95 / max | "
        "Target echo us: min / p05 / median / p95 / max |",
        "|---:|---:|---:|---|---|",
    ]
    for distance, samples, pairs in series:
        stats = [" / ".join(f"{v:.2f}" for v in summary(values)) for values in (samples, [p["echo_us"] for p in pairs])]
        label = "20 (sample resolution limit)" if distance == 20 else str(distance)
        lines.append(f"| {label} | {len(samples)} | {expected_echo_us(distance):.3f} | {stats[0]} | {stats[1]} |")
    return "\n".join(lines) + "\n"


# PRODUCT signed reception bias: retain strict negative bounds to detect late
# rise receipt. Positive bound = ceil(2 * worst_positive * 10) / 10 mm.
# Maxima 14.062436 / 19.787000 / 21.790064 -> 28.2 / 39.6 / 43.6 mm.
# All recorded medians are positive; zero remains valid. No claim at 20 mm.
PULSE_MEDIAN_BOUNDS_MM = {1000: (-12.9, 28.2), 2500: (-1.7, 39.6), 4000: (-4.9, 43.6)}


class MeasurementConditionsError(InfrastructureError):
    """Pulse reception scatter exceeded the recorded measurement conditions."""


def validate_pulse_reception(distance, samples, pairs, record):
    """Compare the stock sample's receive interval with each target echo."""
    require(len(samples) >= MEASUREMENTS and len(pairs) == len(samples), "incomplete paired measurement series")
    bias = [sample - pair["echo_us"] * 0.1715 for sample, pair in zip(samples, pairs, strict=True)]
    stats = summary(bias)
    record(f"PRODUCT PULSE_RECEPTION_BIAS distance_mm={distance} error_mm_min_p05_median_p95_max={stats}")
    if distance == 20:
        record("RESOLUTION_LIMIT: 20 mm pulse reception recorded without a sample accuracy assertion")
        return
    low, high = PULSE_MEDIAN_BOUNDS_MM[distance]
    require(
        low <= stats[2] <= high,
        f"PRODUCT PULSE_RECEPTION_BIAS systematic sample/NOTICE shift at {distance} mm: "
        f"median={stats[2]:.3f} mm, bounds=[{low},{high}] mm",
    )
    record(f"PASS PRODUCT PULSE_RECEPTION_BIAS distance_mm={distance}")


def validate_series(distance, samples, pairs, record):
    """PRODUCT: target fronts and the stock sample's distance median."""
    require(len(samples) >= MEASUREMENTS and len(pairs) == len(samples), "incomplete paired measurement series")
    expected = expected_echo_us(distance)
    rise_delays, fall_delays = [], []
    for pair in pairs:
        # The rise may be coarse; the fall is relative to its actual timestamp.
        rise_late = (pair["rise_ns"] - pair["trigger_ns"]) / 1000 - RISE_DELAY_US
        fall_late = pair["echo_us"] - expected
        rise_delays.append(rise_late)
        fall_delays.append(fall_late)
        require(rise_late >= 0, f"PRODUCT early rising echo at {distance} mm: {rise_late} us")
        require(fall_late >= 0, f"PRODUCT early falling echo at {distance} mm: {fall_late} us")
    record(f"PRODUCT front latency us at {distance}mm: rise={summary(rise_delays)} fall={summary(fall_delays)}")
    rise_median = statistics.median(rise_delays)
    require(
        rise_median <= MEDIAN_RISE_LATENESS_US[distance],
        f"PRODUCT coarse rising-edge median delay exceeds measured bound at {distance} mm: "
        f"observed={rise_median:.3f} us limit={MEDIAN_RISE_LATENESS_US[distance]} us",
    )
    require(statistics.median(fall_delays) <= MEDIAN_FALL_LATENESS_US, "PRODUCT systematic falling-edge delay")
    require(
        all(abs(v - expected) <= ECHO_TOLERANCE_US for v in summary([p["echo_us"] for p in pairs])[1:4]),
        f"PRODUCT target echo central 90 percent out of tolerance at {distance} mm",
    )
    if distance == 20:
        record(f"RESOLUTION_LIMIT distance_mm=20 sample_mm_min_p05_median_p95_max={summary(samples)}")
        record("PASS PRODUCT: 20 mm target fronts checked; sample resolution recorded without an accuracy assertion")
        return
    median_limit, central_limit = SAMPLE_LIMITS_MM[distance]
    median_error = abs(statistics.median(samples) - distance)
    central_error = max(abs(sample - distance) for sample in summary(samples)[1:4])
    require(
        median_error <= median_limit,
        f"PRODUCT sample median out of tolerance at {distance} mm: "
        f"observed={median_error:.3f} mm limit={median_limit} mm",
    )
    record(
        f"PASS PRODUCT distance={distance}mm n={len(samples)} echo_central_90pct_tolerance_us={ECHO_TOLERANCE_US} "
        f"sample_central_error_mm={central_error} "
        f"sample_median_tolerance_mm={median_limit} "
        f"sample_outliers={sum(abs(v - distance) > central_limit for v in samples)} "
        f"echo_outliers={sum(abs(p['echo_us'] - expected) > ECHO_TOLERANCE_US for p in pairs)}"
    )


def validate_measurement_conditions(distance, samples, pairs, record):
    """MEASUREMENT_CONDITIONS: calibrated p05-p95 pulse reception scatter."""
    require(len(samples) >= MEASUREMENTS and len(pairs) == len(samples), "incomplete paired measurement series")
    if distance == 20:
        return
    central_limit = SAMPLE_LIMITS_MM[distance][1]
    central_error = max(abs(value - distance) for value in summary(samples)[1:4])
    record(
        f"MEASUREMENT_CONDITIONS distance_mm={distance} "
        f"sample_central_error_mm={central_error:.3f} calibrated_limit_mm={central_limit}"
    )
    if central_error > central_limit:
        raise MeasurementConditionsError(
            "MEASUREMENT_CONDITIONS: sample pulse reception scatter exceeded the calibrated range; "
            "under TCG it depends on host load; repeat on an idle host. "
            f"distance_mm={distance} p05-p95_error_mm={central_error:.3f} limit_mm={central_limit}"
        )
    record(f"PASS MEASUREMENT_CONDITIONS distance_mm={distance}")


def validate_measurements(series, record):
    """Evaluate every distance before selecting FAIL over measurement conditions."""
    failures = []
    for distance, samples, pairs in series:
        for check in (validate_series, validate_pulse_reception, validate_measurement_conditions):
            try:
                check(distance, samples, pairs, record)
            except (ProductFailure, MeasurementConditionsError) as error:
                failures.append(error)
    product = [error for error in failures if isinstance(error, ProductFailure)]
    if product:
        conditions = [error for error in failures if isinstance(error, MeasurementConditionsError)]
        raise ProductFailure("\n".join(str(error) for error in product + conditions))
    if failures:
        raise MeasurementConditionsError("\n".join(str(error) for error in failures))


def validate_reply_order(log, record):
    require("TB_TEST_WAKE_BEFORE_REPLY" not in log, "REPLY_BEFORE_WAKE: notification preceded trigger reply")
    if "TB_TEST_REPLY_ORDER_OK" not in log:
        raise InfrastructureError("REPLY_BEFORE_WAKE: reply-order control was not exercised")
    record("PASS REPLY_BEFORE_WAKE: native trigger replies precede timing and TX notifications")


def infrastructure_failure(context, detail):
    """Keep the originating reason on the first diagnostic line."""
    lines = [line.strip() for line in detail.splitlines() if line.strip()]
    reason = next(
        (line.removeprefix("INCONCLUSIVE:").strip() for line in lines if line.startswith("INCONCLUSIVE:")),
        lines[0] if lines else context,
    )
    return InfrastructureError(reason if reason == context else f"{reason}\n{context}")


def validate_wait_policy(code, output, record):
    if code not in (0, 1):
        raise infrastructure_failure(f"WAIT_POLICY: native control exited {code}", output)
    require(
        code == 0 and not any(line.startswith("not ok ") for line in output.splitlines()),
        "WAIT_POLICY: native wait controls failed",
    )
    try:
        count = tap_count(output)
    except ProductFailure as error:
        raise InfrastructureError("WAIT_POLICY: native control did not provide complete TAP evidence") from error
    if count != 5:
        raise InfrastructureError(f"WAIT_POLICY: native control provided {count} checks instead of 5")
    record("PASS WAIT_POLICY: rises block, falls spin outside the mutex, one CPU uses coarse waits")


def verify_source(record):
    """Compare bytes to the pinned Git object, even for an ignored working file."""
    path = SAMPLE / "src/Ultrasonic.c"
    relative = path.relative_to(SAMPLES)
    result = subprocess.run(
        ["git", "-C", str(ROOT / SAMPLES), "show", f"HEAD:{relative}"], capture_output=True, check=True, timeout=10
    )
    digest = hashlib.sha256(result.stdout).hexdigest()
    if hashlib.sha256((ROOT / path).read_bytes()).hexdigest() != digest:
        raise InfrastructureError("official HC-SR04 source sha256 differs from the pinned Git object")
    record(f"Pinned source sha256 {path} {digest}")


class Hcsr04Checks:
    def __init__(
        self,
        output,
        record,
        port=0,
        *,
        access=ROOT / "tools/qnx-run.sh",
        observe=None,
        daemon=DAEMON,
        control_only=False,
    ):
        self.output, self.record, self.port = output, record, port
        self.access = access
        self.daemon, self.control_only = daemon, control_only
        self.measurements = 2 if control_only else MEASUREMENTS
        self.distances = (20,) if control_only else DISTANCES
        self.observe = observe
        self.pids = []
        self.sim = None
        self.frames = None
        self.sink = None
        self.deployed = False
        self.owned = False
        self.wait_deployed = False

    def remote(self, *command, put=(), check=True):
        argv = [str(self.access)]
        for path in put:
            argv.extend(["--put", str(path)])
        argv.extend(["--", *command])
        result = execute_remote(argv, command, self.record, check=check, infrastructure=True)
        if result.returncode in (125, 126, 127):
            raise infrastructure_failure(
                f"guest command could not execute (exit {result.returncode})", result.stderr + result.stdout
            )
        return result

    def stop(self, pid):
        if self.remote("kill", "-0", str(pid), check=False).returncode == 0:
            self.remote("kill", "-TERM", str(pid))
        wait_for_condition(
            lambda: self.remote("kill", "-0", str(pid), check=False).returncode != 0,
            f"pid {pid} exit",
            lambda: self.remote("true"),
            infrastructure=True,
        )
        self.pids.remove(pid)

    def command(self, text):
        if self.sim is None or self.sim.stdin is None:
            raise InfrastructureError("sim input unavailable")
        self.record(f"sim> {text}")
        self.sim.stdin.write((text + "\n").encode())
        self.sim.stdin.flush()

    def start_program(self):
        return start_sample(self.remote, "sample", "Ultrasonic", self.pids, self.record, prefix="hcsr04")

    def health(self):
        self.remote("true")
        for pid in self.pids:
            if self.remote("kill", "-0", str(pid), check=False).returncode:
                raise InfrastructureError(f"owned guest process exited: pid={pid}")

    def wait_policy_control(self):
        self.wait_deployed = True
        self.remote("rm", "-f", "hcsr04-wait.pid")
        self.remote("chmod", "+x", WAIT_CONTROL.name, put=[ROOT / WAIT_CONTROL])
        try:
            result = self.remote("sh", "-c", "echo $$ >hcsr04-wait.pid; exec ./test_hcsr04_wait", check=False)
        finally:
            found = self.remote("cat", "hcsr04-wait.pid", check=False)
            if found.returncode == 0:
                pid = int(found.stdout.strip())
                self.pids.append(pid)
                self.stop(pid)
        validate_wait_policy(result.returncode, result.stdout + result.stderr, self.record)

    def checks(self):
        self.remote("uname", "-a")
        self.remote("pidin", "info")
        self.remote("sh", "-c", "test ! -e /dev/gpio && test ! -e /dev/i2c1")
        verify_source(self.record)
        for directory in (SAMPLES / "common/rpi_gpio", SAMPLE):
            clean = ["tools/qnx-container.sh", "exec", "make", "-C", str(directory), "clean"]
            result = subprocess.run(clean, cwd=ROOT, text=True, capture_output=True, timeout=120)
            self.record(f"$ {shlex.join(clean)}\n{result.stdout}{result.stderr}")
            if result.returncode:
                raise InfrastructureError("stock build cleanup failed")
            command = ["tools/qnx-container.sh", "exec", "make", "-C", str(directory), "all"]
            result = subprocess.run(command, cwd=ROOT, text=True, capture_output=True, timeout=120)
            self.record(f"$ {shlex.join(command)}\n{result.stdout}{result.stderr}")
            if result.returncode:
                raise InfrastructureError("stock HC-SR04 build failed")
        sample_provenance(
            [
                SAMPLES / "common/config.mk",
                SAMPLES / "common/rpi_gpio/rpi_gpio.c",
                SAMPLES / "common/rpi_gpio/build/aarch64le-debug/librpi_gpio.a",
                SAMPLE / "Makefile",
                SAMPLE / "src/Ultrasonic.c",
            ],
            [self.daemon, BINARY],
            self.record,
        )
        self.deployed = True
        self.remote("chmod", "+x", self.daemon.name, "Ultrasonic", put=[ROOT / self.daemon, ROOT / BINARY])
        for arguments in (
            ("--hcsr04",),
            ("--hcsr04", "28:25"),
            ("--hcsr04", "13:13"),
            ("--hcsr04", "13:25junk"),
            ("--hcsr04", "13:25", "--hcsr04", "25:1"),
        ):
            result = self.remote(f"./{self.daemon.name}", "10.0.2.2", "1", *arguments, check=False)
            require(
                result.returncode != 0 and "TB_ARGUMENT" in result.stderr + result.stdout,
                "invalid sensor binding accepted",
            )
        self.frames = SimLog(self.output / "sim.log")
        self.sink = self.frames.path.open("ab", buffering=0)
        command = ["uv", "run", "twinbench", "sim", "--bench", "scenarios/hcsr04.toml", "--port", str(self.port)]
        self.record(f"$ {shlex.join(command)}")
        self.sim = subprocess.Popen(
            command, cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        )
        self.frames.attach(self.sim, self.sink, self.health)
        rows = self.frames.wait(
            lambda rs: any("Listening on" in r["line"] for r in rs), "sim listener", infrastructure=True
        )
        port = re.search(r"127\.0\.0\.1:(\d+)", next(r["line"] for r in rows if "Listening on" in r["line"]))
        if port is None:
            raise InfrastructureError("cannot read sim port")
        started = time.monotonic()
        try:
            result = self.remote(
                "sh",
                "-c",
                f"./{self.daemon.name} 10.0.2.2 {port[1]} --hcsr04 13:25 "
                ">hcsr04-daemon.log 2>&1 < /dev/null & echo $! >hcsr04-daemon.pid; cat hcsr04-daemon.pid",
            )
        finally:
            found = self.remote("cat", "hcsr04-daemon.pid", check=False)
            if found.returncode == 0:
                self.pids.append(int(found.stdout.strip()))
                self.owned = True
        elapsed = time.monotonic() - started
        self.record(f"Daemon launch elapsed_s={elapsed:.6f} limit_s=5")
        if elapsed >= 5:
            raise InfrastructureError("daemon launch exceeded 5 seconds")
        self.frames.wait(lambda rs: any("BENCH_READY" in r["line"] for r in rs), "PHYS-ready bench")
        daemon_log = self.remote("cat", "hcsr04-daemon.log").stdout
        require(
            "TB_HCSR04_TIMING policy=SCHED_RR priority=30 sensors=1 service_priority=10" in daemon_log,
            "explicit timing schedule missing",
        )
        hello: dict[str, Any] = dict(rx(self.frames.rows(), "HELLO")[0])
        require(hello["fields"]["capabilities"] == 31, "HELLO must advertise PHYS")
        self.remote("pidin", "-p", str(self.pids[0]), "threads")
        selected = []
        child = None
        for distance in self.distances:
            before = len(self.frames.rows())
            self.command(f"set range distance_mm {distance}")
            rows = self.frames.wait(
                lambda rs, distance=distance, before=before: any(
                    r.get("event") == "display" and r.get("fields", {}).get("distance_mm") == str(distance)
                    for r in rs[before:]
                ),
                "distance update",
            )
            # Repeating the same configuration requests a TIME_SYNC after the
            # first PHYS. Its watermark certifies that first update's delivery.
            before_sync = len(rx(rows, "TIME_SYNC"))
            self.command(f"set range distance_mm {distance}")
            rows = self.frames.wait(lambda rs, count=before_sync: len(rx(rs, "TIME_SYNC")) > count, "target watermark")
            lower = rx(rows, "TIME_SYNC")[-1]["t_ns"]
            if child is None:
                child, _ = self.start_program()
            rows = self.frames.wait(
                lambda rs, lower=lower: (
                    len([p for p in echo_pairs(rs) if p["trigger_ns"] > lower]) >= self.measurements + 2
                ),
                f"{self.measurements} echoes at {distance} mm",
                seconds=30,
            )
            pairs = echo_pairs(rows)
            indices = [i for i, pair in enumerate(pairs) if pair["trigger_ns"] > lower][2 : self.measurements + 2]
            selected.append((distance, indices))
            self.record(f"SERIES distance_mm={distance} indices={indices}")
            if self.observe is not None:
                self.observe(self, distance, child)
        self.stop(child)
        before_sync = len(rx(self.frames.rows(), "TIME_SYNC"))
        self.command("set range distance_mm 4000")
        self.frames.wait(lambda rs: len(rx(rs, "TIME_SYNC")) > before_sync, "final target watermark")
        text = self.remote("cat", "hcsr04-sample.log").stdout
        samples = [float(value) * 10 for value in re.findall(r"^Distance: ([0-9.]+) cm$", text, re.M)]
        self.record(f"Stock sample Distance lines={len(samples)}; values are cm converted to mm")
        rows = self.frames.rows()
        pairs = echo_pairs(rows)
        require(
            len(samples) <= len(pairs) and len(pairs) - len(samples) <= 1,
            "sample lines cannot be paired with target echo fronts",
        )
        series = []
        for distance, indices in selected:
            require(indices[-1] < len(samples), "sample output missing selected measurements")
            values, measured = [samples[i] for i in indices], [pairs[i] for i in indices]
            for index, value, pair in zip(indices, values, measured, strict=True):
                prefix = "CONTROL_MEASUREMENT" if self.control_only else "MEASUREMENT"
                self.record(
                    f"{prefix} index={index} distance_mm={distance} sample_mm={value:.2f} "
                    f"{json.dumps(pair, sort_keys=True)}"
                )
            series.append((distance, values, measured))
        table = timing_table(series)
        (self.output / "timing-table.md").write_text(table)
        self.record(table)
        if self.control_only:
            validate_reply_order(self.remote("cat", "hcsr04-daemon.log").stdout, self.record)
            return
        validate_measurements(series, self.record)
        self.record("PASS: distance changed without restarting the stock sample or daemon")

    def cleanup(self, attempt):
        for pid in list(reversed(self.pids)):
            attempt(lambda pid=pid: self.stop(pid))
        if self.deployed:
            attempt(lambda: self.remote("cat", "hcsr04-daemon.log", check=False))
            attempt(lambda: self.remote("cat", "hcsr04-sample.log", check=False))
        if self.sim is not None:

            def close_sim(sim=self.sim):
                if sim.poll() is None:
                    sim.terminate()
                try:
                    remaining, _ = sim.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    sim.kill()
                    sim.communicate(timeout=5)
                    raise InfrastructureError("sim cleanup timed out") from None
                if self.sink is not None:
                    self.sink.write(remaining)

            attempt(close_sim)
            self.sim = None
        if self.frames is not None:
            attempt(lambda frames=self.frames: self.record("CLI observations:\n" + frames.path.read_text()))
            attempt(self.frames.close)
            self.frames = None
        if self.sink is not None:
            attempt(self.sink.close)
            self.sink = None
        if self.owned:
            attempt(lambda: self.remote("sh", "-c", "test ! -e /dev/gpio && test ! -e /dev/i2c1"))
        if self.wait_deployed:
            attempt(lambda: self.remote("rm", "-f", WAIT_CONTROL.name, "hcsr04-wait.pid"))
            self.wait_deployed = False
        if self.deployed:
            attempt(
                lambda: self.remote(
                    "rm",
                    "-f",
                    self.daemon.name,
                    "Ultrasonic",
                    "hcsr04-daemon.pid",
                    "hcsr04-daemon.log",
                    "hcsr04-sample.log",
                    "hcsr04-sample.pid",
                    "hcsr04-sample.status",
                    "hcsr04-sample-supervisor.pid",
                )
            )
        self.record(f"Cleanup: tracked guest PIDs remaining={self.pids}; both device nodes checked={self.owned}")
        self.deployed = False
        self.owned = False


def record_configuration(status, record):
    if vm_accelerator(status) != "tcg":
        raise InfrastructureError("this timing series requires TCG")
    record(
        "Declared VM invocation (VM must already be running): "
        "-machine virt-8.2 -accel tcg,thread=multi -cpu cortex-a57 -smp 2 -m 1024"
    )
    record("VM status confirms TCG; guest pidin info follows. Host process arguments are not inspected.")


def record_host_context(phase, record):
    """Advisory host context, independent of the acceptance verdict."""
    try:
        averages = "/".join(f"{value:.2f}" for value in os.getloadavg())
    except OSError:
        averages = "unavailable"
    record(f"HOST_CONTEXT phase={phase} loadavg_1_5_15={averages} cpu_count={os.cpu_count()}")


def check_scenarios(output, record):
    from .run_scenario_checks import junit_results

    good = ROOT / "scenarios/run-qemu-hcsr04.toml"
    fault = ROOT / "scenarios/run-qemu-hcsr04-stuck.toml"
    text = fault.read_text()
    start = text.index('[[steps]]\nname = "Echo wire stuck low"')
    end = text.index("[[steps]]", start + 10)
    control = output / "hcsr04-without-fault.toml"
    control.write_text((text[:start] + text[end:]).replace("QEMU HC-SR04 echo stuck low", "QEMU HC-SR04 fault removed"))
    junit = output / "scenarios.xml"
    command = ["uv", "run", "twinbench", "run", str(good), str(fault), str(control), "--junit", str(junit)]
    record(
        "$ uv run twinbench run scenarios/run-qemu-hcsr04.toml scenarios/run-qemu-hcsr04-stuck.toml "
        "REPORT_DIR/hcsr04-without-fault.toml --junit REPORT_DIR/scenarios.xml"
    )
    result = subprocess.run(command, cwd=ROOT, text=True, capture_output=True, timeout=120)
    record(result.stdout + result.stderr)
    try:
        results = junit_results(junit)
    except (InfrastructureError, ProductFailure) as error:
        if result.returncode not in (0, 1):
            raise infrastructure_failure(
                f"qemu scenario command exited {result.returncode}; {error}", result.stderr + result.stdout
            ) from error
        raise
    for scenario in results:
        if scenario.verdict == "INCONCLUSIVE":
            raise infrastructure_failure(f"qemu scenario '{scenario.name}' is INCONCLUSIVE", scenario.reason)
    if result.returncode not in (0, 1):
        raise infrastructure_failure(f"qemu scenario command exited {result.returncode}", result.stderr + result.stdout)
    require(
        [r.verdict for r in results] == ["PASS", "FAIL", "PASS"] and result.returncode == 1,
        "qemu scenarios must give PASS / expected FAIL / fault-removed PASS",
    )
    require("Far echo matches 2500 mm" in results[1].reason, "fault must fail the far-echo assertion")
    values = [float(v) * 10 for v in re.findall(r"^PROGRAM_OUTPUT Distance: ([0-9.]+) cm$", result.stdout, re.M)]
    for distance in (1000, 2500):
        central_limit = SAMPLE_LIMITS_MM[distance][1]
        require(any(abs(v - distance) <= central_limit for v in values), "scenario sample distance missing")
    record("PASS: qemu scenarios PASS / expected FAIL / fault-removed PASS; stock Distance output checked")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--vm-status-file", type=Path)
    parser.add_argument("--report-dir", type=Path)
    args = parser.parse_args()
    output = args.report_dir or Path(tempfile.mkdtemp(prefix="twinbench-hcsr04-"))
    output.mkdir(exist_ok=True)
    with (output / "report.txt").open("w", buffering=1) as report:

        def record(text):
            text = str(text).replace(str(ROOT), "<repo>").replace(str(Path.home()), "<home>")
            print(text, flush=True)
            report.write(text.rstrip() + "\n")

        run = Hcsr04Checks(output, record, args.port)
        control_dir = output / "shell-control"
        control_dir.mkdir(exist_ok=True)
        control = Hcsr04Checks(control_dir, record, daemon=SHELL_CONTROL, control_only=True)

        def cleanup(attempt):
            control.cleanup(attempt)
            run.cleanup(attempt)

        def checks():
            record(f"TwinBench HC-SR04 — live checks, recorded {datetime.now(UTC).isoformat(timespec='seconds')}")
            record(transcript_command("target.tests.ontarget.run_hcsr04_checks", sys.argv))
            status = (
                args.vm_status_file.read_text()
                if args.vm_status_file
                else subprocess.run(
                    ["tools/qnx-vm.sh", "status"], cwd=ROOT, text=True, capture_output=True, check=True, timeout=10
                ).stdout
            )
            record("$ tools/qnx-vm.sh status" + (" (captured output)" if args.vm_status_file else ""))
            record(status.strip())
            if vm_accelerator(status) != "tcg":
                raise InfrastructureError("this timing series requires TCG")
            version = subprocess.run(
                ["qemu-system-aarch64", "--version"], text=True, capture_output=True, check=True, timeout=10
            ).stdout.splitlines()[0]
            record(version)
            record_configuration(status, record)
            record("Timing thread SCHED_RR priority=30; services priority=10; CLOCK_MONOTONIC absolute deadlines")
            record(f"PRODUCT median / MEASUREMENT_CONDITIONS central limits mm={SAMPLE_LIMITS_MM}")
            record(f"PRODUCT PULSE_RECEPTION_BIAS signed median bounds mm={PULSE_MEDIAN_BOUNDS_MM}")
            record(f"Fixed calibration limits: rise_median_us={MEDIAN_RISE_LATENESS_US}; no individual upper bound")
            run.wait_policy_control()
            control.checks()
            control.cleanup(lambda action: action())
            conditions = None
            try:
                run.checks()
            except MeasurementConditionsError as error:
                # Finish the remaining product controls before choosing a verdict.
                conditions = error
            run.cleanup(lambda action: action())
            check_scenarios(output, record)
            run.remote("sh", "-c", "test ! -e /dev/gpio && test ! -e /dev/i2c1")
            record("PASS: independent final guest check: both device nodes absent")
            if conditions is not None:
                raise conditions

        record_host_context("start", record)
        try:
            return run_with_verdict(checks, cleanup, record)
        finally:
            record_host_context("end", record)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        print(f"INCONCLUSIVE: {runner_error(error)}", file=sys.stderr)
        sys.exit(2)
