# TwinBench in pytest

## Custom model instances

The plugin accepts an immutable `CustomI2c` instance in a custom device's
`model` field; TOML benches instead use `model = "module:Class"` and optional
`params`. See [the model contract](CUSTOM.md). Loading a custom TOML device
executes Python code from disk, importing the selected module beside the TOML
first and then on `sys.path`; it never downloads model code.

For example, put [light.py](custom/light.py) beside your test:

```python
from light import LightSensor


def test_custom_light(bench, sample):
    stand = bench(devices=[dict(name="light", kind="custom", model=LightSensor(1, 35))])
    with stand.run(sample.twin()) as run:
        run.twin(name="Measure", command="I2C_SEND 1 35 1 1000000000 10")
        run.set(name="Light changes", device="light", field="illuminance_lux", value=450.0)
        run.twin(name="Read", command="I2C_RECV 1 35 1 1000000000 2")
        run.eventually(
            name="Measured",
            after="Read",
            condition=dict(kind="display", device="light", field="illuminance_lux", op="eq", value=450.0),
        )
```

`set` validates configuration types and uses the device FIFO, preserving state.
`bus` and `address` are fixed. Unknown reading names fail schema validation.
Exceptions or invalid model results produce INCONCLUSIVE with the model name
and cause, reported as a pytest/JUnit error. Model-level faults are rejected;
target I2C faults still work. Existing synchronous fixture rules apply.

Install the workspace with `uv sync --locked`. The `twinbench` pytest11 entry
point provides `bench`, `sample`, and `run_file`; pytest is needed only when
loading the plugin. Ordinary tests do not start a target or import the runner.
These fixtures support synchronous tests; asynchronous tests are not supported.
Open `with stand.run(...)` in the test body. A context opened around `yield` in
a user fixture evaluates its checks during fixture teardown, where pytest
classifies FAIL as a teardown error rather than a test failure.

```python
def test_button_input(bench, sample):
    stand = bench("scenarios/run-button-led.toml", timeout=5)
    with stand.run(sample.twin()) as run:
        run.twin(name="Configure input", command="PUD 20 2")
        run.press(name="Press", device="button")
        run.wait(
            name="Applied input",
            deadline_ms=1000,
            condition={"kind": "notice", "notice": "input_applied", "pin": 20, "level": "low"},
        )
        run.observe(name="Cover tail", duration_ms=20)
        run.eventually(
            name="Target saw the press",
            condition={"kind": "notice", "notice": "input_applied", "pin": 20, "level": "low"},
        )
    assert run.result.verdict.value == "PASS"
```

`bench(path)` reads devices from a bench or scenario file; it does not execute
its steps or checks. Alternatively use
`bench(devices=[{"name": "led", "kind": "led", "pin": 16}])`.
Relative paths in `bench` and `run_file` resolve from pytest's project root
(`rootdir`), even when pytest is launched from another working directory.
Options `timeout` (host seconds, including startup), `port` (default 0), and
`guest_command` have the same role as the command's runner options.

Each `run` method accepts keyword fields from its TOML table, including `name`:
`wait`, `observe`, `press`, `release`, `motion`, `set`, `twin`, `model_fault`,
and `target_fault`. Fault removal uses the same method with `fault="clear"`;
sensor field clearing also supplies `field`. Steps execute immediately through
the command's executor. `within`, `eventually`, `never`, and `max_gap` register
checks with the TOML keys (`condition`, `trigger`, `within_ms`, `max_gap_ms`,
optional `after`). Checks are evaluated on context exit after the final target
barrier. An unfinished wait or missing coverage cannot establish absence.
At least one check is required. Named `after` steps must already be declared.
Target timestamps determine observation and checks; host time bounds infrastructure.

In imperative tests, target time continues while the test runs its own code
between calls. The stand keeps receiving frames, running model timers and
answering I2C requests even while synchronous test code blocks its own thread.
Each new `wait` or `observe` enters at the certified target
watermark obtained when called: `observe(duration_ms=300)` covers another
300 ms, and `wait` starts its deadline at that call. Event waits retain their
earlier event boundary, so an unconsumed event arriving during test code is
still visible. File scenarios, including `run_file`, execute consecutive steps
and retain entry at the previous step's completion.

To run a whole scenario unchanged:

```python
def test_scenario(run_file):
    result = run_file("scenarios/run-button-led.toml", timeout=5)
    assert result.verdict.value == "PASS"
```

The default target is the POSIX twin; its `twin` steps explicitly script the
program side. A QEMU test uses `@pytest.mark.twinbench_qemu` and
`sample.qemu(sample="led-button")`, or
`sample.qemu(binary="path/to/program", args=["argument"], i2c=True)`.
For `run_file`, the file target must match the marker. Target mismatches produce
INCONCLUSIVE. To exclude guest tests, run `uv run pytest -m "not twinbench_qemu"`.
QEMU must already be running and reserved for the test. A guest test should wait
for observable program readiness (for led-button, input pull-up followed by LED
output configuration), before pressing a button. The plugin never starts QEMU.

PASS is an ordinary passing test. FAIL raises `AssertionError` with the core's
check name, reason, and target timestamp. INCONCLUSIVE is a pytest **error** with
an `INCONCLUSIVE:` reason and nonzero exit status, including unavailable guests,
link loss, launch failures, and incomplete evidence. `--junitxml=result.xml`
records `<error>` rather than `<failure>` or `<skipped>`. Pytest 9.2 has no public
API for the error element's `type` attribute; its message contains the
`INCONCLUSIVE:` reason after pytest's standard setup-error prefix. The public
JUnit test property `twinbench_verdict` records PASS, FAIL, or INCONCLUSIVE.
Owned target processes are cleaned up by PID on normal exit and assertions.
During an active run, SIGINT or SIGTERM cleans up the target and interrupts the
whole pytest session with exit code 2. The previous signal handlers are restored
when the run exits.
