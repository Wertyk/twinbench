"""Live TX overflow/reconnect check: uv run python -m target.tests.ontarget.run_tx_overflow.

Uses the reviewer's running QNX guest. Only the daemon PID started here is stopped.
"""

import argparse
import hashlib
import re
import socket
import subprocess
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

from twinbench_core.link import (
    GPIO_COUNT,
    HEADER_SIZE,
    MAX_PAYLOAD,
    PWM_RANGE,
    Frame,
    GpioOut,
    Hello,
    Pwm,
    TimeSync,
    Type,
    decode,
    encode,
)

from .run_gpio_checks import (
    ROOT,
    InfrastructureError,
    ProductFailure,
    execute_remote,
    require,
    run_with_verdict,
    vm_accelerator,
    wait_for_condition,
)


def read_frame(peer):
    deadline = time.monotonic() + 10

    def exact(size):
        data = bytearray()
        while len(data) < size:
            remaining = deadline - time.monotonic()
            require(remaining > 0, "target frame deadline expired")
            peer.settimeout(remaining)
            chunk = peer.recv(size - len(data))
            require(bool(chunk), "target disconnected before completing a frame")
            data.extend(chunk)
        return data

    header = exact(HEADER_SIZE)
    size = int.from_bytes(header[16:18], "little")
    require(size <= MAX_PAYLOAD, "target sent an oversized frame")
    return decode(bytes(header + exact(size)))


def handshake(peer, *, preserved=False):
    peer.sendall(encode(Frame(0, 0, Hello(2, GPIO_COUNT, PWM_RANGE, 3))))
    hello = read_frame(peer)
    require(isinstance(hello.payload, Hello) and hello.payload.role == 1, "target HELLO missing")
    for pin in range(GPIO_COUNT):
        frame = read_frame(peer)
        require(frame.seq == (hello.seq + pin + 1) % 2**32, "snapshot sequence gap")
        require(isinstance(frame.payload, GpioOut) and frame.payload.pin == pin, "invalid GPIO snapshot")
        if preserved and pin == 16:
            require(frame.payload == GpioOut(16, 1, 1, 0), "sample's GPIO state was not preserved")
    if preserved:
        frame = read_frame(peer)
        require(frame.payload == Pwm(16, PWM_RANGE, 512, 50, 1), "sample's PWM state was not preserved")
    return hello


def drain_closed(peer):
    """Drain the closed old session, including its earlier transport-owned bytes."""
    data = bytearray()
    deadline = time.monotonic() + 10
    while True:
        remaining = deadline - time.monotonic()
        require(remaining > 0, "overflowed target session did not close")
        peer.settimeout(remaining)
        try:
            chunk = peer.recv(65536)
        except ConnectionResetError:
            return data
        if not chunk:
            return data
        data.extend(chunk)


def validate_old_prefix(data, start_seq, first_failed_seq):
    """Check the counted prefix after the consumed HELLO/GPIO snapshot, including wrap."""
    remaining = bytes(data)
    limit = (first_failed_seq - start_seq) % 2**32
    require(limit < 2**31, "first rejected seq precedes the consumed snapshot")
    expected = start_seq
    count = 0
    last = None
    while len(remaining) >= 8:
        seq = int.from_bytes(remaining[4:8], "little")
        require(seq == expected, "old session has a sequence gap")
        require((seq - start_seq) % 2**32 < limit, "frame at/after the first rejected seq escaped")
        if len(remaining) < HEADER_SIZE:
            break
        size = HEADER_SIZE + int.from_bytes(remaining[16:18], "little")
        require(size <= HEADER_SIZE + MAX_PAYLOAD, "oversized buffered target frame")
        if len(remaining) < size:
            break
        frame = decode(remaining[:size])
        require(not isinstance(frame.payload, TimeSync), "unsolicited TIME_SYNC in the old session")
        remaining = remaining[size:]
        last = seq
        count += 1
        expected = (expected + 1) % 2**32
    return count, last, len(remaining)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    report_path = args.report or Path(tempfile.mkdtemp(prefix="twinbench-tx-overflow-")) / "report.txt"
    report = report_path.open("w", buffering=1)
    print(f"Live evidence directory: {report_path.parent.name}", flush=True)

    def record(text):
        print(text, flush=True)
        report.write(text + "\n")

    def remote(*command, put=(), check=True, infrastructure=False):
        argv = [str(ROOT / "tools/qnx-run.sh")]
        for path in put:
            argv.extend(["--put", str(path)])
        argv.extend(["--", *command])
        return execute_remote(argv, command, record, check=check, infrastructure=infrastructure or bool(put))

    listener = socket.socket()
    peers = []
    daemon = None
    deployed = False

    def checks():
        nonlocal daemon, deployed
        record(f"TwinBench TX overflow evidence — live run, recorded {datetime.now(UTC).isoformat(timespec='seconds')}")
        status = subprocess.run(
            [str(ROOT / "tools/qnx-vm.sh"), "status"], capture_output=True, text=True, timeout=10, check=True
        ).stdout
        record(f"Target: QNX 8.0 aarch64le, QEMU {vm_accelerator(status).upper()} (live, no timing accuracy claim)")
        remote("test", "!", "-e", "/dev/gpio", infrastructure=True)
        directory = ROOT / "target/build/qnx-aarch64le/qnx/twinbenchd"
        binaries = [directory / name for name in ("twinbenchd", "test_tx_overflow")]
        if not all(path.is_file() for path in binaries):
            raise InfrastructureError("build twinbenchd and test_tx_overflow before running")
        for path in binaries:
            record(f"sha256 {path.relative_to(ROOT)} {hashlib.sha256(path.read_bytes()).hexdigest()}")
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
        listener.bind(("127.0.0.1", args.port))
        listener.listen(4)
        listener.settimeout(10)
        port = listener.getsockname()[1]
        remote("chmod", "+x", "twinbenchd", "test_tx_overflow", put=binaries)
        deployed = True
        result = remote("sh", "-c", f"./twinbenchd 10.0.2.2 {port} >tx-overflow-daemon.log 2>&1 < /dev/null & echo $!")
        daemon = int(result.stdout.strip())
        record(f"Started daemon pid={daemon}")
        peer, _ = listener.accept()
        peers.append(peer)
        first = handshake(peer)
        record(f"PASS: first HELLO seq={first.seq}; stopped reading TCP")
        client = remote("./test_tx_overflow")
        require("PASS: 20000 pull changes" in client.stdout, "GPIO/PWM stress client did not complete")
        daemon_log = remote("cat", "tx-overflow-daemon.log").stdout
        match = re.search(
            r"TB_LINK_TX_OVERFLOW dropped=([0-9]+) first_seq=([0-9]+) type=([0-9]+) INCONCLUSIVE", daemon_log
        )
        if match is None:
            raise ProductFailure("TX overflow was not disclosed as INCONCLUSIVE")
        require(int(match[1]) > 0, "TX overflow did not count its loss")
        first_failed_seq = int(match[2])
        require(int(match[3]) in (Type.GPIO_OUT, Type.NOTICE), "first loss is not a counted GPIO observation")
        require("TB_LINK_DISCONNECTED" in daemon_log, "overflow did not use normal disconnect handling")
        buffered = drain_closed(peer)
        start_seq = (first.seq + 1 + GPIO_COUNT) % 2**32
        count, last, trailing = validate_old_prefix(buffered, start_seq, first_failed_seq)
        prefix_last = last if last is not None else (start_seq - 1) % 2**32
        record(
            f"PASS: old session closed; continuous counted prefix start={first.seq} "
            f"frames={1 + GPIO_COUNT + count} last={prefix_last} first_rejected={first_failed_seq} "
            f"buffered_after_snapshot={count} trailing_bytes={trailing}; "
            "no decoded/header seq at/after rejection"
        )
        record("Old session TIME_SYNC suppression is not measured by this runner; no post-disconnect marker is sent.")
        peer.close()
        peer, _ = listener.accept()
        peers.append(peer)
        second = handshake(peer, preserved=True)
        require(second.seq > first.seq, "core lifetime sequence was reset")
        marker = Frame(50000, 0, TimeSync(0, 123456))
        peer.sendall(encode(marker))
        reply = read_frame(peer)
        require(reply.seq == marker.seq and reply.payload == TimeSync(1, 123456), "new session cannot synchronize")
        remote("kill", "-0", str(daemon))
        record(f"PASS: same daemon reconnected, HELLO seq={second.seq}; GPIO/PWM preserved and TIME_SYNC restored")

    def cleanup(attempt):
        for peer in peers:
            attempt(peer.close)
        attempt(listener.close)
        if daemon is not None:
            attempt(lambda: remote("kill", str(daemon)))
            attempt(
                lambda: wait_for_condition(
                    lambda: remote("test", "!", "-e", "/dev/gpio", check=False).returncode == 0,
                    "/dev/gpio removal",
                    lambda: remote("true", infrastructure=True),
                )
            )
        if deployed:
            attempt(lambda: remote("rm", "-f", "twinbenchd", "test_tx_overflow", "tx-overflow-daemon.log", "run.sh"))

    try:
        return run_with_verdict(checks, cleanup, record)
    finally:
        report.close()


if __name__ == "__main__":
    raise SystemExit(main())
