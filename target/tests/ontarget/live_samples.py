"""Shared stock-sample launch, CLI observation and provenance helpers."""

import hashlib
import re
import shlex
import subprocess
import time
from pathlib import Path

from .run_gpio_checks import (
    ROOT,
    InfrastructureError,
    LiveLog,
    ProductFailure,
    execute_remote,
    require,
    wait_for_condition,
)

SAMPLES = Path("third_party/qnx/rpi-hw-samples")
LAUNCH_MAX_SECONDS = 5


def runner_remote(*command, record, put=(), check=True):
    """Runner housekeeping is infrastructure; product verdicts use require()."""
    argv = [str(ROOT / "tools/qnx-run.sh")]
    for path in put:
        argv.extend(["--put", str(path)])
    argv.extend(["--", *command])
    return execute_remote(argv, command, record, check=check, infrastructure=True)


def sample_launch_command(kind, binary, *, prefix="pwm", arguments=()):
    invocation = shlex.join([f"./{binary}", *arguments])
    body = (
        f"{invocation} >{prefix}-{kind}.log 2>&1 < /dev/null & child=$!; "
        f'echo "$child" >{prefix}-{kind}.pid; wait "$child"; echo $? >{prefix}-{kind}.status'
    )
    # QNX sh retains saved stdout/stderr as fd 11/12 around a redirected
    # compound subshell. Exec a separate shell to close those SSH pipe copies.
    return (
        f"sh -c {shlex.quote(body)} < /dev/null > /dev/null 2>&1 & supervisor=$!; "
        f'echo "$supervisor" >{prefix}-{kind}-supervisor.pid; echo "$supervisor"'
    )


def start_sample(
    remote, kind, binary, own_pids, record, *, now=time.monotonic, prefix="pwm", arguments=(), on_launched=None
):
    supervisor_file, child_file = f"{prefix}-{kind}-supervisor.pid", f"{prefix}-{kind}.pid"
    remote("rm", "-f", supervisor_file, child_file, f"{prefix}-{kind}.status")
    started = now()
    try:
        try:
            remote("sh", "-c", sample_launch_command(kind, binary, prefix=prefix, arguments=arguments))
        finally:
            elapsed = now() - started
            record(f"Launch {binary}: elapsed_s={elapsed:.6f} limit_s={LAUNCH_MAX_SECONDS}")
        if elapsed >= LAUNCH_MAX_SECONDS:
            raise InfrastructureError(f"{kind}: runner launch exceeded {LAUNCH_MAX_SECONDS}s")
        if on_launched is not None:
            on_launched()
    finally:
        # Recover PIDs even if launching timed out or returned too slowly.
        for path in (supervisor_file, child_file):
            result = remote("cat", path, check=False)
            if result.returncode == 0:
                pid = int(result.stdout.strip())
                if pid not in own_pids:
                    own_pids.append(pid)
    wait_for_condition(
        lambda: remote("test", "-s", child_file, check=False).returncode == 0,
        "sample PID",
        lambda: remote("true"),
        infrastructure=True,
    )
    child = int(remote("cat", child_file).stdout.strip())
    if child not in own_pids:
        own_pids.append(child)
    record(f"Started {binary} pid={child}")
    return child, int(remote("cat", supervisor_file).stdout.strip())


def check_sample_exit(remote, kind, *, prefix="pwm"):
    require(remote("cat", f"{prefix}-{kind}.status").stdout.strip() == "0", f"{kind}: sample did not exit successfully")


def sim_row(line):
    """Adapt CLI observations to LiveLog; networking and models stay in sim."""
    row = {"event": "line", "line": line}
    if line.startswith("ERROR "):
        if "SEQ_GAP" in line:
            row["event"] = "seq_gap"
        elif any(code in line for code in ("BAD_FRAME", "TARGET_TIME_REVERSED", "MODEL_ERROR", "SNAPSHOT_ORDER")):
            row["event"] = "protocol_error"
        else:
            raise InfrastructureError(f"sim could not complete observations: {line}")
    match = re.fullmatch(r"t_ns=(\d+) RX ([A-Z_]+) seq=(\d+) (.+)", line)
    if match:
        row.update(event="frame", direction="rx", type=match[2], t_ns=int(match[1]), seq=int(match[3]))
        row["fields"] = {key: int(value) for key, value in re.findall(r"(\w+)=(-?\d+)", match[4])}
    match = re.fullmatch(r"t_ns=(\d+) DISPLAY (\w+) (.+)", line)
    if match:
        row.update(
            event="display", t_ns=int(match[1]), device=match[2], fields=dict(re.findall(r"(\w+)=(\S+)", match[3]))
        )
    return row


class SimLog(LiveLog):
    def rows(self):
        rows = [
            sim_row(line.rstrip()) for line in self.path.read_text().splitlines(keepends=True) if line.endswith("\n")
        ]
        if any(row["line"].startswith("ERROR MODEL_ERROR") for row in rows):
            raise ProductFailure("sim reported MODEL_ERROR; see CLI observations")
        return rows

    def wait(self, *args, **kwargs):
        try:
            return super().wait(*args, **kwargs)
        except InfrastructureError:
            # A CLI may exit immediately after reporting a product failure.
            if self.probe is not None and self.probe.poll() is not None and self.probe.stdout is not None:
                remaining = self.probe.stdout.read()
                if self.sink is not None:
                    self.sink.write(remaining)
                    self.sink.flush()
                if any(row["event"] == "protocol_error" for row in self.rows()):
                    raise ProductFailure("sim reported a model or protocol failure; see CLI observations") from None
            raise


def sample_provenance(paths, binaries, record):
    def git(*args):
        return subprocess.run(
            ["git", "-C", str(SAMPLES), *args], cwd=ROOT, text=True, capture_output=True, check=True
        ).stdout

    revision = git("log", "-1", "--format=%H").strip()
    pinned = re.search(r'^SAMPLES_SHA="([a-f0-9]{40})"', (ROOT / "scripts/fetch-qnx-deps.sh").read_text(), re.MULTILINE)
    if pinned is None or revision != pinned[1] or git("diff", "HEAD", "--"):
        raise InfrastructureError("official samples must be unchanged at the pinned revision")
    record(f"Official samples: github.com/qnx/Raspberry-Pi-Hardware-Component-Samples @ {revision}; tracked diff empty")
    for path in [*paths, *binaries]:
        if not (ROOT / path).is_file():
            raise InfrastructureError(f"build artifact/source missing: {path}")
        record(f"sha256 {path} {hashlib.sha256((ROOT / path).read_bytes()).hexdigest()}")
    return binaries
