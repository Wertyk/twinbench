# A climate monitor that keeps its heartbeat

These are original QNX applications, written for this example. Both read an
SHT3x at I2C bus 1, address `0x44`, and toggle the heartbeat on GPIO16 with a
nominal 200 ms interval between transitions.
GPIO21 signals a sensor fault.

`climate-naive.c` reads the sensor in its main loop. When the sensor stops
answering, that loop waits for the target's roughly two-second I2C deadline and
the heartbeat stalls. `climate-timeout.c` keeps one joinable sensor worker in
the same foreground process. Its main loop waits at most 150 ms for a result,
raises GPIO21 when the result is missing or invalid, and continues toggling
GPIO16. It keeps only one I2C request in progress and joins its worker when the
loop ends, whether by a stop signal or by a GPIO error. A failed monotonic clock
or a failed mutex or condition-variable call ends the process immediately
instead. The worker inherits a mask blocking SIGINT
and SIGTERM; only main unmasks those signals. Their handler updates a lock-free
atomic flag, which both threads can safely read. `CLIMATE_STOPPED join_ns=...`
confirms the join; the runner requires it to stay below 2.5 s, the two-second
I2C deadline plus scheduling margin.
It does not cancel the blocked I2C call: the worker still reaches the target
deadline. Starting a second I2C transaction would encounter the busy bus; GPIO
provides the independent heartbeat.

The shared `climate.c` uses the SHT3x single-shot command and 15 ms conversion
interval used by the official sample, then decodes the six-byte measurement.
It prints both fields as `CLIMATE temperature_c=... humidity_pct=...`.
This teaching example does not validate the sensor's CRC bytes.

## Build and library provenance

The applications use only the public APIs of the official
[QNX Raspberry Pi Hardware Component Samples](https://github.com/qnx/Raspberry-Pi-Hardware-Component-Samples):
`common/rpi_gpio/public/rpi_gpio.h` and
`common/rpi_i2c/public/rpi_i2c.h`. Those client libraries are Apache-2.0 licensed.
Application code was not copied from the samples. The upstream `librpi_gpio`
source itself includes the proprietary `sys/rpi_gpio.h` during its build inside
`third_party/`. Our application sources see only the public client headers.
Downloaded headers, library sources, archives, SDK files, and built binaries
are not distributed in the repository.

Fetch the pinned dependencies using `scripts/fetch-qnx-deps.sh` if they are
not already present. The build requires the configured QNX SDP container;
from the repository root, one command builds both applications for aarch64le:

```sh
tools/qnx-container.sh exec make -C guide/examples all
```

The Makefile builds the two libraries in `third_party/qnx/rpi-hw-samples/`
through their own Makefiles, then links them statically. The application
compiler uses C17 and `-Wall -Wextra -Wpedantic -Wconversion -Wshadow -Werror`.
Public upstream include directories are marked `-isystem`: the upstream I2C
header uses a zero-length array extension. Application warnings remain errors;
the upstream headers are unchanged. `_POSIX_C_SOURCE=200809L` exposes the
clock, signal and thread APIs. Build output is ignored under
`guide/examples/build/aarch64le/`.

## Reproduce the red/green story

Reserve the running QNX guest, then run from the repository root:

```sh
uv run python -m target.tests.ontarget.run_story_checks --port 18808 --report-dir /tmp/twinbench-story
```

This command builds services and examples, executes real `twinbench run`
commands sequentially, and records `/tmp/twinbench-story/report.txt`.
Use a new report directory on each invocation. The story reports are
`/tmp/twinbench-story/combined/junit.xml` and
`/tmp/twinbench-story/combined/report.html`; calibration reports are under
`/tmp/twinbench-story/calibration/`. `--vm-status-file` supplies captured VM status.
It never starts or stops QEMU. Without an accessible guest it reports
INCONCLUSIVE and exits 2.

| Client | Healthy sensor | Model `silence` |
| --- | --- | --- |
| naive | PASS, host-set value received | FAIL, heartbeat `max_gap` and alarm deadline exceeded |
| timeout | PASS, host-set value received | PASS, heartbeat continues and alarm rises |

The calibration phase first runs both healthy clients with a 300 ms heartbeat
limit. It records measured sensor read durations and qualifies the stand's
wait budget. Failed or incomplete stand calibration makes the runner
INCONCLUSIVE; a skipped phase cannot produce PASS. Each product case then runs
three times consecutively, followed by one combined CLI run.
Its `combined/junit.xml` has four cases and one expected failure;
`combined/report.html` shows the same red/green results. The runner exits 0
when the expected story is proved, even though the combined scenario CLI
exits 1. Missing or wrong readings, an unexpected green naive result, or a
missing alarm make the runner FAIL. The naive silence case must fail both
`Heartbeat max_gap stays within 1000 ms` and `Sensor alarm rises within 800 ms`;
the corrected client must pass both. A separate unavailable-guest control must
give INCONCLUSIVE. After each CLI exit it checks owned PIDs, `/dev/gpio`,
`/dev/i2c1`, and launch files before fallback cleanup. See the
[scenario guide](../../scenarios/README.md) for format, commands, and limits.

## Timing budget and recorded observations

These observations were recorded on 2026-11-14 with QNX 8.0 aarch64le under
QEMU TCG on Darwin arm64. Reports identify the host operating system and
architecture. Calibration qualifies only the recorded invocation.

The runner independently checks the host-set **31.25 C / 65.00 %RH** against
`PROGRAM_OUTPUT`, with 0.01 tolerance for quantization and two-decimal printing.
The alarm must rise within **800 ms** from its LOW state at fault confirmation.
`ALARM_AFTER_FAULT_CONFIRMATION_NS` reports its measured response for each silent
threaded case. The scenario also requires an alarm witness and a target I2C
timeout. Missing triggers cannot pass `within`.

Every recording starts with calibration of both healthy clients. The
`CALIBRATION` line states the tested heartbeat upper bound, **300 ms**, the
product limit, **1000 ms**, and their **700 ms** margin. Each calibration scenario
observes **5.5 seconds** in target time, including the head and tail of its check
window. This tests an upper bound, rather than claiming an exact maximum gap.
The 1000 ms product limit remains below the roughly two-second blocked read,
which makes the naive client fail both the heartbeat and alarm checks.

`CLIMATE_READ` measures a complete sensor reading on the target monotonic clock:
command SEND, the **15 ms** conversion interval, and data RECV, including
scheduling and IPC overhead. `CALIBRATION_READ` reports the sample count,
measured `min_ns`/`max_ns`, and `margin_ns` for each client. The printed
`CALIBRATION_READ_LIMIT` requires measured healthy reads at or below **100 ms**.
The **150 ms** wait leaves at least **50 ms** of measured headroom in calibration.
This budget allows occasional slower reads on this stand. These are
qualification bounds; the transcript contains the actual durations for that
invocation. A calibration read above 100 ms makes the runner INCONCLUSIVE.

Outside calibration, `HEALTHY_READ` prints the sample count and measured
`min_ns`/`max_ns` for every healthy product case, including the combined run.
The 100 ms calibration limit does not apply there: the product check remains
`Healthy sensor keeps alarm LOW`. These measurements make slower healthy reads
visible without changing that product check.

The heartbeat failure names `Heartbeat max_gap stays within 1000 ms` and a target
nanosecond timestamp marking the beginning of the offending gap. Product
observation lasts 5.5 seconds after setup. Recheck the calibration whenever the
virtual machine configuration or host load changes. A transcript records only
the invocation that produced it.
