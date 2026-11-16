"""Live I2C framework/IPC checks. The QNX guest must already be running.

uv run python -m target.tests.ontarget.run_i2c_checks --port 18772
"""

import argparse
import hashlib
import json
import shlex
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

from .run_gpio_checks import (
    ROOT,
    InfrastructureError,
    LiveLog,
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


def validate_transfers(rows):
    expected = [
        ("24005a", 0),
        ("", 6),
        ("2400", 6),
        (bytes(range(256)).hex() * 2, 0),
        ("", 512),
        (bytes(range(256)).hex() * 2, 512),
    ]
    requests = rx(rows, "I2C_XFER_REQ")
    require(len(requests) == len(expected), "expected exactly six transfers; rejected requests must not reach LINK")
    for request, (data, length) in zip(requests, expected, strict=True):
        require(
            request["fields"] == {"bus": 1, "address": 0x44, "stop": 1, "data": data, "read_len": length},
            f"incorrect I2C request: {request}",
        )
    return requests


def validate_reply_diagnostics(log):
    replies = [line for line in log.splitlines() if "TB_I2C_REPLY_FAILED" in line]
    require(
        len(replies) == 1 and "errno=5" in replies[0].split(),
        "expected exactly one TB_I2C_REPLY_FAILED diagnostic with errno=5; ESRCH must add none",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--vm-status-file", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    output = args.output or Path(tempfile.mkdtemp(prefix="twinbench-i2c-live-"))
    output.mkdir(exist_ok=True)
    report = (args.report or output / "report.txt").open("w", buffering=1)
    print(f"Live evidence directory: {output.name}", flush=True)

    def record(text):
        print(text, flush=True)
        report.write(text + "\n")

    def remote(*command, put=(), check=True, infrastructure=False):
        argv = [str(ROOT / "tools/qnx-run.sh")]
        for path in put:
            argv.extend(["--put", str(path)])
        argv.extend(["--", *command])
        return execute_remote(argv, command, record, check=check, infrastructure=infrastructure or bool(put))

    owned_pids = []
    owned_files = {"run.sh"}
    resources = RunResources()

    def health():
        if resources.probe is None or resources.probe.poll() is not None:
            raise InfrastructureError("I2C test peer exited unexpectedly")
        remote("true", infrastructure=True)

    def wait_remote(path):
        wait_for_condition(
            lambda: remote("test", "-s", path, check=False).returncode == 0,
            f"nonempty {path}",
            health,
        )
        return remote("cat", path).stdout

    def start(binary, arguments="", *, label=None, bounded=False):
        label = label or binary
        owned_files.add(f"{label}.log")
        invocation = f"./{binary} {arguments}"
        if bounded:
            owned_files.add(f"{label}.status")
            remote("rm", "-f", f"{label}.status", infrastructure=True)
            invocation += f" {label}.status"
        script = f"{invocation} >{label}.log 2>&1 < /dev/null & echo $!"
        pid = int(remote("sh", "-c", script).stdout.strip())
        owned_pids.append(pid)
        record(f"Started {label} pid={pid}")
        return pid

    def stop(pid, *, running=False):
        result = remote("kill", str(pid), check=False)
        if running:
            require(result.returncode == 0, "client exited before the process-death test could terminate it")
        wait_for_condition(
            lambda: remote("sh", "-c", f"kill -0 {pid}", check=False).returncode != 0,
            f"PID {pid} exit",
            lambda: remote("true", infrastructure=True),
        )
        owned_pids.remove(pid)

    def completed(label):
        status = int(wait_remote(f"{label}.status"))
        text = remote("cat", f"{label}.log").stdout
        require(status == 0, f"{label} failed with status {status}: {text}")
        count = tap_count(text)
        record(f"PASS: {label} {count}/{count} TAP checks")

    def checks():
        record(f"TwinBench I2C live checks, recorded {datetime.now(UTC).isoformat(timespec='seconds')}")
        record(transcript_command("target.tests.ontarget.run_i2c_checks", sys.argv))
        status = (
            args.vm_status_file.read_text()
            if args.vm_status_file
            else subprocess.run(
                [str(ROOT / "tools/qnx-vm.sh"), "status"],
                text=True,
                capture_output=True,
                check=True,
                timeout=10,
            ).stdout
        )
        record(f"$ tools/qnx-vm.sh status\n{status.strip()}")
        record(f"QNX 8.0 aarch64le, QEMU {vm_accelerator(status).upper()}; no timing accuracy claim")
        remote("uname", "-a", infrastructure=True)
        remote("sh", "-c", "test ! -e /dev/gpio && test ! -e /dev/i2c1", infrastructure=True)
        base = ROOT / "target/build/qnx-aarch64le/qnx"
        binaries = [
            base / "twinbenchd/twinbenchd",
            base / "twinbenchd/test_i2c_begin_errors",
            base / "i2c-twinbench/i2c-twinbench",
            base / "i2c-twinbench/test_i2c",
        ]
        for binary in binaries:
            if not binary.is_file():
                raise InfrastructureError(f"missing build artifact: {binary.relative_to(ROOT)}")
            record(f"sha256 {binary.relative_to(ROOT)} {hashlib.sha256(binary.read_bytes()).hexdigest()}")
        owned_files.update(binary.name for binary in binaries)
        remote("chmod", "+x", *(binary.name for binary in binaries), put=binaries)
        resources.deployed = True
        frames = LiveLog(output / "frames.jsonl")
        resources.frames = frames
        commands = output / "commands.jsonl"
        commands.touch(exist_ok=False)
        resources.probe_output = (output / "probe.log").open("wb")
        resources.probe = subprocess.Popen(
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
        frames.attach(resources.probe, resources.probe_output, health)

        def send(**fields):
            with commands.open("a") as file:
                file.write(json.dumps(fields) + "\n")

        def mode(value):
            begin = len(frames.rows())
            send(action="i2c_mode", mode=value)
            frames.wait(
                lambda rows: any(row["event"] == "i2c_mode" and row["mode"] == value for row in rows[begin:]),
                f"test peer I2C {value}",
                infrastructure=True,
            )

        def tap(mode):
            text = remote("./test_i2c", mode).stdout
            count = tap_count(text)
            record(f"PASS: test_i2c {mode} {count}/{count} TAP checks")

        def request_count(rows, address):
            return len([row for row in rx(rows, "I2C_XFER_REQ") if row["fields"]["address"] == address])

        sync_seq = 60000

        def sync():
            nonlocal sync_seq
            sync_seq += 1
            send(type="TIME_SYNC", mode=0, host_ns=time.monotonic_ns(), seq=sync_seq)
            rows = frames.wait(
                lambda rows: any(row["seq"] == sync_seq for row in rx(rows, "TIME_SYNC")), "LINK barrier"
            )
            return next(row["t_ns"] for row in rx(rows, "TIME_SYNC") if row["seq"] == sync_seq)

        frames.wait(lambda rows: any(row["event"] == "listening" for row in rows), "probe ready", infrastructure=True)
        daemon = start("twinbenchd", f"10.0.2.2 {args.port}")
        resources.gpio_owned = True
        frames.wait(lambda rows: len(rx(rows, "GPIO_OUT")) == 28, "full GPIO snapshot")
        driver = start("i2c-twinbench", "--u1")
        wait_for_condition(
            lambda: remote("test", "-e", "/dev/i2c1", check=False).returncode == 0,
            "/dev/i2c1",
            health,
        )
        remote("ls", "-l", "/dev/i2c1")
        threads = remote("pidin", "-p", str(daemon)).stdout
        require(
            len([line for line in threads.splitlines() if line.split()[:1] == [str(daemon)]]) == 3,
            "expected three twinbenchd threads",
        )
        record("PASS: pidin observes three twinbenchd threads")
        require("i2c-twinbench" in remote("pidin", "-p", str(driver)).stdout, "driver changed its PID")
        mode("ok")
        begin = len(frames.rows())
        tap("ok")
        sync()
        transfers = validate_transfers(frames.rows()[begin:])
        for row in transfers:
            record(f"I2C request: {json.dumps(row)}")
        record(
            "PASS: SENDRECV is one combined xfer, bus=1, stop=1; "
            "512-byte phases preserved; rejected inputs send no frame"
        )
        tap("malformed")

        mode("nak")
        begin = len(frames.rows())
        tap("error")
        sync()
        responses = [r for r in frames.rows()[begin:] if r["event"] == "frame" and r["direction"] == "tx"]
        require(any(r["type"] == "I2C_XFER_RESP" and r["fields"]["status"] == 1 for r in responses), "NAK not observed")
        record("PASS: host NAK becomes bus NAK")

        mode("silent")
        before_timeout = sync()
        begin = len(frames.rows())
        tap("error")
        sync()
        request = rx(frames.rows()[begin:], "I2C_XFER_REQ")
        require(len(request) == 1, "silence test must issue one request")
        timeout = notices(frames.rows()[begin:], request[0]["seq"])
        require(len(timeout) == 1 and timeout[0]["fields"]["kind"] == 2, "missing or duplicate I2C timeout NOTICE")
        require(timeout[0]["t_ns"] >= before_timeout + 2_000_000_000, "I2C timeout precedes target deadline")
        record(f"PASS: silent peer expires at target deadline: {json.dumps(timeout[0])}")

        begin = len(frames.rows())
        tap("cancel")
        sync()
        cancelled = rx(frames.rows()[begin:], "I2C_XFER_REQ")
        require(len(cancelled) == 16, "unblock did not free slots for all sixteen requests")
        record("PASS: sixteen TimerTimeout unblocks free slots before the 2-second core deadline")

        begin = len(frames.rows())
        doomed = start("test_i2c", "pending", label="i2c-doomed", bounded=True)
        rows = frames.wait(lambda rows: request_count(rows[begin:], 0x49) == 1, "client pending before process death")
        doomed_seq = rx(rows[begin:], "I2C_XFER_REQ")[0]["seq"]
        stop(doomed, running=True)
        begin = len(frames.rows())
        start("test_i2c", "hold", label="i2c-hold", bounded=True)
        rows = frames.wait(
            lambda rows: request_count(rows[begin:], 0x46) == 8, "eight occupied slots after client death"
        )
        held = [row for row in rx(rows[begin:], "I2C_XFER_REQ") if row["fields"]["address"] == 0x46]
        for old in cancelled:
            send(type="I2C_XFER_RESP", status=0, data="ff", seq=old["seq"])
        sync()
        completed("i2c-hold")
        sync()
        rows = frames.rows()
        require(not notices(rows, doomed_seq), "killed client's pending request expired instead of being cancelled")
        require(
            not any(notices(rows, old["seq"]) for old in cancelled),
            "cancelled request later emitted a timeout NOTICE",
        )
        require(
            all(len(notices(rows, row["seq"])) == 1 for row in held), "occupied requests did not expire exactly once"
        )
        record("PASS: killed client's pending request is cancelled, no timeout NOTICE; ninth gets ENOSPC")
        record("Reviewer instrumentation identifies unblock; disconnect cancellation is a fallback, not isolated here.")
        record("PASS: late RESP for cancelled seq completes nothing")

        begin = len(frames.rows())
        start("test_i2c", "pending", label="i2c-reset", bounded=True)
        rows = frames.wait(lambda rows: request_count(rows[begin:], 0x49) == 1, "pending client before session reset")
        pending = rx(rows[begin:], "I2C_XFER_REQ")[0]
        send(action="pause")
        frames.wait(lambda rows: any(row["event"] == "paused" for row in rows[begin:]), "peer paused")
        completed("i2c-reset")
        abandoned = f"TB_I2C_ABANDONED seq={pending['seq']} INCONCLUSIVE"
        wait_for_condition(
            lambda: abandoned in remote("cat", "twinbenchd.log").stdout,
            "post-unlock abandonment diagnostic",
            health,
        )
        daemon_log = remote("cat", "twinbenchd.log").stdout
        require(abandoned in daemon_log, "reset abandonment not disclosed")
        require(not notices(frames.rows(), pending["seq"]), "reset must not emit a simulated timeout NOTICE")
        record("PASS: session reset takes pending result and releases client; abandonment is INCONCLUSIVE")
        tap("error")
        record("PASS: disconnected LINK fails without waiting indefinitely")
        send(action="resume")
        frames.wait(
            lambda rows: len([r for r in rx(rows, "GPIO_OUT") if r["session"] == 2]) == 28, "reconnect snapshot"
        )
        mode("ok")
        tap("ok")
        require("twinbenchd" in remote("pidin", "-p", str(daemon)).stdout, "daemon PID changed")
        daemon_log = remote("cat", "twinbenchd.log").stdout
        require("status=4 type=6" in daemon_log, "late I2C response did not produce ENOENT diagnostic")
        require(
            not any(
                code in daemon_log
                for code in (
                    "TB_I2C_TAKE_FAILED",
                    "TB_I2C_CANCEL_FAILED",
                    "TB_I2C_REPLY_FAILED",
                    "TB_I2C_BATCH_FULL",
                    "TB_I2C_DIAG_OVERFLOW",
                )
            ),
            "I2C waiter ownership failed; see daemon log",
        )
        stop(daemon)
        tap("error")
        driver_log = remote("cat", "i2c-twinbench.log").stdout
        require("TB_I2C_NAME_OPEN_FAILED" in driver_log, "missing service path was not exercised")
        record("PASS: name_open failure returns a bus NAK; no link owned by I2C driver")
        begin = len(frames.rows())
        start("test_i2c_begin_errors", f"10.0.2.2 {args.port}")
        frames.wait(lambda rows: len(rx(rows[begin:], "GPIO_OUT")) == 28, "fault-injection daemon snapshot")
        tap("begin-errors")
        sync()
        require(not rx(frames.rows()[begin:], "I2C_XFER_REQ"), "injected begin errors sent a LINK request")
        record("PASS: real IPC receiver replies EINVAL/ENOSPC/EBUSY/EIO within 1 second; no retry or LINK request")
        tap("reply-errors")
        receiver_log = remote("cat", "test_i2c_begin_errors.log").stdout
        validate_reply_diagnostics(receiver_log)
        require("TB_TEST_MUTEX_HELD" not in receiver_log, "external operation held core mutex in test daemon")
        record("PASS: MsgReply EIO fallback; exactly one reply-failure diagnostic, errno=5; ESRCH adds none")
        record("TLS detector covers test-daemon begin/reply errors, connect/disconnect and link HELLO; not unblock.")
        tap("arm-receiver-error")
        tap("error")
        receiver_log = remote("cat", "test_i2c_begin_errors.log").stdout
        require("TB_I2C_RECEIVE_FAILED errno=5 INCONCLUSIVE exiting" in receiver_log, "receiver did not exit on EIO")
        require("TB_TEST_MUTEX_HELD" not in receiver_log, "external operation held core mutex during receiver failure")
        record("PASS: native receive failure removes named channel; driver client gets bus NAK within 3 seconds")
        tap("error")
        driver_log = remote("cat", "i2c-twinbench.log").stdout
        require("TB_I2C_NAME_CLOSE_FAILED" not in driver_log, "name_close failed; see driver log")
        require("TB_I2C_RPC_FAILED status=-1 errno=3" in driver_log, "channel exit did not report ESRCH to pending RPC")
        require("TB_I2C_NAME_OPEN_FAILED errno=2" in driver_log, "unavailable service did not report ENOENT")
        record("PASS: channel exit gives pending RPC ESRCH, later name_open ENOENT; bus NAK within 3 seconds")
        record("PASS: no name_close failures")

    def cleanup(attempt):
        for pid in list(reversed(owned_pids)):
            attempt(lambda pid=pid: stop(pid))

        def close_probe():
            remaining = b""
            if resources.probe is not None:
                resources.probe.terminate()
                try:
                    remaining, _ = resources.probe.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    resources.probe.kill()
                    remaining, _ = resources.probe.communicate(timeout=5)
                    raise InfrastructureError("I2C peer did not stop on SIGTERM") from None
                finally:
                    if resources.probe_output is not None:
                        resources.probe_output.write(remaining)

        attempt(close_probe)
        if resources.frames is not None:
            attempt(resources.frames.close)
        if resources.probe_output is not None:
            attempt(resources.probe_output.close)

        def guest_cleanup():
            if resources.gpio_owned:
                wait_for_condition(
                    lambda: (
                        remote("sh", "-c", "test ! -e /dev/gpio && test ! -e /dev/i2c1", check=False).returncode == 0
                    ),
                    "both device nodes removed",
                    lambda: remote("true", infrastructure=True),
                )
            require(not owned_pids, f"own PIDs still alive: {owned_pids}")
            names = shlex.join(sorted(owned_files))
            remote("sh", "-c", f'rm -f {names} || exit 1; for file in {names}; do test ! -e "$file" || exit 1; done')
            record("Cleanup PASS: own PIDs exited, exact owned files removed; /dev/gpio and /dev/i2c1 absent")

        attempt(guest_cleanup)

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
