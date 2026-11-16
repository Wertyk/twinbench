"""Pure link-session bookkeeping; all clocks and transport are supplied by the shell."""

from dataclasses import dataclass, replace
from typing import Final

from twinbench_core.link import (
    GPIO_COUNT,
    PWM_RANGE,
    VERSION,
    Fault,
    Frame,
    GpioIn,
    GpioOut,
    Hello,
    I2cRequest,
    I2cResponse,
    Notice,
    Payload,
    Phys,
    Pwm,
    TimeSync,
    encode,
)
from twinbench_core.models import INPUT_APPLIED

ROLE_TARGET: Final = 1
ROLE_HOST: Final = 2
CAP_GPIO: Final = 1 << 0
CAP_PWM: Final = 1 << 1
CAP_I2C: Final = 1 << 2
CAP_PHYS: Final = 1 << 3
CAP_FAULT: Final = 1 << 4
HOST_CAPABILITIES: Final = CAP_GPIO | CAP_PWM | CAP_I2C | CAP_PHYS | CAP_FAULT
I2C_SLOT_COUNT: Final = 8
I2C_PENDING_LIMIT: Final = 8
I2C_HISTORY_LIMIT: Final = 8
TIME_SYNC_REQUEST: Final = 0
TIME_SYNC_RESPONSE: Final = 1
# Stop-and-wait needs no advertised deferred-queue capacity.
GPIO_INPUT_WINDOW: Final = 1
GPIO_SYNC_INTERVAL_NS: Final = 100_000_000
GPIO_INPUT_TIMEOUT_NS: Final = 3_000_000_000


class SessionError(ValueError):
    """An infrastructure failure that invalidates observation coverage."""


@dataclass(slots=True, frozen=True)
class Session:
    """One connection, with independent host seq and target lifetime-seq base.

    Offset is target minus host nanoseconds; uncertainty is half the measured
    RTT, rounded up. A sync response certifies coverage strictly BEFORE its
    timestamp, since later observations may share that timestamp.

    Target I2C slot occupancy is unknown: cancel frees a slot without NOTICE.
    Keep at most I2C_PENDING_LIMIT host requests in receive order, evicting the
    oldest on overflow without failing the connection. Eviction only retires
    host bookkeeping; the target owns RPC completion and deadlines. Retain
    I2C_HISTORY_LIMIT recent evictions/timeout notices to suppress late replies.
    """

    next_seq: int = 0
    hello_sent: bool = False
    target_seq: int | None = None
    capabilities: int = 0
    start_ns: int | None = None
    target_ns: int = 0
    snapshot_pins: frozenset[int] = frozenset()
    pending_sync: tuple[int, int] | None = None
    offset_ns: int | None = None
    uncertainty_ns: int | None = None
    watermark_ns: int | None = None
    pending_i2c: tuple[tuple[int, int], ...] = ()
    expired_i2c: tuple[int, ...] = ()
    queued_gpio: tuple[tuple[int, GpioIn], ...] = ()
    pending_gpio: tuple[Frame, ...] = ()
    input_check_ns: int | None = None
    input_deadline_ns: int | None = None
    last_sync_ns: int | None = None

    @property
    def ready(self) -> bool:
        return len(self.snapshot_pins) == GPIO_COUNT and self.offset_ns is not None

    def estimate(self, host_ns: int) -> int:
        """Estimate target time only for outbound scheduling, never observations."""
        return 0 if self.offset_ns is None else max(0, host_ns + self.offset_ns)

    def send(self, payload: Payload, host_ns: int, *, t_ns: int | None = None) -> tuple[Session, Frame]:
        """Allocate a host seq; keep one sync correlation until reply or teardown."""
        if not self.hello_sent:
            if payload != Hello(ROLE_HOST, GPIO_COUNT, PWM_RANGE, HOST_CAPABILITIES):
                raise SessionError("HELLO_REQUIRED: host must send HELLO first")
        elif isinstance(payload, Hello):
            raise SessionError("DUPLICATE_HELLO")
        elif self.target_seq is None:
            raise SessionError("HELLO_REQUIRED: target has not replied")
        pending = self.pending_sync
        if isinstance(payload, TimeSync):
            if payload != TimeSync(TIME_SYNC_REQUEST, host_ns) or pending is not None:
                raise SessionError("INVALID_TIME_SYNC_REQUEST")
            pending = (self.next_seq, host_ns)
        elif isinstance(payload, GpioIn) and not self.capabilities & CAP_GPIO:
            raise SessionError("GPIO_NOT_NEGOTIATED")
        elif isinstance(payload, Fault) and not self.capabilities & CAP_FAULT:
            raise SessionError("FAULT_NOT_NEGOTIATED")
        elif isinstance(payload, Phys) and not self.capabilities & CAP_PHYS:
            raise SessionError("PHYS_NOT_NEGOTIATED")
        elif isinstance(payload, I2cResponse):
            if not self.capabilities & CAP_I2C:
                raise SessionError("I2C_NOT_NEGOTIATED")
            raise SessionError("I2C_REQUEST_SEQ_REQUIRED: use reply_i2c")
        elif isinstance(payload, I2cRequest):
            raise SessionError("UNEXPECTED_DIRECTION: I2C_XFER_REQ")
        frame = Frame(self.next_seq, self.estimate(host_ns) if t_ns is None else t_ns, payload)
        encode(frame)
        return replace(
            self,
            next_seq=(self.next_seq + 1) % 2**32,
            hello_sent=True,
            pending_sync=pending,
            last_sync_ns=host_ns if isinstance(payload, TimeSync) else self.last_sync_ns,
        ), frame

    def input(
        self, payload: GpioIn, host_ns: int, *, t_ns: int, scheduled: bool = False
    ) -> tuple[Session, tuple[Frame, ...]]:
        """Queue future inputs session-wide, preserving deadlines and arrival order.

        Already observed target time proves an input cannot occupy the deferred
        queue, so ordinary Send effects can pass immediately. Future inputs from
        every device share one window; received target time frees it at its due
        timestamp, independently of INPUT_APPLIED and pin faults.
        Scheduled waveform edges retain their queue order even when late.
        """
        validated, frame = self.send(payload, host_ns, t_ns=t_ns)
        if not scheduled and t_ns <= self.target_ns:
            return validated, (frame,)
        return replace(self, queued_gpio=(*self.queued_gpio, (t_ns, payload))).drain_inputs(host_ns)

    def drain_inputs(self, host_ns: int) -> tuple[Session, tuple[Frame, ...]]:
        """Allocate seq only when handing queued GPIO inputs to the transport."""
        session: Session = self
        frames: tuple[Frame, ...] = ()
        while session.queued_gpio and len(session.pending_gpio) < GPIO_INPUT_WINDOW:
            t_ns, payload = session.queued_gpio[0]
            # Local edges use related_seq=0; never alias them after host wrap.
            if session.next_seq == 0:
                session = replace(session, next_seq=1)
            session, frame = session.send(payload, host_ns, t_ns=t_ns)
            session = replace(
                session,
                queued_gpio=session.queued_gpio[1:],
                pending_gpio=(*session.pending_gpio, frame),
                input_check_ns=host_ns + GPIO_SYNC_INTERVAL_NS,
                input_deadline_ns=host_ns + max(0, t_ns - session.estimate(host_ns)) + GPIO_INPUT_TIMEOUT_NS,
            )
            frames += (frame,)
        return session, frames

    def check_inputs(self, host_ns: int) -> tuple[Session, bool]:
        """Bound a quiet window; ask the shell for a rate-limited TIME_SYNC.

        Host time only bounds the wait. Only a subsequently received target
        timestamp can certify that a sent input has left the deferred queue.
        A responsive peer whose clock stops must expire at the same deadline.
        """
        if self.input_check_ns is None or self.input_deadline_ns is None:
            return self, False
        if host_ns >= self.input_deadline_ns:
            raise SessionError(
                f"GPIO_INPUT_TIMEOUT: target time did not reach due_ns={self.pending_gpio[0].t_ns} "
                f"target_ns={self.target_ns}"
            )
        if host_ns < self.input_check_ns:
            return self, False
        return replace(self, input_check_ns=host_ns + GPIO_SYNC_INTERVAL_NS), self.input_sync_due(host_ns)

    def input_sync_due(self, host_ns: int) -> bool:
        """Recheck probe eligibility after the shell acquires its sync lock."""
        return (
            bool(self.pending_gpio)
            and self.pending_sync is None
            and (self.last_sync_ns is None or host_ns - self.last_sync_ns >= GPIO_SYNC_INTERVAL_NS)
        )

    def reply_i2c(
        self, seq: int, payload: I2cResponse, host_ns: int, *, t_ns: int | None = None
    ) -> tuple[Session, Frame | None]:
        """Consume a received request, preserving its seq; suppress known late replies.

        Keep bounded recent expiration/eviction tombstones. A shell processing an older
        queued request must check pending_i2c before stepping it and suppress it
        if already closed. This bounds both live correlation and late history.
        """
        if not self.hello_sent or self.target_seq is None:
            raise SessionError("HELLO_REQUIRED: target has not replied")
        if not self.capabilities & CAP_I2C:
            raise SessionError("I2C_NOT_NEGOTIATED")
        frame = Frame(seq, self.estimate(host_ns) if t_ns is None else t_ns, payload)
        encode(frame)
        request = next((slot for slot in self.pending_i2c if slot[0] == seq), None)
        if request is None:
            if seq in self.expired_i2c:
                return replace(self, expired_i2c=tuple(old for old in self.expired_i2c if old != seq)), None
            raise SessionError(f"UNEXPECTED_I2C_RESPONSE: seq={seq}")
        if payload.status == 0 and len(payload.data) != request[1]:
            raise SessionError(f"I2C_RESPONSE_LENGTH: seq={seq} expected={request[1]} received={len(payload.data)}")
        return replace(self, pending_i2c=tuple(slot for slot in self.pending_i2c if slot[0] != seq)), frame

    def target_completed_i2c(self, seq: int) -> Session:
        """Retire an open request completed by the target, suppressing its reply.

        This only updates host correlation; native completion belongs to the
        target. Unknown/already closed seq is a no-op, including after history
        eviction. Preserve other slots, wire sequence and observation coverage.
        """
        if type(seq) is not int or not 0 <= seq < 2**32:
            raise ValueError("I2C_COMPLETION_SEQ: expected an unsigned 32-bit integer")
        if not any(slot[0] == seq for slot in self.pending_i2c):
            return self
        return replace(
            self,
            pending_i2c=tuple(slot for slot in self.pending_i2c if slot[0] != seq),
            expired_i2c=(*self.expired_i2c, seq)[-I2C_HISTORY_LIMIT:],
        )

    def reset(self) -> Session:
        """Start a fresh host session, discarding all correlation and sync state."""
        return Session()

    def receive(self, frame: Frame, host_ns: int) -> Session:
        """Validate session order, counted seq, snapshot and sync correlation."""
        if frame.version != VERSION:
            raise SessionError(f"INCOMPATIBLE_VERSION: peer={frame.version} supported={VERSION}")
        encode(frame)
        if not self.hello_sent:
            raise SessionError("HELLO_REQUIRED: host must send HELLO first")
        payload = frame.payload
        if self.target_seq is None:
            if not isinstance(payload, Hello) or payload.role != ROLE_TARGET:
                raise SessionError("HELLO_REQUIRED: expected target HELLO")
            return replace(
                self,
                target_seq=frame.seq,
                capabilities=payload.capabilities & HOST_CAPABILITIES,
                start_ns=frame.t_ns,
                target_ns=frame.t_ns,
            )
        if isinstance(payload, Hello):
            raise SessionError("DUPLICATE_HELLO")
        if frame.t_ns < self.target_ns:
            raise SessionError("TARGET_TIME_REVERSED")
        if isinstance(payload, TimeSync):
            if payload.mode != TIME_SYNC_RESPONSE or self.pending_sync != (frame.seq, payload.host_ns):
                raise SessionError("UNEXPECTED_TIME_SYNC: request correlation failed")
            if host_ns < payload.host_ns:
                raise SessionError("HOST_TIME_REVERSED")
            if len(self.snapshot_pins) != GPIO_COUNT:
                raise SessionError("INCOMPLETE_SNAPSHOT: expected all 28 GPIO pins")
            rtt = host_ns - payload.host_ns
            return replace(
                self,
                pending_sync=None,
                target_ns=frame.t_ns,
                offset_ns=frame.t_ns - (payload.host_ns + rtt // 2),
                uncertainty_ns=(rtt + 1) // 2,
                watermark_ns=frame.t_ns - 1 if frame.t_ns else None,
            )._input_progress()
        expected = (self.target_seq + 1) % 2**32
        if frame.seq != expected:
            raise SessionError(f"SEQ_GAP: expected={expected} received={frame.seq}")
        pins = self.snapshot_pins
        pending_i2c, expired_i2c = self.pending_i2c, self.expired_i2c
        if len(pins) < GPIO_COUNT:
            if not isinstance(payload, GpioOut):
                raise SessionError(f"SNAPSHOT_ORDER: expected GPIO_OUT before {frame.type.name}")
            if payload.pin in pins:
                raise SessionError(f"SNAPSHOT_ORDER: duplicate GPIO_OUT pin={payload.pin}")
        if isinstance(payload, GpioOut):
            if len(pins) == GPIO_COUNT and not self.capabilities & CAP_GPIO:
                raise SessionError("GPIO_NOT_NEGOTIATED")
            pins = pins | {payload.pin}
        elif isinstance(payload, Pwm):
            # Configured PWM snapshots follow the mandatory GPIO snapshot.
            if self.offset_ns is not None and not self.capabilities & CAP_PWM:
                raise SessionError("PWM_NOT_NEGOTIATED")
        elif isinstance(payload, Notice):
            capability = CAP_GPIO if payload.kind == INPUT_APPLIED else CAP_I2C
            if not self.capabilities & capability:
                raise SessionError("NOTICE_NOT_NEGOTIATED")
            # A timeout may race a response already handed to the transport.
            if payload.kind != INPUT_APPLIED and any(slot[0] == payload.related_seq for slot in pending_i2c):
                pending_i2c = tuple(slot for slot in pending_i2c if slot[0] != payload.related_seq)
                expired_i2c = (*expired_i2c, payload.related_seq)[-I2C_HISTORY_LIMIT:]
        elif isinstance(payload, I2cRequest):
            if not self.capabilities & CAP_I2C:
                raise SessionError("I2C_NOT_NEGOTIATED")
            if any(slot[0] == frame.seq for slot in pending_i2c):
                raise SessionError(f"I2C_SEQ_BUSY: seq={frame.seq}")
            if len(pending_i2c) >= I2C_PENDING_LIMIT:
                expired_i2c = (*expired_i2c, pending_i2c[0][0])[-I2C_HISTORY_LIMIT:]
                pending_i2c = pending_i2c[1:]
            pending_i2c = (*pending_i2c, (frame.seq, payload.read_len))
            expired_i2c = tuple(old for old in expired_i2c if old != frame.seq)
        else:
            raise SessionError(f"UNEXPECTED_DIRECTION: {frame.type.name}")
        return replace(
            self,
            target_seq=frame.seq,
            target_ns=frame.t_ns,
            snapshot_pins=pins,
            pending_i2c=pending_i2c,
            expired_i2c=expired_i2c,
        )._input_progress()

    def _input_progress(self) -> Session:
        """Reached target time frees slots; timeline completeness stays separate."""
        pending = tuple(sent for sent in self.pending_gpio if sent.t_ns > self.target_ns)
        return replace(
            self,
            pending_gpio=pending,
            input_check_ns=self.input_check_ns if pending else None,
            input_deadline_ns=self.input_deadline_ns if pending else None,
        )
