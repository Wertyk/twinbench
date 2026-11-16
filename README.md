# TwinBench — a virtual peripheral bench for QNX 8.0

**[Demo video (2:14)](https://youtu.be/GhbR2rJHqrM) · [Pitch deck (PDF)](twinbench-pitch.pdf) ·
[Sensor codelab](guide/codelab.md)**

**Run official QNX C hardware samples without hardware.** In the [recorded run](#official-sample-compatibility),
16 of the 21 programs in scope are confirmed by device-model checks; the other 5 have PARTIAL coverage,
with expected I/O or only limited model behavior confirmed. Sources and Makefiles are unchanged, and the
aarch64le binaries run on QNX 8.0 in QEMU on a laptop. See [QNX_EVIDENCE.md](QNX_EVIDENCE.md)
for how the project uses QNX.

- **On the target** a TwinBench resource manager serves `/dev/gpio` (the `rpi_gpio` message protocol), and an
  I2C driver built on `libi2c-master` serves `/dev/i2c1`.
- **On the host** Python device models (LED, button, servo, SHT3x, BH1750, LCD1602, …) and a web breadboard react
  to them. Press a button in the browser, and a QNX pulse arrives in the sample.
- **On top** sit scenario tests with hardware-level faults (I2C NAK, stuck pin, noise, disconnect) and JUnit output
  for CI.

## Why it works: virtualization at the driver boundary

In QNX a driver is an ordinary process that owns a path in the pathname space. The samples talk to
`/dev/gpio/msg` with `MsgSend` and to `/dev/i2c1` with `devctl()`; none of them maps hardware registers. TwinBench
replaces the *server* behind those paths, so the *client* — the official sample binary — runs unchanged. Instead of
emulating a SoC, TwinBench virtualizes the driver boundary, which only a microkernel makes this clean.

Timing is split on purpose: the host sends slow physical state (distance, temperature, a button press). The target
generates HC-SR04 echo edges locally in a high-priority `SCHED_RR/30` timing thread; the
[recorded timing results and limits](guide/timing.md) apply only to the declared two-CPU QEMU TCG configuration.
HVF was not measured.

## Architecture

```
macOS host (Python 3.15, uv)                    QNX 8.0 aarch64le in qemu-system-aarch64
┌──────────────────────────────┐   link over   ┌─────────────────────────────────────────────┐
│ twinbench CLI                │   TCP          │ twinbenchd — resource manager /dev/gpio     │
│ device models, faults,       │◄─────────────► │   (rpi_gpio protocol, pulses, PWM)          │
│ scenarios, JUnit             │                │ i2c-twinbench — libi2c-master → /dev/i2c1   │
│ web breadboard               │                │ official QNX samples, unmodified            │
└──────────────────────────────┘                └─────────────────────────────────────────────┘
```

Both sides follow *functional core, imperative shell*:
- `target/core` (C17) and `host/core` (Python) hold all logic, with no I/O. They are unit-tested on the host in
  seconds.
- `target/qnx`, `target/hostsim` and `host/sim` are thin adapters.
- The host↔target link protocol is specified in [protocol/LINK.md](protocol/LINK.md) and pinned by shared golden
  vectors.

## Repository layout

| Path | What |
|---|---|
| `protocol/` | Link protocol specification and golden vectors |
| `target/core/` | `tb_core`: pure C17 core (no QNX headers) |
| `target/qnx/` | QNX-only shells: `twinbenchd` and `i2c-twinbench`, with [recorded GPIO and I2C checks](QNX_EVIDENCE.md) |
| `target/hostsim/` | The same core behind a tested POSIX shell, so the host stack runs without QNX ([build and interface](target/hostsim/README.md)) |
| `host/core/` | `twinbench-core`: pure Python device models, faults, scenarios, link codec |
| `host/sim/` | `twinbench`: link server, target/process orchestration, web breadboard, CLI, pytest plugin ([run lifecycle](host/sim/RUN.md#scenario-command)) |
| `scripts/fetch-qnx-deps.sh` | Fetches the official QNX samples at a pinned commit (never committed) |

## Requirements

QNX-specific requirements apply to `qemu` runs; host-only runs need no SDP, Docker or QEMU
([details](host/sim/RUN.md#environment-check)).

| | Version |
|---|---|
| QNX | **QNX SDP 8.0.5** (free non-commercial license via [QNX Everywhere](https://qnx.software/en/developers/get-started/qnx-everywhere)) |
| Target | **QEMU** `qemu-system-aarch64` 11.1 (TCG), QNX image built by `mkqnximage --type=qemu --arch=aarch64le` |
| Toolchain | `qcc -Vgcc_ntoaarch64le` (GCC 12, SDP 8.0.5), CMake + Ninja |
| Build host for QNX code | Linux x86_64 container (`linux/amd64`, Ubuntu 24.04 pinned by digest) with the SDP mounted read-only — `tools/qnx-container.sh` |
| Host | macOS on Apple Silicon (tested), Python 3.15 via [uv](https://docs.astral.sh/uv/), Apple clang for the POSIX twin; Docker Desktop for QNX builds |

## Build and run

Follow the [sensor codelab](guide/codelab.md) to write a Python device model and a QNX C client, then turn an I2C fault test from red to green; a twin-only path needs no SDP.

**For QNX runs, install QNX SDP 8.0:** [guide/install-qnx-sdp-macos.md](guide/install-qnx-sdp-macos.md) covers the free license,
the build container, QNX Software Center and verification with `qcc -V`.

Host part (works today, no QNX needed):

```sh
uv sync --locked          # Python 3.15 environment from uv.lock
uv run twinbench version  # CLI
tools/check.sh            # lint, types, import boundaries, Python and C tests (ASan/UBSan)
```

Official QNX samples (pinned commit, used unmodified):

```sh
scripts/fetch-qnx-deps.sh # → third_party/qnx/rpi-hw-samples (gitignored)
```

QNX build and the QEMU target (works today, needs the SDP; details in the guide):

```sh
tools/qnx-build.sh                     # CMake preset qnx-aarch64le in the build container
tools/qnx-image.sh                     # QNX 8.0 aarch64le image for QEMU (mkqnximage)
QNX_VM_ACCEL=tcg tools/qnx-vm.sh start && tools/qnx-vm.sh wait   # boots to ssh in ~7 s on an M4 Pro
tools/qnx-run.sh --put <binary> -- ./<binary>                     # run a binary in the guest
```

Available commands (from the repository root):

- `uv run twinbench sim --bench scenarios/led-button.toml` — interactive device models and TCP link; commands: `uv run twinbench sim --help`, [signals and device actions](host/sim/RUN.md#signals-in-sim).
- `uv run twinbench up --bench scenarios/led-button.toml` — live web breadboard; [page and WebSocket contract](host/sim/WEBSOCKET.md).
- `uv run twinbench run scenarios/run-button-led.toml` — `target = "twin"` tool self-test; [scenario command](host/sim/RUN.md#scenario-command).
- `uv run twinbench run scenarios/run-qemu-led-button.toml` — `target = "qemu"` with the unchanged official sample; [QNX prerequisites and lifecycle](host/sim/RUN.md#scenario-command).
- `uv run pytest -m "not twinbench_qemu"` — host tests with the installed pytest plugin; [fixtures and JUnit output](scenarios/PYTEST.md).
- `uv run python -m target.tests.ontarget.run_matrix --report-dir /tmp/twinbench-matrix` — 21-program compatibility matrix; [prerequisites and coverage](scenarios/README.md#stock-c-program-compatibility-matrix).

Connect an external target to `sim` or `up`; `run` starts its declared target.
QEMU scenarios require prebuilt binaries and an already running, exclusively reserved guest; `run` does not build
or boot QEMU. Use a new report directory for each matrix invocation.

## Official sample compatibility

The **recorded run on 2026-11-15**, using **QNX 8.0 aarch64le / QEMU TCG**, reports
**16 PASS and 5 PARTIAL out of 21 C programs** (12 GPIO and 9 I2C), with no FAIL or INCONCLUSIVE rows.
Each result covers the observations described in the
[per-program checks and limits](scenarios/README.md#stock-c-program-compatibility-matrix);
it does not establish every behavior of a device or program. HVF was not measured.

<!-- compatibility-matrix:begin -->
| Program | Bus | Status | Reason | Binary sha256 (12) |
| --- | --- | --- | --- | --- |
| led-blink | GPIO | PASS | Observed device behavior confirmed by model checks using target timestamps | 9c6e0e3404e0 |
| led-button | GPIO | PASS | Observed device behavior confirmed by model checks using target timestamps | da50a37420db |
| pir-sensor | GPIO | PASS | Observed device behavior confirmed by model checks using target timestamps | f158339d8540 |
| servo | GPIO | PASS | Observed device behavior confirmed by model checks using target timestamps | 6ca7ee7316ef |
| motor-controller | GPIO | PASS | Observed device behavior confirmed by model checks using target timestamps | 059101c9f51a |
| hc-sr04_ultrasonic_sensor | GPIO | PASS | Observed device behavior confirmed by model checks using target timestamps | 88b0ea894efa |
| 7-segment-display | GPIO | PASS | Observed device behavior confirmed by model checks using target timestamps | 6488cbd70404 |
| 4-digit-7-segment-display | GPIO | PARTIAL | Alive for 3 s; expected exchange observed; missing multiplexed four-digit seven-segment display model | 6ff641572a73 |
| eletromagnet-relay | GPIO | PASS | Observed device behavior confirmed by model checks using target timestamps; Build preparation: mkdir -p build/aarch64le-debug/src before make (Stock Makefile creates only the build root; eletromagnet-relay/c/Makefile:68) | 42dfcaa9f6fe |
| keypad-numeric | GPIO | PARTIAL | Alive for 3 s; expected exchange observed; missing 4x4 matrix keypad model | cb5701fea45a |
| led-rgb-4-wire | GPIO | PASS | Observed device behavior confirmed by model checks using target timestamps | 0e2781bbbeca |
| rotary-encoder | GPIO | PARTIAL | Model scenario confirms a limited subset; Stock FALLING-only decoder loses repeated CCW steps (rotary-encoder.c:76,202-217); scenario confirms one CCW followed by three CW steps and button only | 78002d2db5ee |
| temp-humidity-sht3x | I2C | PASS | Observed device behavior confirmed by model checks using target timestamps | 9cf900f4b3db |
| light-sensor-bh-1750 | I2C | PASS | Observed device behavior confirmed by model checks using target timestamps | 826b61996579 |
| lcd-1602 | I2C | PASS | Observed device behavior confirmed by model checks using target timestamps | 579a6ea8fb3d |
| adafruit-imu-bno055 | I2C | PARTIAL | NAK on chip-ID read; exits 1 before calibration; expected exchange observed; missing BNO055 IMU model | 3a41ef848800 |
| imu-icm20948 | I2C | PARTIAL | NAK on bank selection; initialization fails and exits 1; expected exchange observed; missing ICM-20948 IMU model | 99d77ad45658 |
| sn3218a-rgb-led | I2C | PASS | Observed device behavior confirmed by model checks using target timestamps | 29714269b6ca |
| pcf8591-10kpot | I2C | PASS | Observed device behavior confirmed by model checks using target timestamps | 68982da45e6c |
| pcf8591-10kpot-led-control | I2C | PASS | Observed device behavior confirmed by model checks using target timestamps | d4c39c468916 |
| pcf8591-ggboard | I2C | PASS | Observed device behavior confirmed by model checks using target timestamps | ea5bacae6e2d |
<!-- compatibility-matrix:end -->

- **PASS:** The unchanged binary passed a device-model scenario with checks on target timestamps.
- **PARTIAL:** Expected exchange and lifetime/exit were observed without the named device model, or a model scenario confirms only explicitly limited stock behavior.
- **FAIL:** Compile/link failed with a healthy toolchain, the program died by signal or exited unexpectedly, or observed behavior disagreed with the source, including an unavailable product resource.
- **INCONCLUSIVE:** The stand could not supply trustworthy evidence because of infrastructure failure, unconfirmed sources, incomplete observation or unconfirmed cleanup.

Outside scope: the seven SPI programs (`joystick-matrix-game`, `led-max7219-matrix-8x8`,
`color-temperature`, `demo-reel-100`, `rgb-set-demo`, `rpi_ws281x_rainbow`, `mcp-3008-joystick`)
and all Python samples.

For `eletromagnet-relay`, the runner creates `c/build/aarch64le-debug/src` before stock `make`,
because the sample Makefile creates only the build root; sources and Makefile remain unchanged.
`rotary-encoder` remains PARTIAL despite having a model: the unchanged FALLING-only decoder loses repeated
counterclockwise steps, so its scenario confirms only one counterclockwise step followed by three clockwise steps and the button.

To reproduce, reserve an already running QNX guest exclusively, make the build container available,
and run from the repository root with a new report directory:

```sh
uv run python -m target.tests.ontarget.run_matrix --report-dir /tmp/twinbench-matrix
```

See the [matrix report](guide/evidence/matrix-2026-11-15.md) and
[recorded transcript](guide/evidence/matrix-live-2026-11-15.txt) for build commands,
source and binary hashes, observations and cleanup, and [scenarios/README.md](scenarios/README.md)
for the command's status semantics and each program's coverage limits. The matrix command's exit 0
means it completed the matrix; individual rows can still be PARTIAL or FAIL.

## Check your environment

```sh
uv run twinbench doctor             # three-second deadline per external probe
uv run twinbench doctor --timeout 2
```

Doctor groups **needed for everything** (uv and project Python) separately from
**needed only for runs on QNX** (Docker, build container image, SDP and license,
QEMU, guest status, SSH and acceleration). Each check has an `OK`, `MISSING`,
`PROBLEM`, `UNKNOWN` or `SKIPPED` status and a value; problems include a fix command
or guide reference. `UNKNOWN` means doctor could not parse a successful response;
it shows a bounded, redacted first-line preview and a command to check manually.
Dependent checks are skipped. The final line states what is ready to run, or
`readiness not established` for a group with unknown readiness.

The POSIX target twin, `sim`, `up` and scenarios with `target = "twin"` work
without SDP, Docker or QEMU; build the twin with `tools/check.sh`. Exit codes
have this priority: **1** if any check is `MISSING` or `PROBLEM` (including missing
QNX components when the twin is ready); otherwise **2** if any check is `UNKNOWN`;
otherwise **0** (all ready). Doctor failure or interruption also leaves readiness
unknown; an already established environment problem retains code 1.
SIGINT/SIGTERM stop a hanging probe. Doctor does not install or start components.

License presence is checked without reading files; home paths are shown as `~`
and stderr diagnostics and key paths are hidden. SDP's version comes from its
installation directory name; the patch level and license activation are not
validated. Project timing measurements use **TCG**; HVF does not boot this QNX
configuration and its absence is informational. See [doctor details](host/sim/RUN.md#environment-check)
and the [QNX installation guide](guide/install-qnx-sdp-macos.md).

## Licensing

TwinBench is licensed under the [Apache License 2.0](LICENSE).

QNX SDP, QNX images and the proprietary `sys/rpi_gpio.h` header are **not** part of this repository:
- The header is fetched at build time from the official samples repository. TwinBench includes it from one product
  source file (`target/qnx/twinbenchd/rpi_gpio_wire.c`) and from the on-target test clients in
  `target/tests/ontarget/`. The official sample libraries built inside `third_party/` include it themselves.
- The resource manager is written from scratch.

You need your own QNX license, for example the free non-commercial QNX Everywhere license. Third-party notices are in
[NOTICE](NOTICE).
