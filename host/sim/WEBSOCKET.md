# Live board API v1

## Custom I2C models

`up --bench scenarios/custom/bench.toml` loads the short example described in
[Custom model API](../../scenarios/CUSTOM.md). `kind = "custom"` executes
trusted Python from disk: the `module:Class` is resolved beside the bench,
then on `sys.path`, with no network download. Optional `params` contains
configuration arguments. HTTP snapshots and the page work with a generic card.

Custom snapshot devices have `kind: "custom"`, simple configuration fields,
and state `{"t_ns":"...","user":"[not exposed: custom model state]"}`;
the user state itself stays private to the runtime. Values that the board cannot
represent use explicit `[unavailable: ...]` markers without closing the session.
Custom displays add `readings`, an
array of `[name, value]` pairs, to the existing I2C display envelope:

```json
{"type":"display","cursor":42,"session_id":1,"device":"light","t_ns":"400","bus":1,"address":35,"value":true,"readings":[["illuminance_lux",450.0]]}
```

The timestamp is the target request timestamp. A custom `set` action accepts
any declared configuration field with an `int`, finite `float`, `bool`, or
`str` value, validated against the model's annotation (bool is not int):

```json
{"type":"action","id":"custom-1","session_id":1,"device":"light","action":"set","field":"illuminance_lux","value":450.0}
```

It joins the device FIFO and preserves user state. Changing `bus`/`address`,
unknown fields, wrong value types, or model faults returns `ACTION_FAILED`.
Target I2C faults work normally. A transaction exception or invalid return value
broadcasts a session diagnostic containing `MODEL_ERROR`, the model name and
cause, and verdict INCONCLUSIVE; other devices and the connection remain usable.
The recovery NAK is not broadcast as `i2c_reply` evidence. The diagnostic stays
until a new target connection. No dedicated custom controls are added to the page.

Run `uv run twinbench up --bench scenarios/led-button.toml`. By default the
link listens on `127.0.0.1:4242`, HTTP on `http://127.0.0.1:8000`, and WebSocket
on `ws://127.0.0.1:8000/ws`. `--host` sets both listen addresses; `--port` and
`--http-port` select their ports (zero binds an available port). Actual addresses
are printed after startup. `--timeout` defaults to three seconds. SIGINT and
SIGTERM shut down both listeners and active connections, with exit status zero.
SIGINT/SIGTERM handlers are installed before the event loop starts and remain
installed until process exit, including event-loop cleanup and atexit. Repeated
signals request the same shutdown; late signals after the server stops are
harmless. The exit status of a launcher such as `uv` is outside this server API;
server shutdown is evidenced by `SERVER_STOPPED` without an interrupt traceback.
Neither a target nor a browser is needed to start or stop the command.

`GET /api/snapshot` returns the current snapshot as JSON. Connect to `/ws` for
JSON text messages. `GET /` serves the responsive live board; its scripts,
styles and vendored components are served locally from `host/web/static`.
No browser downloads or third-party requests are needed.

## WebSocket origins

Before accepting `/ws` or capturing a snapshot, the server checks the browser's
`Origin` header. It must exactly match an HTTP origin served by this listener:
the configured HTTP hostname or the connection's local address, with the actual
HTTP port (including the port assigned by `--http-port 0`). A loopback connection
also allows `localhost`, so the default IPv4 listener accepts both
`http://127.0.0.1:PORT` and `http://localhost:PORT`. IPv6 addresses use brackets.
The scheme must match the connection (`http` for `ws`, `https` for `wss`);
the default HTTP/HTTPS port may be omitted. The request's `Host` header does not
authorize an origin. An unrelated host, port, or scheme, `null`, an empty Origin,
or multiple Origin headers is rejected before the handshake with HTTP 403,
without a snapshot or subscription.

Clients without an `Origin` header are allowed for CLI, tests, and non-browser
integrations. Browsers always supply Origin for WebSocket connections. This
policy protects browser access; Origin is not authentication for native clients.

## Encoding and ordering

The first WebSocket message is always a snapshot with `version: 1`. Its capture
and subscription happen without yielding, so subsequent broadcasts cannot slip
between them. All broadcasts have a process-wide increasing integer `cursor`
and a `session_id`. Every subscribed client receives the same broadcasts in the
same order. Request replies are private to the requesting client and have no
cursor. IDs/cursors are scoped to one server process, not persisted across
server restarts. A reconnecting browser receives current state, not a replay.

All fields ending in `_ns`, including nested fields and array elements such as
`bounce_ns`, are decimal **strings**, or null when unknown. Use `BigInt` for
exact arithmetic. Outbound fault `seed` is also a decimal string to preserve
all 64 bits. Other integers (GPIO pins, link seq, session IDs, cursor) are
JSON numbers. Bytes in link payloads are lowercase hexadecimal strings. Booleans
remain booleans. A `frame` timestamp comes directly from the target frame;
`display` uses the model effect's target timestamp. Host wall-clock time is never
substituted for a target observation.

## Server messages

### Snapshot

The initial disconnected snapshot for `scenarios/led-button.toml` is:

```json
{
  "type": "snapshot", "version": 1, "cursor": 0, "live": true,
  "devices": [
    {"name": "led", "kind": "led", "config": {"pin": 16}, "state": null, "display": null},
    {"name": "button", "kind": "button", "config": {"pin": 20, "contact_level": 0, "bounce_ns": []}, "state": null, "display": null}
  ],
  "session": {"id": null, "status": "waiting", "ready": false, "t_ns": null, "start_ns": null, "issue": null, "complete": false, "verdict": null},
  "last_session": null
}
```

`config` and `state` serialize the existing model configuration/state dataclasses;
`kind` is `led`, `button`, `pir`, `sg90`, `drv8833`, `sht3x`, `bh1750`, `lcd1602`,
`hcsr04`, `pcf8591`, `sn3218a`, `relay`, `seven_segment`, `rgb_led`, or
`rotary_encoder`. State is null before the first target
connection. `display` is null until a Display effect, then
`{"t_ns":"320","pin":16,"value":true}`. A button/PIR display describes model
intent; target `NOTICE` / `INPUT_APPLIED` is the evidence of actual application.
LED displays follow observed target GPIO_OUT.

When a target becomes ready, a new snapshot is broadcast with `session_id` and
a new cursor. Readiness requires the runtime's HELLO, all 28 GPIO snapshots,
configured PWM snapshots and TIME_SYNC barrier. Each new target connection
creates fresh runtime bindings; its snapshots restore the target's GPIO state.
The bench configuration and browser connections persist across target sessions.

When faults are active, the snapshot also contains `faults`, a list of confirmed
active records from both layers. Entries have the same device/resource, scope,
kind, parameters, seed and target time bounds as a `fault` event below. A change
replaces the entry for that resource or sensor field; clear removes it. An absent
`faults` field means an empty list, preserving snapshots from benches without
faults. On every snapshot, replace the entire previous fault list, including when
this field is absent. HTTP and the first message to a new WebSocket subscriber
use the same snapshot, so late or previously lagging clients recover active
faults without an event replay.
While no target is connected, `faults` still lists the records of the closed
session. They stop applying with that session: the next target session starts
without them and reports the removed records in `fault_reset`.

`session` contains the current (or most recently closed) session. Status advances
through `waiting` → `connecting` → `ready` → `failed` → `disconnected` (a failure
may occur before readiness). `ready` is true only in status `ready`. A new
connection increments `id` and starts at `connecting`; do not send actions until
the ready snapshot. `last_session` retains the most recently closed session.
After disconnection, retained device state is stale and must be shown as such.

This is live observation without a scenario assertion: `complete` stays false,
a live session's verdict is null, and a failed/closed session's verdict is
`INCONCLUSIVE`. No amount of observed data alone produces PASS. `issue` retains
the runtime diagnostic (including sequence gaps, malformed frames and EOF).

### Session lifecycle

```json
{"type":"session","cursor":40,"session_id":1,"session":{"id":1,"status":"disconnected","ready":false,"t_ns":"320","start_ns":"100","issue":"LINK_DISCONNECTED: target closed connection","complete":false,"verdict":"INCONCLUSIVE"}}
```

The server broadcasts lifecycle updates at connection, first failure, and close.
A target reconnect starts a new session with its own HELLO/frame stream and ready
snapshot; it does not reset the broadcast cursor or disconnect browsers.

### Target frame

```json
{"type":"frame","cursor":41,"session_id":2,"frame_type":"GPIO_OUT","seq":37,"t_ns":"400","payload":{"pin":16,"level":1,"select":1,"pull":0}}
```

`frame_type` is the uppercase LINK v1 name. `payload` uses the fields of the
existing codec dataclass, as defined in [LINK.md](../../protocol/LINK.md).
All validated received frames are streamed, including HELLO, initialization
GPIO_OUT/PWM, TIME_SYNC and NOTICE. Use GPIO_OUT/PWM for analyzer observations;
initial snapshots describe state, rather than proving a physical edge. Outbound
model intent is not reported as target observation. Displays may follow the
corresponding frame asynchronously because the shared runtime serializes model
steps per device without blocking reception.

### Display

```json
{"type":"display","cursor":42,"session_id":2,"device":"led","t_ns":"400","pin":16,"value":true}
```

Apply a Display to the named device. It does not complete a scenario or certify
coverage. A later snapshot contains the latest display for each device.

PWM models add numeric fields to the same message and snapshot `display`:

```json
{"type":"display","cursor":43,"session_id":2,"device":"servo","t_ns":"410","pin":18,"value":true,"angle_deg":88.59375,"pulse_us":1484.375}
{"type":"display","cursor":44,"session_id":2,"device":"motor","t_ns":"420","pin":18,"value":true,"right":{"direction":"forward","speed":0.5},"left":{"direction":"forward","speed":0.5}}
```

SG90's `angle_deg` and `pulse_us` are numbers, or null for unknown/off/full-on/
BALANCED PWM. `value` means the angle is known. Angle is the instantaneous
command calibrated for the official sample's 180-degree servo, without travel
time. DRV8833's `right`/`left` objects contain `direction` (`forward`, `reverse`,
`coast`, `brake`) and normalized `speed` from 0 to 1; `value` means either motor
is driven. Speed is a command, not RPM; mechanics and nSLEEP wake-up are not
modeled. Coast/brake have speed zero. These fields come from the existing pure
model effects; timestamps keep the encoding above. Configured PWM is recognized
from PWM frames independently of GPIO select.

Use `scenarios/servo.toml` or `scenarios/motor.toml`. DRV8833's `config` includes
`pin` (enable), `right_pins`, `left_pins`, and `reverse_left`; all five GPIO pins
belong to that device. The shell's model registration pairs each pure model with
its state factory and routing adapter. Routing accepts all bound GPIOs; a future
bus/address adapter can supply its own matching without changing the runtime FIFO.

### I2C devices and replies

I2C configurations use `bus` (0..255) and unshifted 7-bit `address` (0..127),
without `pin`. A bus/address pair belongs to one device; the same address on
different buses is allowed. Examples are `scenarios/sht3x.toml`,
`scenarios/bh1750.toml` and `scenarios/lcd1602.toml`. Sensor configuration fields
are `temperature_c`/`humidity_pct` for SHT3x and `illuminance_lux` for BH1750.
The state and config retain the existing model dataclass fields, with bytes
encoded as hex and timestamps as decimal strings.

I2C requests use the existing target `frame` message:

```json
{"type":"frame","cursor":45,"session_id":2,"frame_type":"I2C_XFER_REQ","seq":81,"t_ns":"430","payload":{"bus":1,"address":68,"stop":1,"read_len":6,"data":"2c06"}}
```

Replies add a separate message, preserving the request seq and the model's
target completion timestamp. A reply does not consume the host sequence counter:

```json
{"type":"i2c_reply","cursor":46,"session_id":2,"device":"climate","seq":81,"t_ns":"430","payload":{"status":0,"data":"6666938000a2"}}
```

Status follows LINK v1: 0 OK, 1 NAK, 2 TIMEOUT. Missing bindings receive NAK,
empty data and `device:null`. Correlate replies with requests by session and seq;
the request supplies bus/address and lengths. This outbound message means the
host wrote the reply, not that the target accepted it before its local deadline.
The host always advertises I2C, including on benches with only GPIO devices or
no devices. A peer without I2C negotiates only the shared capabilities. Requests
and responses require negotiated I2C. The session tracks at most eight open
request seq/read-length pairs; unknown or duplicate responses are session errors.
The existing target `frame` with `NOTICE` kind 2, pin 255, level 0 records an
actual I2C timeout; `related_seq` identifies the request. It is never routed to
GPIO devices or treated as INPUT_APPLIED.

A timeout NOTICE closes the matching open request. The runtime suppresses any
queued step/reply for that expired request and logs
`t_ns=... I2C_REPLY_LATE seq=... reply=suppressed`, without disconnecting. The
target would discard a response arriving after expiration with `TB_ENOENT`;
suppression preserves the same completed TIMEOUT result. A NOTICE racing an
already written reply is still accepted and does not reopen the request. The
pure session retains at most eight recent expiration markers; queued runtime
jobs also check whether their accepted request is still open, so even older
expired jobs are suppressed without growing history. New/reset sessions discard
all request bookkeeping. A late reply or display cannot turn a timeout into OK.

I2C display effects use the existing `display` message with bus/address instead
of pin. Snapshots retain the full latest display, including subclass fields:

```json
{"type":"display","cursor":47,"session_id":2,"device":"climate","t_ns":"430","bus":1,"address":68,"value":true,"temperature_c":25.0,"humidity_pct":50.0}
{"type":"display","cursor":48,"session_id":2,"device":"light","t_ns":"440","bus":1,"address":35,"value":true,"illuminance_lux":100.0}
{"type":"display","cursor":49,"session_id":2,"device":"lcd","t_ns":"450","bus":1,"address":39,"value":true,"lines":["Hello           ","TwinBench       "],"backlight":true}
```

Readings retain model quantization. `value` means a valid reading or an enabled
LCD; it does not certify transaction success. LCD rows are exactly 16 characters.

`sim` accepts `set NAME FIELD VALUE` interactively or through redirected stdin,
for example `set climate temperature_c 22.5`, `set climate humidity_pct 65`, or
`set light illuminance_lux 450`. Only these physical fields can be changed, using
finite values within the model's ranges. Changes join the device FIFO, preserve
bus state and latched measurements, and apply to the next measurement. Config
in later snapshots reflects changes for the current target session; reconnect
starts from the bench file again. The browser can change the same fields with
the additive `set` action below.

I2C CLI logs use the same target timestamp prefix:

```text
t_ns=430 DISPLAY climate value=1 bus=1 address=68 temperature_c=25.0 humidity_pct=50.0
t_ns=450 DISPLAY lcd value=1 bus=1 address=39 lines=('Hello           ', 'TwinBench       ') backlight=1
t_ns=460 CONFIG climate temperature_c=22.5
```

Unknown effects, unexplained missing/duplicate replies, wrong seq and wrong OK read lengths
are model errors: the runtime attempts NAK, then reports MODEL_ERROR with
INCONCLUSIVE and closes the session. Reply transport failures are labeled
I2C_REPLY_FAILED with INCONCLUSIVE. Ordinary models reply immediately; fault
wrappers can deliberately withhold or delay replies as described below. The
target alone enforces its transaction deadline.

### Fault commands and observations

Fault control is an additive action on the same `/ws` connection:

```json
{"type":"action","id":"f1","session_id":1,"device":"climate","action":"fault","scope":"model","kind":"noise","seed":42,"parameters":{"field":"temperature_c","value":2.0}}
{"type":"action","id":"f2","session_id":1,"device":"climate","action":"fault","scope":"model","kind":"clear","seed":42,"parameters":{"field":"temperature_c"}}
{"type":"action","id":"f3","session_id":1,"device":"climate","action":"fault","scope":"i2c","kind":"disconnect","seed":42}
```

The action requires a ready matching `session_id` and the usual bounded action
deadline. `parameters` defaults to `{}`. `seed` is a required JSON integer in
0..18446744073709551615, including for clear and deterministic faults. Clients
must serialize large integer seeds exactly, without rounding through a JavaScript
Number. Malformed messages produce `BAD_ACTION`; unknown devices, fault kinds,
unsupported fields, extra parameters or values outside the core's ranges produce
`ACTION_FAILED`. These errors leave the target session open. Success returns
`action_result` with `code:"OK"`; fault events are broadcast to all clients.

| Scope | Kind | Parameters and meaning |
| --- | --- | --- |
| `gpio` | `stuck_low`, `stuck_high`, `disconnect`, `clear` | Optional integer `pin`, default device pin; must belong to this device. Sends target FAULT. |
| `i2c` | `nak`, `disconnect`, `clear` | No parameters; uses the device's exact bus/address. Sends target FAULT. |
| `model` | `nak`, `silence`, `disconnect`, `clear` | I2C models; no parameters. Clear removes the I2C wrapper fault. |
| `model` | `stretch` | I2C models; integer `delay_ns` in 1..60000000000. |
| `model` | `noise`, `drift`, `stuck` | SHT3x/BH1750; string `field` and numeric `value`. Noise is amplitude, drift is physical units per second since activation, stuck is an explicit reading. |
| `model` | `clear` with `field` | Remove this sensor field's fault; other fields and I2C faults remain active. |
| `model` | `bounce` | Button; nonempty even-length strictly increasing positive integer `offsets_ns` array. |
| `model` | `clear` on a button | Restore configured bounce and settle the current contact intention. |

Sensor fields and physical ranges match `set`. Noise amplitude is nonnegative
and at most one field range (175 C, 100 %RH, 54612.5 lux); drift may have either
sign. The core clamps readings before encoding and keeps ordinary quantization
and CRC. Setting `noise` passes the supplied seed to the core event and restarts
that device's PRNG stream; subsequent measurements advance it. `stuck`, `drift`
and clear never reseed it, even when their logged command seed differs. Other
fault commands log the seed without consuming sensor randomness. In the core,
`SetSensorFault.seed` is optional and accepted only for noise; omitting it keeps
the current stream. Equal noise seeds and ordered measurements reproduce noise.
Setting or clearing a fault joins the device FIFO alongside
frames, actions and `set`; fields and unrelated fault layers are preserved.

Each change produces a log and broadcast with the same fields:

```json
{"type":"fault","cursor":50,"session_id":1,"device":"climate","scope":"i2c","kind":"disconnect","seed":"42","parameters":{},"t_ns":"460","lower_ns":"460","upper_ns":"480","resource":1,"address":68}
```

For a model fault, `t_ns`, `lower_ns` and `upper_ns` are equal: the target time
supplied to the wrapper step. For target faults, `t_ns` is the host's intention
and lower bound. FAULT takes effect on receipt, within the inclusive interval
`[lower_ns, upper_ns]` from TIME_SYNC replies before and after transmission;
neither bound is presented as the exact application instant. `resource` is the
GPIO pin or I2C bus, `address` is zero for GPIO; both are null for model faults.
The log uses `t_ns=... FAULT` followed by `key=value` fields, including seed and
both bounds; `parameters` is compact JSON. For example:

```text
t_ns=460 FAULT device=climate scope=i2c kind=disconnect resource=1 address=68 parameters={} seed=42 lower_ns=460 upper_ns=480
```

A target without negotiated FAULT receives no FAULT frame; the action
fails with `FAULT_NOT_NEGOTIATED` and the session stays open.

Target I2C `nak` leaves previously transmitted requests pending: the runtime
still answers those normally. Target `disconnect` also closes pending native
RPCs. The runtime suppresses matching model steps and late replies until clear;
known requests completed this way produce `I2C_TARGET_FAULT ... status=NAK` and:

```json
{"type":"i2c_target_fault","cursor":51,"session_id":1,"device":"climate","seq":81,"t_ns":"455","status":"NAK","scope":"target"}
```

This timestamp belongs to the request, not an exact target completion instant.
New transactions rejected locally by the target produce no request frame, so
the host cannot enumerate them. They are never reported as successful host
exchanges. Model `silence` emits no I2C response; target deadline expiration is
observed through `NOTICE I2C_TIMEOUT`. Silent cancellations emit no NOTICE;
bounded host bookkeeping still permits subsequent transactions.

Stretch delays the reply until at least request target time plus `delay_ns`.
Displays and model state advance immediately. **A second transaction before
wakeup steps the device immediately too**, even while an earlier reply is
delayed. This wrapper does not serialize a physical stretched bus. Clearing
stretch releases queued responses immediately; silence discards them and model
disconnect releases them as NAK. Expired/evicted replies remain suppressed.

Under a target pin fault, button contact/display state describes intention.
GPIO_IN has no new `INPUT_APPLIED` until clear, when only the last retained
input is acknowledged at actual target time. Repeated GPIO_OUT frames under a
fault can carry the same effective level; count level transitions, not frames.
PWM frames continue to report sample configuration. GPIO faults on SG90 PWM
or DRV8833 enable PWM pins are rejected because v1 does not model them; DRV8833
direction pins can still have GPIO faults.

Every new target session resets target faults, model faults and model PRNG
state; model settings also restart from the bench file. Before its ready
snapshot on reconnection, the runtime logs `FAULT_RESET target=cleared
model=cleared seed=reset faults=[...]` and broadcasts the records removed from
the previous session. A first clean session emits no reset. Reconnection without
previous faults still announces a reset with an empty `faults` list:

```json
{"type":"fault_reset","cursor":52,"session_id":2,"t_ns":"500","target":"cleared","model":"cleared","seed":"reset","faults":[]}
```

Interactive `sim` uses the same operations and prints the same log fields:

```text
fault climate model noise 42 field="temperature_c" value=2.0
fault climate model clear 42 field="temperature_c"
fault climate model silence 42
fault climate model stretch 42 delay_ns=100000000
fault button model bounce 42 offsets_ns=[1000000,2000000]
fault button gpio stuck_high 42
fault climate i2c nak 42
fault climate i2c clear 42
```

Syntax: `fault NAME SCOPE KIND SEED [KEY=JSON ...]`. JSON parameter values must
have no spaces. Seed is always explicit. Like other actions, a command without
a ready target prints `NO_TARGET`; `quit` and EOF remain available.

Invalid JSON parameters, excessive nesting and malformed seed text produce
named `ERROR fault: ...` diagnostics. Physical values too large to convert to a
finite number are validation errors naming `value`. A rejected CLI command or
WebSocket action leaves the target session open. WebSocket envelope/size errors
remain `BAD_ACTION`; a well-formed action with an invalid physical value returns
`ACTION_FAILED`. Later valid actions can use the same connection.

### CLI Display log

`sim` and `up` preserve the existing boolean Display prefix and append PWM fields:

```text
t_ns=410 DISPLAY servo value=1 angle_deg=88.59375 pulse_us=1484.375
t_ns=420 DISPLAY motor value=1 right=forward left=forward right_speed=0.5 left_speed=0.5
```

`t_ns` is the model effect's target nanosecond timestamp. Unknown servo values
are printed as `None`; JSON uses null. Numeric fields retain their model values.
Duplicate PWM may produce no new Display; keep the preceding value. Link RX
lines still record every validated PWM frame, including duplicate commands.

## Client actions and private replies

```json
{"type":"action","id":"button-1","session_id":2,"device":"button","action":"press"}
```

Required fields only; extra keys and type coercion are rejected. `id` and
`device` are strings of 1–64 characters, `session_id` is an integer >= 1.
`action` is `press`, `release` (button), or `motion` (PIR). Fields must describe
an existing device supporting that action.

Sensor sliders use an additive action through `Connection.configure`:

```json
{"type":"action","id":"sensor-1","session_id":2,"device":"climate","action":"set","field":"temperature_c","value":22.5}
```

`set` requires exactly the common action fields plus `field` and `value`.
`field` is `temperature_c`, `humidity_pct`, or `illuminance_lux`; `value` is a
finite JSON number, with no string/boolean coercion. Device/field combinations
and ranges are validated by the existing runtime/model API. Unsupported fields
or malformed schemas get BAD_ACTION; unsupported devices, wrong combinations
and out-of-range values get ACTION_FAILED. `set` uses the same session check,
deadline and private `action_result` schema as the original actions. Its OK
detail is `Sensor setting updated; applies to the next measurement.` It
acknowledges configuration, not a new reading. Latched measurements and bus
state are preserved; later displays report model quantization. Later snapshots
contain the updated configuration; a new target session uses the bench file.

HC-SR04 adds the same `set` envelope with `field:"distance_mm"` and a strict
JSON integer in 20..4000, without string, boolean or floating-point coercion:

```json
{"type":"action","id":"range-1","session_id":2,"device":"range","action":"set","field":"distance_mm","value":3500}
```

For `kind:"hcsr04"`, config contains `trigger`, `echo`, and `distance_mm`.
Both pins belong to the device. Example bench: `scenarios/hcsr04.toml`.
Once link readiness is certified the model sends initial PHYS for the trigger
pin through its FIFO; each distance change follows the same path. The target
must advertise PHYS and be configured with `--hcsr04 TRIGGER:ECHO`. The `run`
command supplies this binding; external targets used with `sim`/`up` need the
option at startup. An unsupported target remains ready. Its `set` reply has
`code:"ACTION_FAILED"` and detail starting `PHYS_NOT_NEGOTIATED`; no PHYS is
transmitted. Out-of-range integer values also return ACTION_FAILED without
changing configuration or closing the session. Noninteger values produce BAD_ACTION.

Snapshots and `display` messages retain the three model readings:

```json
{"type":"display","cursor":53,"session_id":2,"device":"range","t_ns":"20908163","pin":13,"value":true,"distance_mm":3500,"echo_us":20408.163,"measured_mm":3499.9999545}
```

`distance_mm` is requested physical state. `echo_us` uses only the target
timestamps of a complete local INPUT_APPLIED rise/fall pair on echo
(`related_seq:0`), following the trigger GPIO_OUT pulse. `measured_mm` uses the
official sample's formula. `t_ns` on a new measured display is the falling
NOTICE's timestamp. The measured fields are null and `value` is false until
the first complete pair; incomplete/repeated/reversed fronts create no new
measurement. Later distance changes preserve the last complete measurement
until another echo arrives. An OK set reply acknowledges configuration, not a
measurement. Reconnecting starts from the bench distance with no measured pair.
HC-SR04 model faults return ACTION_FAILED; target GPIO faults can select
`parameters:{"pin":25}` for the echo in this example. The page serves this
device through its existing generic fallback; no sensor-specific widget is added.

Actions use `Connection.action`: synchronize target time, run the existing pure
model, and apply its effects in the shared device order. They are bounded by
three times `--timeout`. The browser receiver accepts one action at a time;
accepted actions finish within their deadline even if that browser disconnects.
Actions are never queued waiting for a future target or transferred to another
session. Sending a stale session ID returns STALE_SESSION; sending the current
ID while its target is absent/not ready returns NO_TARGET immediately.

```json
{"type":"action_result","id":"button-1","session_id":2,"code":"OK","detail":"Model action completed; target application requires INPUT_APPLIED evidence."}
```

`code` is `OK`, `STALE_SESSION`, `NO_TARGET`, `ACTION_FAILED` (unsupported device,
action or runtime/session error), or `ACTION_TIMEOUT`. `OK` acknowledges a model
step, not target application or an observation verdict. An expired action is
inconclusive. Request IDs are correlation labels, not deduplication keys.
Malformed JSON, binary messages, invalid fields or unsupported action names get:

```json
{"type":"error","code":"BAD_ACTION","detail":"Invalid action message."}
```

## Backpressure and deadlines

Each browser has a separate bounded outgoing queue of **256 messages**, including
snapshots and request replies. Broadcasting only does `put_nowait`; it never
waits for a network write. Queue overflow removes that client from the broadcast
set and closes it with code **1013**, reason
`CLIENT_LAGGED: reconnect for a fresh snapshot`. Queued events are not silently
coalesced or dropped while the client remains connected. A send exceeding
`--timeout` closes only that browser with code 1013 and reason
`CLIENT_SEND_TIMEOUT: reconnect for a fresh snapshot`. Reconnect and replace state
with the new snapshot; do not interpret missing analyzer data as complete.

The CLI limits incoming WebSocket messages to 4096 bytes (larger frames close
with 1009) and the transport receive queue to 16 frames. Idle browsers use
uvicorn's ping/pong liveness deadline. Link handshake, partial frames, drains,
actions and browser sends have deadlines; idle listeners remain cancellable by
signals. Infrastructure issues retain INCONCLUSIVE, and clients never infer PASS
from an unfinished stream. Only the lagging browser is disconnected; the target
and other browsers continue.

The server uses plain `uvicorn` and an explicit `websockets` dependency with
`ws="websockets-sansio"`; a missing backend fails startup. The earlier `standard`
extra pulled in unused packages, including PyYAML 6.0.3, which was built from
sdist because it lacked a CPython 3.15 wheel. That extra and its unused packages
have been removed. External dependencies were verified in an empty environment
and cache with `uv sync --locked --no-build --no-install-workspace`; local
workspace packages are excluded from that wheel-only check. Dependency versions
are selected by the repository's unchanged `exclude-newer` policy.

CLI diagnostics and uvicorn warnings enter one bounded queue of 256 lines,
with at most 1024 bytes per line. Only a daemon writer thread writes to private
duplicates of stdout/stderr. Inherited descriptor flags are never changed,
including when stdout and stderr share a terminal or pipe (`2>&1`). Uvicorn does
not replace this queue handler with a synchronous stderr handler.

Queue overflow drops diagnostic lines, not target frames or WebSocket events.
After the writer recovers, one `LOG_DROPPED count=N reason=stdout_backpressure`
line summarizes the accumulated drops. Shutdown waits at most 0.1 seconds for
the writer; a blocked daemon writer does not keep the process alive. A permanently
unread/broken pipe may therefore lose queued final diagnostics and the summary.
Diagnostic text is best effort and must not be used as proof of complete
observation.

## PCF8591 and SN3218A

Snapshots also support `kind = "pcf8591"` and `kind = "sn3218a"`. PCF8591
configuration contains `bus`, `address`, and integer `ain0`..`ain3` (0..255).
A ready session accepts:

```json
{"type":"action","id":"pot","session_id":1,"device":"adc","action":"set","field":"ain0","value":222}
```

Fractional, boolean or string channel values are `BAD_ACTION`; out-of-range
integers are `ACTION_FAILED`. Its I2C display adds `adc` (last returned byte),
`analog_output` (null while disabled or unknown before the first DAC data write)
and `output_enabled`. Enabling the output without writing the DAC keeps its
value null; a subsequent data write establishes the value, including zero. SN3218A displays add
`channels` (18 effective latched PWM values in physical channel order, 0..17)
and `shutdown`. No pending PWM/enable setting becomes visible before UPDATE.
Display `t_ns` is the triggering I2C request's target timestamp; it is model
observation, not a measured analog voltage or optical output.

Both devices reject every `scope:"model"` fault, including clear, with
`ACTION_FAILED` and “not modeled in this version”. Existing `scope:"i2c"`
NAK/DISCONNECT/clear actions work by device address. A rejected action leaves
the session ready. HTTP snapshots and the static page remain available for
these benches; there are no dedicated widgets for the new devices.

### Additional GPIO readings and rotation

Snapshots/configurations accept `relay`, `seven_segment`, `rgb_led` and
`rotary_encoder` in bench TOML and snapshots. Existing `display` messages add these fields:

| Device | Fields |
| --- | --- |
| Relay | `closed`: boolean or null while the pin is not OUTPUT |
| Seven segment | `mask`: integer a..g,DP bits 0..7; `digit`: 0..9 or null; `symbol`: digit string, digit with `.`, `blank`, `unknown`, or null while transitioning; `transitional`, `decimal_point`: booleans |
| RGB LED | `red`, `green`, `blue`: booleans or null until configured; `color`: one of eight digital combinations, or null |
| Rotary encoder | `position`: signed full-cycle count from actual target input notices; `a`, `b`: observed levels; `pressed`: button model intent |

Example rotation (strict integer `steps` 1..16):

```json
{"type":"action","id":"turn-1","session_id":1,"device":"encoder","action":"rotate","steps":3,"direction":"cw"}
```

`direction` is `cw` or `ccw`. Existing press/release actions also accept an
encoder device. A successful action_result means future edges were sent with
requested target timestamps; it does not certify their application. Watch
NOTICE INPUT_APPLIED and subsequent position displays for actual evidence.
Rotations, received frames and button actions share the device FIFO. Model
fault requests for these four devices return ACTION_FAILED with an explicit
unsupported-model-fault explanation. Target GPIO faults still apply to any
member pin. The page and snapshot API remain usable without dedicated widgets.
