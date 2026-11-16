# Environment check

```sh
uv run twinbench doctor
uv run twinbench doctor --timeout 2
```

`doctor` separates tools needed for everything (uv and the running project's
Python, matched against `.python-version`) from tools needed only for QNX runs.
The second group checks Docker's version and daemon, the build container image,
SDP installation and version, license presence, QEMU's version, guest status,
acceleration and one SSH `true` command. Each check prints
`OK | MISSING | PROBLEM | UNKNOWN | SKIPPED`, its name and a value. Each problem has a
`Fix:` line with a command or a repository guide section. The final summary
states whether the target twin and QNX runs are ready.

The POSIX target twin, `sim`, `up` and `run` with `target = "twin"` work without
SDP, Docker or QEMU. Build the twin separately with `tools/check.sh` when needed.
Doctor reports environment prerequisites; it does not build binaries, create an
image, start Docker or boot the guest.

Exit codes follow this priority: **1** if any check is `MISSING` or `PROBLEM`;
otherwise **2** if any check is `UNKNOWN`; otherwise **0** (all ready).
Missing QNX components give code 1 even when the target twin is ready.
`UNKNOWN` means doctor could not establish readiness: a successful probe returned
an unrecognized response, doctor failed, or checking was interrupted. Unknown
readiness alone gives a group summary of `readiness not established`; a proven
environment problem makes that group `not ready`. QNX runs also depend on the
common group. Dependent probes are `SKIPPED` when their prerequisite is unknown.

An unrecognized response includes what could not be parsed and a preview of its
first line, limited to 120 escaped characters plus quotes. Home paths become `~`,
secret environment values and credential assignments are redacted, and control
characters are escaped. `Check manually:` gives the probe command. A missing
executable has an installation hint; an executable that cannot be launched has
a hint to check its format, execute permissions and `PATH` directory access.
Both are environment problems, code 1.

Each external probe has a deadline of three seconds by default; `--timeout`
sets a positive finite number of seconds per probe. A hung command is stopped
by its owned process group and reaped, with a separate one-second cleanup bound.
SIGINT and SIGTERM interrupt probes and return code 2 unless an environment
problem was already established (code 1 takes priority). Final output also has a
bounded write. No guest applications are launched or stopped.

Settings come from `tools/qnx-container.sh` (image and home-relative mount
paths) and `tools/qnx-vm.sh` (QEMU command). Guest status and SSH are delegated
to that VM script, including its `QNX_VM_SSH_PORT` and `QNX_VM_SSH_KEY` settings
and defaults shared with `tools/qnx-run.sh`. Doctor never displays their values
or stderr diagnostics. Only `UNKNOWN` responses have a redacted first-line preview.
Home paths appear as `~`.

SDP's version is the installation series inferred from its directory name,
such as `qnx800` → `8.0`; its patch level is not checked. Doctor only checks
the existence of the license file or directory used by the container script;
it does not read or list it, validate activation or open SSH keys itself.
SSH authentication is handled by the VM script. Project timing measurements
use TCG. HVF does not boot this QNX configuration; its absence is informational.

# Scenario command

Custom I2C models use `kind = "custom"`, `model = "module:Class"`, and optional
`params`. The selected module is imported beside the TOML file first, then on
`sys.path`; it executes trusted Python code from disk, with no network download.
See [Custom model API](../../scenarios/CUSTOM.md) for `CustomI2c.transact`,
`I2cTransaction`, declared readings and the short BH1750-compatible example.
`uv run twinbench run scenarios/custom/run.toml --port 0` runs it on the POSIX
twin; `scenarios/custom/qemu.toml` uses the unchanged official BH1750 program.
`set` changes declared configuration fields through the device FIFO while
preserving user state; bindings cannot change. Reading conditions use declared
names and target request timestamps. Model errors name the class and cause and
produce INCONCLUSIVE, exit 2 and a JUnit error. Model faults are unsupported;
target I2C NAK/disconnect faults work at the configured address.

The same bench loads in `sim --bench scenarios/custom/bench.toml` and
`up --bench scenarios/custom/bench.toml`. In `sim`, custom values use JSON
scalars, for example `set light illuminance_lux 450.0` (booleans `true`/`false`,
strings in double quotes). `up` serves a generic card, HTTP snapshot and the
WebSocket API. Custom models do not add dedicated widgets.

```sh
uv run twinbench run scenarios/run-button-led.toml scenarios/run-sensor.toml --junit result.xml --html result.html
uv run twinbench run scenarios/run-stuck-led.toml scenarios/run-silent-sensor.toml --timeout 10 --port 0
```

`run` executes TOML scenarios sequentially. Every step and check prints a target
nanosecond timestamp (`-` when unavailable), verdict and reason. After execution,
final lines are written as `SCENARIO verdict=<V> name=<JSON string> reason=<reason>`.
The verdict is always the first field. Control characters are escaped; names and
reason details are bounded. Infrastructure causes precede unfinished-step details.
`RUN_STARTED`, `STEP`, and `CHECK` also use a JSON string in their `name` field.
Bounded summaries retain an INCONCLUSIVE program's `PROGRAM_EXITED status=<n>`.
Final output allows two seconds without write progress and responds to shutdown
signals; a progressing reader renews that deadline. A stalled or interrupted
output phase returns code 2 (a proven FAIL retains code 1) and writes
`FINAL_OUTPUT_INTERRUPTED` to stderr. Signals after completed output retain its exit code.

Exit codes are 0 when all scenarios PASS, 1 when any scenario FAILs, otherwise 2
for INCONCLUSIVE. SIGINT and SIGTERM stop observation, clean up owned processes
and produce code 2 for an interrupted run without a previously proven failure.
Unexpected tool failures also return 2 without a traceback. A failed report write
prints `REPORT_WRITE_FAILED option=--junit|--html` to final output and independently
to stderr, so stdout backpressure cannot hide it; the other report is still
attempted. A shared stdout/stderr destination receives the diagnostic once.
Report failure makes a passing run return 2; a proven FAIL retains 1.
Report paths must name regular files (or new files in existing writable directories); special files, including symlink targets, are rejected before scenarios start.
An interrupted run still writes JUnit and HTML evidence; only a new signal during a report write cancels that write.
JUnit uses `failure` for FAIL and `error type="INCONCLUSIVE"` for insufficient
or unavailable evidence. Both reports cover all input files, including errors.

`--timeout` bounds each scenario's observation, including startup and external
waits. Cleanup has its own deadline and is not shortened by that timeout or a
signal. `--port 0` selects a free loopback link port. Only regular files are read;
invalid scenarios and device/fault bindings are rejected before starting a target.
Unreadable files produce one INCONCLUSIVE result; subsequent files still run.
A busy link port reports `LINK_PORT_IN_USE` with its port number.

The scenario declares `target = "twin"` or `target = "qemu"`. Devices have the
same fields as the bench files accepted by `sim`. See the complete schema example
in `twinbench_core.scenario` and the `run-*.toml` files in `scenarios/`.

Target time, certified by TIME_SYNC replies, determines checks. Each action has
a certified start before dispatch and confirmation afterwards. The next event
wait can consume an INPUT_APPLIED or reaction between those marks; each event is
used once. Deadlines, state waits and `observe` retain the confirmation time.
`after` on an action opens at its start; a state from before that window counts
at confirmation only if it still holds then. A complete timeline requires all
steps and the final target barrier. Host clocks only bound infrastructure waits.

For `twin`, build the host preset with `tools/check.sh`. Each `kind = "twin"`
step sends one line of the twin's command interface and requires a successful
`RESULT` for that line. A nonzero RESULT is an impossible scripted command and
makes the run INCONCLUSIVE; a NAK/TIMEOUT in I2C_RESULT is program behavior.
Twin steps explicitly describe the program side; no QNX binary runs on this
POSIX target. This is a self-test of the tool and device models.

For `qemu`, provide `[program]` with exactly one of `sample = "led-button"` or
`binary = "path/relative/to/repository"`, optional `args = []`, and required
`i2c = true` or `false`. A sample resolves to the sole executable in
`third_party/qnx/rpi-hw-samples/<sample>/c/build/aarch64le-debug/`; its name can
differ from the directory. Services resolve under `target/build/qnx-aarch64le/qnx/`.
Missing or ambiguous binaries produce INCONCLUSIVE, list the candidates and all
missing artifacts, and show build commands. The tool never builds or starts QEMU.

Link shutdown preserves queued frame order and allows at most one second to
flush, capped by the connection timeout. If the peer stops reading, the host
aborts the transport, cancels model jobs and waits for the connection handler
to finish. `LINK_CLOSE_TIMEOUT ... transport=aborted verdict=INCONCLUSIVE`
records the failure once; a flush failure also invalidates a completed scenario
snapshot. The same shutdown path serves twin and QEMU runs, `sim`, `up` and the
pytest plugin. Rejected connections have the same close deadline. Listener
shutdown rejects pending accepts and joins its handlers before waiting for
server closure.

HTTP/WebSocket shutdown keeps Uvicorn's graceful deadline, then aborts any
remaining client transports and joins their tasks. `HTTP_CLOSE_TIMEOUT` marks
an unfinished response as INCONCLUSIVE; an unread response cannot retain a
socket after `up` has stopped.

Each guest launch, health probe and cleanup uses one `tools/qnx-run.sh` call to
copy and execute a script file with stdin from `/dev/null`. Detached supervisors
retain child PIDs and exit status. The target waits for HELLO and its snapshot;
scenario waits establish program readiness. Health probes have a minimum interval.
Cleanup stops only owned PIDs, checks device-node removal and removes owned
`tb-run-<uuid>-*` files. The guest must be reserved for the run.

User programs must remain in the foreground. If a program detaches with its PID
still alive after its supervisor reports a status, `PROGRAM_DETACHED` identifies
that observation and cleanup reports `PROGRAM_DETACHED_STOPPED`. A live PID with
a status file is signalled only when the guest process name still matches the
owned binary. An unconfirmed identity produces INCONCLUSIVE with
`GUEST_PID_IDENTITY_UNCONFIRMED`; that PID is not signalled. This identity check
also applies to services that detach. A completed supervisor's PID is retired
without signalling a process that may have reused its number.

The first event wait can see events from the target watermark before program
launch (on the twin, from the start of coverage). A program ending normally or
with an error prints `PROGRAM_EXITED status=<n>` once; observation continues.
Steps and checks determine the verdict. An unresolved run includes that status
in its reason. Death of `twinbenchd` or the I2C driver is `TARGET_EXITED` and
invalidates observation. Reports identify the POSIX twin or the QEMU accelerator
read from host VM status, with host operating system and architecture.
The console log states the same once per run in a `TARGET_CONFIGURATION` line, and
prints a bounded capture of the guest program's output as `PROGRAM_OUTPUT` lines
(the diagnostic tail by default; a prefix when `output_contains` is configured)
after the program has stopped.

## Console evidence and backpressure

`sim`, `up`, `run`, and their `LinkServer` diagnostics share an ordered writer.
The queue grows on demand to 16,384 records, each at most 1,024 bytes including
its newline: at most 16 MiB of payload, plus bounded Python record overhead.
At the limit, producers wait for queue capacity. When writing stops, this delays
the event loop by at most the stalled-write interval before capacity is freed. Burst
output does not discard evidence, including when the queue is full at shutdown.

`LOG_STALL_TIMEOUT` is three seconds without a successful write to a destination.
This seconds-scale grace period accommodates reader scheduling and burst
processing; it is not a throughput limit. It leaves time for cleanup within
the existing four-second `sim` signal-exit regression deadline.
Each successful write renews it.
While buffer space remains, even a longer pause retains all queued records.
At the memory limit or during shutdown, a stall allows records for that
destination to be counted and discarded until writes can resume.
A broken destination instead reports `LOG_WRITE_FAILED`;
each undelivered record is counted, including subsequent records.

After recovery, `LOG_DROPPED count=N reason=stdout_backpressure` reports the
unreported stalled-reader losses. At shutdown, stderr repeats the total and
`OUTPUT_INCOMPLETE dropped=N verdict=INCONCLUSIVE`. The final `sim` or `up` line
also identifies incomplete output. `run` returns 2 on incomplete console evidence
(a previously proven FAIL retains 1); its final command verdict is INCONCLUSIVE.
Scenario reports use the internal observations independently of console delivery.
If stdout and stderr share an unread pipe, even the loss summary may be unavailable.

Live readers are drained in order on shutdown. An unread destination has the
three-second stall deadline; `sim` retains SIGTERM/SIGINT exit codes 143/130.
Repeated signals preserve the first signal and do not interrupt resource cleanup.
Inherited descriptor flags are preserved.

## Examples

| Scenario | Verdict |
| --- | --- |
| `run-button-led.toml` | PASS: scripted reactions after actual press and release |
| `run-sensor.toml` | PASS: configured temperature and host model I2C reply |
| `run-stuck-led.toml` | FAIL: a target line stuck LOW hides a HIGH write |
| `run-silent-sensor.toml` | FAIL: the silent model causes a target I2C timeout; removing the fault gives PASS |
| `run-link-loss.toml` | INCONCLUSIVE: QUIT closes the link before its time confirmation, so observe never starts |
| `run-hcsr04.toml` | PASS: changing distance changes the target-generated echo width |
| `run-hcsr04-stuck-echo.toml` | Expected FAIL: an echo pin stuck LOW prevents measurement; removing only that fault step gives PASS |

The indicator in the silence example is explicitly driven by twin steps. Its
pause is scripted, not caused by a QNX application. A causal application and
indicator story requires a real program in QEMU.

## HC-SR04 physical state

```sh
uv run twinbench run scenarios/run-hcsr04.toml --port 0 --junit range.xml
uv run twinbench run scenarios/run-hcsr04-stuck-echo.toml --port 0
```

The second command intentionally exits 1. These are tool self-tests: `twin`
steps supply the trigger writes, and no QNX sample runs. The bench and scenario
use the same device fields:

```toml
[[devices]]
name = "range"
kind = "hcsr04"
trigger = 13
echo = 25
distance_mm = 1000
```

Both pins must be distinct and unshared GPIOs in 0..27. `distance_mm` defaults
to 1000 and must be an integer in 20..4000. A `set` step uses
`device = "range"`, `field = "distance_mm"`, and an integer `value`.
The host sends PHYS once readiness has been certified, before BENCH_READY, and
on changes, through the same device FIFO as received frames. A peer without
PHYS stays connected; distance commands report `PHYS_NOT_NEGOTIATED`.
Invalid settings leave the session open.

The runner derives `--hcsr04 13:25` from each device and passes it to the twin.
For QEMU it passes the same option to `twinbenchd`; that daemon option requires
the HC-SR04 QNX shell implementation. A bench without HC-SR04 adds no options.
When using `sim` or `up`, start the external target with the binding yourself:

```sh
uv run twinbench sim --bench scenarios/hcsr04.toml
# In another terminal, using the printed link port:
target/build/host/hostsim/twinbench-hostsim --host 127.0.0.1 --port "$PORT" --hcsr04 13:25
# In sim: set range distance_mm 3500
```

Reading conditions use `kind = "display"`, the device name and one of
`distance_mm` (requested), `echo_us` (last measured HIGH interval), or
`measured_mm` (the official sample's `echo_us * 0.0343 * 10 / 2`). A measurement
requires the trigger output and a complete local INPUT_APPLIED rise/fall pair
on echo, with `related_seq = 0`. Width and witness time come from the NOTICE
target timestamps; delivery and host processing times are excluded. Before a
complete pair, both measured fields are null. Reconnection resets model state
and restores the bench distance. Model-level distance faults are unsupported;
use target GPIO faults on the echo pin instead.

The POSIX twin's ideal width is `round(distance_mm * 2000000 / 343)` ns.
The examples allow 5 ms of scheduling error, matching its existing integration
tests, and use nonoverlapping windows for 1000 and 3500 mm. This tolerance
describes POSIX poll scheduling and is not a measurement of QNX precision.
Changing the far-width expectation to 50000..60000 us yields FAIL with a target
timestamp. Link loss or twin death yields INCONCLUSIVE.

## PCF8591 and SN3218A

`scenarios/pcf8591.toml` and `scenarios/sn3218a.toml` are bench files for `sim`
and `up`. PCF8591 binds `bus` (0..255) and `address` (0x48..0x4f); its four
`ain0`, `ain1`, `ain2`, `ain3` settings are integers 0..255 (default 0).
Change a channel with `set adc ain1 88` in `sim`, or a scenario `set` step with
`device = "adc"`, `field = "ain1"`, `value = 88`. Settings are serialized with
requests in the device FIFO; changing an input preserves the ADC pipeline.
Its readings are `adc` (last byte returned), `analog_output` (0..255, or null
when disabled or before the first DAC data write), and `output_enabled`.
Enabling the output alone does not establish a numeric DAC value. Numeric
conditions on `analog_output` require a known value; null does not match zero. Analog inputs are ideal digital counts,
not calibrated voltages. Differential/mixed input modes and reserved control
bits return NAK without changing device state.

SN3218A binds `bus` and fixed 7-bit `address = 84` (0x54). Its `channels` reading
contains 18 effective PWM values, indexed 0..17, and `shutdown` describes the
software shutdown bit. PWM and channel enable writes remain pending until
UPDATE (0x16); reset (0x17, any byte) restores shutdown and zeroes both banks.
Disabled/shutdown channels read as zero. Reads, short writes and writes outside
0x00..0x17 return NAK atomically. Scenario display conditions accept
`field = "channels[0]"` or equality/inequality of the full `channels` array of
18 integer values. The full array checks a simultaneous pattern.

Both devices reject model faults with “not modeled in this version”. Target
I2C NAK/DISCONNECT by address use the existing path. Neither model predicts
conversion timing, oscillator transients, LED current, optical brightness or
noise. No extra board widgets are supplied; snapshots include their state.

```sh
uv run twinbench run scenarios/run-pcf8591.toml scenarios/run-sn3218a.toml --port 0
uv run twinbench run scenarios/run-qemu-pcf8591-ggboard.toml --port 0 --timeout 40
uv run twinbench run scenarios/run-qemu-sn3218a-rgb-led.toml --port 0 --timeout 40
```

QEMU `[program]` optionally accepts `output_contains = ["initial", "changed"]`
and `stop_signal = "INT"` (default `"TERM"`). These fragments must occur in order
in captured program output. Add `\n` to require the end of a numeric line.
Output checks are separate from target-clock model checks and print `t_ns=-`;
they do not measure latency. Cleanup captures at most the first 64 KiB for these
assertions (otherwise the existing last 8 KiB diagnostic tail). Missing output
is FAIL only with a confirmed complete capture and completed scenario, otherwise
INCONCLUSIVE. Each captured line retains whether its LF was present. An
unterminated final line, including a line cut inside a number, cannot satisfy
an output assertion. A complete line at the capture boundary remains a valid
witness. `PROGRAM_OUTPUT_UNTERMINATED` labels a diagnostic tail without implying
a terminating LF; program bytes are not extended for assertions. The
CLI prints matching output lines once, preserving their order, to keep evidence
bounded. Program-specific cleanup signals apply only to the owned program PID;
services and supervisors retain SIGTERM. Named samples nested one directory
below the sample root, including the PCF8591 programs, resolve by their leaf name.


## Signals in sim

`sim` handles SIGINT and SIGTERM while waiting for a target or processing a
session. Both write `OBSERVATION_STOPPED verdict=INCONCLUSIVE` to stderr, close the link
listener and stdin adapter, restore inherited stdin flags, and exit with
`128 + signal number`: 130 for SIGINT, 143 for SIGTERM. Handlers are restored
after cleanup. Quit and EOF retain their existing completion behavior. This
signal exit rule is specific to `sim`; the `run` and `up` rules above are unchanged.

All session output, including link diagnostics, uses the shared FIFO described
under Console evidence and backpressure. Each encoded line is limited to 1024
bytes including its LF, with `...[truncated]` for long messages. Closing the
queue preserves every queued line; a live reader is drained before final output.
At the memory limit, a producer can wait up to the stalled-reader deadline for
capacity. A signal still reaches cleanup after that bounded wait.

After cleanup, the writer has a 0.1-second close wait, then drains until completed
or a destination stalls for three seconds. The final signal verdict is attempted
on stderr; a pending signal ends that wait promptly if stderr is also blocked.
Unavailable output can lose queued lines and the verdict, but the exit code
still reflects the first shutdown signal. Further signals preserve that code.

### Additional GPIO devices

`relay`, `seven_segment`, `rgb_led` and `rotary_encoder` are accepted by both
bench files and scenarios. See `scenarios/README.md` for bindings, polarity,
readings and sample-specific limits. Use `scenarios/run-relay.toml`,
`run-seven-segment.toml`, `run-rgb-led.toml` and `run-rotary-encoder.toml` for
POSIX self-tests, or their `run-qemu-*` counterparts for unchanged QNX samples.
Seven-segment signs become known only after a target-time stability interval;
`mask` remains available during transitions. Unknown stable masks are distinct
from digits. RGB exposes digital channels and one of eight color names.

A scenario rotation is:

```toml
[[steps]]
name = "Turn back two steps"
kind = "rotate"
device = "encoder"
steps = 2
direction = "ccw"
```

The live CLI command is `rotate encoder 2 ccw` (or `cw`). `press encoder` and
`release encoder` control its active LOW button. Rotation counts are integers
1..16 per action; actions are serialized in the device FIFO. The model assigns
future GPIO_IN target timestamps using the device's `edge_ns` and `lead_ns`.
The pure session queues these inputs and sends one at a time, across all
devices, advancing when a received target timestamp reaches the sent edge's
deadline. GPIO observations and TIME_SYNC replies both provide this evidence;
host clock estimates never release the window. Further
rotations are retained in order without changing their deadlines. Ordinary
inputs at an already observed target timestamp bypass this window: they
cannot occupy the target's deferred queue. A pin fault retains the input in
the target core but does not block the window after its deadline. CLEAR can
still produce INPUT_APPLIED for that retained input. A quiet occupied window
requests TIME_SYNC at most once per 100 ms. Each sent edge has a fixed wait
limit: its estimated remaining time to the deadline plus 3 seconds of host
time. Missing sync replies also obey the connection timeout. Expiration
reports an infrastructure reason and INCONCLUSIVE; disconnect discards the queue.
Position accumulates from actual INPUT_APPLIED notices, so the
requested count alone is not evidence that a rotation reached the target.
Model faults are unavailable for these devices; target GPIO faults remain
supported. No additional web widgets are required to view their snapshots.
The stock rotary program loses repeated CCW steps; its matrix row remains
PARTIAL even when the limited one-CCW/three-CW scenario passes.
