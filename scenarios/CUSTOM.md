# Custom Python I2C models

A bench can load your own device without changes to TwinBench. See the
24-line [LightSensor](custom/light.py), [bench](custom/bench.toml), and
[POSIX scenario](custom/run.toml). The example accepts command `0x10` and
returns a big-endian two-byte BH1750-compatible light reading. Its protocol
matches the pinned official `light-sensor-bh-1750` C program: command `0x10`,
two-byte reads, raw value divided by 1.2. It models immediate ideal readings,
without conversion latency, noise, or the full BH1750 command set.

**A file containing `kind = "custom"` executes Python code from disk.** Only
load code you trust. The loader does not download code or scan other Python
files. It imports the selected module and whatever that module itself imports.
Model code must stay pure: stdlib only, no I/O, clocks, randomness or mutation.
This is a programming contract, not a Python sandbox.

```toml
[[devices]]
name = "light"
kind = "custom"
model = "light:LightSensor"
bus = 1
address = 35
params = { illuminance_lux = 100.0 }
```

`model` is `module:Class` (dotted module names are supported). The module is
looked up beside the TOML file first, then on `sys.path`. Local modules use a
private namespace per directory, so two benches can use the same filename.
Restart the command after editing model source. `params` is optional and
contains configuration constructor arguments; `bus` and `address` belong at
the device's top level. References, classes, bindings, duplicates, and parameter
types are validated before starting the target. Errors identify paths such as
`devices[0].params.illuminance_lux`.

## Model API

Import `CustomI2c`, `I2cTransaction`, and `ReadingType` from
`twinbench_core.models`. Derive a `@dataclass(slots=True, frozen=True)` class
from `CustomI2c`. The base supplies required integer `bus` (0..255) and
unshifted 7-bit `address` (0..127), with range checks. Additional dataclass
fields are configuration and must be annotated `int`, `float`, `bool` or `str`.
Integers are accepted for float fields; bool is never an integer setting.
Nonfinite float settings and readings are rejected. Constructors may add
validation through `__post_init__`; call `CustomI2c.__post_init__(self)` there.

Declare two class variables:

- `initial_state: ClassVar[object]`: initial immutable user state (default `None`).
- `reading_types: ClassVar[tuple[tuple[str, ReadingType], ...]]`: unique reading
  identifiers and their `int`, `float`, `bool` or `str` types, for example
  `(("illuminance_lux", float),)`. `value` is reserved by the display helper.

Implement one pure method:

```python
def transact(self, written: bytes, read_len: int, t_ns: int, state: object) -> I2cTransaction: ...
```

`written` contains all bytes from the write phase; `read_len` is the requested
read length; `t_ns` is the target request timestamp. STOP boundaries do not
reset state. Return `I2cTransaction(reply, new_state, readings)`:

- `reply`: exactly `read_len` bytes for OK, `b""` for a write ACK, or `None`
  for an intentional device NAK.
- `new_state`: immutable primitives (`None`, numbers, booleans, strings, bytes),
  recursively immutable tuples/frozensets, or frozen slots dataclasses composed
  of these values. Mutable containers and arbitrary objects are rejected.
- `readings`: a dictionary from declared names to values of the declared types.
  The helper copies readings into immutable display effects. Publish the fields
  needed by your checks when a measurement succeeds; an ACK alone creates no
  reading evidence.

The helper owns request validation, nondecreasing target time, link replies,
request sequence correlation, and `CustomI2cDisplay`. Irrelevant events are
ignored. Malformed I2C requests NAK before calling `transact`. Do not override
`step`, `start`, `validate`, or `config_types`.

Exceptions, wrong reply length, mutable state, undeclared readings or wrong
reading types raise `ModelError`, including the model class and cause. The
shell logs `MODEL_ERROR` and marks the run INCONCLUSIVE (exit 2, JUnit error).
A recovery NAK releases the target client but is not published as successful
device evidence. In `sim` and `up`, the connection and other devices remain
usable; the error stays in that session's diagnostic until a fresh connection.

## Controls and checks

`set` changes a configuration field through the same device FIFO as received
transactions, preserving user state. `bus` and `address` cannot change.

```toml
[[steps]]
name = "Change light"
kind = "set"
device = "light"
field = "illuminance_lux"
value = 450.0

[[checks]]
name = "Light measured"
kind = "eventually"
condition = { kind = "display", device = "light", field = "illuminance_lux", op = "eq", value = 450.0 }
```

Reading names and types are declared so typos are schema errors before launch.
Conditions use the same numeric, text and boolean operators as built-in
readings; their timestamps are target request timestamps. A setting changes
configuration, not observations: the program must make another measurement.
Wait for readiness using a value-independent sign, such as an OK I2C read;
assert the measured value in a check so a wrong model parameter produces FAIL.
Target `nak`/`disconnect` faults at the model's bus/address work normally.
Model-level faults are explicitly unsupported for custom devices.

```sh
uv run twinbench sim --bench scenarios/custom/bench.toml --port 4242
# In sim: set light illuminance_lux 450.0
uv run twinbench up --bench scenarios/custom/bench.toml --port 4242 --http-port 8000
uv run twinbench run scenarios/custom/run.toml --port 0 --timeout 5
# Requires built QNX services, the unchanged official sample, and an exclusive running guest:
uv run twinbench run scenarios/custom/qemu.toml --port 0 --timeout 30
```

The HTTP snapshot and WebSocket expose custom configuration and readings;
user state stays private to the runtime and is replaced by the literal marker
`"[not exposed: custom model state]"` in `state.user`, alongside `state.t_ns`.
This applies to every allowed state shape, including dataclasses inside
frozensets, nested tuples, and bytes; the model's allowed state types are unchanged.
Any other value that the board cannot represent, at any device boundary, becomes
an explicit `[unavailable: ...]` marker instead of breaking the connection.
The model helper validates reading names and their declared simple types before
creating reply/display effects; a type mismatch is a model error (INCONCLUSIVE).
The current page has a generic card; there are no custom sensor sliders.
For Python instance construction and synchronous tests, see [PYTEST.md](PYTEST.md).
