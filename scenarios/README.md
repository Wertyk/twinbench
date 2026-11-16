# Scenarios and the climate monitor story

## Custom I2C devices

Write a frozen Python dataclass with one pure transaction function, then use
`kind = "custom"`, `model = "module:Class"`, and optional `params` in a bench.
See [the API and executable example](CUSTOM.md). The same model works with
`sim`, `up`, scenario `run`, and the pytest plugin. Loading a custom device
executes trusted Python code from disk; there is no network code download.

## Stock C-program compatibility matrix

With the build container available and an already running, exclusively reserved
QNX guest, run from the repository root:

```sh
uv run python -m target.tests.ontarget.run_matrix --report-dir /tmp/twinbench-matrix
uv run python -m target.tests.ontarget.run_matrix --report-dir /tmp/twinbench-one --only led-blink
```

Use a new report directory. Repeat `--only NAME` to select several programs.
`--vm-status-file FILE` accepts captured `tools/qnx-vm.sh status` output; it
does not replace the live guest-access check. The runner never starts or
restarts the VM. The existing `QNX_VM_SSH_PORT` setting controls guest access;
an unreachable SSH port produces INCONCLUSIVE and exit 2.

[`compatibility.toml`](compatibility.toml) is the single registry: 12 GPIO
programs (including two PWM programs), nine I2C programs, seven excluded SPI
programs, and the excluded Python clients. Every entry names its stock make
directory, target, binary, source references (`file:line`, relative to the
pinned samples checkout), and expected GPIO select/pull, PWM configuration or
I2C request. GPIO select/pull and PWM mode use the numeric LINK protocol values;
I2C `data` is hexadecimal. The registry is checked against C entry points in
the checkout, including the three mini_fastled clients whose library provides
`main()`. Source revision and tracked modifications are checked before builds
and after each program. Untracked and ignored files in program/common directories
are checked too: extra sources, headers and Makefiles are rejected by filename,
including those hidden in build directories. Only outputs in the known
`build/aarch64le-debug` directories are allowed. Source and binary SHA-256
values are recorded.

The runner rebuilds services and each selected program using its unchanged
stock Makefile (`make -B all` in the container), then runs programs sequentially.
Before building, a minimal C program is compiled and linked with the same
`qcc -Vgcc_ntoaarch64le` target and stock debug flags. A failed probe makes
the matrix INCONCLUSIVE. A failing sample make is checked for recorded compiler,
license, container and interruption diagnostics; source compilation/link errors
qualify as FAIL only with a healthy follow-up compiler probe.
An unsuccessful make without a recognizable source diagnostic remains
INCONCLUSIVE, even when the follow-up probe succeeds.

For `eletromagnet-relay`, the runner first creates
`c/build/aarch64le-debug/src`: its stock Makefile creates only the build root.
The optional `build_preparation` registry entry names the directory, reason,
and Makefile line. Every relay row states this preparation requirement,
including rows where a stand failure prevented the build. The transcript
records the actual directory-creation command. Sources and Makefiles remain
unchanged.

Seventeen programs use `twinbench run` with device models and target-stamped
assertions. The original nine are LED blink, LED/button, PIR, SG90, DRV8833,
HC-SR04, SHT3x, BH1750 and LCD1602; the four additional I2C and four GPIO
scenarios are described below. The encoder remains PARTIAL because its stock
decoder loses repeated CCW steps. These are scoped behavior checks, rather than a claim that every
path through a program has been exercised. Servo readiness waits for the
persistent PWM configuration, while its low/high angle assertions retain the
whole target observation history. No host-arrival latency is used as a device
timing measurement. The HC-SR04 scenario retains the existing TCG width
checks; sample accuracy and host-load acceptance remain the separate HC-SR04
measurement runner's responsibility, described below.

| Program | Behavior confirmed by its model scenario |
| --- | --- |
| `led-blink` | Modeled LED lights and goes dark again; no complete long-running waveform claim. |
| `led-button` | Applied button press lights the LED within the scenario's 1-second target-time bound. |
| `pir-sensor` | Motion lights the LED, then the LED clears after the modeled hold expires. |
| `servo` | SG90 model observes the low and high angle commands; return travel and mechanics are not checked. |
| `motor-controller` | DRV8833 model observes forward and reverse commands on both bridges; RPM, mechanics and the full ramp are not checked. |
| `hc-sr04_ultrasonic_sensor` | Local echo widths match the 1000/2500 mm settings on target timestamps; stock-client accuracy is measured separately. |
| `temp-humidity-sht3x` | Model measurements reflect the host-set temperature and humidity, followed by a successful six-byte read. |
| `light-sensor-bh-1750` | A successful sensor read follows the host illuminance change and the model shows the new setting. |
| `lcd-1602` | LCD model renders the greeting and initial marquee text; later scrolling and physical LCD timing are not checked. |

Four programs still use the existing test-only link peer. Their
post-snapshot traffic must contain every registered operation on the expected
pins or I2C address, with the registered mode or request bytes/read length.
Unregistered pins/addresses do not qualify. Programs must remain alive for
three seconds after launch, or exit with the source-documented status.
Without an I2C device model, the peer returns NAK; the registry describes
whether this makes the stock client exit. A source-documented exit 1 after
NAK can qualify as PARTIAL; a signal or unrelated exit cannot.

| Program | Exchange-only coverage; remaining limitation |
| --- | --- |
| `4-digit-7-segment-display` | Twelve output pins configured; multiplexed digits are not modeled. |
| `keypad-numeric` | Row outputs and pulled-up column inputs configured; key detection is not modeled. |
| `adafruit-imu-bno055` | Chip-ID read receives NAK and the client exits 1; calibration and sensor values are not modeled. |
| `imu-icm20948` | Initial bank selection receives NAK and the client exits 1; IMU operation is not modeled. |

| Status | Meaning |
| --- | --- |
| PASS | The unchanged binary passed a device-model scenario with checks on target timestamps. |
| PARTIAL | Expected exchange and program lifetime/exit were observed, but the named device model is missing; or a model scenario confirms only the explicitly limited stock behavior. |
| FAIL | Sources failed to compile/link with a healthy toolchain, the program died by signal or exited unexpectedly, or observed behavior disagreed with the source. An unavailable product resource is a failure, with its diagnostic retained. |
| INCONCLUSIVE | The stand could not supply trustworthy evidence: compiler/license/container/guest/link failure, unconfirmed source provenance, incomplete observation, or unconfirmed cleanup. |

The matrix command exits **0** when the matrix is built, even when some rows
are FAIL or PARTIAL; **2** if any row is INCONCLUSIVE or the runner cannot
complete; **1** for an inconsistent matrix check, such as registry/tree drift.
These codes differ deliberately from the individual scenario command's codes.
Per-program observation, guest operations and cleanup have deadlines. Infinite
programs are stopped by their owned PIDs. After each program and at the end,
the runner checks PIDs, `/dev/gpio`, `/dev/i2c1`, and temporary guest files.
Cleanup failure prevents PASS/PARTIAL; a subsequent recovery does not erase it.

SIGINT and SIGTERM interrupt startup, builds and program observation with exit
**2**. Cleanup and report writes finish before the runner exits; repeated signals
do not abandon them. The transcript and `matrix.json` remain, with
`interrupted = true`. Completed program rows retain their verdicts; unfinished
rows are INCONCLUSIVE with an `interrupted` reason. The final console line states
that the interrupted matrix is incomplete and is not a result.

An interrupted run does **not** produce `matrix.md`. If a signal arrives during
report writing, any fragment created by that invocation is removed. This keeps
an interrupted matrix from being published accidentally as a completed result.
The runner checks the guest after interruption whenever access was attempted,
including a first SSH operation interrupted before its response arrived.

The report directory contains `report.txt` (redacted transcript), `matrix.json`
(full hashes, statuses, reasons and decision evidence), and `matrix.md` (ready
to publish, with UTC date, QEMU accelerator, 12-character hashes, totals and
scope exclusions). Model rows additionally retain JUnit/HTML and CLI output;
exchange-only rows retain `frames.jsonl`, a **recorded** target/host exchange.
Recorded evidence describes that invocation, not the availability of a
current guest. Missing build artifacts are shown as `unavailable`, never as
the hash of an older binary. Mac tests use substitute builds/guest access and
the real test peer, without requiring QNX.

Run commands from the repository root after `uv sync --locked`. The command
executes files sequentially and writes one result per scenario to JUnit XML and
HTML. It does not start QEMU or build missing binaries.

For the POSIX twin, first build with `tools/check.sh`, then run:

```sh
uv run twinbench run scenarios/run-button-led.toml scenarios/run-sensor.toml scenarios/run-stuck-led.toml scenarios/run-silent-sensor.toml scenarios/run-link-loss.toml --port 0 --timeout 10 --junit /tmp/twinbench-scenarios.xml --html /tmp/twinbench-scenarios.html
```

The final scenario verdicts are PASS, PASS, FAIL, FAIL, INCONCLUSIVE, in that
order; the command exits 1. These twin examples are tool self-tests: their
`twin` steps explicitly script the program side, including the indicator pause
in `run-silent-sensor.toml`.

## File format

HC-SR04 examples are `hcsr04.toml` (bench), `run-hcsr04.toml` (PASS), and
`run-hcsr04-stuck-echo.toml` (expected FAIL). Removing only its echo GPIO fault
step produces PASS. The run examples are POSIX tool self-tests: `twin` steps
script the trigger pulse, and no QNX program runs. Use `--port 0` for a free
link port. The runner derives each target's `--hcsr04 TRIGGER:ECHO` binding from
the device's `trigger` and `echo` fields.

`kind = "hcsr04"` accepts `distance_mm` as integer physical state in 20..4000;
`set` changes that same field. Display conditions can read `distance_mm`,
`echo_us`, and `measured_mm`. The echo measurement uses target NOTICE marks,
with no host-time calculation. Nonoverlapping width windows at 1000 and 3500 mm
include the existing POSIX target test's 5 ms scheduling allowance; they do not
claim QNX timing precision. See [RUN.md](../host/sim/RUN.md#hc-sr04-physical-state).

TOML has `name`, `target`, `[[devices]]`, `[[steps]]`, and `[[checks]]`.
Unknown keys, invalid bindings and invalid values are rejected before launch.
Devices use the bench schema: for example a `led` has a `pin`; an `sht3x` has
`bus`, `address`, `temperature_c`, and `humidity_pct`.

| Target | Program side |
| --- | --- |
| `twin` | POSIX executable built from the same C core. A `kind = "twin"` step sends one command such as `WRITE 16 1`. No QNX program runs. |
| `qemu` | A real QNX binary. Required `[program]` selects exactly one of `sample = "led-button"` or `binary = "guide/examples/build/aarch64le/climate-naive"`, with `i2c = true` or `false` and optional `args = []`. Paths are relative to the repository. |

For QEMU, build the services with `tools/qnx-build.sh` and build the program.
Official sample binaries resolve under
`third_party/qnx/rpi-hw-samples/<sample>/c/build/aarch64le-debug/`.
The guest must already be running and reserved for the test. User programs
remain in the foreground; the timeout example uses a thread inside that process.

Steps run in order. `press`, `release`, `motion`, and `set` change a bound
device; `target_fault` and `model_fault` inject or clear a fault. A `wait` has a
`condition` and `deadline_ms`; `observe` covers `duration_ms` of target time.
Wait for program readiness (GPIO configuration or an I2C read) before injecting
inputs: HELLO alone does not mean the program has subscribed or configured pins.

Checks support `eventually`, `never`, `within` with `trigger` and `within_ms`,
and `max_gap` with `max_gap_ms`. Optional `after = "Step name"` opens a window
at that action's certified start, or a wait/observe's completion. For example:

```toml
[[checks]]
name = "Heartbeat remains responsive"
kind = "max_gap"
after = "Client receives configured measurement"
max_gap_ms = 1000
condition = { kind = "gpio_edge", pin = 16, source = "out", edge = "either" }
```

Conditions include `gpio`, `gpio_edge`, `pwm`, `notice`, `i2c`, and `display`.
Use names such as `level = "high"`, `select = "output"`, `pull = "up"`,
`status = "timeout"`, and `notice = "input_applied"`. Numeric display conditions
support `eq`/`ne` with `tolerance`, comparisons, and inclusive `between`.
The complete schema example is in the
[`twinbench_core.scenario` docstring](../host/core/src/twinbench_core/scenario.py).

All checks use target nanoseconds certified by TIME_SYNC. State waits accept
an already established state. Event waits consume events from the preceding
action chain, including a reaction before its confirmation; consecutive waits
cannot reuse one event. `max_gap` checks adjacent events and the observed tail;
with `after`, it also checks the head. An empty event stream cannot pass.
An unfinished scenario cannot prove absence. `within` requires a response for
every trigger; identical or implied trigger/condition pairs are rejected.

## Fault layers and observation limits

| Layer | Step and supported faults |
| --- | --- |
| Target GPIO | `kind = "target_fault"`, `scope = "gpio"`, `pin`: `stuck_low`, `stuck_high`, `disconnect`, `clear`. The output reports the effective line level; CLEAR exposes the program's retained latch. PWM pin faults are rejected. |
| Target I2C | `kind = "target_fault"`, `scope = "i2c"`, `bus`, `address`: `nak`, `disconnect`, `clear`. NAK rejects new transactions; disconnect also releases requests already in flight. |
| Host I2C model | `kind = "model_fault"`, `device`: `nak`, `silence`, `stretch` with `delay_ms`, `disconnect`, `clear`. Silence suppresses replies until the target's transaction deadline. |
| Host sensor field | `model_fault` with `field`: `stuck` with `value`, `noise` with `amplitude` and optional `seed`, `drift` with `rate_per_s`; `clear` with `field` removes that field fault. |
| Host button | `model_fault`: `bounce` with `offsets_ns`; `clear` removes bounce. |

Target FAULT applies when received. Its header timestamp is an intention, and
the next target watermark bounds its application from above. A model fault
acts on the host model. These layers have different observable effects:

- A target I2C fault can suppress the request before it reaches the host.
  I2C conditions cannot observe that fault; test the program's visible behavior.
  `ok`/`nak` I2C conditions describe host model replies at the target request
  timestamp. Only a matched `I2C_TIMEOUT` notice supplies target completion time.
- Under a GPIO pin fault, input is retained; `INPUT_APPLIED` arrives only when
  the fault is cleared, using the actual application time on the target.
- With 128 queued future `GPIO_IN` frames, the daemon stops reading the socket.
  A following FAULT waits; an already waiting I2C client can reach its roughly
  two-second target deadline first.
- Guest access must be sequential. Concurrent SSH calls have broken connections
  in live runs; lost guest access makes the observation INCONCLUSIVE.
- During model `stretch`, a second transaction steps the model immediately,
  before the first delayed reply wakes. The wrapper delays replies, rather than
  freezing model state.

## Verdicts and reports

| Verdict | Meaning | CLI exit | JUnit |
| --- | --- | --- | --- |
| PASS | All checks proved on complete observation | 0 | `testcase` |
| FAIL | A covered observation proves a violation | 1 | `failure type="FAIL"` |
| INCONCLUSIVE | Missing evidence, unfinished steps, or infrastructure failure | 2 | `error type="INCONCLUSIVE"` |

Across files, any FAIL gives exit 1; otherwise any INCONCLUSIVE gives exit 2.
Logs include `RUN_STARTED`, target-stamped `STEP`/`CHECK`, `PROGRAM_OUTPUT`, and
final `SCENARIO verdict=...` lines. Expected failure reasons name the check and
target timestamp. `--timeout` bounds observation and startup in host seconds;
cleanup has a separate deadline and stops only owned PIDs. Reports state the
target configuration. See [the command reference](../host/sim/RUN.md) for
output, shutdown, program exit, and report failure details. The
[pytest plugin guide](PYTEST.md) describes the equivalent Python interface.

## Red to green: a silent climate sensor

The [two original QNX clients](../guide/examples/README.md) read SHT3x and
toggle GPIO16 every 200 ms. GPIO21 indicates a sensor fault. The naive program
reads I2C in its main loop; the corrected program has one sensor worker and a
150 ms timed wait. A second I2C transaction cannot serve as a heartbeat while
the bus is busy, so the indicator uses GPIO.

With the services and examples built and the QEMU TCG guest reserved, one
command rebuilds, runs, checks, and records the story:

```sh
uv run python -m target.tests.ontarget.run_story_checks --port 18808 --report-dir /tmp/twinbench-story
```

Use a new report directory for each invocation. The transcript is
`/tmp/twinbench-story/report.txt`, calibration XML/HTML are under
`/tmp/twinbench-story/calibration/`, and the story reports are
`/tmp/twinbench-story/combined/junit.xml` and
`/tmp/twinbench-story/combined/report.html`, containing the four cases: healthy naive PASS, healthy
timeout PASS, silent naive FAIL, silent timeout PASS. Each functional case runs
three times consecutively; the combined CLI invocation runs them once more.
An additional wrong-port control must produce INCONCLUSIVE. The runner exits 0
when these expected results are verified; an unexpected result exits 1, and
unavailable infrastructure exits 2. No accessible guest means INCONCLUSIVE.
SIGINT interrupts observation, completes cleanup and guest verification, and
returns INCONCLUSIVE (2) unless an earlier product failure already requires
FAIL (1). Repeated SIGINT during cleanup does not skip verification.

The recorded summary contains:

```text
STORY naive healthy=PASS silence=FAIL; timeout healthy=PASS silence=PASS; repetitions=3
STORY_REPORTS combined/junit.xml combined/report.html; unavailable=INCONCLUSIVE
```

Both healthy clients must print the host-set 31.25 C and 65.00 %RH, independently
checked against `PROGRAM_OUTPUT`. The two silence scenarios differ only in
name and binary. Their checks require a target I2C timeout, a bounded heartbeat,
and the alarm transition within 800 ms from its LOW state at fault confirmation.
The naive result must fail both `Heartbeat max_gap stays within 1000 ms` and
`Sensor alarm rises within 800 ms`, with numeric target timestamps. The
corrected client must pass every check. Before these product cases, the runner
executes `story-naive-calibration.toml` and `story-timeout-calibration.toml`:
both healthy clients must meet the 300 ms heartbeat limit and the 100 ms read
limit, leaving at least 50 ms to the 150 ms wait. This accommodates occasional
slower reads on this stand. `CALIBRATION_READ` prints measured durations and
margins, while `HEALTHY_READ` prints the maximum for every healthy product case
outside calibration. Its product check remains `Healthy sensor keeps alarm LOW`.
`CALIBRATION` prints the 700 ms margin to the 1000 ms product heartbeat limit. A failed stand
calibration is INCONCLUSIVE; skipping the phase cannot produce PASS.
The runner checks guest PIDs, both device nodes, and temporary launch files
after each CLI exit, before recovery cleanup. The transcript removes personal
host paths. Optional `--report-dir` requires a new directory;
`--vm-status-file` accepts captured VM status without starting the VM.

Timing budgets apply to the stated QEMU TCG configuration; see the examples
README for the measurements and margin. A recorded transcript is a past run,
not evidence that a current guest is available.

## HC-SR04 on the QNX guest

Build `twinbenchd` with `tools/qnx-build.sh`, and the unchanged official
`hc-sr04_ultrasonic_sensor/c` sample with its stock Makefile (`make all` in the
container). Then run:

```sh
uv run twinbench run scenarios/run-qemu-hcsr04.toml --junit hcsr04.xml
uv run twinbench run scenarios/run-qemu-hcsr04-stuck.toml --junit hcsr04-stuck.xml
uv run python -m target.tests.ontarget.run_hcsr04_checks --report-dir REPORT_DIR
```

The first scenario expects PASS after changing 1000 mm to 2500 mm. Readiness
is a complete echo generated by the sample's own trigger. The second expects
FAIL on `Far echo matches 2500 mm`: GPIO25 is stuck LOW before the host changes
the distance. Removing only the `target_fault` step gives PASS; the live runner
checks this control too. The scenarios measure echo width from target NOTICE
`t_ns`, with a 400 us allowance chosen from the corrected QEMU TCG p95 scatter.
They do not use host TCP arrival time. The runner separately checks the stock `Distance:` output,
changes distance without restarting the sample, and records 30 measurements
at each of 20, 1000, 2500 and 4000 mm. All target fronts at 20 mm are now distinct:
the fall follows the actual rise.
The shell replies to the trigger write before waking timing/TX, blocks before
a lone rise, and actively waits only in a nearby fall window on two or more
CPUs. Model turnaround is 5 ms, independent of echo width; the guard is 3.5 ms,
with RR/30 and no CPU affinity or own-priority transitions. The existing
8-second readiness and 1-second observation windows cover the sample's settling
delay and repeated triggers.
The HC-SR04 runner distinguishes PRODUCT from MEASUREMENT_CONDITIONS.
PRODUCT limits at 1000/2500/4000 mm are Distance median error
29.7/43.3/45.6 mm and signed PULSE_RECEPTION_BIAS intervals
[-12.9,28.2]/[-1.7,39.6]/[-4.9,43.6] mm. Their violation gives FAIL.
MEASUREMENT_CONDITIONS p05-p95 endpoint-error ranges are
211.6/161.4/202.2 mm; excess sample reception scatter alone gives INCONCLUSIVE
(exit 2), asking for a repeat on an idle host. If a product check also fails,
the verdict remains FAIL. Host load averages and CPU count are advisory context
at the start and end of the transcript. Keep the host free of other load for
acceptance. Limits use twelve recorded series of the same executable plus the
verifier's loaded-host scatter observation: twice the observed maximum,
rounded outward to 0.1 mm, with at least half the limit left as reserve.
Seven fresh complete runs (five idle, two concurrent with tools/check.sh) passed
without changing those limits; reserve remains valid across all nineteen
recorded series and the verifier observations.
Strict negative reception-bias bounds are retained to reject late rising-pulse
receipt. The 20 mm sample row records resolution without an accuracy assertion.
Target width retains its 400 us allowance, including that row; the scenario
files and target timing limits are unchanged. The runner separately checks
Distance and PULSE_RECEPTION_BIAS. Reception by the stock sample has a residual
bias of about 100 us in this emulated guest. Measurements, verdict definitions,
bounds and reserve, all extrema, delay selection, CPU cost and unmeasured modes
are in [the timing report](../guide/timing.md).

## PCF8591 ADC/DAC and SN3218A LED driver

The bench files `pcf8591.toml` and `sn3218a.toml` add ideal I2C models, without
QNX source or SDK files. PCF8591 inputs `ain0`..`ain3` are integer counts 0..255;
`set` changes each channel while the program is running. The ADC pipeline
returns the previous conversion first (POR 0x80), selects channels through the
control byte and wraps auto-increment after channel 3. DAC output is visible
only after a DAC data write and with output enable set. Until that first write,
including when enabled, `analog_output` is unknown (null); disabled output is
also null. A write of zero establishes a known zero, distinct from unknown. Unsupported
mixed/differential input modes and reserved control bits NAK explicitly.
SN3218A stages PWM and channel enable registers until UPDATE; its 18-channel
reading is gated by latched enables and software shutdown. RESET restores
power-on state. Reads, short writes and writes outside its map NAK atomically.
Model faults for both devices are explicitly unavailable in this version;
target NAK/DISCONNECT by address remain supported.

`run-pcf8591.toml` and `run-sn3218a.toml` drive the POSIX target twin through the
real `twinbench run` path. They test host input changes/ADC/DAC and staged RGB
updates respectively. These self-tests do not execute a QNX program.

After stock `make all` builds in the QNX container, run each of these QEMU
scenarios (one at a time, on a reserved guest):

| Scenario / unchanged C program | Checked behavior | Not checked |
| --- | --- | --- |
| `run-qemu-pcf8591-10kpot.toml` / `pcf8591-10kpot` | ADC requests; host input 17 then 222 appears in ordered `PROGRAM_OUTPUT`; target-stamped ADC readings and output enable | Real potentiometer voltage, conversion latency, noise |
| `run-qemu-pcf8591-10kpot-led-control.toml` / `pcf8591-10kpot-led-control` | Host input 17 then 222 appears in ADC and DAC output messages; DAC model shows both commands with output enabled, using request target timestamps | LED current/light, voltage calibration |
| `run-qemu-pcf8591-ggboard.toml` / `pcf8591-ggboard` | Four individual double reads, auto-increment batch and sample permutation; ordered output 17/63/129/241 then 222/88/144/233; target-stamped changed ADC observation | Photoresistor/thermistor physics, differential modes, continuous operation beyond this interval |
| `run-qemu-sn3218a-rgb-led.toml` / `sn3218a-rgb-led` | Initialization output; simultaneous 18-channel unique pattern, red, green, blue, off after UPDATE; software shutdown state; SIGINT cleanup/reset output | Optional commented-out channel walk, physical wiring, current, gamma response, hardware SDB pin |

The infinite loops are observed over a bounded interval, with readiness based
on I2C/model observations. Program output has no target timestamp; the scenario
checks it separately after owned-process cleanup, including the live input
change. SN3218A uses the sample's SIGINT handler to flush output and reset.
The model observations use request target timestamps, not host arrival clocks;
they describe commands rather than target RPC completion time. These scenarios
make no timing-accuracy claim under TCG or HVF. The compatibility registry uses
these scenarios for the four rows; traffic without a model cannot earn PASS.
Other I2C limitations are unchanged; GPIO model coverage is described below.

### Relay, single digit, digital RGB and rotary encoder

Bench files `relay.toml`, `seven-segment.toml`, `rgb-led.toml` and
`rotary-encoder.toml` work with `sim` and `up`. Their `run-*.toml` counterparts
exercise the POSIX twin with explicit program-side GPIO commands; they do not
run QNX sample code. Readings retain target observation timestamps. No new
web widgets are provided; these devices remain visible in snapshots/events.

| TOML kind | Binding and readings | Model limits |
| --- | --- | --- |
| `relay` | `pin`; `closed` (unknown unless OUTPUT), HIGH closes by default; optional `active_level = 0` | Ideal contact intent; no load, mechanical delay or relay bounce |
| `seven_segment` | Required `a`..`g`, optional `dp`; `mask` bit 0..7 = a,b,c,d,e,f,g,dp; `digit`, `symbol`, `decimal_point`, `transitional` | HIGH lights a segment. Sign absent during updates; decode after `settle_ns` (100 ms default) of unchanged target state. Stable unknown pattern is `symbol = "unknown"`; blank is `"blank"`. DP appends `.` to a known digit. A stable electrical pattern is not an optical measurement |
| `rgb_led` | `red`, `green`, `blue`; three boolean channels and `color` (black, red, green, blue, cyan, magenta, yellow, white) | Digital channels only; `common_anode = false` default, true inverts active levels; no current, brightness or gamma model |
| `rotary_encoder` | `a`, `b`, `button`; `position`, observed `a`/`b`, and button intent `pressed` | Full quadrature cycle = one step, CW positive. `rotate` takes integer `steps` 1..16 and `direction = "cw"` or `"ccw"`. Position follows actual INPUT_APPLIED, not sent intent. Press/release reuse Button semantics |

A rotation queues all its edges with target deadlines, separated by
`edge_ns` (50 ms default) and starting after `lead_ns` (250 ms default).
Later rotations are appended after earlier ones. The pure session sends one
future GPIO_IN at a time across all devices, waiting for a received target
timestamp to reach its deadline before sending another. This needs no advertised queue
capacity and leaves room in the target's 128-entry deferred queue. Inputs
at already observed target times apply immediately without occupying that
queue. A pin fault retains the input in the core after its deadline but does
not keep that deferred-queue slot occupied. CLEAR can produce the retained
input's INPUT_APPLIED notice. With a quiet target, the session requests
TIME_SYNC at most every 100 ms. The fixed wait limit is the estimated time
remaining until the edge's deadline plus 3 seconds of host time; an unanswered
sync also has the connection timeout. Expiration reports INCONCLUSIVE with a
reason. Position still follows applied notices independently of the window.
The target schedules future GPIO_IN; late inputs still apply immediately
under LINK v1, retaining their original deadlines. Network delay can
make a requested waveform late, so actual NOTICE timestamps are the evidence.
The default was selected from QEMU TCG runs: three 25 ms series passed, while
10 us edges produced incorrect sample output. The 50 ms default leaves more
than half its interval beyond the largest recorded application lateness in
those series. This is a tested configuration, not a maximum supported rate.
Model faults for all four devices are rejected. Target STUCK/DISCONNECT/CLEAR
still act on their GPIO pins (select a member pin for multichannel devices).

| QEMU scenario / unchanged C program | Checked behavior | Not checked / compatibility limit |
| --- | --- | --- |
| `run-qemu-relay.toml` / `eletromagnet-relay` | GPIO17 contact starts open, closes after button press and opens after release, with debounce interval between edges | The source toggles on both accepted button edges; it does not mirror the input level. No physical contacts or current are measured. Stock make needs `build/aarch64le-debug/src` created first; the matrix always reports this preparation |
| `run-qemu-seven-segment.toml` / `7-segment-display` | Ordered 0..8, then `9.`; each stable mask matches the source table, including decimal point on 9 | No multiplexing, optical brightness or bound on time between individual pin writes. Intermediate known masks have no declared sign until the stability interval completes |
| `run-qemu-rgb-led.toml` / `led-rgb-4-wire` | Ordered black, red, green, blue, yellow, white from target-stamped GPIO observations | Digital combination only; no brightness or optical measurement |
| `run-qemu-rotary-encoder.toml` / `rotary-encoder` | One CCW followed by three CW steps reaches model position -1 then 2; ordered program output -1,0,1,2 and Button Pressed | **PARTIAL:** repeated CCW steps are lost by the stock FALLING-only decoder. The recorded two-CCW/three-CW test reached model -2 then 1 but program output omitted -2. Arbitrary repeated reverse motion is not claimed; the sample is unchanged |

Run each QEMU scenario sequentially with `uv run twinbench run <file> --port 0
--timeout 45`, after stock make builds. Readiness uses GPIO configuration/model
conditions, followed by a bounded target observation for the encoder receiver.
Program launch can finish after the initial digit 0 has ended. The single-digit
scenario therefore allows 20 seconds to acquire the next 0 of the source
10-second cycle, then checks 1..9 in order; it does not reuse an expired 0
from before entry into the first wait.
Wait deadline expiry is INCONCLUSIVE. Program output checks have no target
timestamp and are checked separately after cleanup. The matrix executes all
four model scenarios, retaining PARTIAL for the documented encoder limitation;
a failing supported-subset scenario remains FAIL. Recorded encoder traces in
`target/tests/ontarget/fixtures/gpio-encoder-calibration.json` are marked as
recorded and include the failing high-rate and repeated-CCW cases.
