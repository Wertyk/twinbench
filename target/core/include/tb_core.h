/*
 * TwinBench pure core — public contract.
 * No QNX headers, system calls, clocks or global mutable state behind this API.
 * The entire v1 wire format is frozen, including PHYS and FAULT.
 * Explicitly authorized FAULT application or PHYS, echo wiring and edge scheduling
 * work may add C functions/enum values and increment TB_CORE_VERSION_MINOR.
 * This includes replacing TB_ENOTSUP for
 * PHYS/FAULT in tb_link_receive with real handling and expanding target HELLO
 * capabilities. Other existing signature/semantic changes require a material
 * decision; additive C API changes do not change wire v1.
 */
#ifndef TB_CORE_H
#define TB_CORE_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define TB_CORE_VERSION_MAJOR 0u
#define TB_CORE_VERSION_MINOR 3u
#define TB_GPIO_COUNT 28u
#define TB_PWM_RANGE 1024u
#define TB_I2C_MAX_DATA 512u
#define TB_I2C_MAX_PENDING 8u
#define TB_HCSR04_MAX_SENSORS 4u
#define TB_HCSR04_MAX_PENDING_PHYS 32u
/* TCG measurements select 5 ms so the client can receive the rise.
 * At 2 ms the median can be closer to zero, but the under-reading tail is wider.
 * The burst itself is eight 40 kHz periods; turnaround does not change width. */
#define TB_HCSR04_RISE_DELAY_NS UINT64_C(5000000)
#define TB_CORE_STORAGE_SIZE 16384u

#define TB_LINK_MAGIC 0x4254u
#define TB_LINK_VERSION 1u
#define TB_LINK_HEADER_SIZE 18u
#define TB_LINK_MAX_PAYLOAD 1024u
#define TB_LINK_MAX_FRAME (TB_LINK_HEADER_SIZE + TB_LINK_MAX_PAYLOAD)

/* Neutral errors, never native errno numbers; shells map these to errno. */
typedef uint8_t tb_status_t;
enum {
    TB_OK = 0, TB_EINVAL = 1, TB_EBUSY = 2, TB_ENOSPC = 3, TB_ENOENT = 4,
    TB_EIO = 5, TB_ETIMEOUT = 6, TB_EPROTO = 7, TB_EAGAIN = 8, TB_ENOTSUP = 9
};
typedef uint8_t tb_link_error_t;
enum {
    TB_LINK_OK = 0, TB_LINK_ARGUMENT = 1, TB_LINK_SHORT = 2, TB_LINK_MAGIC_ERROR = 3,
    TB_LINK_VERSION_ERROR = 4, TB_LINK_TYPE_ERROR = 5, TB_LINK_LENGTH = 6,
    TB_LINK_PAYLOAD = 7, TB_LINK_CAPACITY = 8
};
typedef uint8_t tb_link_type_t;
enum {
    TB_LINK_HELLO = 1, TB_LINK_GPIO_OUT = 2, TB_LINK_GPIO_IN = 3, TB_LINK_PWM = 4,
    TB_LINK_I2C_XFER_REQ = 5, TB_LINK_I2C_XFER_RESP = 6, TB_LINK_PHYS = 7,
    TB_LINK_TIME_SYNC = 8, TB_LINK_FAULT = 9, TB_LINK_NOTICE = 10
};
enum { TB_ROLE_TARGET = 1, TB_ROLE_HOST = 2 };
enum {
    TB_CAP_GPIO = 1, TB_CAP_PWM = 2, TB_CAP_I2C = 4, TB_CAP_PHYS = 8, TB_CAP_FAULT = 16,
    TB_CAP_ALL = 31
};
enum { TB_SELECT_INPUT = 0, TB_SELECT_OUTPUT = 1, TB_SELECT_ALT0 = 2,
       TB_SELECT_ALT1 = 3, TB_SELECT_ALT2 = 4, TB_SELECT_ALT3 = 5,
       TB_SELECT_ALT4 = 6, TB_SELECT_ALT5 = 7 };
enum { TB_PULL_OFF = 0, TB_PULL_DOWN = 1, TB_PULL_UP = 2 };
enum { TB_INPUT_LOW = 0, TB_INPUT_HIGH = 1, TB_INPUT_RELEASE = 2 };
/* Edge events only. Shells reject HIGH/LOW level events with EINVAL;
 * none of the official samples in scope uses level events. */
enum { TB_EDGE_RISING = 1, TB_EDGE_FALLING = 2, TB_EDGE_BOTH = 3 };
enum { TB_PWM_MODE_MS = 1, TB_PWM_MODE_BALANCED = 2 };
enum { TB_I2C_OK = 0, TB_I2C_NAK = 1, TB_I2C_TIMEOUT = 2 };
enum { TB_PHYS_DISTANCE_MM = 1 };
enum { TB_SYNC_REQUEST = 0, TB_SYNC_RESPONSE = 1 };
enum { TB_FAULT_GPIO = 1, TB_FAULT_I2C = 2 };
enum { TB_FAULT_CLEAR = 0, TB_FAULT_STUCK_LOW = 1, TB_FAULT_STUCK_HIGH = 2,
       TB_FAULT_DISCONNECT = 3, TB_FAULT_NAK = 4 };
enum { TB_NOTICE_INPUT_APPLIED = 1, TB_NOTICE_I2C_TIMEOUT = 2, TB_NOTICE_NO_PIN = 255 };

typedef struct {
    uint8_t role;
    uint8_t gpio_count;
    uint16_t pwm_range;
    uint32_t capabilities;
} tb_link_hello_t;
typedef struct { uint8_t pin, level, select, pull; } tb_link_gpio_out_t;
typedef struct { uint8_t pin, level; } tb_link_gpio_in_t;
typedef struct {
    uint8_t pin;
    uint16_t range, duty;
    uint32_t frequency_hz;
    uint8_t mode;
} tb_pwm_t;
typedef struct {
    uint8_t bus, address, stop;
    uint16_t write_len, read_len;
    uint8_t data[TB_I2C_MAX_DATA];
} tb_i2c_request_t;
typedef struct {
    uint8_t status;
    uint16_t read_len;
    uint8_t data[TB_I2C_MAX_DATA];
} tb_i2c_response_t;
typedef struct { uint8_t pin, kind; uint32_t value; } tb_link_phys_t;
typedef struct { uint8_t mode; uint64_t host_ns; } tb_link_time_sync_t;
typedef struct { uint8_t scope, resource, address, kind; } tb_link_fault_t;
typedef struct { uint8_t kind, pin, level; uint32_t related_seq; } tb_link_notice_t;

/* In-memory representation only: never memcpy this structure onto the wire. */
typedef struct {
    uint8_t version;
    tb_link_type_t type;
    uint32_t seq;
    uint64_t t_ns;
    union {
        tb_link_hello_t hello;
        tb_link_gpio_out_t gpio_out;
        tb_link_gpio_in_t gpio_in;
        tb_pwm_t pwm;
        tb_i2c_request_t i2c_req;
        tb_i2c_response_t i2c_resp;
        tb_link_phys_t phys;
        tb_link_time_sync_t time_sync;
        tb_link_fault_t fault;
        tb_link_notice_t notice;
    } payload;
} tb_link_frame_t;

/* Core API version as (major << 16) | minor. */
uint32_t tb_core_version(void);

/* Encode one validated frame (version=TB_LINK_VERSION) into caller memory.
 * No allocation; see LINK.md.
 * Arguments must be non-NULL and nonoverlapping. On error, buffer and *written
 * remain unchanged. On success only the first *written bytes are modified. */
tb_link_error_t tb_link_encode(const tb_link_frame_t *frame, uint8_t *buffer,
                               size_t capacity, size_t *written);

/* Decode exactly one frame, rejecting trailing bytes. No borrowed storage.
 * Arguments must be non-NULL and nonoverlapping; *frame is unchanged on error.
 * SHORT means more bytes are needed, LENGTH means oversized/trailing/mismatched
 * lengths, PAYLOAD means an invalid field. Error precedence is in LINK.md. */
tb_link_error_t tb_link_decode(const uint8_t *buffer, size_t length, tb_link_frame_t *frame);

/* Shell-owned event token: the core never interprets a QNX sigevent/pulse ID. */
typedef struct { uint32_t owner; uint64_t token; uint8_t edges; } tb_event_registration_t;
typedef struct {
    uint32_t owner;
    uint64_t token;
    uint64_t t_ns;
    uint8_t pin, edge, level;
} tb_event_t;

/* All ports are bounded and nonblocking, with no allocation or logging.
 * Callbacks are synchronous, never retain pointers, and use caller context.
 * now_ns returns target monotonic nanoseconds. deliver_event and link_send
 * return TB_OK or TB_EIO. link_send only copies to a fixed-capacity shell queue;
 * the queue must hold at least 57 frames (HELLO + 28 GPIO_OUT + up to 28 PWM).
 * A full/unavailable queue returns TB_EIO immediately, never performs socket I/O.
 * Observation send failures count as dropped and never fail GPIO/PWM operations;
 * only tb_i2c_begin returns TB_EIO for a link failure. The core ignores every
 * deliver_event return value: delivery failure never affects any core API result.
 * The shell removes dead clients with tb_event_remove_owner outside callbacks.
 * Shells serialize core access; the core neither locks nor calls back into itself. */
typedef struct {
    void *context;
    uint64_t (*now_ns)(void *context);
    tb_status_t (*deliver_event)(void *context, const tb_event_t *event);
    tb_status_t (*link_send)(void *context, const tb_link_frame_t *frame);
} tb_ports_t;

typedef uint8_t tb_gpio_command_kind_t;
enum {
    TB_GPIO_SET_SELECT = 1, TB_GPIO_GET_SELECT = 2, TB_GPIO_WRITE = 3, TB_GPIO_READ = 4,
    TB_GPIO_PUD = 5, TB_GPIO_ADD_EVENT = 6, TB_GPIO_PWM_SETUP = 7, TB_GPIO_PWM_DUTY = 8
};
typedef struct {
    tb_gpio_command_kind_t kind;
    uint8_t pin;
    union {
        uint8_t select, level, pull;
        tb_event_registration_t event;
        struct { uint16_t range; uint32_t frequency_hz; uint8_t mode; } pwm_setup;
        uint16_t duty;
    } argument;
} tb_gpio_command_t;
typedef struct { uint32_t value; } tb_gpio_result_t;

/* Caller-owned, aligned storage; implementation details stay private to core.
 * No allocation is required. Storage and callback context outlive the instance. */
typedef union { max_align_t alignment; uint8_t bytes[TB_CORE_STORAGE_SIZE]; } tb_core_storage_t;
typedef struct tb_core tb_core_t;

/* Initialize storage and copy ports (all callbacks required); return TB_EINVAL
 * for NULL arguments. Reset all 28 pins to INPUT, undriven, pull OFF (READ=0);
 * no events, PWM, faults or pending I2C. Initialize the lifetime outgoing seq
 * counter, await HELLO, dropped=0. The host takes its base from target HELLO,
 * never assumes a zero seq. Return *core on TB_OK only; send no frames. */
tb_status_t tb_core_init(tb_core_storage_t *storage, const tb_ports_t *ports, tb_core_t **core);

/* Receive a decoded frame (or an equivalent validated caller-built frame).
 * Verify frame.version, host HELLO role/capabilities, session order and feature
 * negotiation; invalid frames/order/direction return TB_EPROTO. A valid first
 * HELLO establishes the session and queues target HELLO with the current seq
 * (capabilities GPIO|PWM|I2C|PHYS|FAULT), then GPIO_OUT for all 28 pins (select,
 * output latch, pull) with now_ns, then PWM for each configured channel. This
 * mandatory handshake snapshot is not gated by negotiated feature capabilities.
 * The shell queue must hold at least 57 frames; snapshot enqueue loss counts as
 * dropped. Handle GPIO_IN via input application and I2C_XFER_RESP via
 * tb_i2c_complete; answer TIME_SYNC requests with echoed seq/host_ns and now_ns.
 * Unsolicited TIME_SYNC responses return TB_EPROTO. PHYS requires negotiated PHYS;
 * otherwise TB_EPROTO. A configured trigger accepts DISTANCE_MM, effective at
 * header t_ns (late updates apply immediately); unconfigured triggers return
 * TB_ENOTSUP without closing the session. Unknown kinds are invalid wire fields
 * (TB_EPROTO). Future PHYS updates are bounded by TB_HCSR04_MAX_PENDING_PHYS;
 * a full queue returns TB_ENOSPC without changing state. Negotiated FAULT applies on receipt,
 * in FAULT receive order, ignoring header t_ns for scheduling; otherwise TB_EPROTO.
 * Faults replace the previous fault on the same resource; CLEAR is idempotent.
 * Shells invoke deferred
 * GPIO_IN by ascending t_ns, preserving arrival order for equal timestamps,
 * only when due; an earlier queued input can reach the core under a later FAULT.
 * The core never waits. INPUT_APPLIED uses actual now_ns and the incoming seq,
 * or the last retained input's seq when CLEAR applies it. Send failures only
 * increment dropped, not return EIO;
 * deliver_event return values are ignored. No storage is borrowed from frame.
 * Among receive results only TB_EPROTO closes the session. The shell logs
 * TB_ENOENT (late I2C after expire/cancel, expected under TCG), TB_ENOTSUP and
 * TB_EINVAL for individual fields if returned, then continues processing. */
tb_status_t tb_link_receive(tb_core_t *core, const tb_link_frame_t *frame);

/* Disconnect/reset session: preserve lifetime outgoing seq, await a fresh host
 * HELLO, clear negotiation/sync state, all GPIO/I2C faults and retained inputs.
 * Pending I2C become completed TIMEOUT for
 * take/cancel; already completed results remain. Release GPIO_IN host drives:
 * pins become undriven and their input levels follow UP=1, DOWN/OFF=0. Deliver
 * registered matching INPUT edges caused by release at now_ns, ignoring delivery
 * results. Preserve select, output latch, pull, PWM, sample event registrations
 * and dropped count. Send no frames/NOTICE or consume seq on the disconnected
 * link. Shells discard old RX/TX and deferred GPIO_IN queues before reconnect. */
void tb_link_session_reset(tb_core_t *core);

/* Lost outgoing observations/enqueue attempts since init, saturating at
 * UINT32_MAX. Before HELLO, observations are dropped without consuming seq.
 * This is target-local diagnostics only; hosts detect loss using frame seq.
 * The core assigns all outgoing seq (including NOTICE); shells never set them.
 * The counter lives from init through every session reset. Each session starts
 * with HELLO carrying its current value. After HELLO each new frame attempt
 * advances seq by exactly 1 modulo 2^32 even when enqueue fails. Hosts take the
 * base from HELLO and treat any seq gap as loss and INCONCLUSIVE. TIME_SYNC
 * replies echo host request seq, do not consume seq and are excluded from this
 * check. Never skip seq for occupied I2C slots; begin returns EBUSY on collision. */
uint32_t tb_link_dropped(const tb_core_t *core);

/* Bind an HC-SR04 trigger to an echo pin before HELLO. At most
 * TB_HCSR04_MAX_SENSORS bindings; pins must be distinct, 0..27, and cannot be
 * shared with another sensor. EINVAL for invalid arguments, EBUSY for a connected
 * session or reused pin, ENOSPC at capacity. No GPIO configuration is changed.
 * Wiring survives session reset; physical state, trigger tracking and scheduled
 * work do not. The shell configures the trigger OUTPUT and echo INPUT normally.
 *
 * An effective trigger HIGH->LOW after at least 10 us HIGH starts a measurement.
 * Repeated triggers while either echo edge is pending are ignored. Echo rises
 * no earlier than TB_HCSR04_RISE_DELAY_NS after the falling trigger. The
 * datasheet specifies an eight-period 40 kHz burst, not the entire turnaround.
 * The model leaves measured time for an emulated client to return from its
 * trigger write and wait for the pulse, as it can after a microsecond-scale
 * write on hardware. This turnaround does not change the echo width.
 * Width is latched at that trigger: round(distance_mm * 2000000 / 343) ns,
 * matching the sample's 0.0343 cm/us / 2. The fall deadline is the actual
 * application time of the rise plus that width, so a late rise cannot shorten it.
 * Range is 20..4000 mm inclusive. Missing distance or any out-of-range value
 * models no obstacle: the echo pulse is 38 ms. PHYS changes during a measurement
 * affect only subsequent measurements. No pulse is scheduled if its earliest
 * timestamps would exceed UINT64_MAX; a late rise is discarded if its actual
 * time plus the latched width would overflow. This is a deterministic sensor
 * model, not a claim about hardware latency. Trigger pin faults affect the effective trigger;
 * echo pin faults retain local fronts exactly like direct tb_gpio_input calls. */
tb_status_t tb_hcsr04_configure(tb_core_t *core, uint8_t trigger, uint8_t echo);

/* Earliest pending echo edge or future PHYS application, without reading a clock
 * or changing state. EINVAL for NULL; ENOENT if none. Output unchanged on error.
 * Shells include this deadline in their wait alongside I2C and queued GPIO_IN. */
tb_status_t tb_hcsr04_next_deadline(const tb_core_t *core, uint64_t *deadline_ns);

/* Earliest scheduled echo fall across all sensors, without reading a clock or
 * changing state. A pending rise has no fall yet. EINVAL for NULL; ENOENT if
 * no falls are scheduled. Output unchanged on error. Compare with all-work
 * deadlines to select a precise falling-edge wait without duplicating the model. */
tb_status_t tb_hcsr04_next_fall(const tb_core_t *core, uint64_t *deadline_ns);

/* Apply due PHYS and echo edges using now_ns from the port. Never applies a
 * future edge early. Due edges are processed in deadline order (binding order
 * for ties), through tb_gpio_input, with actual application time and related_seq=0.
 * Applying a rise schedules its fall from that actual now_ns plus the latched
 * width. Both fronts of one pulse never occur in the same call or share a
 * timestamp, even when the rise is overdue. An overflowing fall deadline
 * discards the rise instead of leaving the echo HIGH. Repeated calls without
 * new due work have no effect. NULL is a no-op. */
void tb_hcsr04_expire(tb_core_t *core);

/* Execute a neutral GPIO subtype. Pin is 0..27; select is INPUT/OUTPUT/ALT0..5;
 * WRITE level is 0/1; pull is OFF/DOWN/UP. SET_SELECT returns the previous select
 * in result.value, GET_SELECT/READ return the current select/effective level;
 * other successes return 0. Undriven INPUT reads UP=1, DOWN/OFF=0. A changed PUD on
 * an undriven INPUT delivers an edge if its effective level changes, and emits
 * INPUT_APPLIED (related_seq=0) only without a pin fault. Invalid fields return
 * TB_EINVAL. ADD_EVENT/PWM
 * commands have the same semantics as their APIs below. WRITE updates the driven latch;
 * GPIO_OUT reports changes of latch/select/pull at now_ns. Under a pin fault every
 * WRITE emits GPIO_OUT, even for the same latch, with the effective fault level.
 * GPIO/PWM state commits
 * despite link_send failure: return TB_OK and increment dropped. No native QNX
 * values appear here: rpi_gpio_wire.c translates them. Ignore deliver_event
 * return values; event delivery failure never changes the command result. */
tb_status_t tb_gpio_execute(tb_core_t *core, const tb_gpio_command_t *command,
                            tb_gpio_result_t *result);

/* Apply LOW/HIGH or RELEASE at actual target t_ns (never host receive time).
 * RELEASE marks the pin undriven: effective input is UP=1, DOWN/OFF=0. Retain
 * input drive state independently of the output latch. A changed effective
 * INPUT level (including release/pull changes) delivers a matching edge; other
 * selections retain their driven latch and do not deliver input edges. Emit
 * INPUT_APPLIED NOTICE on every application/release, even an unchanged level,
 * related_seq=0 for direct calls. Its level is the effective 0/1 input level.
 * Invalid pin/level returns TB_EINVAL. Link errors never roll back the input;
 * deliver_event return values are ignored and never change the API result.
 *
 * FAULT GPIO semantics (also for direct tb_gpio_input calls): STUCK_LOW/HIGH
 * override READ and GPIO_OUT without changing the sample latch or host drive.
 * INPUT edges use the effective level, including fault application/removal.
 * DISCONNECT makes INPUT read its pull;
 * other selections still read the sample latch, and GPIO_OUT reports zero.
 * Under any pin fault, retain only the latest input level (including RELEASE)
 * and related_seq, without applying the drive or emitting an edge/NOTICE.
 * CLEAR commits it at now_ns with a matching INPUT edge if the effective level
 * changes and one INPUT_APPLIED using the retained seq (0 for direct calls).
 * Replacement preserves the retained input; session reset discards it and
 * releases host drives. No INPUT_APPLIED is emitted while a pin fault is active,
 * including for pull changes. Fault changes emit GPIO_OUT when its reported
 * level changes. PWM frames always report sample settings, unchanged by faults.
 * GPIO faults on a PWM device pin are not modeled in v1; the host rejects such
 * commands. The core need not reject the frame and keeps the static rules above. */
tb_status_t tb_gpio_input(tb_core_t *core, uint8_t pin, uint8_t level, uint64_t t_ns);

/* Register one event per pin. A second registration returns TB_EBUSY, including
 * the same owner. edges is RISING/FALLING/BOTH. Tokens are delivered unchanged;
 * the QNX shell delivers the client's registered sigevent unchanged, including
 * its pulse code and value. The core does not interpret native pulse IDs. */
tb_status_t tb_event_add(tb_core_t *core, uint8_t pin, const tb_event_registration_t *event);

/* Remove a registration owned by owner; TB_ENOENT if none or owner differs. */
tb_status_t tb_event_remove(tb_core_t *core, uint8_t pin, uint32_t owner);

/* Drop all registrations for a disconnected owner; no event delivery. */
void tb_event_remove_owner(tb_core_t *core, uint32_t owner);

/* Configure PWM with range exactly 1024, frequency_hz > 0, mode MS/BALANCED,
 * duty initially 0. Preserve the client's frequency/mode without conversion to
 * a period. Report a complete PWM snapshot; invalid fields EINVAL. Enqueue
 * failure increments dropped but state commits and the result remains TB_OK. */
tb_status_t tb_pwm_setup(tb_core_t *core, uint8_t pin, uint16_t range,
                          uint32_t frequency_hz, uint8_t mode);

/* Set duty in 0..1024 inclusive; ENOENT before setup, EINVAL outside range.
 * Reports a complete PWM snapshot. Duty=0 is off, duty=1024 is fully on.
 * Enqueue failure increments dropped but state commits and returns TB_OK. */
tb_status_t tb_pwm_duty(tb_core_t *core, uint8_t pin, uint16_t duty);

/* Start a nonblocking I2C RPC using link_send and target now_ns; reserve one of
 * 8 slots and return its unique seq. Request constraints are those of LINK.md.
 * deadline_ns must be > now_ns. After a full 2^32 counter cycle, if the next seq
 * belongs to an occupied slot (pending or waiting for take), return TB_EBUSY
 * without sending, allocating a slot or advancing the counter. Never skip seq.
 * ENOSPC when full; EIO on send failure with no slot retained (also before HELLO).
 * The core owns seq; on enqueue failure
 * its counter advances, dropped increments, and *seq is unchanged. Shells wait
 * outside the core and map NAK/TIMEOUT to bus NAK.
 *
 * FAULT I2C semantics: NAK/DISCONNECT complete new requests locally as NAK,
 * without sending I2C_XFER_REQ. Normal validation/capacity/negotiation still
 * apply. A local result uses a free identifier below the next wire seq, without
 * advancing the wire counter; only occupied slots require unique identifiers.
 * This is not a wire seq: it may repeat or equal an unrelated frame's seq.
 * DISCONNECT also completes all pending slots for its exact bus/address as NAK;
 * completed results remain.
 * Late replies return ENOENT. CLEAR/reset remove the fault, not completed results. */
tb_status_t tb_i2c_begin(tb_core_t *core, const tb_i2c_request_t *request,
                        uint64_t deadline_ns, uint32_t *seq);

/* Complete a matching pending seq; OK read_len must equal requested read_len.
 * Unknown/already completed seq returns ENOENT, invalid response EPROTO.
 * A response at/after its deadline completes as TIMEOUT instead and emits one
 * I2C_TIMEOUT NOTICE (pin=NO_PIN, level=0, related_seq=request seq, t_ns=now_ns). */
tb_status_t tb_i2c_complete(tb_core_t *core, uint32_t seq, const tb_i2c_response_t *response);

/* Mark expired pending requests TIMEOUT using now_ns, emitting one I2C_TIMEOUT
 * NOTICE per expiration, including the related request seq and actual now_ns.
 * Never blocks; NOTICE enqueue failure only increments dropped. */
void tb_i2c_expire(tb_core_t *core);

/* Release a pending/completed slot after client unblock without a timeout
 * NOTICE. Return TB_ENOENT if seq is unknown; late responses cannot revive it. */
tb_status_t tb_i2c_cancel(tb_core_t *core, uint32_t seq);

/* Return the earliest pending deadline without reading a clock or mutating
 * state. TB_ENOENT if no pending requests; output unchanged on error. */
tb_status_t tb_i2c_next_deadline(const tb_core_t *core, uint64_t *deadline_ns);

/* Copy and release a completed response; EAGAIN if pending, ENOENT if unknown.
 * Output is unchanged on error. NAK and TIMEOUT are response.status values. */
tb_status_t tb_i2c_take(tb_core_t *core, uint32_t seq, tb_i2c_response_t *response);

#ifdef __cplusplus
}
#endif

#endif /* TB_CORE_H */
