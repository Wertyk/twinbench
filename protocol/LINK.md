# TwinBench link protocol — version 1

> The entire v1 wire format is frozen, including PHYS and FAULT, together with
> `protocol/vectors/`. Wire changes require a material decision, a version bump and updated codecs/vectors.
> The C API in `target/core/include/tb_core.h` may grow additively (new functions/enum values and an increment
> of `TB_CORE_VERSION_MINOR`) only for explicitly authorized FAULT application or PHYS, echo wiring and
> edge scheduling work. These additive changes explicitly include replacing TB_ENOTSUP for
> FAULT/PHYS in `tb_link_receive` with real handling and expanding the target HELLO capabilities for that work.
> Other changes to existing signatures or semantics remain material decisions.

The link connects the target (`twinbenchd` on QNX, or the host twin `target/hostsim`) with the host simulator
(`twinbench`). The target connects out to the host over TCP; in QEMU user-mode networking the host is `10.0.2.2`.

## Principles

- **Binary frames, little-endian, fixed-width integers.** Codecs are hand-written in C (`tb_core`) and Python
  (`twinbench_core.link`). Both must pass the same golden vectors. No padding, native structures or floats on the wire.
- **The target is the source of truth for time.** `t_ns` is the target's monotonic time in nanoseconds. The host
  keeps an offset from `TIME_SYNC` and never stamps target events with its own receive time.
- **Bounded sizes.** `len` is at most `TB_LINK_MAX_PAYLOAD = 1024`. Maximum frame size is 1042 bytes. Each I2C
  write/read is independently limited to 512 bytes. A larger value is an error, never a buffer overrun.
- **Versioned.** The first frame each side sends is `HELLO`. Only version 1 is accepted; no implicit downgrade.
  A version mismatch closes the link with a clear error. Unknown types, capabilities, enum values and extra bytes
  are rejected. Wire extensions require a new version.

## Frame

The header is exactly 18 bytes. Offsets are decimal byte offsets from the beginning of the frame.
All integers are unsigned and little-endian, including unaligned fields. There is no checksum or terminator.

| Offset | Field | Type | Notes |
|---|---|---|---|
| 0 | `magic` | u16 | `0x4254` (wire bytes `54 42`, ASCII `TB`) |
| 2 | `version` | u8 | Peer version, must be 1 |
| 3 | `type` | u8 | IDs 1..10 below |
| 4 | `seq` | u32 | Per-sender counter; responses echo the request `seq` |
| 8 | `t_ns` | u64 | Target monotonic time; host-originated frames use an estimate of target time |
| 16 | `len` | u16 | Payload length, 0..1024; also constrained by type |
| 18 | `payload` | u8[len] | Type-specific |

The core owns `seq` for every frame it sends, including HELLO, observations, I2C requests, NOTICE and TIME_SYNC
replies; the target shell never assigns it. The outgoing counter belongs to the lifetime of the core instance,
from `tb_core_init`, and `tb_link_session_reset` never resets it. It advances by exactly 1 modulo 2^32 for each
new frame attempt, even if the shell queue rejects the frame. The first frame of each session is the target
HELLO with the current counter value; the host must not assume a zero starting value. TIME_SYNC replies echo
the host request seq and neither advance nor participate in the target's counter sequence.

The host takes its sequence base from the target HELLO. Every subsequent target frame except a TIME_SYNC reply
must have seq equal to the previous counted frame's seq plus 1 modulo 2^32. Any gap is a lost-frame indication
and makes the run INCONCLUSIVE. `tb_link_dropped` is target-local diagnostics only, not the host's loss detector.

No seq values are skipped for I2C slots. A collision is possible only after a full 2^32 counter cycle: if the next
seq is held by an occupied I2C slot (pending or completed but not taken), `tb_i2c_begin` returns TB_EBUSY without
sending, allocating another slot or advancing the counter. The host owns an independent outgoing counter; I2C
responses echo the target request seq. Correlation includes the connection and request type, not just seq.
The I2C router supports at most 8 occupied slots.

TCP reads may split or combine frames. The shell buffers 18 bytes, rejects an excessive `len` before buffering
payload, then calls decode with exactly `18 + len` bytes. The codec does not perform I/O, retain partial input,
check session order/direction, or advance clocks. On malformed input the shell closes the session; it does not
scan arbitrary payload bytes for the next magic. Infrastructure failures produce an INCONCLUSIVE run verdict.

### Core session lifecycle

`tb_core_init` initializes the lifetime counter; session reset preserves it. Both leave the core awaiting a host
HELLO and send nothing. The host sends HELLO first. The shell passes decoded frames to `tb_link_receive`; the
core checks the version retained in the in-memory Frame, host role, known capabilities and session order.
A valid first host HELLO negotiates capabilities.
Core API 0.3 advertises GPIO|PWM|I2C|PHYS|FAULT.
NOTICE needs no separate capability bit:
INPUT_APPLIED belongs to GPIO and I2C_TIMEOUT to I2C. Unknown/duplicate HELLO, wrong directions, unnegotiated
GPIO/I2C traffic and unsolicited TIME_SYNC responses return TB_EPROTO. HELLO/TIME_SYNC are base features.

After accepting the host HELLO, the core queues its own HELLO with the current seq, then GPIO_OUT snapshots
for all 28 pins (select, output latch and pull), then PWM snapshots for every configured channel. Snapshot
frames use target now_ns. This mandatory handshake state transfer precedes normal feature traffic; capabilities
gate feature operations, not this initial state snapshot. The shell's fixed-capacity link_send queue must hold
at least 57 frames (1 HELLO + 28 GPIO_OUT + up to 28 PWM). A smaller/full queue can lose the snapshot; rejected
frames count as dropped and the shell closes the session under the enqueue-failure rule below, making the run
INCONCLUSIVE even when no later counted frame exposes a seq gap.

Once HELLO is accepted, the core handles GPIO_IN, I2C_XFER_RESP, TIME_SYNC requests and negotiated FAULT.
Unnegotiated FAULT returns TB_EPROTO. PHYS requires negotiated PHYS, otherwise TB_EPROTO. A PHYS frame whose pin
is not a configured sensor trigger returns TB_ENOTSUP and leaves the session open; an update with a future `t_ns`
is held until due, and a full queue of held updates returns TB_ENOSPC without changing state.
The shell schedules future GPIO_IN frames in stable order: ascending t_ns, with arrival order breaking ties.
It invokes receive when each frame is due; the core never waits.
Late GPIO_IN reaches the core immediately; a [pin fault](#fault-4-bytes) retains it until CLEAR. Otherwise the
core applies it immediately and stamps INPUT_APPLIED with actual target now_ns. The stateless codecs
validate wire fields; session/negotiation checks belong to the core. Invalid caller-built frames return TB_EPROTO.

Among `tb_link_receive` results, only TB_EPROTO causes the shell to close the session. The shell logs TB_ENOENT,
TB_ENOTSUP and TB_EINVAL (if returned for an individual field) and continues processing. TB_ENOENT for an I2C
response after expire or cancel is an expected late response, including under TCG, not a reason to disconnect.

On disconnect the shell discards old RX/TX and deferred GPIO_IN queues and calls `tb_link_session_reset`.
Reset clears negotiation/sync state and all GPIO/I2C faults, and preserves the lifetime outgoing seq. Pending I2C become completed
TIMEOUT responses retained for take/cancel; already completed responses remain. Reset releases every input
level driven by the host via GPIO_IN, like physically disconnecting the bench: those pins become undriven and
their input levels follow their pulls (UP=1, DOWN/OFF=0). On INPUT pins, any resulting effective level change
delivers the registered matching edge at target now_ns. Reset preserves select, output latch, pull, PWM, sample
event registrations and the dropped counter; `/dev/gpio` clients keep subscriptions. It sends no frames or NOTICE
on the disconnected link and does not consume seq for these releases.
Shells classify the disconnected run as an infrastructure error independently of the bus-level TIMEOUT/NAK result.

All ports are bounded and nonblocking, not only on the RT path. `link_send` copies a frame into a fixed-capacity
shell queue of at least 57 frames and immediately returns TB_EIO if unavailable/full; it does no socket I/O and
retains no pointers.
If enqueue fails during an established session, the shell stops applying host inputs and handing queued or new
frames (including TIME_SYNC replies) to the transport, closes the session, discards its queues and resets the
core session. Frames handed to the transport before the failure, including the link thread's current send
buffer and bytes already in TCP, may still reach the host; for a counted-frame loss, their counted seq precedes
the first rejected seq.
The subsequent disconnect makes the run INCONCLUSIVE, and the shell follows its normal reconnect or link-loss
exit policy; a TIME_SYNC reply already handed to the transport cannot certify completeness after that disconnect.
The shell also closes and resets a session if a frame is not assembled within 2 seconds of its first received
byte, without extending this deadline for later bytes or limiting silence between complete frames.
Before the first accepted host HELLO, a separate handshake deadline bounds even a completely silent TCP
connection: `twinbenchd` allows 5 seconds from connection establishment, then logs `TB_LINK_HELLO_TIMEOUT`
and resets/reconnects as on transport loss; hostsim uses its documented `--timeout-ms` TCP/HELLO window.
Accepting HELLO disarms this deadline; established sessions may remain silent indefinitely.
The core is authoritative for GPIO/PWM state. A failed observation enqueue leaves the committed state and TB_OK
command result unchanged. `tb_link_dropped` returns the count of lost outgoing frames since init, saturating at
UINT32_MAX; it survives session reset. Before HELLO, observations are counted as dropped without consuming seq.
After HELLO, every failed enqueue (including HELLO, NOTICE, TIME_SYNC and I2C) increments dropped. Only
`tb_i2c_begin` returns TB_EIO because of a link failure and retains no slot; other send failures do not propagate.
The core ignores every deliver_event return value; delivery failure never changes the result of tb_gpio_execute,
tb_gpio_input, tb_link_receive or any other core function. The shell removes a dead client through
`tb_event_remove_owner` outside callbacks; delivery failures do not roll back input state or become TB_EIO.

## Types

Payload offsets below start at the first payload byte. Arrays contain exactly the stated number of bytes.
There are no optional fields. All ranges and constant fields are checked on encode and decode.

| ID | Type | Direction | Purpose |
|---|---|---|---|
| 1 | `HELLO` | both | Version and capabilities |
| 2 | `GPIO_OUT` | target → host | Pin state or [GPIO fault](#fault-4-bytes) observation |
| 3 | `GPIO_IN` | host → target | A modelled input changed level (button, PIR) |
| 4 | `PWM` | target → host | Complete PWM setup/duty snapshot |
| 5 | `I2C_XFER_REQ` | target → host | One I2C transaction |
| 6 | `I2C_XFER_RESP` | host → target | Read bytes and status: OK / NAK / TIMEOUT |
| 7 | `PHYS` | host → target | Slow physical state for on-target signal generation |
| 8 | `TIME_SYNC` | both | Offset estimation |
| 9 | `FAULT` | host → target | Inject or clear a hardware-level fault |
| 10 | `NOTICE` | target → host | Actual input application or local I2C timeout |

### HELLO (8 bytes)

`0: role u8 | 1: gpio_count u8 | 2: pwm_range u16 | 4: capabilities u32`

Role: 1 target, 2 host. `gpio_count = 28`, `pwm_range = 1024` on both sides.
Capabilities: bit 0 GPIO, bit 1 PWM, bit 2 I2C, bit 3 PHYS, bit 4 FAULT; bits 5..31 must be zero.
Zero capabilities is legal. Peers use the intersection for feature operations; sending an unnegotiated operation
is a session error. The mandatory state snapshot after HELLO is handshake state, independent of that intersection.
The header carries the protocol version. Initial host HELLO may use `t_ns = 0` until synchronization.

### GPIO_OUT (4 bytes)

`0: pin u8 | 1: level u8 | 2: select u8 | 3: pull u8`

Pin 0..27; level 0/1. Select: 0 INPUT, 1 OUTPUT, 2 ALT0, 3 ALT1, 4 ALT2, 5 ALT3, 6 ALT4, 7 ALT5.
Pull: 0 OFF, 1 DOWN, 2 UP. This is a complete state snapshot, including the driven latch when selected as INPUT.
Under a [GPIO fault](#fault-4-bytes), level reports the effective bench-visible level instead of the sample's
latch. GPIO_OUT is also emitted when the fault changes its reported level and for every sample WRITE under
the fault, even an unchanged latch. Consumers compare levels rather than count frames to detect transitions.
These are TwinBench values; the QNX adapter translates native values without exposing QNX headers to the core.

### GPIO_IN (2 bytes)

`0: pin u8 | 1: level u8`

Pin 0..27; level 0 LOW, 1 HIGH, 2 RELEASE. RELEASE removes the host's input drive. All pins start undriven; until
the host drives a pin, READ on INPUT returns UP=1, DOWN=0, OFF=0. Release restores this pull-derived level.
Any effective INPUT level change caused by GPIO_IN, release or a changed pull delivers a registered matching edge;
repeated effective levels do not deliver edges. Input drive state is retained separately from the output latch.
The core supports rising/falling/both edges only: the shell rejects high/low level events with EINVAL. No official
sample in scope uses level events.

`t_ns` is the requested application time in target coordinates. The shell schedules future inputs by t_ns, stably
preserving arrival order when timestamps are equal; late inputs are applied immediately.
Without a pin fault, the core emits INPUT_APPLIED NOTICE for every GPIO_IN application (including release and
repeated levels), and for a changed pull on an undriven INPUT. Under a [GPIO fault](#fault-4-bytes), GPIO_IN is
retained without an edge or NOTICE until CLEAR applies the last retained input; pull changes emit no NOTICE.
NOTICE carries the actual target application time.
High-frequency echoes are generated locally from PHYS, not by network GPIO_IN edges.

### PWM (10 bytes)

`0: pin u8 | 1: range u16 | 3: duty u16 | 5: frequency_hz u32 | 9: mode u8`

Pin 0..27, range exactly 1024, duty 0..1024 inclusive, frequency_hz 1..4294967295.
Mode 1 MS (`TB_PWM_MODE_MS`), 2 BALANCED (`TB_PWM_MODE_BALANCED`); other modes are invalid.
Duty 0 is off; duty 1024 is fully on. Setup reports duty 0. Every later duty update reports all fields.
The client's frequency and mode are preserved directly, without conversion to a period. Both official PWM
samples in scope use MS. A lost PWM observation does not change the successful command result or local state.

### I2C_XFER_REQ (7 + write_len bytes)

`0: bus u8 | 1: address u8 | 2: stop u8 | 3: write_len u16 | 5: read_len u16 | 7: data u8[write_len]`

Bus 0..255, 7-bit address 0..127 (no shifted R/W bit), stop 0/1. Each length is 0..512; at least one is nonzero.
Write-only, read-only and combined write-then-read are supported. In a combined transaction there is a repeated
START between phases; stop controls the final STOP. Official C samples use stop=1. No native devctl structure
crosses the link. `t_ns` is the target transaction start time.

### I2C_XFER_RESP (3 + read_len bytes)

`0: status u8 | 1: read_len u16 | 3: data u8[read_len]`

Status: 0 OK, 1 NAK, 2 TIMEOUT. Length 0..512; NAK/TIMEOUT must have length 0.
OK must contain exactly the request's read_len (zero for write-only). This correlation check belongs to the
router, since a stateless codec cannot know the request. Response `seq` echoes the request. Response `t_ns` is
the host's estimate of target time when the model completed. The target router uses its own monotonic clock
for deadlines and completion timestamps. A missing/late response becomes TIMEOUT, mapped to bus NAK by the
shell. Unknown/duplicate responses must not complete a different request.

### PHYS (6 bytes)

`0: pin u8 | 1: kind u8 | 2: value u32`

Pin 0..27 identifies the configured sensor's trigger pin. Kind 1 is distance in millimetres; value 0..4294967295.
This is slow physical state, effective at `t_ns`. Sensor-to-echo-pin wiring and the timing algorithm belong to
target configuration/logic; this packet neither assigns an echo pin nor specifies an edge timestamp.

### TIME_SYNC (9 bytes)

`0: mode u8 | 1: host_ns u64`

Mode 0 request, 1 response. The host sends a request with its monotonic send time in host_ns and its current
target-time estimate in the header (0 if unknown). The target replies immediately with the same seq and host_ns,
and a fresh target `t_ns`. If host send/receive times are h0/h1, estimate target minus host offset as
`t_ns - (h0 + (h1 - h0) / 2)` using signed/wide arithmetic outside the codec. No clock is changed. Uncertainty
includes half the round-trip time; offset estimation is not a timing accuracy claim. Host clocks are used only
for this estimate; recorded target events retain target timestamps. Matching/expired sync requests are tracked
by the shell. No unsolicited responses or response-to-response loops.

### FAULT (4 bytes)

`0: scope u8 | 1: resource u8 | 2: address u8 | 3: kind u8`

Scope 1 GPIO: resource is pin 0..27, address must be 0; kind 0 CLEAR, 1 STUCK_LOW, 2 STUCK_HIGH, 3 DISCONNECT.
Scope 2 I2C: resource is bus 0..255, address is 0..127; kind 0 CLEAR, 3 DISCONNECT, 4 NAK.
A fault replaces the previous fault for that resource (a GPIO pin or an exact I2C bus/address pair).
CLEAR removes it and succeeds even when no fault exists. Session reset removes all faults while preserving
sample configuration and already completed I2C results.

FAULT requires negotiated FAULT capability and is applied on receipt, preserving order among FAULT frames;
it is never queued for the header `t_ns`. That timestamp expresses host intent. Only GPIO_IN with a future
`t_ns` is deferred by the shell: an earlier GPIO_IN can reach the core after a later FAULT and is then retained
under that fault until CLEAR, as described below. To bound FAULT application time, the host waits for a TIME_SYNC
response before sending FAULT, then requests another TIME_SYNC response after it. Their two target timestamps
bound application from below and above. Fault changes alone do not emit INPUT_APPLIED; CLEAR can emit it for
a retained input.

For GPIO, STUCK_LOW/HIGH overrides the effective line level seen by sample READ, INPUT edge detection and
GPIO_OUT. The sample's output latch is retained: sample writes during STUCK become visible after CLEAR.
Applying, replacing or clearing a fault delivers a registered matching INPUT edge
if the effective input level changes. GPIO_OUT reports the effective fault level, including on latch/function/pull
updates, and fault application/removal emits a GPIO_OUT at target now_ns when its reported level changes.
Every sample WRITE under a pin fault emits GPIO_OUT with the effective fault level, even when the sample
repeats its previous latch value. Consumers must compare levels rather than count these frames as transitions.
Without a fault, GPIO_OUT retains its normal output-latch semantics, including when selected as INPUT.

GPIO DISCONNECT breaks the connection to the bench: INPUT reads its pull (UP=1, DOWN/OFF=0), while OUTPUT/ALT
reads the local sample latch. GPIO_OUT reports zero because the bench device sees no signal. Other pins are
unaffected. Edge delivery remains INPUT-only.

For any pin fault (STUCK_LOW/HIGH or DISCONNECT), GPIO_IN is retained without changing the applied input drive,
delivering an edge or emitting INPUT_APPLIED. The core keeps only the last received level, including RELEASE,
and its seq. CLEAR applies that input at actual target now_ns, delivers a matching INPUT edge if the effective
level changes, and emits exactly one INPUT_APPLIED with the retained frame's related_seq and the resulting
level. The transition is from the fault's effective level directly to the resulting level, without an intermediate
return to the pre-fault drive. Earlier retained inputs produce no NOTICE. Without a retained input, CLEAR restores
the previous drive. Replacing a fault preserves the retained input; session reset discards it and releases host
drives. No INPUT_APPLIED is emitted while a pin fault is active, including for pull changes.

PWM frames report sample configuration/duty, unchanged by GPIO faults. GPIO faults on a PWM device pin are
not modeled in v1; the host rejects such commands. The core need not reject a decoded frame: the static GPIO
rules above remain defined, and no PWM waveform edges are synthesized.

For I2C, NAK makes new transactions to the exact bus/address complete locally with NAK and zero read bytes,
without I2C_XFER_REQ. Existing pending transactions are unaffected by NAK. DISCONNECT does the same for new
transactions and additionally completes all pending transactions to that bus/address as NAK immediately when
applied, even if a deadline has passed but expiration has not yet been processed. Completed results are retained.
A late I2C_XFER_RESP for a disconnected transaction returns TB_ENOENT, before or after take, and does not close
the session. Neither fault emits a timeout NOTICE. Other addresses and buses are unaffected.

Normal request validation, negotiated I2C capability and the eight-slot bound still apply. A local NAK occupies
a completed slot until take/cancel. Its identifier is selected from free values below the next outgoing wire seq
(with u32 wrap); only occupied slots require unique identifiers. It does not consume the outgoing wire counter
or introduce an observation gap. This identifier is not a wire seq: it may repeat after take/cancel and may equal
the seq of an unrelated frame. The POSIX twin prints it in I2C_RESULT. No host request exists for that identifier.
CLEAR allows subsequent transactions
to reach the host and does not alter previously completed results.
Stochastic/model-specific faults are model inputs on the host; this packet has no random generator or seed.

### NOTICE (7 bytes)

`0: kind u8 | 1: pin u8 | 2: level u8 | 3: related_seq u32`

Kind 1 INPUT_APPLIED: pin 0..27, effective input-source level 0/1 (never RELEASE). Header t_ns is the actual
target application time, not the requested time from GPIO_IN. related_seq echoes the originating GPIO_IN seq,
including release. For a local pull change, a locally generated sensor echo edge or a direct tb_gpio_input call without an incoming
frame, related_seq=0.
It is observational context, not an RPC response; a zero value alone does not prove that a GPIO_IN request exists.
Repeated GPIO_IN levels normally still produce a NOTICE, although they do not produce another registered edge.
Under a [GPIO fault](#fault-4-bytes), INPUT_APPLIED is deferred until CLEAR and emitted only for the last retained
input, with its original related_seq, the resulting level and actual target application time. No such NOTICE is
emitted under an active pin fault.

Kind 2 I2C_TIMEOUT: pin=255 (`TB_NOTICE_NO_PIN`), level=0, related_seq is the expired I2C request seq. Header t_ns
is the actual target time when expiration was processed. Emit once when an RPC expires, including discovery of
an expired deadline on response arrival. Timeout processing is idempotent. Cancel and session reset do not emit
timeout NOTICE. The header seq is independently assigned by the core; related_seq is never used to complete an
RPC on the host. Unknown kinds, invalid pins/levels, or a payload size other than 7 are rejected.

## Codec errors and ownership

C returns `tb_link_error_t`; Python raises `CodecError` with matching `.code` (`Error` enum).

| Code | Name | Meaning |
|---|---|---|
| 0 | OK | Success |
| 1 | ARGUMENT | NULL C argument |
| 2 | SHORT | Fewer than 18 header bytes, or fewer bytes than header len requires |
| 3 | MAGIC | Wrong magic |
| 4 | VERSION | Unsupported peer version; byte 2 is the peer's version |
| 5 | TYPE | Unknown type |
| 6 | LENGTH | len > 1024, trailing bytes, wrong fixed size or inconsistent inner length |
| 7 | PAYLOAD | Invalid field value or I2C inner length > 512 |
| 8 | CAPACITY | C destination too small |

Decode checks in this order: C arguments, complete header, magic, version, type, len limit, truncated payload,
trailing bytes, type-specific fixed/minimum size, I2C inner length bounds, exact I2C size, field values.
Encode validates version, type and fields before checking destination capacity. Both in-memory Frame types retain
version; C callers must set it to TB_LINK_VERSION, Python defaults to VERSION. On decode VERSION, Python
`CodecError.received_version` contains byte 2 and the message names the peer version (None for other errors).
C keeps output unchanged; the shell reads byte 2 from the rejected complete header to report the peer version.
Sequence and timestamp admit their entire unsigned width. In Python, Frame.type is derived from its typed payload.
API arguments must have their declared types; integer range errors produce PAYLOAD.
C inputs/outputs must not overlap.
C outputs (including written) remain unchanged on failure, and bytes beyond the successful output length remain untouched.
Decode copies payload data into caller-owned structures; neither implementation retains input storage.
C uses no heap.

There is no CRC: a changed data/seq/timestamp byte can still be a legal frame. Golden tests detect wire drift by
comparing both decoded semantic fields and independently encoded expected fields with the complete stored bytes.
This is a compatibility oracle, not an integrity claim for TCP data.

## Neutral core API

`tb_core.h` exposes API version 0.3, including FAULT application and PHYS-driven echo scheduling, and defines
GPIO/I2C/events and session APIs.
All core access is serialized by the shell. All callbacks copy their input
synchronously, are bounded and nonblocking, never retain pointers, and perform no allocation/logging.
Callers provide aligned opaque `tb_core_storage_t` (16384 bytes); implementation details may change within that storage without changing this contract.
Core errors are neutral codes, mapped by the shell:
EINVAL, EBUSY, ENOSPC, ENOENT, EIO, ETIMEOUT, EPROTO, EAGAIN, ENOTSUP. The core is compiled with
`-fno-strict-aliasing` so caller-provided union storage does not depend on qcc -O2 effective-type assumptions.

GPIO commands are SET_SELECT, GET_SELECT, WRITE, READ, PUD, ADD_EVENT, PWM_SETUP, PWM_DUTY. There are 28 pins,
one event registration per pin (a second returns EBUSY), unchanged owner/token delivery with rising/falling/both
edge selection, and owner cleanup. The QNX shell delivers the client's registered sigevent unchanged, preserving
its pulse code and value; the core does not interpret native pulse IDs. SET_SELECT returns the previous select in result.value;
GET_SELECT/READ return the current select/effective level. PWM uses range 1024, frequency_hz and MS/BALANCED mode.
I2C begin/complete/expire/take is a bounded, nonblocking RPC state machine. `tb_i2c_cancel` releases a slot on
client unblock (ENOENT if unknown), without a timeout NOTICE. `tb_i2c_next_deadline` reads the earliest pending
deadline without mutating state/reading a clock (ENOENT if none, output unchanged). Completed slots do not
contribute deadlines. After a full seq cycle, `tb_i2c_begin` returns TB_EBUSY on an occupied next seq without
sending or consuming seq; it never skips a counter value. The shell performs waits and maps timeout to NAK.
Full per-function preconditions, outputs and errors are documented beside declarations in `tb_core.h`.

## Shared golden vectors

`protocol/vectors/link-v1.txt` is ASCII, read directly by both test runners with only their standard libraries.
Blank lines and lines beginning with `#` are ignored. Each other line has 12 whitespace-separated columns:

`name error type seq t_ns a b c d e data_hex frame_hex`

Names are unique. Numbers are unsigned decimal; error is the numeric code above. Hex uses two lowercase digits
per byte, no separators; `-` means empty. For error=0, type/seq/t_ns and the following semantic fields are the
independent oracle. For error!=0, semantic columns are zero/empty and frame_hex is rejected with that exact code.

| Type | a | b | c | d | e | data_hex |
|---|---|---|---|---|---|---|
| HELLO | role | gpio_count | pwm_range | capabilities | 0 | empty |
| GPIO_OUT | pin | level | select | pull | 0 | empty |
| GPIO_IN | pin | level | 0 | 0 | 0 | empty |
| PWM | pin | range | duty | frequency_hz | mode | empty |
| I2C_XFER_REQ | bus | address | stop | read_len | 0 | write bytes |
| I2C_XFER_RESP | status | 0 | 0 | 0 | 0 | read bytes |
| PHYS | pin | kind | value | 0 | 0 | empty |
| TIME_SYNC | mode | host_ns | 0 | 0 | 0 | empty |
| FAULT | scope | resource | address | kind | 0 | empty |
| NOTICE | kind | pin | level | related_seq | 0 | empty |

Tests verify all correct rows with encode and decode, all incorrect rows with their expected error, every proper
prefix, trailing bytes, and mutations at every byte against the oracle. To reproduce the deliberate drift check,
XOR frame_hex byte 4 with 1 in any correct row while leaving semantic seq unchanged: both golden suites must fail.
Restore the original fixture bytes before running the complete project checks.
