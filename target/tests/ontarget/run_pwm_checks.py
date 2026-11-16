"""Live unmodified PWM samples through the actual twinbench sim CLI.

Build with tools/qnx-build.sh and the official Makefiles first. Run:
uv run python -m target.tests.ontarget.run_pwm_checks --report /tmp/pwm-live.txt
The reviewer owns VM startup; this runner stops only its own PIDs.
"""

import argparse
import re
import shlex
import struct
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

from twinbench_core.link import PWM_RANGE, Pwm
from twinbench_core.models import PWM_MS, Drv8833, Sg90, Sg90State

from .live_samples import (
    LAUNCH_MAX_SECONDS as LAUNCH_MAX_SECONDS,
)
from .live_samples import (
    SimLog as SimLog,
)
from .live_samples import (
    check_sample_exit as check_sample_exit,
)
from .live_samples import (
    runner_remote as runner_remote,
)
from .live_samples import (
    sample_provenance,
)
from .live_samples import (
    sim_row as sim_row,
)
from .live_samples import (
    start_sample as start_sample,
)
from .run_gpio_checks import (
    ROOT,
    InfrastructureError,
    require,
    run_with_verdict,
    runner_error,
    rx,
    vm_accelerator,
    wait_for_condition,
)

SAMPLES = Path("third_party/qnx/rpi-hw-samples")
# Pinned servo.c / drv8833-motor-driver.c configuration and loop constants.
SERVO_FREQUENCY_HZ = 50
MOTOR_FREQUENCY_HZ = 1000
SERVO_MIN_PERCENT = 2.5
SERVO_MAX_PERCENT = 12.5
SERVO_MAX_ANGLE = 180
SERVO_ANGLE_STEP = 10
MOTOR_SPEED_STEP = 10


def float32(value):
    return struct.unpack("f", struct.pack("f", value))[0]


def percentage_duty(percent):
    return int(float32(percent) * PWM_RANGE / 100)


def sample_pwm(kind, duty=0):
    model, frequency = (Sg90(), SERVO_FREQUENCY_HZ) if kind == "servo" else (Drv8833(), MOTOR_FREQUENCY_HZ)
    return Pwm(model.pin, PWM_RANGE, duty, frequency, PWM_MS)


def servo_reference(duty):
    return Sg90State(pwm=sample_pwm("servo", duty))


def servo_commands():
    # servo.c passes a double expression to a float parameter in rpi_gpio.c.
    angles = (*range(0, SERVO_MAX_ANGLE + 1, SERVO_ANGLE_STEP), *range(SERVO_MAX_ANGLE, -1, -SERVO_ANGLE_STEP))
    return [
        (angle, percentage_duty(SERVO_MIN_PERCENT + angle * (SERVO_MAX_PERCENT - SERVO_MIN_PERCENT) / SERVO_MAX_ANGLE))
        for angle in angles
    ]


def servo_angle_resolution():
    center = next(duty for angle, duty in servo_commands() if angle == SERVO_MAX_ANGLE // 2)
    angle, next_angle = servo_reference(center).angle_deg, servo_reference(center + 1).angle_deg
    if angle is None or next_angle is None:
        raise InfrastructureError("servo calibration reference is unavailable")
    return next_angle - angle


def motor_ramp_commands():
    commands = []
    for percent in (*range(0, 101, MOTOR_SPEED_STEP), *range(100, -1, -MOTOR_SPEED_STEP)):
        direction = "forward" if percent else "coast"
        commands.append((percentage_duty(percent), direction, direction))
    return commands


def motor_tail_commands():
    return [
        (percentage_duty(50), "reverse", "reverse"),
        (0, "coast", "coast"),
        (percentage_duty(30), "forward", "reverse"),
        (0, "coast", "coast"),
        (percentage_duty(30), "reverse", "forward"),
        (0, "coast", "coast"),
        (0, "coast", "coast"),
    ]


def motor_commands():
    # main() in drv8833-motor-driver.c, including setup, every stop and disable.
    return [(0, "coast", "coast"), *motor_ramp_commands(), *motor_tail_commands()]


def motor_levels(right, left, model=None):
    """Pinned direction functions; the left bridge has reversed wiring."""
    model = model or Drv8833()
    bridge = {"forward": (1, 0), "reverse": (0, 1), "coast": (0, 0), "brake": (1, 1)}
    left_levels = bridge[left][::-1] if model.reverse_left else bridge[left]
    return (*bridge[right], *left_levels)


def validate_sample(rows, kind, record):
    """Check the complete command stream and its CLI displays after sample exit."""
    require(not any(row["event"] == "protocol_error" for row in rows), "sim model/protocol failure")
    if any(row["event"] == "seq_gap" for row in rows):
        raise InfrastructureError("link observations are missing (seq gap)")
    pwms = rx(rows, "PWM")
    expected = servo_commands() if kind == "servo" else motor_commands()
    setup = sample_pwm(kind)
    # PWM_SETUP is an observation too; every PWM_DUTY follows, even duplicates.
    duties = [0, *(item[1] if kind == "servo" else item[0] for item in expected)]
    require(len(pwms) == len(duties), f"{kind}: incomplete or extra PWM commands ({len(pwms)} != {len(duties)})")
    for frame, duty in zip(pwms, duties, strict=True):
        require(
            frame["fields"]
            == {
                "pin": setup.pin,
                "range": setup.range,
                "duty": duty,
                "frequency_hz": setup.frequency_hz,
                "mode": setup.mode,
            },
            f"{kind}: PWM differs from the pinned sample: {frame}",
        )
    # Duplicate PWM is silent. Use target time, including the last observation
    # retained for a repeated 180-degree/100% command.
    displays = [row for row in rows if row["event"] == "display" and row["device"] == kind]
    for index, frame in enumerate(pwms[1:]):
        observed = [row for row in displays if row["t_ns"] <= frame["t_ns"]]
        require(bool(observed), f"{kind}: model display missing at seq={frame['seq']}")
        display = observed[-1]
        fields = display["fields"]
        if kind == "servo":
            angle, duty = servo_commands()[index]
            require("angle_deg" in fields and fields["angle_deg"] != "None", "servo: numeric angle missing")
            measured = float(fields["angle_deg"])
            reference = servo_reference(duty)
            pulse = reference.pulse_us
            require(float(fields["pulse_us"]) == pulse, "servo: wrong pulse width")
            require(0 <= angle - measured < servo_angle_resolution(), "servo: angle exceeds one PWM-count error")
            require(measured == reference.angle_deg, "servo: wrong calibrated angle")
            record(
                f"PASS servo seq={frame['seq']} t_ns={frame['t_ns']} duty={duty}/{PWM_RANGE} Hz={setup.frequency_hz} "
                f"intended_deg={angle} angle_deg={measured} pulse_us={pulse}"
            )
        else:
            duty, right, left = motor_commands()[index]
            require(fields.get("right") == right and fields.get("left") == left, f"motor: wrong direction: {fields}")
            require(
                float(fields["right_speed"]) == duty / PWM_RANGE and float(fields["left_speed"]) == duty / PWM_RANGE,
                "motor: wrong normalized speed",
            )
            record(
                f"PASS motor seq={frame['seq']} t_ns={frame['t_ns']} duty={duty}/{PWM_RANGE} Hz={setup.frequency_hz} "
                f"right={right} left={left} speed={duty / PWM_RANGE}"
            )
    record(f"PASS: {kind} complete; {len(pwms)} PWM frames, {len(expected)} sample commands")


def provenance(record):
    paths = [
        SAMPLES / "common/config.mk",
        SAMPLES / "common/rpi_gpio/Makefile",
        SAMPLES / "common/rpi_gpio/rpi_gpio.c",
        SAMPLES / "common/rpi_gpio/build/aarch64le-debug/librpi_gpio.a",
        SAMPLES / "servo/c/Makefile",
        SAMPLES / "servo/c/src/servo.c",
        SAMPLES / "motor-controller/c/Makefile",
        SAMPLES / "motor-controller/c/src/drv8833-motor-driver.c",
    ]
    binaries = [
        Path("target/build/qnx-aarch64le/qnx/twinbenchd/twinbenchd"),
        SAMPLES / "servo/c/build/aarch64le-debug/servo",
        SAMPLES / "motor-controller/c/build/aarch64le-debug/drv8833-motor-driver",
    ]
    return sample_provenance(paths, binaries, record)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--vm-status-file", type=Path)
    parser.add_argument("--output", type=Path, help="New directory for CLI logs (default: temporary)")
    args = parser.parse_args()
    output = args.output or Path(tempfile.mkdtemp(prefix="twinbench-pwm-"))
    output.mkdir(exist_ok=True)
    report = (args.report or output / "report.txt").open("w", buffering=1)
    own_pids = []
    sims = []
    deployed = False
    gpio_owned = False

    def record(text):
        text = text.replace(str(ROOT), "<repo>").replace(str(Path.home()), "<home>")
        print(text, flush=True)
        report.write(text.rstrip() + "\n")

    remote = partial(runner_remote, record=record)

    def stop(pid):
        if remote("kill", "-0", str(pid), check=False).returncode == 0:
            remote("kill", str(pid))
        wait_for_condition(
            lambda: remote("kill", "-0", str(pid), check=False).returncode != 0,
            f"pid {pid} exit",
            lambda: remote("true"),
            infrastructure=True,
        )
        own_pids.remove(pid)

    def checks():
        nonlocal deployed, gpio_owned
        record(f"TwinBench PWM evidence — live checks, recorded {datetime.now(UTC).isoformat(timespec='seconds')}")
        status = (
            args.vm_status_file.read_text()
            if args.vm_status_file
            else subprocess.run(
                [str(ROOT / "tools/qnx-vm.sh"), "status"], cwd=ROOT, text=True, capture_output=True, timeout=10
            ).stdout
        )
        record("$ tools/qnx-vm.sh status" + (" (captured output)" if args.vm_status_file else ""))
        record(status.strip())
        record(f"Target: QNX 8.0 aarch64le, QEMU {vm_accelerator(status).upper()}; no timing accuracy claim")
        record("Models: instantaneous SG90 command; DRV8833 normalized command, no RPM/mechanics/nSLEEP wake-up model")
        remote("uname", "-a")
        remote("test", "!", "-e", "/dev/gpio")
        # Build inside the runner so the transcript proves the stock commands.
        for directory in ("common/rpi_gpio", "servo/c", "motor-controller/c"):
            command = ["tools/qnx-container.sh", "exec", "make", "-C", str(SAMPLES / directory)]
            result = subprocess.run(command, cwd=ROOT, text=True, capture_output=True, timeout=120)
            record(f"$ {shlex.join(command)}\n{result.stdout}{result.stderr}")
            if result.returncode:
                raise InfrastructureError("official sample build did not complete")
        binaries = provenance(record)
        deployed = True
        remote("chmod", "+x", *(path.name for path in binaries), put=[ROOT / path for path in binaries])
        for kind, binary in (("servo", "servo"), ("motor", "drv8833-motor-driver")):
            frames = SimLog(output / f"{kind}-sim.log")
            sink = frames.path.open("ab", buffering=0)
            command = ["uv", "run", "twinbench", "sim", "--bench", f"scenarios/{kind}.toml", "--port", str(args.port)]
            record(f"$ {shlex.join(command)}")
            sim = subprocess.Popen(
                command, cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
            )
            sims.append((sim, frames, sink))
            frames.attach(sim, sink, lambda: remote("true"))
            rows = frames.wait(
                lambda rs: any("Listening on" in r["line"] for r in rs), "sim listener", infrastructure=True
            )
            match = re.search(r"127\.0\.0\.1:(\d+)", next(r["line"] for r in rows if "Listening on" in r["line"]))
            if match is None:
                raise InfrastructureError("cannot parse sim listening port")
            port = int(match[1])
            daemon = int(
                remote(
                    "sh", "-c", f"./twinbenchd 10.0.2.2 {port} >pwm-daemon.log 2>&1 < /dev/null & echo $!"
                ).stdout.strip()
            )
            own_pids.append(daemon)
            gpio_owned = True
            record(f"Started twinbenchd pid={daemon}")
            frames.wait(lambda rs: any("BENCH_READY" in r["line"] for r in rs), "complete sim snapshot")
            child, supervisor = start_sample(remote, kind, binary, own_pids, record)
            # No host stimulus is sent: readiness is proved by the sample PWM.
            frames.wait(lambda rs: bool(rx(rs, "PWM")), "sample PWM_SETUP")
            record(f"PASS: {kind} configured PWM before observations are evaluated")
            expected_count = 1 + len(servo_commands() if kind == "servo" else motor_commands())
            frames.wait(
                lambda rs, count=expected_count: len(rx(rs, "PWM")) >= count,
                "complete sample PWM sequence",
                seconds=100,
            )
            wait_for_condition(
                lambda kind=kind: remote("test", "-s", f"pwm-{kind}.status", check=False).returncode == 0,
                "sample normal exit",
                lambda: remote("true"),
                seconds=30,
                infrastructure=True,
            )
            check_sample_exit(remote, kind)
            remote("cat", f"pwm-{kind}.log")
            if sim.stdin is None:
                raise InfrastructureError("sim command pipe missing")
            sim.stdin.write(b"quit\n")
            sim.stdin.flush()
            remaining, _ = sim.communicate(timeout=10)
            sink.write(remaining)
            rows = frames.rows()
            require(sim.returncode == 0, f"{kind}: sim failed")
            require(any("OBSERVATION_COMPLETE" in row["line"] for row in rows), "final target barrier missing")
            validate_sample(rows, kind, record)
            stop(child)
            stop(supervisor)
            stop(daemon)
            wait_for_condition(
                lambda: remote("test", "!", "-e", "/dev/gpio", check=False).returncode == 0,
                "/dev/gpio removal",
                lambda: remote("true"),
                infrastructure=True,
            )

    def cleanup(attempt):
        for pid in list(reversed(own_pids)):
            attempt(lambda pid=pid: stop(pid))
        for sim, frames, sink in sims:

            def close_sim(sim=sim, sink=sink):
                if sim.poll() is None:
                    sim.terminate()
                if sim.stdout is not None and not sim.stdout.closed:
                    try:
                        remaining, _ = sim.communicate(timeout=5)
                    except subprocess.TimeoutExpired:
                        sim.kill()
                        remaining, _ = sim.communicate(timeout=5)
                        sink.write(remaining)
                        raise InfrastructureError("sim did not stop on SIGTERM") from None
                    sink.write(remaining)

            attempt(close_sim)
            attempt(lambda frames=frames: record(f"CLI observations ({frames.path.name}):\n{frames.path.read_text()}"))
            attempt(frames.close)
            attempt(sink.close)
        if gpio_owned:
            attempt(
                lambda: wait_for_condition(
                    lambda: remote("test", "!", "-e", "/dev/gpio", check=False).returncode == 0,
                    "/dev/gpio removal",
                    lambda: remote("true"),
                    infrastructure=True,
                )
            )
        if deployed:
            attempt(
                lambda: remote(
                    "rm",
                    "-f",
                    "twinbenchd",
                    "servo",
                    "drv8833-motor-driver",
                    "pwm-daemon.log",
                    *(f"pwm-{kind}-supervisor.pid" for kind in ("servo", "motor")),
                    *(f"pwm-{kind}.{suffix}" for kind in ("servo", "motor") for suffix in ("pid", "status", "log")),
                )
            )
        record(f"Cleanup: tracked guest PIDs remaining={own_pids}; /dev/gpio removal checked={gpio_owned}")

    def interruptible_checks():
        try:
            checks()
        except KeyboardInterrupt as error:
            raise InfrastructureError("runner interrupted") from error

    try:
        return run_with_verdict(interruptible_checks, cleanup, record)
    finally:
        report.close()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        print(f"INCONCLUSIVE: {runner_error(error)}", file=sys.stderr)
        sys.exit(2)
