"""Live FAULT checks on QNX 8.0 / QEMU TCG; the guest must already be running.

uv run python -m target.tests.ontarget.run_fault_checks --port 18776
"""

import argparse
import hashlib
import json
import re
import shlex
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

from .live_samples import start_sample
from .run_gpio_checks import (
    ROOT,
    InfrastructureError,
    LiveLog,
    ProductFailure,
    RunResources,
    execute_remote,
    notices,
    require,
    run_with_verdict,
    runner_error,
    rx,
    tap_count,
    transcript_command,
    vm_accelerator,
    wait_for_condition,
)
from .run_i2c_sample_checks import write_record

# LINK.md: GPIO=1, PWM=2, I2C=4, FAULT=16 (PHYS is not implemented).
FAULT_CAPABILITY = 16
TARGET_CAPABILITIES = 31
FAULT_REPLY_BOUND_NS = 1_500_000_000


def validate_nak(before, during, after):
    expected = {"bus": 1, "address": 0x44, "stop": 1, "data": "", "read_len": 1}
    for rows in (before, after):
        requests = rx(rows, "I2C_XFER_REQ")
        require(
            len(requests) == 1 and requests[0]["fields"] == expected, "baseline/CLEAR must send one real I2C request"
        )
    require(not rx(during, "I2C_XFER_REQ"), "I2C NAK FAULT leaked an I2C_XFER_REQ to the host")
    require(
        not any(row["fields"]["kind"] == 2 for row in rx(during, "NOTICE")),
        "local NAK emits no I2C_TIMEOUT NOTICE; excludes core deadline timeout (local ID is not wire seq)",
    )


def validate_writes(rows):
    writes = [row for row in rx(rows, "GPIO_OUT") if row["fields"]["pin"] == 16]
    require(
        len(writes) == 3 and all(row["fields"]["level"] == 1 for row in writes),
        "each of three WRITEs under STUCK_HIGH must report effective HIGH, including repeated latch values",
    )


def validate_timing(text):
    match = re.search(
        r"# I2C start_ns=(\d+) end_ns=(\d+) elapsed_ns=(\d+) bound_ns=(\d+) core_deadline_ns=(\d+) status=(\d+)",
        text,
    )
    if match is None:
        raise ProductFailure("client did not record target-monotonic I2C timing")
    start, end, elapsed, bound, deadline, status = map(int, match.groups())
    require(
        status != 0 and end >= start and end - start == elapsed < bound < deadline,
        "I2C fault reply did not precede the declared target deadline bound",
    )
    return start, end


def validate_disconnect_delivery(request_ns, lower):
    if lower - request_ns >= FAULT_REPLY_BOUND_NS:
        raise InfrastructureError("test bed delivered DISCONNECT outside the 1.5-second target-time budget")


def validate_disconnect_timing(text, request_ns, lower, upper, record):
    validate_disconnect_delivery(request_ns, lower)
    start, end = validate_timing(text)
    require(start <= request_ns <= lower <= end, "DISCONNECT did not interrupt an already pending client")
    require(end - lower < FAULT_REPLY_BOUND_NS, "DISCONNECT reaction upper bound exceeds 1.5 seconds")
    record(
        f"DISCONNECT client_blocking_ns={end - start} reaction_upper_ns={end - lower} lower_ns={lower} upper_ns={upper}"
    )


def validate_disconnect_reason(rows, daemon_log):
    if any(row["event"] == "disconnected" for row in rows):
        if re.search(
            r"^TB_LINK_RECEIVE status=7 type=9 seq=\d+ INCONCLUSIVE session closed$", daemon_log, re.MULTILINE
        ):
            raise ProductFailure("daemon rejected advertised FAULT capability: TB_LINK_RECEIVE status=7 type=9")
        raise InfrastructureError("FAULT test lost the daemon link")


def validate_disconnect_frames(rows, lower_seq, end_ns, record):
    sent = [row for row in rows if row["event"] == "frame" and row["direction"] == "tx"]
    indices = [index for index, row in enumerate(sent) if row["type"] == "TIME_SYNC" and row["seq"] == lower_seq]
    require(len(indices) == 1, "DISCONNECT lower TIME_SYNC must appear once in TX evidence")
    tail = sent[indices[0] :]
    record(f"DISCONNECT_TX_AT_CLIENT_EXIT end_ns={end_ns} frames={json.dumps(tail)}")
    require(
        len(tail) >= 2
        and tail[1]["type"] == "FAULT"
        and tail[1]["fields"] == {"scope": 2, "resource": 1, "address": 0x44, "kind": 3},
        "DISCONNECT lower TIME_SYNC and FAULT must be adjacent host frames",
    )
    require(len(tail) == 2, "DISCONNECT must have no host frame between FAULT and client exit")
    record("PASS: DISCONNECT TX lower TIME_SYNC then FAULT; no host frame before confirmed client exit")


class FaultRun:
    def __init__(self, output, port, record, *, access=None):
        self.output, self.port, self.record = output, port, record
        self.access = access or ROOT / "tools/qnx-run.sh"
        self.resources = RunResources()
        self.pids = []
        self.services = {}
        self.files = {"run.sh"}
        self.sync_seq = 60000
        self.commands = output / "commands.jsonl"
        self.frames = LiveLog(output / "frames.jsonl")
        self.resources.frames = self.frames

    def remote(self, *command, put=(), check=True):
        argv = [str(self.access)]
        for path in put:
            argv.extend(["--put", str(path)])
        argv.extend(["--", *command])
        return execute_remote(argv, command, self.record, check=check, infrastructure=True)

    def health(self):
        probe = self.resources.probe
        if probe is None or probe.poll() is not None:
            raise InfrastructureError("FAULT test peer exited unexpectedly")
        self.remote("true")
        for name, pid in self.services.items():
            if self.remote("kill", "-0", str(pid), check=False).returncode != 0:
                raise InfrastructureError(f"{name} exited unexpectedly")
        if any(row["event"] == "disconnected" for row in self.frames.rows()):
            validate_disconnect_reason(self.frames.rows(), self.remote("cat", "fault-daemon.log").stdout)

    def send(self, **fields):
        self.send_batch(fields)

    def send_batch(self, *commands):
        with self.commands.open("a") as file:
            file.write("".join(json.dumps(fields) + "\n" for fields in commands))

    def sync_request(self):
        self.sync_seq += 1
        return dict(type="TIME_SYNC", mode=0, host_ns=time.monotonic_ns(), seq=self.sync_seq)

    def wait_sync(self, seq):
        rows = self.frames.wait(lambda rows: any(row["seq"] == seq for row in rx(rows, "TIME_SYNC")), "LINK barrier")
        return next(row["t_ns"] for row in rx(rows, "TIME_SYNC") if row["seq"] == seq)

    def sync(self):
        request = self.sync_request()
        self.send(**request)
        return self.wait_sync(request["seq"])

    def fault(self, scope, resource, kind, address=0, *, after_send=None):
        request = self.sync_request()
        # One append queues both frames before the peer can send either one.
        # A delayed test-bed dispatch moves the lower target timestamp too.
        self.send_batch(request, dict(type="FAULT", scope=scope, resource=resource, address=address, kind=kind))
        lower = self.wait_sync(request["seq"])
        if after_send is not None:
            after_send(lower)
        upper = self.sync()
        self.record(
            f"FAULT scope={scope} resource={resource} address={address} kind={kind} lower_ns={lower} upper_ns={upper}"
        )
        return lower, upper

    def disconnect_pending(self, begin):
        rows = self.frames.wait(
            lambda rows: bool(rx(rows[begin:], "I2C_XFER_REQ")), "pending request before DISCONNECT"
        )
        request = rx(rows[begin:], "I2C_XFER_REQ")[0]
        completed = []

        def client_exited(lower):
            validate_disconnect_delivery(request["t_ns"], lower)
            text = self.completed("i2c-disconnect", timed=True, check_health=False)
            _, end = validate_timing(text)
            validate_disconnect_frames(self.frames.rows(), self.sync_seq, end, self.record)
            completed.append(text)

        lower, upper = self.fault(2, 1, 3, 0x44, after_send=client_exited)
        return request, lower, upper, completed[0]

    def mode(self, value):
        begin = len(self.frames.rows())
        self.send(action="i2c_mode", mode=value)
        self.frames.wait(
            lambda rows: any(row["event"] == "i2c_mode" and row["mode"] == value for row in rows[begin:]),
            f"host I2C mode {value}",
            infrastructure=True,
        )

    def start(self, label, binary, *arguments, service=False, on_launched=None):
        self.files.update(f"fault-{label}{suffix}" for suffix in (".log", ".pid", ".status", "-supervisor.pid"))
        child, _ = start_sample(
            self.remote,
            label,
            binary,
            self.pids,
            self.record,
            prefix="fault",
            arguments=arguments,
            on_launched=on_launched,
        )
        if service:
            self.services[label] = child
        return child

    def completed(self, label, *, timed=False, check_health=True):
        # No LINK traffic here: TIME_SYNC would mask a missing local-result wake.
        path = f"fault-{label}.status"
        observed = []

        def collect():
            result = self.remote("sh", "-c", f"test -s {path} && cat {path} fault-{label}.log", check=False)
            if result.returncode != 0:
                return False
            status, text = result.stdout.split("\n", 1)
            observed.append((int(status), text))
            return True

        wait_for_condition(
            collect,
            f"{label} client exit",
            self.health,
        )
        if check_health:
            self.health()
        status, text = observed[0]
        (self.output / f"{label}.tap").write_text(text)
        if status not in (0, 1):
            raise InfrastructureError(f"{label}: unexpected client exit {status}")
        try:
            count = tap_count(text)
            require(status == 0, f"{label}: client exited {status}")
            if timed:
                validate_timing(text)
        except ProductFailure:
            if not check_health:
                self.health()
            raise
        self.record(f"PASS: {label} {count}/{count} TAP checks")
        return text

    def client(self, label, mode, *, timed=False):
        self.start(label, "test_fault", mode)
        return self.completed(label, timed=timed)

    def wait_log(self, label, marker):
        wait_for_condition(
            lambda: marker in self.remote("cat", f"fault-{label}.log").stdout,
            f"{label}: {marker}",
            self.health,
        )

    def checks(self):
        self.remote("uname", "-a")
        self.remote("sh", "-c", "test ! -e /dev/gpio && test ! -e /dev/i2c1")
        base = ROOT / "target/build/qnx-aarch64le/qnx"
        binaries = [base / "twinbenchd" / name for name in ("twinbenchd", "test_fault")]
        binaries.append(base / "i2c-twinbench/i2c-twinbench")
        for binary in binaries:
            if not binary.is_file():
                raise InfrastructureError(f"missing build artifact: {binary.relative_to(ROOT)}")
            self.record(f"sha256 {binary.relative_to(ROOT)} {hashlib.sha256(binary.read_bytes()).hexdigest()}")
        self.files.update(binary.name for binary in binaries)
        self.remote("chmod", "+x", *(binary.name for binary in binaries), put=binaries)
        self.resources.deployed = True
        self.commands.touch(exist_ok=False)
        self.resources.probe_output = (self.output / "probe.log").open("wb")
        self.resources.probe = subprocess.Popen(
            [
                sys.executable,
                str(Path(__file__).with_name("link_probe.py")),
                "--port",
                str(self.port),
                "--output",
                str(self.frames.path),
                "--commands",
                str(self.commands),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        self.frames.attach(self.resources.probe, self.resources.probe_output, self.health)
        self.frames.wait(
            lambda rows: any(row["event"] == "listening" for row in rows), "probe ready", infrastructure=True
        )
        self.resources.gpio_owned = True
        self.start("daemon", "twinbenchd", "10.0.2.2", str(self.port), service=True)
        rows = self.frames.wait(lambda rows: len(rx(rows, "GPIO_OUT")) >= 28, "HELLO and full snapshot")
        target = rx(rows, "HELLO")[0]
        host = next(row for row in rows if row.get("direction") == "tx" and row.get("type") == "HELLO")
        require(
            target["fields"]["capabilities"] == TARGET_CAPABILITIES,
            "daemon HELLO must advertise GPIO|PWM|I2C|PHYS|FAULT",
        )
        require(
            host["fields"]["capabilities"] & target["fields"]["capabilities"] & FAULT_CAPABILITY,
            "daemon and test LINK peer must both advertise FAULT",
        )
        self.record(f"PASS: daemon HELLO capabilities=31; test LINK peer advertises FAULT; t_ns={target['t_ns']}")
        self.start("driver", "i2c-twinbench", "--u1", service=True)
        wait_for_condition(
            lambda: self.remote("test", "-e", "/dev/i2c1", check=False).returncode == 0, "/dev/i2c1", self.health
        )

        self.client("gpio-baseline", "output-baseline")
        self.fault(1, 16, 2)
        begin = len(self.frames.rows())
        self.client("gpio-stuck", "output-stuck")
        self.sync()
        validate_writes(self.frames.rows()[begin:])
        self.record("PASS: test LINK peer negotiated FAULT; first STUCK_HIGH applied to client READ and GPIO_OUT")
        self.record("PASS: every WRITE under STUCK_HIGH emits effective HIGH GPIO_OUT (including repeated writes)")
        begin = len(self.frames.rows())
        self.fault(1, 16, 0)
        self.client("gpio-clear", "output-clear")
        require(
            any(
                row["fields"]["pin"] == 16 and row["fields"]["level"] == 0
                for row in rx(self.frames.rows()[begin:], "GPIO_OUT")
            ),
            "CLEAR must restore LOW in GPIO_OUT",
        )

        self.fault(1, 16, 1)
        self.client("gpio-latch-write", "output-latch-write")
        begin = len(self.frames.rows())
        self.fault(1, 16, 0)
        self.client("gpio-latch-clear", "output-latch-clear")
        require(
            any(
                row["fields"]["pin"] == 16 and row["fields"]["level"] == 1
                for row in rx(self.frames.rows()[begin:], "GPIO_OUT")
            ),
            "CLEAR must expose the HIGH latch written under STUCK_LOW in GPIO_OUT",
        )

        self.client("gpio-retained-baseline", "input-baseline")
        self.fault(1, 20, 2)
        begin = len(self.frames.rows())
        for seq, level in ((41003, 1), (41004, 0)):
            self.send(type="GPIO_IN", pin=20, level=level, seq=seq)
        self.sync()
        require(
            not notices(self.frames.rows()[begin:], 41003) and not notices(self.frames.rows()[begin:], 41004),
            "retained GPIO_IN must stay unapplied under STUCK_HIGH",
        )
        lower, upper = self.fault(1, 20, 0)
        self.client("gpio-retained-low", "input-retained-low")
        applied = notices(self.frames.rows()[begin:], 41004)
        require(
            not notices(self.frames.rows()[begin:], 41003)
            and len(applied) == 1
            and applied[0]["fields"]["level"] == 0
            and lower <= applied[0]["t_ns"] <= upper,
            "CLEAR must apply last retained LOW opposite to pull-UP and previous HIGH",
        )

        self.send(type="GPIO_IN", pin=20, level=2, seq=41005)
        self.frames.wait(lambda rows: bool(notices(rows, 41005)), "release retained LOW before edge checks")

        self.start("gpio-input", "test_fault", "input")
        self.wait_log("gpio-input", "# READY:")
        self.fault(1, 20, 1)
        self.wait_log("gpio-input", "# STUCK:")
        begin = len(self.frames.rows())
        for seq, level in ((41001, 0), (41002, 1)):
            self.send(type="GPIO_IN", pin=20, level=level, seq=seq)
        self.sync()
        require(
            not notices(self.frames.rows()[begin:], 41001) and not notices(self.frames.rows()[begin:], 41002),
            "GPIO_IN emitted INPUT_APPLIED under STUCK",
        )
        require(
            self.remote("test", "-e", "fault-gpio-input.status", check=False).returncode != 0,
            "GPIO_IN under STUCK delivered a premature edge",
        )
        lower, upper = self.fault(1, 20, 0)
        self.completed("gpio-input")
        applied = notices(self.frames.rows()[begin:], 41002)
        require(
            not notices(self.frames.rows()[begin:], 41001)
            and len(applied) == 1
            and applied[0]["fields"]["kind"] == 1
            and applied[0]["fields"]["level"] == 1
            and lower <= applied[0]["t_ns"] <= upper,
            "CLEAR must apply only the last retained GPIO_IN at target time",
        )
        self.record(
            f"PASS: FAULT/CLEAR deliver event_id=42; retained GPIO_IN applied on CLEAR: {json.dumps(applied[0])}"
        )

        self.mode("ok")
        begin = len(self.frames.rows())
        self.client("i2c-baseline", "i2c-ok")
        self.sync()
        before = self.frames.rows()[begin:]
        self.fault(2, 1, 4, 0x44)
        begin = len(self.frames.rows())
        text = self.client("i2c-nak", "i2c-error", timed=True)
        self.sync()
        during = self.frames.rows()[begin:]
        self.record(next(line for line in text.splitlines() if line.startswith("# I2C")))
        self.fault(2, 1, 0, 0x44)
        begin = len(self.frames.rows())
        self.client("i2c-clear", "i2c-ok")
        self.sync()
        validate_nak(before, during, self.frames.rows()[begin:])
        self.record(
            "PASS: local NAK has no I2C_XFER_REQ/timeout NOTICE; same-address baseline and CLEAR both reach host"
        )

        self.mode("silent")
        begin = len(self.frames.rows())
        interrupted = []

        # Interrupt before SSH PID collection can consume the core's deadline.
        # The launcher still recovers both PIDs if observation fails.
        self.start(
            "i2c-disconnect",
            "test_fault",
            "i2c-disconnect",
            on_launched=lambda: interrupted.append(self.disconnect_pending(begin)),
        )
        request, lower, upper, text = interrupted[0]
        validate_disconnect_timing(text, request["t_ns"], lower, upper, self.record)
        require(
            not any(row["fields"]["kind"] == 2 for row in rx(self.frames.rows()[begin:], "NOTICE")),
            "DISCONNECT emits no I2C_TIMEOUT NOTICE; excludes core deadline timeout",
        )
        self.record(
            f"PASS: DISCONNECT interrupts pending /dev/i2c1 request wire_seq={request['seq']} "
            f"lower_ns={lower} upper_ns={upper}"
        )
        self.record(next(line for line in text.splitlines() if line.startswith("# I2C")))
        self.send(type="I2C_XFER_RESP", status=0, data="44", seq=request["seq"])
        self.sync()
        daemon_log = self.remote("cat", "fault-daemon.log").stdout
        require(
            f"status=4 type=6 seq={request['seq']} continuing" in daemon_log,
            "late disconnected response must return ENOENT and keep session",
        )
        self.fault(2, 1, 0, 0x44)
        self.mode("ok")
        self.client("i2c-recovered", "i2c-ok")
        self.sync()
        self.health()
        for label in ("daemon", "driver"):
            text = self.remote("cat", f"fault-{label}.log").stdout
            (self.output / f"{label}.log").write_text(text)
            if "INCONCLUSIVE" in text:
                raise InfrastructureError(f"{label} reported infrastructure failure; see service log")
        require(len(rx(self.frames.rows(), "HELLO")) == 1, "FAULT unexpectedly reset the session")

    def cleanup(self, attempt):
        def stop(pid):
            if self.remote("kill", "-0", str(pid), check=False).returncode == 0:
                self.remote("kill", str(pid), check=False)
            wait_for_condition(
                lambda: self.remote("kill", "-0", str(pid), check=False).returncode != 0,
                f"own PID {pid} exit",
                lambda: self.remote("true"),
                infrastructure=True,
            )
            self.pids.remove(pid)

        for pid in list(reversed(self.pids)):
            attempt(lambda pid=pid: stop(pid))

        def close_probe():
            remaining = b""
            probe = self.resources.probe
            if probe is None:
                return
            probe.terminate()
            try:
                remaining, _ = probe.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                probe.kill()
                remaining, _ = probe.communicate(timeout=5)
                raise InfrastructureError("FAULT peer did not stop on SIGTERM") from None
            finally:
                if self.resources.probe_output is not None:
                    self.resources.probe_output.write(remaining)

        attempt(close_probe)
        attempt(self.frames.close)
        if self.resources.probe_output is not None:
            attempt(self.resources.probe_output.close)

        def guest_cleanup():
            if self.resources.gpio_owned:
                wait_for_condition(
                    lambda: (
                        self.remote("sh", "-c", "test ! -e /dev/gpio && test ! -e /dev/i2c1", check=False).returncode
                        == 0
                    ),
                    "both device nodes removed",
                    lambda: self.remote("true"),
                    infrastructure=True,
                )
            if self.pids:
                raise InfrastructureError("own guest PIDs remain after cleanup")
            names = shlex.join(sorted(self.files))
            self.remote(
                "sh", "-c", f'rm -f {names} || exit 1; for file in {names}; do test ! -e "$file" || exit 1; done'
            )
            devices = (
                "; /dev/gpio and /dev/i2c1 absent" if self.resources.gpio_owned else "; no device ownership acquired"
            )
            self.record(f"Cleanup PASS: own PIDs exited; exact owned files removed{devices}")

        attempt(guest_cleanup)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--vm-status-file", type=Path)
    parser.add_argument(
        "--report-dir", type=Path, help="New directory for report.txt, TAP and LINK JSONL (default: temporary)"
    )
    args = parser.parse_args()
    if args.report_dir is None:
        output = Path(tempfile.mkdtemp(prefix="twinbench-fault-live-"))
        print(f"Live evidence directory: {output.name} (in the temporary directory)", flush=True)
    else:
        output = args.report_dir
        try:
            output.mkdir(exist_ok=False, parents=True)
        except FileExistsError:
            raise InfrastructureError("report directory already exists; use a new directory") from None
    with (output / "report.txt").open("w", buffering=1) as report:
        record = partial(write_record, report, paths=(output, *([args.vm_status_file] if args.vm_status_file else [])))
        run = FaultRun(output, args.port, record)

        def checks():
            record(f"TwinBench FAULT live checks, recorded {datetime.now(UTC).isoformat(timespec='seconds')}")
            record(transcript_command("target.tests.ontarget.run_fault_checks", sys.argv))
            status = (
                args.vm_status_file.read_text()
                if args.vm_status_file
                else subprocess.run(
                    [str(ROOT / "tools/qnx-vm.sh"), "status"], capture_output=True, text=True, check=True, timeout=10
                ).stdout
            )
            record(f"$ tools/qnx-vm.sh status\n{status.strip()}")
            if vm_accelerator(status) != "tcg":
                raise InfrastructureError("FAULT reply bound is defined only for QEMU TCG")
            record(
                "QNX 8.0 aarch64le, QEMU TCG; client CLOCK_MONOTONIC bound 1.5 s, "
                "core deadline 2 s; no timing accuracy claim"
            )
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
