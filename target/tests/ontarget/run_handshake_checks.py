"""Live silent-peer/HELLO regression; requires the running QNX guest and QNX build.

uv run python -m target.tests.ontarget.run_handshake_checks --port 18972
"""

import argparse
import hashlib
import socket
import struct
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

from twinbench_core.link import (
    GPIO_COUNT,
    HEADER_SIZE,
    PWM_RANGE,
    CodecError,
    Frame,
    GpioIn,
    GpioOut,
    Hello,
    Notice,
    TimeSync,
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
    tap_count,
    transcript_command,
    vm_accelerator,
    wait_for_condition,
)

HELLO_SECONDS = 5
CLOSE_MARGIN_SECONDS = 3


def receive_frame(peer, deadline):
    data = bytearray()

    def read_to(size):
        while len(data) < size:
            remaining = deadline - time.monotonic()
            require(remaining > 0, "target frame missed observation deadline")
            peer.settimeout(remaining)
            try:
                chunk = peer.recv(size - len(data))
            except TimeoutError as error:
                raise ProductFailure("target frame missed observation deadline") from error
            require(bool(chunk), "target closed the established session")
            data.extend(chunk)

    read_to(HEADER_SIZE)
    read_to(HEADER_SIZE + struct.unpack_from("<H", data, 16)[0])
    try:
        return decode(bytes(data))
    except CodecError as error:
        raise ProductFailure(f"invalid target frame: {error}") from error


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    output = args.output or Path(tempfile.mkdtemp(prefix="twinbench-handshake-"))
    output.mkdir(exist_ok=True)
    report = (output / "report.txt").open("w", buffering=1)
    owned_pids = []
    deployed = False
    gpio_owned = False
    peer = None
    listener = socket.socket()

    def record(text):
        print(text, flush=True)
        report.write(text + "\n")

    def remote(*command, put=(), check=True, infrastructure=False):
        argv = [str(ROOT / "tools/qnx-run.sh")]
        for path in put:
            argv.extend(["--put", str(path)])
        argv.extend(["--", *command])
        return execute_remote(argv, command, record, check=check, infrastructure=infrastructure or bool(put))

    def health():
        remote("true", infrastructure=True)

    def start(binary, arguments):
        pid = int(remote("sh", "-c", f"./{binary} {arguments} >{binary}.log 2>&1 < /dev/null & echo $!").stdout)
        owned_pids.append(pid)
        record(f"Started {binary} pid={pid}")

    def checks():
        nonlocal deployed, gpio_owned, peer
        record(f"HELLO deadline regression, recorded {datetime.now(UTC).isoformat(timespec='seconds')}")
        record(transcript_command("target.tests.ontarget.run_handshake_checks", sys.argv))
        status = subprocess.run(
            [str(ROOT / "tools/qnx-vm.sh"), "status"], text=True, capture_output=True, check=True, timeout=10
        ).stdout
        if vm_accelerator(status) != "tcg":
            raise InfrastructureError("this recorded timing check requires QEMU TCG")
        record(f"QNX 8.0 aarch64le, QEMU TCG; {status.strip()}")
        remote("sh", "-c", "test ! -e /dev/gpio && test ! -e /dev/i2c1", infrastructure=True)
        base = ROOT / "target/build/qnx-aarch64le/qnx"
        binaries = [
            base / "twinbenchd/twinbenchd",
            base / "twinbenchd/test_gpio_wire",
            base / "i2c-twinbench/i2c-twinbench",
            base / "i2c-twinbench/test_i2c",
        ]
        for binary in binaries:
            if not binary.is_file():
                raise InfrastructureError(f"missing build artifact: {binary.relative_to(ROOT)}")
            record(f"sha256 {binary.relative_to(ROOT)} {hashlib.sha256(binary.read_bytes()).hexdigest()}")
        remote("chmod", "+x", *(binary.name for binary in binaries), put=binaries)
        deployed = True
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", args.port))
        listener.listen(1)
        listener.settimeout(10)
        start("i2c-twinbench", "--u1")
        wait_for_condition(lambda: remote("test", "-e", "/dev/i2c1", check=False).returncode == 0, "/dev/i2c1", health)
        start("twinbenchd", f"10.0.2.2 {args.port}")
        gpio_owned = True
        try:
            peer, _ = listener.accept()
        except TimeoutError as error:
            health()
            raise ProductFailure("daemon did not connect to listening peer") from error
        connected_at = time.monotonic()
        gpio = remote("./test_gpio_wire").stdout
        tap = remote("./test_i2c", "error").stdout
        record(f"PASS: {tap_count(gpio)} GPIO and {tap_count(tap)} I2C checks reply before HELLO (bus NAK)")
        peer.settimeout(max(0.001, connected_at + HELLO_SECONDS + CLOSE_MARGIN_SECONDS - time.monotonic()))
        try:
            closed = peer.recv(1)
        except TimeoutError as error:
            health()
            raise ProductFailure("silent TCP peer was not closed by HELLO deadline + margin") from error
        elapsed = time.monotonic() - connected_at
        require(closed == b"", "target sent data before host HELLO")
        require(HELLO_SECONDS - 0.5 <= elapsed <= HELLO_SECONDS + CLOSE_MARGIN_SECONDS, f"close took {elapsed:.3f}s")
        record(f"PASS: zero-byte peer closed after {elapsed:.3f}s (deadline {HELLO_SECONDS}s, margin 3s)")
        peer.close()
        peer = None
        try:
            peer, _ = listener.accept()
        except TimeoutError as error:
            health()
            raise ProductFailure("daemon did not reconnect after HELLO timeout") from error
        begin = time.monotonic()
        peer.settimeout(3)
        peer.sendall(encode(Frame(1, 0, Hello(2, GPIO_COUNT, PWM_RANGE, 7))))
        first = receive_frame(peer, begin + 3)
        require(isinstance(first.payload, Hello) and first.payload.role == 1, "missing target HELLO on reconnect")
        snapshot = [receive_frame(peer, begin + 3) for _ in range(GPIO_COUNT)]
        require(
            all(isinstance(frame.payload, GpioOut) for frame in snapshot)
            and {frame.payload.pin for frame in snapshot if isinstance(frame.payload, GpioOut)}
            == set(range(GPIO_COUNT)),
            "reconnected session lacks full GPIO snapshot",
        )
        record(f"PASS: reconnect accepted host HELLO and returned HELLO + 28 pins in {time.monotonic() - begin:.6f}s")
        peer.sendall(encode(Frame(2, 0, TimeSync(0, 123))))
        sync = receive_frame(peer, time.monotonic() + 3)
        require(sync.seq == 2 and sync.payload == TimeSync(1, 123), "missing TIME_SYNC response")
        due = sync.t_ns + (HELLO_SECONDS + 1) * 1_000_000_000
        peer.sendall(encode(Frame(3, due, GpioIn(18, 1))))
        idle_at = time.monotonic()
        applied = receive_frame(peer, time.monotonic() + HELLO_SECONDS + CLOSE_MARGIN_SECONDS)
        idle_seconds = time.monotonic() - idle_at
        require(
            isinstance(applied.payload, Notice) and applied.payload.related_seq == 3 and applied.t_ns >= due,
            "future GPIO input did not certify session survival beyond HELLO deadline",
        )
        require(idle_seconds > HELLO_SECONDS, "observation did not cover idle beyond HELLO deadline")
        peer.sendall(encode(Frame(4, 0, TimeSync(0, 456))))
        sync = receive_frame(peer, time.monotonic() + 3)
        require(sync.seq == 4 and sync.payload == TimeSync(1, 456), "established session did not survive idle")
        record(f"PASS: established session survives {idle_seconds:.3f}s idle; same socket answers TIME_SYNC")
        daemon_log = remote("cat", "twinbenchd.log").stdout
        require(
            daemon_log.count("TB_LINK_HELLO_TIMEOUT timeout_ns=5000000000 INCONCLUSIVE session closed") == 1,
            "missing or duplicate HELLO timeout diagnostic",
        )
        require(daemon_log.count("TB_LINK_CONNECTED") == 2, "unexpected extra reconnect")

    def cleanup(attempt):
        def stop(pid):
            remote("kill", str(pid), check=False)
            wait_for_condition(
                lambda: remote("kill", "-0", str(pid), check=False).returncode != 0, f"PID {pid} exit", health
            )
            owned_pids.remove(pid)

        for pid in list(reversed(owned_pids)):
            attempt(lambda pid=pid: stop(pid))
        if peer is not None:
            attempt(peer.close)
        attempt(listener.close)
        if deployed:
            attempt(lambda: (output / "twinbenchd.log").write_text(remote("cat", "twinbenchd.log").stdout))
            if gpio_owned:
                attempt(lambda: remote("sh", "-c", "test ! -e /dev/gpio && test ! -e /dev/i2c1"))
            attempt(lambda: require(not owned_pids, f"own processes still alive: {owned_pids}"))
            attempt(
                lambda: remote(
                    "rm",
                    "-f",
                    "twinbenchd",
                    "i2c-twinbench",
                    "test_i2c",
                    "test_gpio_wire",
                    "twinbenchd.log",
                    "i2c-twinbench.log",
                    "run.sh",
                    infrastructure=True,
                )
            )

    try:
        return run_with_verdict(checks, cleanup, record)
    finally:
        report.close()


if __name__ == "__main__":
    sys.exit(main())
