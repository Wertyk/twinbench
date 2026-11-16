"""Live QNX integration checks; requires built binaries and a running QNX guest.

uv run python target/tests/ontarget/run_gpio_checks.py --port 18677
The VM is never started/stopped. Only PIDs created by this runner are terminated.
"""

import argparse
import hashlib
import itertools
import json
import os
import re
import selectors
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from twinbench_core.link import Frame, TimeSync, encode

ROOT = Path(__file__).resolve().parents[3]


def transcript_command(module: str, argv: list[str], root: Path = ROOT) -> str:
    def display_path(value):
        path = Path(value).resolve()
        try:
            return str(path.relative_to(root.resolve()))
        except ValueError:
            return path.name

    path_options = {"--report", "--output", "--report-dir", "--vm-status-file"}
    fields = ["uv", "run", "python", "-m", module]
    path_next = False
    for argument in argv[1:]:
        if path_next:
            fields.append(display_path(argument))
            path_next = False
            continue
        option, equals, value = argument.partition("=")
        if option in path_options:
            if equals:
                fields.append(f"{option}={display_path(value)}")
            else:
                fields.append(option)
                path_next = True
        else:
            fields.append(argument)
    return "$ " + shlex.join(fields)


class InfrastructureError(RuntimeError):
    """The test environment cannot provide an observation."""


class ProductFailure(RuntimeError):
    """A product requirement failed with a working test environment."""


def require(condition, message):
    if not condition:
        raise ProductFailure(message)


def runner_error(error):
    if isinstance(error, (InfrastructureError, ProductFailure)):
        return error
    return InfrastructureError(f"runner error: {type(error).__name__}: {error}")


def run_with_verdict(body, cleanup, record):
    errors = []
    interrupted = False
    interrupted_phase = ""
    cleaning = False

    def interrupt(_number, _frame):
        nonlocal interrupted, interrupted_phase
        first = not interrupted
        if first:
            interrupted_phase = "cleanup" if cleaning else "observation"
        interrupted = True
        if first and not cleaning:
            raise KeyboardInterrupt

    def attempt(action):
        try:
            action()
        except KeyboardInterrupt:
            errors.append(InfrastructureError("INTERRUPTED: live checks interrupted"))
            record("INCONCLUSIVE: INTERRUPTED: live checks interrupted")
        except Exception as error:
            failure = runner_error(error)
            errors.append(failure)
            record(f"{verdict_for([failure])}: {failure}")

    main_thread = threading.current_thread() is threading.main_thread()
    previous = signal.signal(signal.SIGINT, interrupt) if main_thread else None
    try:
        attempt(body)
        cleaning = True
        attempt(lambda: cleanup(attempt))
        if interrupted and not any("INTERRUPTED:" in str(error) for error in errors):
            failure = InfrastructureError(f"INTERRUPTED: live checks interrupted during {interrupted_phase}")
            errors.append(failure)
            record(f"INCONCLUSIVE: {failure}")
        verdict = verdict_for(errors)
        record(f"{verdict}: live checks completed")
        return {"PASS": 0, "FAIL": 1, "INCONCLUSIVE": 2}[verdict]
    finally:
        if main_thread:
            signal.signal(signal.SIGINT, previous)


def execute_remote(argv, command, write, *, check=True, infrastructure=False):
    try:
        result = subprocess.run(argv, cwd=ROOT, text=True, capture_output=True, timeout=30)
    except subprocess.TimeoutExpired as error:
        if infrastructure:
            raise InfrastructureError("infrastructure command timed out") from error
        try:
            ping = subprocess.run([argv[0], "--", "true"], text=True, capture_output=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired) as ping_error:
            raise InfrastructureError("QNX guest health check timed out") from ping_error
        remote_status(ping, infrastructure=True)
        raise ProductFailure("target command timed out while the guest is reachable") from error
    write(f"$ {shlex.join(command)}\n{result.stdout}{result.stderr}")
    remote_status(result, check=check, infrastructure=infrastructure)
    return result


def vm_accelerator(status):
    match = re.fullmatch(r"running \(pid [0-9]+, accel=(tcg|hvf)\)", status.strip())
    if match is None:
        raise InfrastructureError("VM status does not identify a running VM and its accelerator")
    return match[1]


def remote_status(result, *, check=True, infrastructure=False):
    if result.returncode == 255:
        raise InfrastructureError("SSH connection to the QNX guest failed (exit 255)")
    if check and result.returncode != 0:
        error = InfrastructureError if infrastructure else ProductFailure
        raise error(f"target command exited {result.returncode}: {result.stdout}{result.stderr}")


def deadline_failure(description, health, *, infrastructure=False):
    if infrastructure:
        raise InfrastructureError(f"deadline waiting for {description}")
    health()
    raise ProductFailure(f"deadline waiting for {description}; guest and probe are alive")


def wait_for_condition(condition, description, health, seconds=15, *, infrastructure=False):
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() >= deadline:
            deadline_failure(description, health, infrastructure=infrastructure)


def verdict_for(errors):
    if any(isinstance(error, ProductFailure) for error in errors):
        return "FAIL"
    return "INCONCLUSIVE" if errors else "PASS"


def tap_count(output):
    plans = [line for line in output.splitlines() if line.startswith("1..")]
    passed = [line for line in output.splitlines() if line.startswith("ok ")]
    if (
        any(line.startswith("not ok ") for line in output.splitlines())
        or len(plans) != 1
        or not plans[0][3:].isdigit()
        or int(plans[0][3:]) != len(passed)
        or not passed
    ):
        raise ProductFailure(f"on-target TAP checks failed or are incomplete:\n{output}")
    return len(passed)


class LiveLog:
    def __init__(self, path: Path):
        self.path = path
        path.touch()
        self.selector = selectors.DefaultSelector()
        self.probe = None
        self.sink = None
        self.health = lambda: None

    def attach(self, probe, sink, health):
        if probe.stdout is None:
            raise InfrastructureError("probe notification pipe is unavailable")
        self.probe = probe
        self.sink = sink
        self.health = health
        self.selector.register(probe.stdout, selectors.EVENT_READ)

    def rows(self):
        lines = self.path.read_text().splitlines(keepends=True)
        return [json.loads(line) for line in lines if line.endswith("\n")]

    def wait(self, predicate, description, seconds=20, *, infrastructure=False):
        deadline = time.monotonic() + seconds
        while True:
            if self.probe is None or self.probe.poll() is not None:
                raise InfrastructureError("link probe exited unexpectedly")
            rows = self.rows()
            if any(row["event"] == "protocol_error" for row in rows):
                raise ProductFailure("target violated the link protocol; see frames.jsonl")
            if any(row["event"] == "seq_gap" for row in rows):
                raise InfrastructureError("link observations are missing (seq gap); see frames.jsonl")
            if predicate(rows):
                return rows
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                deadline_failure(description, self.health, infrastructure=infrastructure)
            for key, _ in self.selector.select(min(remaining, 1)):
                data = os.read(key.fd, 65536)
                if not data:
                    raise InfrastructureError("link probe notification pipe closed")
                sink = self.sink
                if sink is None:
                    raise InfrastructureError("probe log sink is unavailable")
                sink.write(data)
                sink.flush()

    def close(self):
        self.selector.close()


@dataclass
class RunResources:
    frames: LiveLog | None = None
    probe: subprocess.Popen[bytes] | None = None
    probe_output: BinaryIO | None = None
    deployed: bool = False
    gpio_owned: bool = False


def rx(rows, kind=None):
    return [r for r in rows if r["event"] == "frame" and r["direction"] == "rx" and (kind is None or r["type"] == kind)]


def led(rows, level):
    return any(
        r["fields"]["pin"] == 16 and r["fields"]["select"] == 1 and r["fields"]["level"] == level
        for r in rx(rows, "GPIO_OUT")
    )


def notices(rows, seq):
    return [r for r in rx(rows, "NOTICE") if r["fields"]["related_seq"] == seq]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--report", type=Path, help="Write the recorded transcript directly to this file")
    parser.add_argument("--vm-status-file", type=Path, help="Captured output of tools/qnx-vm.sh status")
    parser.add_argument("--output", type=Path, help="New evidence directory (default: temporary directory)")
    args = parser.parse_args()
    output = args.output or Path(tempfile.mkdtemp(prefix="twinbench-live-"))
    output.mkdir(exist_ok=True)
    print(f"Live evidence directory: {output.name}", flush=True)
    report = (args.report or output / "report.txt").open("w", buffering=1)

    def write(text):
        report.write("\n".join(line.rstrip() for line in text.splitlines()) + "\n")

    def record(text):
        print(text, flush=True)
        write(text)

    record(f"TwinBench evidence — twinbenchd live checks, recorded {datetime.now(UTC).isoformat(timespec='seconds')}")
    record(transcript_command("target.tests.ontarget.run_gpio_checks", sys.argv))

    def remote(*command, put=(), check=True, infrastructure=False):
        argv = [str(ROOT / "tools/qnx-run.sh")]
        for path in put:
            argv.extend(["--put", str(path)])
        argv.extend(["--", *command])
        return execute_remote(argv, command, write, check=check, infrastructure=infrastructure or bool(put))

    own_pids = []

    def wait_remote_file(path, description, *, infrastructure=False, seconds=10):
        deadline = time.monotonic() + seconds
        while remote("sh", "-c", f"test -s {shlex.quote(path)}", check=False).returncode != 0:
            if time.monotonic() >= deadline:
                deadline_failure(
                    description, lambda: remote("true", infrastructure=True), infrastructure=infrastructure
                )
        return remote("cat", path).stdout.strip()

    def start(binary, arguments="", *, label=None, timeout=None):
        label = label or binary
        invocation = f"./{binary} {arguments}"
        if timeout is None:
            script = f"{invocation} >{label}.log 2>&1 < /dev/null & echo $!"
        else:
            remote("rm", "-f", f"{label}.pid", f"{label}.status", infrastructure=True)
            child = f"echo $$ >{label}.pid; exec {invocation}"
            script = (
                f"(timeout -k 1 {timeout} sh -c {shlex.quote(child)} >{label}.log 2>&1; "
                f'result=$?; echo "$result" >{label}.status) < /dev/null & echo $!'
            )
        result = remote("sh", "-c", script)
        pid = int(result.stdout.strip())
        own_pids.append(pid)
        if timeout is not None:
            pid = int(wait_remote_file(f"{label}.pid", "bounded child PID", infrastructure=True))
            own_pids.append(pid)
        record(f"Started {label} pid={pid}")
        return pid

    def stop(pid):
        remote("kill", str(pid), check=False)
        deadline = time.monotonic() + 15
        while remote("sh", "-c", f"kill -0 {pid}", check=False).returncode == 0:
            if time.monotonic() >= deadline:
                raise ProductFailure(f"pid {pid} did not exit after termination")
        own_pids.remove(pid)

    resources = RunResources()

    def checks():
        remote("uname", "-a", infrastructure=True)
        samples = "third_party/qnx/rpi-hw-samples"
        revision = subprocess.run(
            ["git", "-C", samples, "log", "-1", "--format=%H"], cwd=ROOT, text=True, capture_output=True, check=True
        ).stdout.strip()
        pinned = re.search(
            r'^SAMPLES_SHA="([a-f0-9]{40})"', (ROOT / "scripts/fetch-qnx-deps.sh").read_text(), re.MULTILINE
        )
        if pinned is None or revision != pinned[1]:
            raise InfrastructureError("official sample checkout does not match the pinned revision")
        record(f"Official samples: github.com/qnx/Raspberry-Pi-Hardware-Component-Samples @ {revision}")
        paths = [
            ROOT / "target/build/qnx-aarch64le/qnx/twinbenchd" / name
            for name in ("twinbenchd", "test_gpio_wire", "test_frame_timeout")
        ]
        paths += [
            ROOT / "third_party/qnx/rpi-hw-samples" / name / "c/build/aarch64le-debug" / name
            for name in ("led-blink", "led-button")
        ]
        for path in paths:
            if not path.is_file():
                raise InfrastructureError(f"build artifact missing: {path.relative_to(ROOT)}; build before running")
            record(f"sha256 {path.relative_to(ROOT)} {hashlib.sha256(path.read_bytes()).hexdigest()}")
        record("$ tools/qnx-vm.sh status" + (" (captured output)" if args.vm_status_file else ""))
        if args.vm_status_file:
            status = args.vm_status_file.read_text()
        else:
            result = subprocess.run(
                [str(ROOT / "tools/qnx-vm.sh"), "status"], cwd=ROOT, text=True, capture_output=True, timeout=10
            )
            status = result.stdout
        record(status.strip())
        accelerator = vm_accelerator(status)
        record(f"Target configuration: QNX 8.0, aarch64le, QEMU {accelerator.upper()}. No timing accuracy claim.")
        frames = LiveLog(output / "frames.jsonl")
        resources.frames = frames
        commands = output / "commands.jsonl"
        commands.touch(exist_ok=False)
        probe_output = (output / "probe.log").open("wb")
        resources.probe_output = probe_output
        probe = subprocess.Popen(
            [
                sys.executable,
                str(Path(__file__).with_name("link_probe.py")),
                "--port",
                str(args.port),
                "--output",
                str(frames.path),
                "--commands",
                str(commands),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )

        resources.probe = probe

        def health():
            if probe.poll() is not None:
                raise InfrastructureError("link probe exited unexpectedly")
            remote("true", infrastructure=True)

        frames.attach(probe, probe_output, health)

        def send(**fields):
            with commands.open("a") as file:
                file.write(json.dumps(fields) + "\n")

        sync_seq = 50000

        def sync():
            nonlocal sync_seq
            sync_seq += 1
            send(type="TIME_SYNC", mode=0, host_ns=time.monotonic_ns(), seq=sync_seq)
            rows = frames.wait(lambda rs: any(r["seq"] == sync_seq for r in rx(rs, "TIME_SYNC")), "TIME_SYNC")
            return next(r["t_ns"] for r in rx(rows, "TIME_SYNC") if r["seq"] == sync_seq)

        def edge(level, seq, expected_led, t_ns=0):
            begin = len(frames.rows())
            send(type="GPIO_IN", pin=20, level=level, seq=seq, t_ns=t_ns)
            rows = frames.wait(
                lambda rs: notices(rs[begin:], seq) and led(rs[begin:], expected_led),
                f"GPIO_IN {level} -> LED {expected_led}",
            )
            record(f"Button seq={seq}: {json.dumps(notices(rows, seq)[-1])}")
            record(f"LED: {json.dumps([r for r in rx(rows[begin:], 'GPIO_OUT') if r['fields']['pin'] == 16])}")
            return notices(rows, seq)[-1]["t_ns"]

        frames.wait(lambda rs: any(r["event"] == "listening" for r in rs), "probe listening", infrastructure=True)
        remote("sh", "-c", "test ! -e /dev/gpio", infrastructure=True)
        remote(
            "chmod", "+x", "twinbenchd", "test_gpio_wire", "test_frame_timeout", "led-blink", "led-button", put=paths
        )
        resources.deployed = True
        daemon = start("twinbenchd", f"10.0.2.2 {args.port}")
        resources.gpio_owned = True
        frames.wait(lambda rs: len(rx(rs, "GPIO_OUT")) >= 28, "HELLO and full pin snapshot")
        listing = remote("ls", "-1", "/dev/gpio").stdout.splitlines()
        require(set(listing) == {*(str(i) for i in range(28)), "msg"}, f"incorrect GPIO nodes: {listing}")
        record("PASS: /dev/gpio lists 0..27 and msg")
        remote("pidin", "-p", str(daemon))
        remote("sh", "-c", "test ! -e /dev/gpio/99 && test ! -e /dev/gpio/msg/x")
        record("PASS: test -e rejects /dev/gpio/99 and /dev/gpio/msg/x")
        second = start("twinbenchd", f"10.0.2.2 {args.port}", label="twinbenchd-busy", timeout=5)
        second_status = int(wait_remote_file("twinbenchd-busy.status", "busy daemon exit", seconds=10))
        second_output = remote("cat", "twinbenchd-busy.log").stdout
        require(second_status == 1 and "TB_GPIO_BUSY" in second_output, "second daemon did not refuse the busy device")
        stop(second)
        record("PASS: a second daemon refuses the existing /dev/gpio")
        negative = remote("./test_gpio_wire").stdout
        count = tap_count(negative)
        record(f"PASS: on-target test_gpio_wire {count}/{count}")

        begin = len(frames.rows())
        blink = start("led-blink")
        rows = frames.wait(
            lambda rs: len([r for r in rx(rs[begin:], "GPIO_OUT") if r["fields"]["pin"] == 16]) >= 4,
            "four LED transitions",
        )
        blink_frames = [r for r in rx(rows[begin:], "GPIO_OUT") if r["fields"]["pin"] == 16]
        levels = [r["fields"]["level"] for r in blink_frames]
        require(all(a != b for a, b in itertools.pairwise(levels)), f"LED levels do not alternate: {levels}")
        record(f"PASS: unmodified led-blink: {json.dumps(blink_frames)}")
        stop(blink)

        button = start("led-button")
        deadline = time.monotonic() + 15
        while "RECEIVE" not in remote("pidin", "-p", str(button)).stdout:
            if time.monotonic() >= deadline:
                deadline_failure("led-button waiting for a pulse", health)
        edge(0, 101, 1)
        released = edge(2, 102, 0)
        record("PASS: unmodified led-button GPIO20 LOW/RELEASE -> GPIO16 HIGH/LOW, event_id=0")
        edge(0, 103, 1, released + 200_000_000)

        stale_due = sync() + 3_000_000_000
        send(type="GPIO_IN", pin=20, level=0, seq=1999, t_ns=stale_due)
        sync()  # Proves the future input was received before closing the socket.
        previous = [r for r in rx(frames.rows()) if r["type"] != "TIME_SYNC"][-1]
        send(action="pause")
        frames.wait(lambda rs: any(r["event"] == "paused" for r in rs), "disconnection", infrastructure=True)
        offline = remote("./test_gpio_wire").stdout
        count = tap_count(offline)
        record(f"PASS: /dev/gpio clients complete {count}/{count} checks while the link is down")
        require("twinbenchd" in remote("pidin", "-p", str(daemon)).stdout, "daemon exited during disconnection")
        require("led-button" in remote("pidin", "-p", str(button)).stdout, "sample exited during disconnection")
        send(action="resume")
        rows = frames.wait(
            lambda rs: len([r for r in rx(rs, "GPIO_OUT") if r["session"] == 2]) >= 28, "new session snapshot"
        )
        hello = next(r for r in rx(rows, "HELLO") if r["session"] == 2)
        require(hello["seq"] > previous["seq"], "target reset its lifetime sequence on reconnect")
        snapshot = [r for r in rx(rows, "GPIO_OUT") if r["session"] == 2]
        require(
            next(r["fields"]["level"] for r in snapshot if r["fields"]["pin"] == 16) == 0,
            "session reset did not release the button and switch off the LED",
        )
        record(f"PASS: daemon/client PIDs unchanged; reset releases input, new HELLO: {json.dumps(hello)}")
        edge(0, 104, 1)
        edge(2, 105, 0)
        record("PASS: button subscription survives reconnect")
        stop(button)
        sample_output = remote("sh", "-c", "cat led-blink.log led-button.log").stdout
        require(not sample_output, f"official sample reported an error: {sample_output}")
        record("Official samples stdout/stderr: empty (these successful loops print no output)")

        send(type="GPIO_IN", pin=19, level=1, seq=2000, t_ns=stale_due + 200_000_000)
        rows = frames.wait(lambda rs: notices(rs, 2000), "post-reset marker after discarded input's deadline")
        require(not notices(rows, 1999), "old deferred input survived reset")
        record("PASS: previous session's deferred GPIO_IN was discarded")

        now = sync()
        scheduled = [
            (1001, now + 600_000_000, 0),
            (1002, now + 300_000_000, 0),
            (1003, now + 300_000_000, 2),
            (1004, now + 600_000_000, 2),
        ]
        for seq, due, level in scheduled:
            send(type="GPIO_IN", pin=20, level=level, seq=seq, t_ns=due)
        rows = frames.wait(lambda rs: all(notices(rs, seq) for seq, _, _ in scheduled), "scheduled inputs")
        actual = [r for r in rx(rows, "NOTICE") if r["fields"]["related_seq"] in {1001, 1002, 1003, 1004}]
        require(
            [r["fields"]["related_seq"] for r in actual] == [1002, 1003, 1001, 1004],
            "future inputs violated timestamp/arrival order",
        )
        require([r["fields"]["level"] for r in actual] == [0, 1, 0, 1], "incorrect applied input levels")
        due_by_seq = {seq: due for seq, due, _ in scheduled}
        require(
            all(r["t_ns"] >= due_by_seq[r["fields"]["related_seq"]] for r in actual),
            "future input applied before its target deadline",
        )
        record(f"PASS: scheduled inputs ordered by target t_ns then arrival: {json.dumps(actual)}")

        due = sync() + 150_000_000
        send(type="GPIO_IN", pin=20, level=0, seq=1101, t_ns=due)
        frames.wait(lambda rs: notices(rs, 1101), "due input before late input")
        send(type="GPIO_IN", pin=20, level=2, seq=1102, t_ns=due - 1)
        rows = frames.wait(lambda rs: notices(rs, 1102), "immediate late input")
        applied = [r for r in rx(rows, "NOTICE") if r["fields"]["related_seq"] in {1101, 1102}]
        require(
            [r["fields"]["related_seq"] for r in applied] == [1101, 1102], "late input overtook an already due input"
        )
        record(f"PASS: due input precedes late input: {json.dumps(applied)}")

        send(type="PHYS", pin=20, kind=1, value=100)
        send(type="I2C_XFER_RESP", status=0, data="", seq=49999)
        sync()
        require(
            max(r["session"] for r in rx(frames.rows(), "HELLO")) == 2, "nonfatal core status disconnected the session"
        )
        record("PASS: ENOTSUP and late I2C ENOENT keep the session connected")
        protocol_session = max(r["session"] for r in rx(frames.rows(), "HELLO")) + 1
        send(type="HELLO", role=2, gpio_count=28, pwm_range=1024, capabilities=31)
        rows = frames.wait(
            lambda rs: any(r["session"] == protocol_session for r in rx(rs, "HELLO")), "EPROTO reconnect"
        )
        if any(r["event"] == "seq_gap" for r in rows):
            raise InfrastructureError("link observations are missing (seq gap)")
        record("PASS: duplicate HELLO gives EPROTO and a new session; no seq gaps inside sessions")
        daemon_output = remote("cat", "twinbenchd.log").stdout
        require(
            all(f"status={status}" in daemon_output for status in (9, 4, 7)),
            "daemon did not report the exercised core statuses",
        )

        partial_session = max(r["session"] for r in rx(frames.rows(), "HELLO"))
        reset_session = partial_session + 1
        watcher = start("test_frame_timeout")
        ready = wait_remote_file("test_frame_timeout.log", "GPIO frame-timeout client readiness")
        require("READY:" in ready, "GPIO frame-timeout client failed setup")
        send(type="GPIO_IN", pin=18, level=0, seq=3001)
        frames.wait(lambda rs: notices(rs, 3001), "GPIO18 held LOW before partial frame")
        wait_for_condition(
            lambda: "LOW: host input drive observed" in remote("cat", "test_frame_timeout.log").stdout,
            "client confirms GPIO18 LOW",
            health,
        )
        prefix = encode(Frame(50002, 0, TimeSync(0, time.monotonic_ns())))[:5]
        send(action="partial_frame", data=prefix.hex())
        frames.wait(lambda rs: any(r["event"] == "partial_frame" for r in rs), "partial header sent")
        across_reset = remote("./test_gpio_wire").stdout
        count = tap_count(across_reset)
        record(f"PASS: GPIO clients complete {count}/{count} checks across the partial-frame timeout and session reset")
        rows = frames.wait(
            lambda rs: len([r for r in rx(rs, "GPIO_OUT") if r["session"] == reset_session]) >= 28,
            "frame-timeout disconnect and new HELLO/snapshot",
            seconds=10,
        )
        require(
            next(r["seq"] for r in rx(rows, "HELLO") if r["session"] == reset_session)
            > next(r["seq"] for r in rx(rows, "HELLO") if r["session"] == partial_session),
            "frame-timeout reconnect reset the lifetime sequence",
        )
        wait_for_condition(
            lambda: "PASS: session reset released GPIO18" in remote("cat", "test_frame_timeout.log").stdout,
            "GPIO release client completion",
            health,
        )
        watcher_output = remote("cat", "test_frame_timeout.log").stdout
        require(
            "LOW: host input drive observed" in watcher_output
            and "PASS: session reset released GPIO18" in watcher_output,
            "partial-frame timeout did not release the host input and deliver its edge",
        )
        stop(watcher)
        daemon_output = remote("cat", "twinbenchd.log").stdout
        require(
            "TB_LINK_FRAME_TIMEOUT received=5 needed=18 INCONCLUSIVE" in daemon_output,
            "daemon did not disclose the partial-frame timeout",
        )
        sync()
        require("twinbenchd" in remote("pidin", "-p", str(daemon)).stdout, "daemon PID changed after frame timeout")
        record(
            "PASS: partial-frame timeout releases GPIO18, preserves client responsiveness "
            "and reconnects the same daemon"
        )

    def cleanup(attempt):
        for pid in list(reversed(own_pids)):
            attempt(lambda pid=pid: stop(pid))

        def close_probe():
            probe = resources.probe
            if probe is None:
                return
            probe.terminate()
            try:
                remaining, _ = probe.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                probe.kill()
                remaining, _ = probe.communicate(timeout=5)
                if resources.probe_output is not None:
                    resources.probe_output.write(remaining)
                raise InfrastructureError("probe did not stop on SIGTERM") from None
            if resources.probe_output is not None:
                resources.probe_output.write(remaining)

        attempt(close_probe)
        if resources.probe_output is not None:
            attempt(resources.probe_output.close)
        if resources.frames is not None:
            attempt(resources.frames.close)

        def remove_guest_files():
            remote("pidin")
            require(not own_pids, f"own PIDs still alive: {own_pids}")
            if resources.gpio_owned:
                wait_for_condition(
                    lambda: remote("test", "!", "-e", "/dev/gpio", check=False).returncode == 0,
                    "/dev/gpio removal",
                    lambda: remote("true", infrastructure=True),
                )
            owned_files = ["run.sh"]
            if resources.deployed:
                owned_files += [
                    "twinbenchd",
                    "test_gpio_wire",
                    "test_frame_timeout",
                    "test_frame_timeout.log",
                    "led-blink",
                    "led-button",
                    "twinbenchd.log",
                    "led-blink.log",
                    "led-button.log",
                    "twinbenchd-busy.log",
                    "twinbenchd-busy.pid",
                    "twinbenchd-busy.status",
                ]
            names = shlex.join(owned_files)
            remote(
                "sh",
                "-c",
                f"rm -f {names} || exit 1; for item in {names}; do "
                'test ! -e "$item" || exit 1; done; echo OWNED_FILES_REMOVED; ls -1',
            )
            record(
                "Cleanup: tracked PIDs exited; exact owned file names removed"
                + ("; device removal observed" if resources.gpio_owned else "")
            )

        attempt(remove_guest_files)

    result = run_with_verdict(checks, cleanup, record)
    report.close()
    return result


def entrypoint():
    try:
        return main()
    except Exception as error:
        print(f"INCONCLUSIVE: {runner_error(error)}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(entrypoint())
