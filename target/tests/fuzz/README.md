# Generated-input tests for `tb_core`

Two [libFuzzer](https://llvm.org/docs/LibFuzzer.html) harnesses feed generated input into the pure core
(`target/core`). They are built with AddressSanitizer and UndefinedBehaviorSanitizer and only by the `fuzz`
preset: the `host` and `qnx-aarch64le` presets and `tools/check.sh` neither build nor run them.

| Harness | Input | What it exercises |
|---|---|---|
| `fuzz_link` | A setup byte, then records of a 16-bit length and frame bytes | `tb_link_decode` on an exact-size heap copy of every record; each accepted frame goes to `tb_link_receive`, then `tb_i2c_expire`, `tb_hcsr04_expire`, `tb_hcsr04_next_deadline` and `tb_hcsr04_next_fall` |
| `fuzz_client` | A setup byte, then records of an operation, a selector and arguments | `tb_gpio_execute` with arbitrary subtype, pin and argument bytes, event registration and removal, bench input, I2C begin/complete/take/cancel/expire, HC-SR04 PHYS and echo scheduling, session reset and clock steps, in any order |

The setup byte selects the conditions of a run: a failing `link_send` port, a failing `deliver_event` port, no
host session, no negotiated capabilities, an open I2C transfer and a configured HC-SR04 binding.

Besides the sanitizers, the harnesses stop on these conditions:

- the decoder or a core call returns a value outside its status enum;
- a frame the decoder accepted does not encode again, or its second encoding differs from the first;
- the core hands the `link_send` port a frame that the encoder rejects;
- a pending falling echo edge is reported without pending work, or earlier than the earliest pending deadline.

## Build and run

Apple clang ships no libFuzzer, so the preset needs another clang, passed through the standard `CC` variable.
Configuring with a compiler that lacks libFuzzer stops with a message that names this fix. The commands below
were run on macOS with LLVM from Homebrew; on Linux a distribution clang should work the same way, but that was
not tried here.

```sh
cd target
CC="$(brew --prefix llvm)/bin/clang" uv run cmake --preset fuzz
uv run cmake --build --preset fuzz
uv run python tests/fuzz/make_corpus.py ../protocol/vectors/link-v1.txt build/fuzz/corpus
cd build/fuzz
mkdir -p work/link work/client
cp corpus/link/* work/link/ && cp corpus/client/* work/client/
./tests/fuzz/fuzz_link work/link -max_total_time=600 -max_len=4096 -print_final_stats=1
./tests/fuzz/fuzz_client work/client -max_total_time=600 -max_len=4096 -print_final_stats=1
```

`make_corpus.py` derives the starting inputs from the link golden vectors: one `fuzz_link` input per vector plus
all vectors in one session (86 inputs), and 15 `fuzz_client` inputs built from the GPIO, PWM, I2C and PHYS
vectors. The generated corpus is reproducible and is not committed.

`./tests/fuzz/fuzz_link work/link -runs=0 -print_coverage=1` prints the functions a corpus reaches.

## Measured run

Recorded on 2026-11-15: Apple M4 Pro, macOS 27.2, Homebrew clang 23.1.5, `RelWithDebInfo`, one process per
harness, 600 s each, core API 0.3.

| Harness | Executions | Executions per second | Final corpus | Peak memory | Sanitizer reports, crashes, timeouts |
|---|---|---|---|---|---|
| `fuzz_link` | 33,216,378 | 55,268 | 688 inputs, 595 KB | 691 MB | none |
| `fuzz_client` | 14,555,606 | 24,218 | 1,492 inputs, 487 KB | 851 MB | none |

Function-level report of the final corpora (`-print_coverage=1`): the harness binaries contain 45 instrumented
core functions from `tb_core.c`, `link_codec.c` and `hcsr04.c`. `fuzz_link` reaches 28 of them and `fuzz_client`
41; every one of the 45 is reached by at least one harness (24 by both, 4 only by `fuzz_link`, 17 only by
`fuzz_client`). `fuzz_link` does not reach the client-side entry points (GPIO commands and bench input, events,
PWM, I2C take/cancel and deadlines, session reset, the drop counter); `fuzz_client` does not reach `tb_link_decode`, its two integer readers and FAULT
application, because it builds frames in memory instead of decoding bytes. `tb_core_version` returns a constant
and is not linked into the harnesses.

These numbers describe this run only. A run without reports shows that this input generator found no defect
in the stated time; it is not evidence that none exists.

## Outside the scope

- The QNX shell: resource-manager message handling in `target/qnx/twinbenchd` (length checks of `_IO_MSG`,
  the I2C RPC channel) lives outside `tb_core` and is covered by the on-target tests in `target/tests/ontarget`.
- The Python codec in `host/core`; it shares the golden vectors with the C codec.
- Concurrency: each harness drives one core instance from one thread with a simulated clock.
- The `qnx-aarch64le` build: the harnesses run on the development host, not in the QNX guest.
