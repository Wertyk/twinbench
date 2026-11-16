"""Live unchanged QNX I2C samples through twinbench sim.

uv run python -m target.tests.ontarget.run_i2c_sample_checks --report /tmp/i2c-samples.txt
The reviewer owns VM startup. Only this runner's PIDs are stopped.
"""

import argparse
import ast
import re
import shlex
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

from twinbench_core.link import Frame, I2cRequest
from twinbench_core.models import (
    Bh1750,
    Bh1750State,
    I2cReply,
    Lcd1602,
    Lcd1602Display,
    Lcd1602State,
    Sht3x,
    Sht3xState,
)

from .live_samples import SAMPLES, SimLog, runner_remote, sample_provenance, start_sample
from .run_gpio_checks import (
    ROOT,
    InfrastructureError,
    require,
    run_with_verdict,
    runner_error,
    rx,
    transcript_command,
    vm_accelerator,
    wait_for_condition,
)

KINDS = {"sht3x": "temp-humidity-sht3x", "bh1750": "light-sensor-bh-1750", "lcd1602": "lcd-1602"}
VALUES = {"sht3x": ((22.5, 65.0), (31.25, 65.0)), "bh1750": ((123.0,), (456.0,))}
NAMES = {"sht3x": "climate", "bh1750": "light", "lcd1602": "lcd"}
# The driver's local RPC deadline is 3 seconds; allow guest/SSH scheduling too.
ERROR_EXIT_SECONDS = 8


def redact(text, paths=()):
    replacements = {}
    for path in paths:
        path = Path(path).absolute()
        try:
            display = str(path.resolve().relative_to(ROOT.resolve()))
        except ValueError:
            display = path.name
        for source in (path, path.resolve()):
            replacements[str(source)] = display
    for path, display in ((ROOT, "."), (Path.home(), "~")):
        for source in (path, path.resolve()):
            replacements[str(source)] = display
    # The macOS temporary root identifies the host. Shared /tmp paths can also
    # belong to the guest; redact only explicitly supplied host paths there.
    temporary = Path(tempfile.gettempdir())
    if temporary.resolve() != Path("/tmp").resolve():
        for source in (temporary, temporary.resolve()):
            replacements[str(source)] = "<host-tmp>"
    for source in sorted(replacements, key=len, reverse=True):
        text = re.sub(re.escape(source) + r"(?=$|[/\s'\"),:])", lambda _, display=replacements[source]: display, text)
    return text


def write_record(report, text, *, paths=()):
    text = redact(text, paths)
    print(text, flush=True)
    report.write(text.rstrip() + "\n")


def record_cli_summary(frames, record):
    record(f"Full CLI observations retained in --output: {frames.path.name}")


def i2c_row(row):
    match = re.fullmatch(r"t_ns=(\d+) (RX|TX) (I2C_XFER_REQ|I2C_XFER_RESP) seq=(\d+) (.+)", row["line"])
    if match:
        call = ast.parse(match[5], mode="eval").body
        if not isinstance(call, ast.Call) or call.args:
            raise InfrastructureError("cannot parse CLI I2C payload")
        row.update(
            event="frame",
            direction=match[2].lower(),
            type=match[3],
            t_ns=int(match[1]),
            seq=int(match[4]),
            fields={item.arg: ast.literal_eval(item.value) for item in call.keywords},
        )
    if row["event"] == "display" and " lines=" in row["line"]:
        match = re.search(r" lines=(.+) backlight=([01])$", row["line"])
        if match is None:
            raise InfrastructureError("cannot parse CLI LCD display")
        row["lines"] = ast.literal_eval(match[1])
        row["backlight"] = bool(int(match[2]))
    return row


class I2cLog(SimLog):
    def rows(self):
        return [i2c_row(row) for row in super().rows()]


def reference_data(kind, values):
    if kind == "sht3x":
        model = Sht3x(temperature_c=values[0], humidity_pct=values[1])
        request = I2cRequest(model.bus, model.address, 1, 6, b"\x2c\x06")
        _, effects = model.step(Sht3xState(), Frame(1, 1, request), 1)
    else:
        model = Bh1750(illuminance_lux=values[0])
        request = I2cRequest(model.bus, model.address, 1, 2, b"\x10")
        _, effects = model.step(Bh1750State(), Frame(1, 1, request), 1)
    data = next(effect.payload.data for effect in effects if isinstance(effect, I2cReply))
    raw = int.from_bytes(data[:2], "big")
    if kind == "sht3x":
        require(
            abs(-45 + 175 * raw / 65535 - values[0]) <= 175 / (2 * 65535),
            "SHT3x reference exceeds temperature quantization",
        )
        require(
            abs(100 * int.from_bytes(data[3:5], "big") / 65535 - values[1]) <= 100 / (2 * 65535),
            "SHT3x reference exceeds humidity quantization",
        )
    else:
        require(0 <= raw / 1.2 - values[0] < 1 / 1.2, "BH1750 reference exceeds count quantization")
    return data


def sample_numbers(kind, data) -> tuple[float, ...]:
    raw = int.from_bytes(data[:2], "big")
    if kind == "sht3x":
        # The pinned sample uses float and printf %.2f; tolerance includes its rounding.
        return -45 + 175 * raw / 65535, 100 * int.from_bytes(data[3:5], "big") / 65535
    return (int(raw / 1.2),)


def transactions(rows):
    require(not any(row["event"] == "protocol_error" for row in rows), "sim model/protocol failure")
    if any(row["event"] == "seq_gap" for row in rows):
        raise InfrastructureError("incomplete I2C observations (sequence gap)")
    requests = rx(rows, "I2C_XFER_REQ")
    replies = [row for row in rows if row["event"] == "frame" and row.get("type") == "I2C_XFER_RESP"]
    require(len({row["seq"] for row in replies}) == len(replies), "duplicate I2C replies")
    responses = {row["seq"]: row for row in replies}
    require(len({row["seq"] for row in requests}) == len(requests), "duplicate I2C requests")
    require(set(responses) == {row["seq"] for row in requests}, "missing or unsolicited I2C reply")
    return [(request, responses[request["seq"]]) for request in requests]


def sensor_reads(rows):
    return [(request, reply) for request, reply in transactions(rows) if request["fields"]["read_len"]]


def matching_reads(rows, data):
    # A request and its reply may arrive in separate stdout chunks while live.
    return sum(
        row["event"] == "frame" and row.get("type") == "I2C_XFER_RESP" and row["fields"] == {"status": 0, "data": data}
        for row in rows
    )


def validate_sensor(rows, kind, output, record):
    pairs = transactions(rows)
    model = Sht3x() if kind == "sht3x" else Bh1750()
    for request, reply in pairs:
        fields = request["fields"]
        require(
            (fields["bus"], fields["address"], fields["stop"]) == (model.bus, model.address, 1), "wrong I2C binding"
        )
        require(reply["fields"]["status"] == 0, f"{kind}: unexpected I2C error")
    reads = sensor_reads(rows)
    pattern = r"Temp: (-?\d+\.\d+)°C, Humidity: (\d+\.\d+)%" if kind == "sht3x" else r"lux: (\d+)"
    lines = output.splitlines()
    parsed = [re.fullmatch(pattern, line) for line in lines]
    require(bool(lines) and all(parsed), f"{kind}: unexpected sample output: {output}")
    require(len(lines) == len(reads), f"{kind}: sample lines {len(lines)} != completed reads {len(reads)}")
    expected = [reference_data(kind, values) for values in VALUES[kind]]
    stages = []
    for match, (request, reply) in zip(parsed, reads, strict=True):
        data = reply["fields"]["data"]
        require(
            request["fields"]["data"] == b"" and request["fields"]["read_len"] == len(expected[0]),
            f"{kind}: changed sample read transaction",
        )
        require(data in expected, f"{kind}: model returned a value other than host A/B: {data.hex()}")
        stages.append(expected.index(data))
        assert match is not None
        actual = tuple(float(value) for value in match.groups())
        numbers = sample_numbers(kind, data)
        require(all(abs(a - b) <= 0.0051 for a, b in zip(actual, numbers, strict=True)), f"{kind}: wrong sample value")
        record(f"PASS {kind} seq={request['seq']} t_ns={request['t_ns']} raw={data.hex()} sample={actual}")
    require(stages == sorted(stages) and stages.count(0) >= 3 and stages.count(1) >= 3, f"{kind}: A then B not proven")
    record(f"PASS: {kind} host A -> B; {len(lines)} sample lines equal {len(reads)} read transactions")


def lcd_windows():
    text = "C on QNX!" + " " * 16
    return ["".join(text[(pos + i) % len(text)] for i in range(16)) for _ in range(3) for pos in range(len(text))]


def lcd_commands():
    # Pinned sample: six init bytes, padded first row, 3*25 marquee windows, clear.
    commands = [(byte, 0, 0) for byte in (0x33, 0x32, 0x06, 0x0C, 0x28, 0x01)]
    commands += [(0x80, 0, 8), *((ord(char), 1, 8) for char in "Hello, world!".ljust(16))]
    for window in lcd_windows():
        commands += [(0xC0, 0, 8), *((ord(char), 1, 8) for char in window)]
    return [*commands, (1, 0, 0)]


def lcd_writes():
    writes = []
    for byte, mode, backlight in lcd_commands():
        for nibble in (byte & 0xF0, byte << 4 & 0xF0):
            port = mode | nibble | backlight
            writes.extend(bytes((0, value)) for value in (port, port | 4, port & ~4))
    return writes


def validate_lcd(rows, record):
    pairs = transactions(rows)
    writes = lcd_writes()
    require(len(pairs) == len(writes), f"lcd: incomplete sample writes {len(pairs)} != {len(writes)}")
    state = Lcd1602State()
    model = Lcd1602()
    expected_displays = []
    for (request, reply), data in zip(pairs, writes, strict=True):
        payload = I2cRequest(1, model.address, 1, 0, data)
        require(
            request["fields"] == {"bus": 1, "address": model.address, "stop": 1, "read_len": 0, "data": data},
            f"lcd: changed or missing nibble at seq={request['seq']}",
        )
        require(reply["fields"] == {"status": 0, "data": b""}, "lcd: write not acknowledged")
        state, effects = model.step(state, Frame(request["seq"], request["t_ns"], payload), request["t_ns"])
        expected_displays.extend(
            (effect.t_ns, effect.lines, effect.backlight) for effect in effects if isinstance(effect, Lcd1602Display)
        )
    displays = [row for row in rows if row["event"] == "display" and row["device"] == "lcd"]
    require(bool(displays), "lcd: host Display missing")
    require(
        [(row["t_ns"], row["lines"], row["backlight"]) for row in displays] == expected_displays,
        "lcd: host Display differs from complete PCF8574 stream",
    )
    # Independent text checkpoints also catch a corrupted reference/model implementation.
    for index, window in enumerate(lcd_windows()):
        last_write = (6 + 17 + (index + 1) * 17) * 6 - 1
        t_ns = pairs[last_write][0]["t_ns"]
        observed = [row for row in displays if row["t_ns"] <= t_ns]
        require(bool(observed), f"lcd: missing Display at marquee window {index}")
        current = observed[-1]
        require(
            current["lines"] == ("Hello, world!".ljust(16), window) and current["backlight"],
            f"lcd: wrong complete marquee window {index} at t_ns={t_ns}",
        )
        record(f"PASS LCD window={index} t_ns={t_ns} lines={current['lines']!r}")
    require(displays[-1]["lines"] == (" " * 16, " " * 16) and not displays[-1]["backlight"], "lcd: final clear missing")
    record(f"PASS: LCD Hello, world!; all 75 marquee windows C on QNX!; final clear; {len(pairs)} writes")


def await_sample_exit(remote, label, health, *, seconds=ERROR_EXIT_SECONDS):
    wait_for_condition(
        lambda: remote("test", "-s", f"i2c-{label}.status", check=False).returncode == 0,
        f"{label} sample exit",
        health,
        seconds=seconds,
    )
    status = int(remote("cat", f"i2c-{label}.status").stdout.strip())
    return status, remote("cat", f"i2c-{label}.log").stdout


def terminate_sample(remote, label, pid, health):
    remote("kill", "-TERM", str(pid))
    status, output = await_sample_exit(remote, label, health)
    require(status == 0, f"{label}: sample did not exit successfully on SIGTERM")
    return output


def validate_expected_error(status, output, message, record):
    require(
        status != 0 and message in output and "error with devctl:" in output,
        f"expected I2C error was not observed: exit={status}, output={output}",
    )
    record(f"PASS: expected error without hanging; exit={status}; sample says {message!r}")


def validate_missing_model(rows, record):
    pairs = transactions(rows)
    require(
        len(pairs) == 1
        and pairs[0][0]["fields"]["address"] == Bh1750().address
        and pairs[0][1]["fields"] == {"status": 1, "data": b""},
        "absent model did not NAK",
    )
    request, reply = pairs[0]
    record(
        f"PASS: absent model host NAK seq={reply['seq']} t_ns={reply['t_ns']} "
        f"bus={request['fields']['bus']} address=0x{request['fields']['address']:02x} "
        f"status={reply['fields']['status']}"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--vm-status-file", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    output = args.output or Path(tempfile.mkdtemp(prefix="twinbench-i2c-samples-", dir="/tmp"))
    if output.resolve().is_relative_to(ROOT.resolve()):
        parser.error("--output must be outside the repository")
    output.mkdir(exist_ok=True)
    report = (args.report or output / "report.txt").open("w", buffering=1)
    pids, sims, owned_files = [], [], set()
    deployed = False

    record = partial(
        write_record, report, paths=(output, args.report or output / "report.txt", args.vm_status_file or output)
    )

    remote = partial(runner_remote, record=record)

    def health():
        remote("true")

    def stop(pid):
        if remote("kill", "-0", str(pid), check=False).returncode == 0:
            remote("kill", "-TERM", str(pid))
        try:
            wait_for_condition(
                lambda: remote("kill", "-0", str(pid), check=False).returncode != 0,
                f"PID {pid} exit",
                health,
                seconds=5,
                infrastructure=True,
            )
        except InfrastructureError:
            remote("kill", "-KILL", str(pid), check=False)
            wait_for_condition(
                lambda: remote("kill", "-0", str(pid), check=False).returncode != 0,
                f"PID {pid} forced cleanup",
                health,
                infrastructure=True,
            )
            raise
        finally:
            if remote("kill", "-0", str(pid), check=False).returncode != 0:
                pids.remove(pid)

    def start_service(binary, arguments=""):
        owned_files.add(f"i2c-samples-{binary}.log")
        pid = int(
            remote(
                "sh", "-c", f"./{binary} {arguments} >i2c-samples-{binary}.log 2>&1 < /dev/null & echo $!"
            ).stdout.strip()
        )
        pids.append(pid)
        return pid

    def launch(label, binary):
        owned_files.update(f"i2c-{label}.{suffix}" for suffix in ("pid", "status", "log"))
        owned_files.add(f"i2c-{label}-supervisor.pid")
        return start_sample(remote, label, binary, pids, record, prefix="i2c")

    def begin(kind):
        frames = I2cLog(output / f"{kind}-{len(sims)}.log")
        sink = frames.path.open("ab", buffering=0)
        command = ["uv", "run", "twinbench", "sim", "--bench", f"scenarios/{kind}.toml", "--port", str(args.port)]
        record(f"$ {shlex.join(command)}")
        sim = subprocess.Popen(
            command, cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        )
        sims.append((sim, frames, sink))
        frames.attach(sim, sink, health)
        rows = frames.wait(lambda rs: any("Listening on" in r["line"] for r in rs), "sim listener", infrastructure=True)
        match = re.search(r"127\.0\.0\.1:(\d+)", next(r["line"] for r in rows if "Listening on" in r["line"]))
        if match is None:
            raise InfrastructureError("cannot parse sim port")
        daemon = start_service("twinbenchd", f"10.0.2.2 {match[1]}")
        frames.wait(lambda rs: any("BENCH_READY" in r["line"] for r in rs), "sim snapshot")
        driver = start_service("i2c-twinbench", "--u1")
        wait_for_condition(lambda: remote("test", "-e", "/dev/i2c1", check=False).returncode == 0, "/dev/i2c1", health)
        remote("ls", "-l", "/dev/i2c1")
        return sim, frames, sink, daemon, driver

    def send(sim, command):
        record(f"sim stdin: {command}")
        if sim.stdin is None:
            raise InfrastructureError("missing sim stdin")
        sim.stdin.write((command + "\n").encode())
        sim.stdin.flush()

    def finish(sim, frames, sink):
        send(sim, "quit")
        remaining, _ = sim.communicate(timeout=10)
        sink.write(remaining)
        rows = frames.rows()
        require(sim.returncode == 0, "sim did not complete")
        require(any("OBSERVATION_COMPLETE" in r["line"] for r in rows), "missing final target barrier")
        return rows

    def devices_absent():
        wait_for_condition(
            lambda: remote("sh", "-c", "test ! -e /dev/gpio && test ! -e /dev/i2c1", check=False).returncode == 0,
            "both device nodes removed",
            health,
            infrastructure=True,
        )

    def end_bench(child, supervisor, driver, daemon):
        for binary in ("twinbenchd", "i2c-twinbench"):
            remote("cat", f"i2c-samples-{binary}.log")
        for pid in (child, supervisor, driver, daemon):
            stop(pid)
        devices_absent()

    def checks():
        nonlocal deployed
        record(
            f"TwinBench I2C sample evidence — live checks, recorded {datetime.now(UTC).isoformat(timespec='seconds')}"
        )
        record(transcript_command("target.tests.ontarget.run_i2c_sample_checks", sys.argv))
        status = (
            args.vm_status_file.read_text()
            if args.vm_status_file
            else subprocess.run(
                [str(ROOT / "tools/qnx-vm.sh"), "status"],
                cwd=ROOT,
                text=True,
                capture_output=True,
                check=True,
                timeout=10,
            ).stdout
        )
        record(f"$ tools/qnx-vm.sh status\n{status.strip()}")
        record(f"QNX 8.0 aarch64le; QEMU {vm_accelerator(status).upper()}; no timing accuracy claim")
        record("Ideal sensor conversion, no latency/noise; LCD text/PCF8574 interface, no electrical timing model.")
        remote("uname", "-a")
        remote("sh", "-c", "test ! -e /dev/gpio && test ! -e /dev/i2c1")
        paths = [
            SAMPLES / "common/config.mk",
            SAMPLES / "common/rpi_i2c/Makefile",
            SAMPLES / "common/rpi_i2c/rpi_i2c.c",
            SAMPLES / "common/rpi_i2c/public/rpi_i2c.h",
            SAMPLES / "common/rpi_i2c/build/aarch64le-debug/librpi_i2c.a",
        ]
        binaries = [
            Path("target/build/qnx-aarch64le/qnx/twinbenchd/twinbenchd"),
            Path("target/build/qnx-aarch64le/qnx/i2c-twinbench/i2c-twinbench"),
        ]
        record(
            "Build: make all (the sample Makefile's existing all target); lcd-1602's default make target "
            "builds only librpi_i2c.a, so all is needed to build its executable."
        )
        for binary in KINDS.values():
            directory = SAMPLES / binary / "c"
            command = ["tools/qnx-container.sh", "exec", "make", "-C", str(directory), "all"]
            result = subprocess.run(command, cwd=ROOT, text=True, capture_output=True, timeout=120)
            record(f"$ {shlex.join(command)}\n{result.stdout}{result.stderr}")
            if result.returncode:
                raise InfrastructureError("sample make all failed")
            paths.extend((directory / "Makefile", directory / "src" / f"{binary}.c"))
            binaries.append(directory / "build/aarch64le-debug" / binary)
        sample_provenance(paths, binaries, record)
        owned_files.update(path.name for path in binaries)
        deployed = True
        remote("chmod", "+x", *(path.name for path in binaries), put=[ROOT / path for path in binaries])
        for kind in ("sht3x", "bh1750", "lcd1602"):
            sim, frames, sink, daemon, driver = begin(kind)
            child = supervisor = None
            if kind != "lcd1602":
                fields = ("temperature_c", "humidity_pct") if kind == "sht3x" else ("illuminance_lux",)
                for stage, values in enumerate(VALUES[kind]):
                    for field, value in zip(fields, values, strict=True):
                        text = f"CONFIG {NAMES[kind]} {field}={value}"
                        begin_row = len(frames.rows())
                        send(sim, f"set {NAMES[kind]} {field} {value}")
                        frames.wait(
                            lambda rs, text=text, begin_row=begin_row: any(text in r["line"] for r in rs[begin_row:]),
                            text,
                        )
                    if stage == 0:
                        child, supervisor = launch(kind, KINDS[kind])
                    data = reference_data(kind, values)
                    frames.wait(
                        lambda rs, data=data: matching_reads(rs, data) >= 3, f"{kind} stage {stage} three readings"
                    )
                assert child is not None
                output_text = terminate_sample(remote, kind, child, health)
                (output / f"{kind}-sample.log").write_text(output_text)
                rows = finish(sim, frames, sink)
                validate_sensor(rows, kind, output_text, record)
            else:
                child, supervisor = launch(kind, KINDS[kind])
                frames.wait(
                    lambda rs: len(rx(rs, "I2C_XFER_REQ")) >= len(lcd_writes()), "complete LCD sample", seconds=240
                )
                exit_status, output_text = await_sample_exit(remote, kind, health)
                (output / f"{kind}-sample.log").write_text(output_text)
                require(exit_status == 0, "lcd sample failed")
                validate_lcd(finish(sim, frames, sink), record)
            assert child is not None and supervisor is not None
            end_bench(child, supervisor, driver, daemon)
        # A bench with SHT3x has no model at BH1750's address: initial write NAK.
        sim, frames, sink, daemon, driver = begin("sht3x")
        child, supervisor = launch("missing", KINDS["bh1750"])
        started = time.monotonic()
        exit_status, text = await_sample_exit(remote, "missing", health)
        (output / "missing-sample.log").write_text(text)
        record(f"Missing-model sample exit: elapsed_s={time.monotonic() - started:.6f} limit_s={ERROR_EXIT_SECONDS}")
        rows = finish(sim, frames, sink)
        validate_missing_model(rows, record)
        validate_expected_error(exit_status, text, "Failed to write byte", record)
        end_bench(child, supervisor, driver, daemon)
        sim, frames, sink, daemon, driver = begin("bh1750")
        child, supervisor = launch("disconnected", KINDS["bh1750"])
        frames.wait(
            lambda rs: matching_reads(rs, reference_data("bh1750", (100.0,))) >= 3, "BH1750 ready before disconnect"
        )
        finish(sim, frames, sink)
        started = time.monotonic()
        exit_status, text = await_sample_exit(remote, "disconnected", health)
        (output / "disconnected-sample.log").write_text(text)
        record(f"Disconnected sample exit: elapsed_s={time.monotonic() - started:.6f} limit_s={ERROR_EXIT_SECONDS}")
        validate_expected_error(exit_status, text, "Failed to read lux", record)
        end_bench(child, supervisor, driver, daemon)
        record(
            "Not covered (no models): adafruit-imu-bno055, imu-icm20948, sn3218a-rgb-led, "
            "pcf8591-ggboard, pcf8591-10kpot, pcf8591-10kpot-led-control; "
            "see README.md#official-sample-compatibility for the full compatibility matrix"
        )

    def cleanup(attempt):
        for pid in list(reversed(pids)):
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
            attempt(lambda frames=frames: record_cli_summary(frames, record))
            attempt(frames.close)
            attempt(sink.close)
        if deployed:

            def guest_cleanup():
                devices_absent()
                require(not pids, f"own PIDs remain: {pids}")
                remote("rm", "-f", "run.sh", *sorted(owned_files))
                record(f"Cleanup: tracked guest PIDs remaining={pids}; /dev/gpio and /dev/i2c1 absent checked")

            attempt(guest_cleanup)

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
        print(f"INCONCLUSIVE: {redact(str(runner_error(error)))}", file=sys.stderr)
        sys.exit(2)
