# POSIX target twin

`twinbench-hostsim` runs the same `tb_core` as the QNX shell, with a single
POSIX `poll` loop and `CLOCK_MONOTONIC` target timestamps. It connects to a host
TCP server; GPIO, PWM and I2C behavior belongs entirely to the core. It uses no QNX
SDK, daemon, sample binary, or hardware.

Build from `target/`:

```sh
uv run cmake --preset host
uv run cmake --build --preset host
uv run ctest --preset host
./build/host/hostsim/twinbench-hostsim --host 127.0.0.1 --port "$PORT"
```

`PORT` is the TCP port selected by your server. Both `--host` (a numeric IPv4 or
IPv6 address, such as `127.0.0.1` or `::1`) and `--port` (1–65535) are required.
The twin does not resolve DNS names. Tests bind their server to port zero and
pass the assigned port to the child process.

The host sends wire-v1 HELLO first. The core replies with target HELLO, all 28
GPIO_OUT snapshots, then snapshots of configured PWM channels. The wire format
and session rules are in [LINK.md](../../protocol/LINK.md). Partial reads and
writes are retained; payload validation uses the existing C codec. Malformed
wire data or `TB_EPROTO` ends the session with exit 76 and a diagnostic on stderr.
An incompatible wire version reports `INCOMPATIBLE_VERSION` with received and
supported versions. Other core receive errors are logged as `RECEIVE_STATUS`
with their numeric code, frame type, and sequence number; processing continues.

The target advertises GPIO|PWM|I2C|PHYS|FAULT. FAULT is enabled only by the HELLO
capability intersection; an unnegotiated FAULT ends the session with `TB_EPROTO`.
Send faults as wire frames from the host, without a stdin command. The core applies
them on receipt, even for a future header timestamp. To bound application time,
wait for a TIME_SYNC reply before sending FAULT, then request a second reply after
it; the two target timestamps provide the bounds. GPIO STUCK changes READ and
GPIO_OUT while retaining sample writes for CLEAR; DISCONNECT reports GPIO_OUT
level zero. Under any pin fault the core retains the last GPIO_IN, including
RELEASE, without applying it or emitting an edge/INPUT_APPLIED. CLEAR applies it
with its original related_seq and actual target time, without a phantom transition
through the old drive. Replacement preserves it; session reset discards it.
An earlier future GPIO_IN may become due after a later FAULT and follows this
same rule. Every sample WRITE under a pin fault emits GPIO_OUT with the same
effective level, even for an unchanged latch; consumers compare levels rather
than count frames. PWM frames always report sample settings; GPIO faults on a
PWM device pin are not modeled in v1 and the host rejects those commands.
I2C NAK completes new matching transactions locally; DISCONNECT also completes
matching pending requests. Both produce normal `I2C_RESULT ... 1 0 -` lines,
without I2C_XFER_REQ or timeout NOTICE. Local completion identifiers do not consume
wire sequence numbers: they are unique only among occupied slots, may repeat and
may equal an unrelated frame's seq. I2C_RESULT prints this local identifier.
CLEAR removes a resource's fault; disconnect/reset removes
all faults. Detailed semantics, including PWM and pull behavior, are in LINK.md.

## HC-SR04 echo

Bind a sensor at startup with `--hcsr04 <trigger>:<echo>`, for example
`--hcsr04 13:25` for the official C sample's pins. Repeat the option for up to
four sensors. Pins are decimal 0–27, must differ, and cannot be shared between
bindings; invalid bindings exit 64. Without this option there are no sensors or
local echo fronts. PHYS is still advertised; a valid PHYS for an unconfigured
trigger returns `TB_ENOTSUP` (logged code 9) and the session continues.

Negotiate PHYS in host HELLO and send `PHYS {pin: 13, kind: DISTANCE_MM,
value: 1000}` as a wire frame. The header `t_ns` is the physical state's effective
target time: late updates apply immediately, future updates are kept in the
core's 32-entry queue in timestamp order, preserving arrival order for ties.
Queue exhaustion returns `TB_ENOSPC` (code 3). Unnegotiated PHYS is `TB_EPROTO`;
unknown kinds are invalid wire payloads and end the session, as required by LINK.md.
Use a TIME_SYNC reply after PHYS as a receipt barrier before sending commands.

Configure the client through the existing stdin interface:

```text
SELECT 13 1
SELECT 25 0
EVENT 25 7 99 3
WRITE 13 1
NOW
WRITE 13 0
```

Keep the trigger HIGH for at least 10 us of target time (query NOW until that
condition holds). Its falling edge starts a measurement; additional triggers
are ignored until the falling echo has been processed. Echo rises after
`TB_HCSR04_RISE_DELAY_NS` (5 ms, declared in `tb_core.h`)
and falls after `round(distance_mm * 2000000 / 343)` ns.
This inverts the official sample's `distance_cm = echo_us * 0.0343 / 2`.
The modeled range is 20–4000 mm inclusive. Missing/out-of-range distance models
no obstacle, with a 38 ms HIGH echo. Updates during an active measurement only
affect the next measurement. Sensor constants follow the
[ElecFreaks datasheet](https://content.arduino.cc/assets/HCSR04.pdf) and the
[HC-SR04 sequence chart](https://www.darisus.de/Elektonikshop/Datenblaetter/ARDUINO/HC-SR04.pdf);
the burst occupies eight 40 kHz periods (200 us). The model's separate
turnaround lets the emulated client return from its trigger write before the
echo; it does not change the latched width.

The poll loop includes `tb_hcsr04_next_deadline` and invokes `tb_hcsr04_expire`.
Local fronts use the ordinary core input path: READ sees the effective level,
matching events reach the client, and the host receives INPUT_APPLIED NOTICE
with `related_seq=0` and actual target application time. Echo pin faults retain
the last local front until CLEAR, with the same semantics as GPIO_IN. Reset
cancels all pending fronts and PHYS updates, releases the echo drive and clears
distance/trigger tracking, while preserving wiring and client configuration.

The POSIX twin measures software scheduling, with millisecond poll granularity
on macOS. Overdue fronts use actual time; the fall follows the actual rise,
so their timestamps stay distinct and the pulse is never shortened. It is
unsuitable for microsecond accuracy claims about QNX.
CTest prints series of actual NOTICE widths at four distances and checks a
measured tolerance; pure-core unit tests check exact deadlines separately.

## Command interface

Send one ASCII command per stdin line. Names are case sensitive. Arguments are
unsigned decimal integers except I2C hex data; spaces/tabs separate fields, and CRLF is accepted.
The maximum line length before LF is 1151 bytes. A blank, malformed, overlong,
NUL-containing, or out-of-width command receives `TB_EINVAL` without execution.
EOF also terminates a final nonempty line. EOF disables command input while the
TCP session continues, including with stdin from `/dev/null` (POLLNVAL on macOS
is treated as EOF). `QUIT` ends processing, including subsequent queued lines.
Commands can run before HELLO or during reconnect; the core counts observations
made before a session as dropped. Wait for the target snapshot before starting a
live scenario.

Each processed line receives exactly one stdout response:

```text
RESULT <line_number> <status> <value>
```

Line numbers start at 1, including invalid lines. Status is the neutral `tb_core`
code, never native `errno`. Values are zero for errors and successful setters,
except `SELECT`, which returns the previous selection, and accepted I2C commands,
which return the request seq.

| Command | Meaning / value |
| --- | --- |
| `SELECT pin select` | Set function: 0 INPUT, 1 OUTPUT, 2–7 ALT0–ALT5; return previous function |
| `GET_SELECT pin` | Return current function |
| `WRITE pin level` | Set output latch to 0 or 1 |
| `READ pin` | Return effective level |
| `PUD pin pull` | Set pull: 0 OFF, 1 DOWN, 2 UP |
| `EVENT pin owner token edges` | Register: owner u32, token u64, edges 1 RISING / 2 FALLING / 3 BOTH |
| `REMOVE pin owner` | Remove the matching registration |
| `REMOVE_OWNER owner` | Remove this owner's registrations |
| `PWM_SETUP pin range frequency_hz mode` | Configure range u16 (1024), frequency u32, mode 1 MS / 2 BALANCED |
| `PWM_DUTY pin duty` | Set duty u16 (0–1024) |
| `I2C_SEND bus address stop timeout_ns hex` | Start a write-only RPC; return request seq |
| `I2C_RECV bus address stop timeout_ns read_len` | Start a read-only RPC; return request seq |
| `I2C_SENDRECV bus address stop timeout_ns read_len hex` | Start a combined write/read RPC; return request seq |
| `I2C_CANCEL seq` | Cancel a pending RPC started by this twin; return its seq |
| `NOW` | Return target monotonic nanoseconds (u64) |
| `DROPPED` | Return the core's lifetime lost observation count |
| `QUIT` | Reply successfully and exit 0 |

Pin and enum arguments must fit u8; semantic checks belong to `tb_core`.
`TB_OK=0`, `TB_EINVAL=1`, `TB_EBUSY=2`, `TB_ENOSPC=3`, `TB_ENOENT=4`,
`TB_EIO=5`, `TB_ETIMEOUT=6`, `TB_EPROTO=7`, `TB_EAGAIN=8`, `TB_ENOTSUP=9`.
Level-triggered event requests are invalid; the interface supports edges only.

I2C SEND/RECV/SENDRECV commands are nonblocking: their RESULT reports whether `tb_i2c_begin`
accepted the request, and its value is the core-assigned seq on success. Bus is
0–255, address is the unshifted 7-bit address (0–127), and stop is 0/1. The final
STOP follows stop; SENDRECV uses a repeated START between phases. `timeout_ns`
is a positive relative duration added to target command time; overflow is invalid.
`hex` is 1–512 bytes as contiguous hexadecimal pairs, without a `0x` prefix
(either letter case). Read length is 1–512 for RECV and 0–512 for SENDRECV.
The core supports eight occupied slots; full capacity returns `TB_ENOSPC`.
Before HELLO, or without negotiated I2C, begin returns `TB_EIO` with no slot.
Before HELLO, `tb_i2c_begin` also increments `dropped` without consuming seq.

`I2C_CANCEL` takes a decimal u32 seq and calls `tb_i2c_cancel`. On success it
immediately frees the core slot and removes the twin's client record. A cancelled
request produces no I2C_RESULT, I2C_ABANDONED, or timeout NOTICE. A later host
response is ignored with `RECEIVE_STATUS code=4` (`TB_ENOENT`); the session stays
open. Unknown, already cancelled, or completed seq returns `TB_ENOENT` with value
zero without stopping the process. Completions already collected before a cancel
command retain their I2C_RESULT; cancel then returns `TB_ENOENT`.

Each accepted I2C request that is not cancelled produces a separate stdout completion line:

```text
I2C_RESULT <seq> <i2c_status> <read_len> <hex_or_dash>
```

I2C status is 0 OK, 1 NAK, or 2 TIMEOUT, distinct from the core status in RESULT.
Bytes use lowercase hex; an empty result uses `-`. NAK/TIMEOUT always have zero
length. Completions may arrive in any order, interleaved with RESULT and EVENT;
dispatch by seq. The shell copies and releases results with `tb_i2c_take`.
It wakes at `tb_i2c_next_deadline` and calls `tb_i2c_expire`; expiration emits
one I2C_TIMEOUT NOTICE on the link. Before reset, the shell collects already
completed responses as I2C_RESULT. Requests still pending at reset (including
disconnect, QUIT and signals) instead produce:

```text
I2C_ABANDONED <seq> verdict=INCONCLUSIVE
```

These requests have no I2C_RESULT and no timeout NOTICE. The core's reset TIMEOUT
only releases the client; it is not evidence of deadline expiration. QUIT still
exits 0, and its final stderr diagnostic includes `verdict=INCONCLUSIVE` if any
request was abandoned. An accepted request that is not cancelled produces exactly one I2C_RESULT or
I2C_ABANDONED line.
QUIT, signals, GPIO commands and incoming frames remain responsive during I2C.

For example, a combined sensor command followed by a two-byte read is:

```text
I2C_SENDRECV 1 68 1 1000000000 2 2400
```

After `RESULT <line> 0 <seq>`, a successful host response containing bytes
`01 02` produces `I2C_RESULT <seq> 0 2 0102`. A missing response produces
`I2C_RESULT <seq> 2 0 -` when the one-second target deadline is processed.

Registered events are separate stdout lines, interleaved with responses:

```text
EVENT <owner> <token> <pin> <edge> <level> <t_ns>
```

Tokens and owners are returned unchanged. Events caused by a command precede its
RESULT. A test client must dispatch EVENT and RESULT separately. Events use actual
target time; they may also occur during disconnect, when reset releases a driven
input to its pull. Diagnostics go only to stderr. Consume stdout continuously:
client output is bounded, and an unread/broken output channel is an infrastructure
error rather than silent success.

For the official `led-button` pin configuration, send:

```text
SELECT 20 0
PUD 20 2
EVENT 20 7 99 3
SELECT 16 1
WRITE 16 0
```

Then the host sends GPIO_IN for GPIO20 LOW. The client receives
`EVENT 7 99 20 2 0 <t_ns>` and can send `WRITE 16 1`; the host receives GPIO_OUT
for GPIO16 HIGH. A host GPIO_IN RELEASE (level 2) restores the pull-up and emits
a rising event. The client sends `WRITE 16 0` to turn the LED off. This input
interface replaces the sample client; it does not implement sample debounce or
LED logic inside the shell. Unchanged latch/function writes need not emit a frame.

## Bounds, disconnects, and exit codes

The three fixed queues each hold 128 copied records: outgoing link frames,
deferred GPIO_IN, and client events. The link callback does no socket I/O,
allocation, or logging and immediately returns `TB_EIO` if unavailable/full.
The core records that observation loss through `tb_link_dropped`; GPIO/PWM
commands retain their core result. The writer alone encodes and sends frames,
retaining a partially sent head until completion. A full deferred-input queue
ends the transport as an infrastructure error (74); a full client-event queue
ends the process with 74. Stdout has a separate 64 KiB buffer.

Before processing each received frame, the shell applies queued GPIO_IN whose
target `t_ns` is due, in ascending timestamp order with arrival order breaking
ties. A received GPIO_IN at or before the current target time is then passed to
the core immediately, in arrival order, ahead of subsequent frames such as TIME_SYNC.
Only future GPIO_IN is queued; equal future timestamps keep arrival order.
Under a pin fault the core retains it until CLEAR, including an earlier queued
input that becomes due under a later fault. INPUT_APPLIED carries actual
application time at CLEAR in that case. Scheduling makes no timing
claims about Raspberry Pi or QEMU.

On every transport/session shutdown, the shell discards RX bytes, TX frames and
deferred inputs, then calls `tb_link_session_reset`. It initializes the core only
once. Reset preserves sample pins, PWM, subscriptions, dropped count, and lifetime
sequence counter, and releases host input drives while discarding retained inputs.
Client events caused by release
and I2C completion/abandonment lines are retained. By default a disconnected TCP connection
ends the process with 74.

Frame assembly has a fixed 2-second deadline starting with the first received byte
(`TB_LINK_FRAME_TIMEOUT_NS`). Later header/payload fragments do not extend it.
Expiry logs `TB_LINK_FRAME_TIMEOUT ... INCONCLUSIVE` and follows the same reset
and exit-74 / `--reconnect` behavior as transport loss. Complete frames disarm
the deadline; silence between frames has no timeout. The separate initial
TCP/HELLO deadline still applies until the handshake completes.

An established session's TX enqueue failure logs `TB_LINK_TX_OVERFLOW ... INCONCLUSIVE`
and stops applying host inputs or handing queued/new frames to the transport,
including TIME_SYNC replies. Earlier transport-owned bytes may still arrive;
the disconnect invalidates completeness. The normal reset discards pending TX/RX and deferred inputs;
exit is 74, or `--reconnect` starts a new session. GPIO/PWM commands still succeed
and the core's dropped counter increases. Before HELLO, observations only increase
dropped; there is no session to close.

With `--reconnect`, transport loss starts a new bounded connection attempt window;
connection refusal is retried at 100 ms intervals. `--timeout-ms N` sets that
window and the initial TCP/HELLO deadline (default 3000, allowed 1–600000). A TCP
connection alone does not restart the deadline: the host must complete HELLO.
After success, a later transport loss gets a fresh window. Every session starts
with a new host HELLO followed by the core's HELLO and snapshot, with continuing
outgoing seq. Protocol errors remain final even with `--reconnect`. Commands,
client event delivery, and signal handling continue during connection attempts.
Multiple connection attempts are summarized once per window as
`CONNECT_RETRY attempts=N` when HELLO succeeds, the deadline expires, or shutdown
ends the attempts. The count includes the window's successful TCP attempt, if
any. Exhaustion also reports `CONNECT_TIMEOUT`. `LINK_DISCONNECTED` is reserved
for a session whose host HELLO was accepted; unsuccessful connection attempts
do not each report a disconnected session.

| Exit | Meaning |
| --- | --- |
| 0 | Explicit QUIT completed |
| 64 | Invalid CLI arguments |
| 69 | TCP connection / HELLO deadline expired, including reconnect exhaustion |
| 74 | Disconnected link without reconnect, local I/O failure, or queue overflow |
| 76 | Malformed frame, incompatible version, or core `TB_EPROTO` |
| 130 | SIGINT handled |
| 143 | SIGTERM handled |

Signal handlers only set a flag and wake the loop through a nonblocking self-pipe.
Cleanup closes the socket and descriptors and resets the session. Pending client
output gets at most one second to drain; an output failure takes exit 74.
The shell saves inherited stdin/stdout status flags before setup and restores
them on exit, including signals, transport loss, and setup failure. An inherited
`O_NONBLOCK` flag is preserved; a blocking terminal returns to blocking mode.
Infrastructure diagnostics carry `verdict=INCONCLUSIVE`; no exit code asserts a
scenario PASS or FAIL. Lost observations are also reported at exit.

CTest includes queue/adapter unit tests and real child-process TCP tests for
HELLO/snapshots, led-button, reconnect, stable scheduling, partial frames,
recoverable receive errors, incompatible versions, deadlines, signals, and EOF.
I2C tests cover all three command forms, both 512-byte phases, out-of-order
responses, NAK, remote/local TIMEOUT, late responses, reset/reconnect and QUIT
with a pending request. Cancellation tests distinguish silent cancel from expire,
reject unknown/completed seq, ignore late replies, and reuse a freed slot at full capacity.
FAULT process tests send TCP frames to exercise STUCK/CLEAR with sample writes,
local NAK without wire requests or sequence gaps, DISCONNECT with a late response,
and a future GPIO_IN retained under a later FAULT until CLEAR without a phantom edge.
Regressions check late GPIO_IN arrival order within a TCP batch, ordering before
TIME_SYNC, aggregate retry logs, and inherited pipe flags after every child exit.
Tests use the existing C codec, readiness/deadline waits, and PID-specific cleanup.
EOF/QUIT are distinct, and no test uses a fixed sleep.
