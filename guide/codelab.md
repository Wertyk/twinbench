# Build and test a QNX 8.0 sensor app without hardware

Write a Python sensor, read it from a QNX C application, inject a bus failure,
and turn a failing test green. No Raspberry Pi or physical sensor is needed.

**Time: ~60 min**, plus downloads and license activation. The **twin-only path**
takes ~30 min: complete steps 1 and 3 without QNX SDP, Docker, or QEMU.

You need:

- An Apple Silicon Mac, a TwinBench checkout, uv, an installed CPython 3.15,
  and Apple command-line developer tools (clang). Install these before step 1;
  `uv python find 3.15` and `xcrun --find clang` must succeed. See the
  [host requirements](../README.md#requirements). Use a terminal at the checkout root
  for every command below; a second terminal is needed only for the optional live bench.
- **For steps 2, 4, and 5:** your own QNX SDP 8.0 license (the free non-commercial
  QNX Everywhere license is suitable), the Linux SDP in the build container,
  Docker, and QEMU. Follow [the Mac installation guide](install-qnx-sdp-macos.md)
  for license activation, container setup, extra QEMU packages, and image creation.
  Keep installers, licenses, SDK files, and images outside version control.
- Exclusive use of the guest while a QNX scenario runs. Run one scenario at a time.
  Reuse an already running guest; do not rebuild its image or restart it for this tutorial.

The output excerpts below are **recorded examples from 2026-11-15**, using
QNX 8.0 aarch64le on QEMU **TCG**. Ports, PIDs, and target timestamps change.
The observation intervals allow the scenario to collect evidence; they are
not hardware timing claims. The tutorial text and teaching code are original;
the official sample is fetched separately and stays unchanged.

See the [recorded codelab run](evidence/codelab-live-2026-11-15.txt) for the verified QNX sequence and its red/green results.

## 1. Prepare the bench

Goal: install the locked workspace and establish which targets are available.

**Time: ~20 min.**

```sh
uv sync --locked
tools/check.sh
uv run twinbench doctor
```

`tools/check.sh` builds the POSIX target twin and runs the host checks. It uses
an already installed Python 3.15 and does not download a Python toolchain.

**You should see:**

```text
check.sh: all green
```

Doctor lists each prerequisite separately. With QNX configured, its final line is:

```text
Summary: target twin: ready (sim, up, run target=twin; no SDP, Docker or QEMU needed); QNX runs: ready.
```

**Twin-only:** QNX checks can report `MISSING` and doctor can exit 1 while its
summary still says `target twin: ready`. This is sufficient for step 3.
`UNKNOWN` means readiness was not established; follow doctor's diagnostic.
For the full path, resolve the QNX checks using the installation guide before step 2.

## 2. Run an unchanged official sensor sample

Goal: make the official SHT3x C sample print temperature and humidity set on the host.

**Time: ~5 min** after QNX installation. **Requires SDP and a license.**

Fetch the pinned official sources once, then build the target services and sample:

```sh
scripts/fetch-qnx-deps.sh
tools/qnx-build.sh
tools/qnx-container.sh exec make -C third_party/qnx/rpi-hw-samples/temp-humidity-sht3x/c all
tools/qnx-vm.sh status
```

If status is `stopped`, finish image creation in the installation guide first,
then start that guest once:

```sh
QNX_VM_ACCEL=tcg tools/qnx-vm.sh start
tools/qnx-vm.sh wait
```

If it is already `running (... accel=tcg)`, continue directly:

```sh
uv run twinbench run scenarios/run-qemu-sht3x.toml --port 0 --timeout 60
```

**You should see:**

```text
PROGRAM_OUTPUT Temp: 31.25\u00b0C, Humidity: 65.00%
SCENARIO verdict=PASS name="QEMU SHT3x configured value"
```

The verdict line continues with its reason and a target timestamp. The supplied
[scenario](../scenarios/run-qemu-sht3x.toml) changes the host model to 31.25 °C
and 65% humidity, waits for reads, and checks the observations. The same
SHT3x device definition is available as [a live bench](../scenarios/sht3x.toml).
The sample, its Makefile, and its client library are unmodified.

`run` starts the services and program, captures output, and removes its device
nodes on exit. It does not boot QEMU. Keep this guest running for steps 4 and 5.
**Twin-only:** skip this step; a POSIX twin does not execute QNX binaries.

## 3. Write your own sensor model

Goal: implement and test a small, custom I2C protocol on the POSIX twin.

**Time: ~10 min. No SDP required.**

Our teaching tank sensor is deliberately different from SHT3x and the
[custom light example](../scenarios/CUSTOM.md). It measures an ideal liquid
level in millimetres; it does not implement a commercial sensor or fluid dynamics.

| Item | Teaching protocol |
| --- | --- |
| Bus / unshifted 7-bit address | 1 / `0x31` (49 decimal) |
| Combined write/read | Write `a1`, read exactly two bytes |
| Reply | Unsigned 16-bit level, low byte first: 750 → `ee 02` |
| Other requests | NAK |

Open [level.py](codelab/level.py). This is the complete 26-line implementation:

```sh
cat guide/codelab/level.py
```

The frozen dataclass inherits `CustomI2c`, declares the integer `level_mm`
setting and reading, and implements one pure `transact` method. It returns
`I2cTransaction(reply_bytes, state, readings)`, or `None` for the reply to NAK.
The helper handles link frames, validation, and target timestamps. This sensor
uses the default `None` state; a device with a conversion sequence can return
immutable state for its next request. No clocks, files, or network calls belong
in the model. See [the full API](../scenarios/CUSTOM.md) when extending it.

[bench.toml](codelab/bench.toml) loads it beside the bench file:

```toml
[[devices]]
name = "tank"
kind = "custom"
model = "level:LevelSensor"
bus = 1
address = 0x31
params = { level_mm = 750 }
```

**Loading a custom bench executes Python code from disk.** Use trusted files;
the loader does not download model code. Restart the command after editing Python.

Run the provided protocol transaction and the model tests:

```sh
uv run twinbench run guide/codelab/twin.toml --port 0 --timeout 5
uv run pytest -q target/tests/ontarget/test_codelab_model.py
```

**You should see:**

```text
SCENARIO verdict=PASS name="Codelab level on twin"
3 passed
```

These tests exercise the actual twin, check 750 and a changed setting of 1234,
verify the little-endian reply, and reject an unsupported command. The twin
scenario scripts the program side explicitly with `I2C_SENDRECV`; it tests the
model and stand, while step 4 runs the C application. The tests are included in
`tools/check.sh`; the [pytest plugin](../scenarios/PYTEST.md) also lets you write
imperative `set`, `wait`, and `eventually` checks.

Optional live bench, still without QNX: in terminal A run:

```sh
uv run twinbench sim --bench guide/codelab/bench.toml --port 4242
```

In terminal B start the twin, then wait for `BENCH_READY` in terminal A:

```sh
target/build/host/hostsim/twinbench-hostsim --host 127.0.0.1 --port 4242
```

Type `set tank level_mm 1234` in terminal A and wait for `CONFIG tank level_mm=1234`.
Type `I2C_SENDRECV 1 49 1 1000000000 2 a1` in terminal B.
You should see fragments like these (the numeric prefix of `I2C_RESULT` can vary):

```text
DISPLAY tank value=1 bus=1 address=49 readings={'level_mm': 1234}
I2C_RESULT 29 0 2 d204
```

`d2 04` is 1234 in little-endian. To finish, type `quit` in terminal A; the twin in terminal B then exits
on its own when the link closes. You should see:

```text
A: OBSERVATION_COMPLETE verdict=INCONCLUSIVE reason=no_scenario_assertion
B: hostsim: LINK_DISCONNECTED code=74 verdict=INCONCLUSIVE
```

INCONCLUSIVE is expected here: an interactive session makes no claim. Scenarios, as in step 5, give PASS or FAIL.
**Twin-only:** this completes your model workflow; continue below when SDP is available.

## 4. Read the model from a QNX application

Goal: build a C client that reads the host's liquid level through `/dev/i2c1`.

**Time: ~10 min. Requires SDP and a license.**

Open [level-naive.c](codelab/level-naive.c). Its initial loop deliberately ignores
the result of `smbus_read_block_data(1U, 0x31, 0xa1, bytes, 2U)`, decodes the
two reply bytes, and prints the level. GPIO21 is a separate error indicator,
initially LOW. The application polls until stopped; the scenario owns its lifetime.

[The Makefile](codelab/Makefile) builds both supplied versions and links the
official `rpi_i2c` and `rpi_gpio` client libraries from `third_party/`. Our code
includes only their `public/` headers. No SDK or proprietary header is copied here.

```sh
tools/qnx-container.sh exec make -C guide/codelab
uv run twinbench run guide/codelab/naive-healthy.toml --port 0 --timeout 60
```

**You should see:**

```text
PROGRAM_OUTPUT LEVEL level_mm=1234
SCENARIO verdict=PASS name="Codelab naive: healthy"
```

The scenario sets `tank.level_mm` to 1234 on the host. The QNX binary is copied
into the guest and calls the public client library; the target driver forwards
the I2C transaction to your Python model. The scenario checks both its reading
and a complete output line, and confirms that the alarm stays LOW.

## 5. Inject NAK, fix the client, and get green

Goal: detect a rejected I2C transfer instead of presenting stale data as a new reading.

**Time: ~15 min. Requires SDP and a license.**

Run the initial version under a target fault:

```sh
uv run twinbench run guide/codelab/naive-nak.toml --port 0 --timeout 60
echo $?
```

**You should see:** exit **1**, the library error, and a failure like this
recorded example:

```text
PROGRAM_OUTPUT error with devctl: Input/output error
t_ns=423909137541999 CHECK verdict=FAIL name="NAK raises sensor alarm" reason=Scenario ended without expected observation
SCENARIO verdict=FAIL name="Codelab naive: nak"
```

The scenario first proves healthy reads, then applies:

```toml
[[steps]]
name = "Sensor NAK"
kind = "target_fault"
scope = "i2c"
fault = "nak"
bus = 1
address = 0x31
```

New transfers to that address fail on the target, before reaching the model.
The initial client ignores the error and prints its previous 1234 again; the
ordered `Program output 3` check confirms a level line after the library error.
The CLI displays matching lines once; the ordered checks use the captured bytes.
The alarm never rises. The failing check includes a target timestamp because
GPIO21 is observed on the target. Stdout checks use `t_ns=-`; they do not measure
response time. An I2C `status="nak"` condition would describe a host model reply,
so it cannot observe this target-local fault.

Keep the initial file for the red regression. Recreate the correction in
[level-checked.c](codelab/level-checked.c); that file already contains the completed
answer for reference. Check the return code before
decoding or printing the buffer, report the error, and raise GPIO21:

```c
const int status = smbus_read_block_data(1U, 0x31, 0xa1, bytes, 2U);
if (status == I2C_SUCCESS) {
    const unsigned level = (unsigned)bytes[0] + (unsigned)bytes[1] * 256U;
    printf("LEVEL level_mm=%u\n", level);
} else {
    puts("LEVEL_SENSOR_ERROR");
}
```

The next GPIO write selects LOW on success or HIGH on error. The program tries
again on subsequent polls; it prints a level only when the transfer succeeds.
Compare the two complete files to see the small change:

```sh
diff -u guide/codelab/level-naive.c guide/codelab/level-checked.c
tools/qnx-container.sh exec make -C guide/codelab
uv run twinbench run guide/codelab/checked-nak.toml --port 0 --timeout 60
```

`diff` exits 1 when it finds the intended differences; run the following commands
separately if your shell stops on nonzero status.

**You should see:** exit **0** from `twinbench run` and:

```text
PROGRAM_OUTPUT LEVEL_SENSOR_ERROR
t_ns=423962766692000 CHECK verdict=PASS name="NAK raises sensor alarm" reason=Expected observation found
SCENARIO verdict=PASS name="Codelab checked: nak"
```

The corrected scenario uses the same devices, fault, observation interval, and
alarm check. It selects the corrected binary and also requires its error message.

Finally, reproduce the complete sequence with the guest runner:

```sh
uv run python -m target.tests.ontarget.run_codelab_checks --port 0
```

**You should see:**

```text
CODELAB official=PASS healthy=PASS naive_nak=FAIL checked_nak=PASS unavailable=INCONCLUSIVE
Cleanup PASS: all recorded owned PIDs exited; /dev/gpio and /dev/i2c1 absent
PASS: live checks completed
```

The runner builds everything, runs step 2, qualifies both healthy clients,
checks the red/green pair, and deliberately tries an unused SSH port. Its exit
0 means the expected outcomes were verified, including the initial FAIL.
An unavailable guest, stalled service command, or broken link makes a real run
**INCONCLUSIVE** (exit 2); an unexpected application result makes the runner
exit 1. Neither is a green result.

The printed evidence directory contains a redacted `report.txt` transcript,
per-case `cli.log`, `junit.xml`, and `report.html`. Use `--report-dir /tmp/codelab-review`
to choose a **new** directory. Keep raw local logs private; `report.txt` removes
personal host paths. The runner reuses serialized, file-based SSH operations
with stdin closed and cleanup by owned PID. It never starts or stops the VM.
All scenario exits clean up their services; after the runner, neither `/dev/gpio`
nor `/dev/i2c1` should exist. You can now adapt the model's protocol and replace
the teaching client with your own application.
