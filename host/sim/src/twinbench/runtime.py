"""Asyncio transport and model-effect adapters for a live target connection."""

import asyncio
import json
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from time import monotonic_ns

from twinbench.bench import Device, DeviceState, HostModel, RunningModel, sensor_value
from twinbench.fault_control import FaultChange, FaultRecord, validate_fault
from twinbench_core.link import (
    GPIO_COUNT,
    HEADER_SIZE,
    MAX_PAYLOAD,
    PWM_RANGE,
    CodecError,
    Error,
    Frame,
    GpioIn,
    Hello,
    I2cRequest,
    I2cResponse,
    Notice,
    Payload,
    Pwm,
    TimeSync,
    decode,
    encode,
)
from twinbench_core.models import (
    INPUT_APPLIED,
    Bh1750,
    Bh1750Display,
    Button,
    CustomI2c,
    CustomI2cDisplay,
    Display,
    Drv8833Display,
    Effects,
    Hcsr04,
    Hcsr04Display,
    I2cDisplay,
    I2cReply,
    Lcd1602Display,
    ModelError,
    ModelInput,
    Motion,
    Pcf8591,
    Pcf8591Display,
    Pir,
    Press,
    Reading,
    RelayDisplay,
    Release,
    RgbLedDisplay,
    RotaryEncoder,
    RotaryEncoderDisplay,
    Rotate,
    ScheduledInput,
    Send,
    SevenSegmentDisplay,
    Sg90Display,
    Sht3x,
    Sht3xDisplay,
    Sn3218aDisplay,
    Tick,
    WakeAt,
    custom_value,
)
from twinbench_core.session import (
    CAP_FAULT,
    CAP_PHYS,
    HOST_CAPABILITIES,
    ROLE_HOST,
    TIME_SYNC_REQUEST,
    Session,
    SessionError,
)
from twinbench_core.timeline import Timeline

DEFAULT_PORT = 4242
MAX_CLOSE_TIMEOUT = 1.0


def _log_field(value: int | None) -> str:
    return "-" if value is None else str(value)


def _transport_issue(error: OSError, operation: str) -> str:
    label = "LINK_DISCONNECTED" if isinstance(error, ConnectionError) else f"LINK_{operation}_FAILED"
    return f"{label}: {type(error).__name__}: {error}"


async def _close_writer(writer: asyncio.StreamWriter, timeout: float, failed: Callable[[str], None]) -> None:
    writer.close()
    try:
        async with asyncio.timeout(timeout):
            await writer.wait_closed()
    except TimeoutError:
        writer.transport.abort()
        failed(f"LINK_CLOSE_TIMEOUT: deadline_s={timeout:g} transport=aborted")
    except OSError as error:
        writer.transport.abort()
        failed(f"LINK_CLOSE_FAILED: {type(error).__name__}: {error} transport=aborted")
    except asyncio.CancelledError:
        writer.transport.abort()
        failed("LINK_CLOSE_CANCELLED: transport=aborted")
        raise


async def read_frame(reader: asyncio.StreamReader, prefix: bytes = b"") -> Frame:
    """Buffer one bounded frame; the shared codec owns all wire validation."""
    try:
        header = prefix + await reader.readexactly(HEADER_SIZE - len(prefix))
    except asyncio.IncompleteReadError as error:
        raise asyncio.IncompleteReadError(prefix + error.partial, HEADER_SIZE) from error
    length = int.from_bytes(header[16:18], "little")
    # Validate a bad header immediately, even if its promised payload never arrives.
    try:
        decode(header)
    except CodecError as error:
        if error.code != Error.SHORT:
            raise
    if length > MAX_PAYLOAD:
        raise CodecError(Error.LENGTH)
    try:
        payload = await reader.readexactly(length)
    except asyncio.IncompleteReadError as error:
        raise asyncio.IncompleteReadError(header + error.partial, HEADER_SIZE + length) from error
    return decode(header + payload)


@dataclass(slots=True)
class Binding:
    device: Device
    adapter: HostModel
    running: RunningModel
    pending: asyncio.Task[None] | None = None

    @classmethod
    def create(cls, device: Device) -> Binding:
        adapter = device.adapter
        return cls(device, adapter, adapter.start())

    @property
    def model(self) -> HostModel:
        """Compatibility for callers of the original shell registration API."""
        return self.adapter

    @property
    def state(self) -> DeviceState:
        return self.running.state

    def step(self, event: ModelInput, t_ns: int) -> Effects:
        return self.running.step(event, t_ns)


@dataclass(slots=True, frozen=True)
class RuntimeEvent:
    """Synchronous observations for shell adapters; callbacks must never block."""

    kind: str
    frame: Frame | None = None
    device: str | None = None
    display: Display | I2cDisplay | None = None
    fault: FaultRecord | None = None
    cleared_faults: tuple[FaultRecord, ...] = ()


class Connection:
    """One live observation run. Disconnects invalidate it, including clean EOF.

    finish() returns a scenario snapshot certified by a TIME_SYNC barrier. A
    subsequent infrastructure failure still invalidates this connection's live
    timeline. Outbound inputs are kept separately from target observations.
    """

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        devices: tuple[Device, ...],
        log: Callable[[str], None],
        timeout: float,
        observe: Callable[[Connection, RuntimeEvent], None] | None = None,
    ) -> None:
        self.reader, self.writer = reader, writer
        self.log, self.timeout = log, timeout
        self.observe = observe
        self.session = Session()
        self.bindings = {device.name: Binding.create(device) for device in devices}
        self.frames: list[Frame] = []
        self.sent: list[Frame] = []
        self.displays: dict[str, Display | I2cDisplay] = {}
        self.applied: dict[int, Frame] = {}
        self.pwm: dict[int, Frame] = {}
        self.target_faults: dict[tuple[int, int, int], FaultChange] = {}
        self._active_faults: dict[tuple[str, str, str], FaultRecord] = {}
        self.reconnected = False
        self.cleared_faults: tuple[FaultRecord, ...] = ()
        self._requests: dict[int, Frame] = {}
        self.issue: str | None = None
        self.close_issue: str | None = None
        self.model_errors: dict[str, str] = {}
        self.closed = asyncio.Event()
        self.changed = asyncio.Event()
        self._hello = asyncio.Event()
        self._ready = asyncio.Event()
        self._sync_lock = asyncio.Lock()
        self._sync_reply: asyncio.Future[Frame | None] | None = None
        self._wakes: dict[str, asyncio.TimerHandle] = {}
        self._input_wake: asyncio.TimerHandle | None = None
        self._initial_wakes: dict[str, int] = {}
        self._jobs: set[asyncio.Task[None]] = set()
        self._close_task: asyncio.Task[None] | None = None
        self._running = False
        self._stopping = False
        self._complete = False
        self._end_ns: int | None = None

    def _emit(self, event: RuntimeEvent) -> None:
        if self.observe is not None:
            self.observe(self, event)

    @property
    def active_faults(self) -> tuple[FaultRecord, ...]:
        return tuple(self._active_faults.values())

    def _fail(self, issue: str) -> None:
        if self.issue is None:
            self.issue = issue
            self.log(f"ERROR {issue} verdict=INCONCLUSIVE")
            self._emit(RuntimeEvent("issue"))
        self._ready.set()
        self.changed.set()
        if self._sync_reply is not None and not self._sync_reply.done():
            self._sync_reply.set_result(None)
        self._begin_close()

    def _begin_close(self) -> None:
        self.writer.close()
        if self._running and self._close_task is None:
            # Failure paths can leave RX waiting while close() flushes a full TX
            # buffer. Start the deadline here, without relying on RX to exit.
            self._close_task = asyncio.create_task(
                _close_writer(self.writer, min(self.timeout, MAX_CLOSE_TIMEOUT), self._close_failed)
            )

    def _close_failed(self, issue: str) -> None:
        self.close_issue = issue
        if self.issue is None:
            self._fail(issue)
        else:
            self.issue += "; " + issue
            self.log(f"ERROR {issue} verdict=INCONCLUSIVE")
            self._emit(RuntimeEvent("issue"))
            self.changed.set()

    async def _send(self, payload: Payload, *, t_ns: int | None = None) -> Frame:
        if self.issue is not None or self._stopping:
            raise SessionError(self.issue or "CONNECTION_CLOSED")
        self.session, frame = self.session.send(payload, monotonic_ns(), t_ns=t_ns)
        await self._write(frame)
        return frame

    async def _write(self, frame: Frame, failure_context: str = "") -> None:
        self.sent.append(frame)
        try:
            self.writer.write(encode(frame))
            async with asyncio.timeout(self.timeout):
                await self.writer.drain()
        except OSError as error:
            self._fail(failure_context + _transport_issue(error, "WRITE"))
            raise SessionError(self.issue) from error

    async def _input(self, payload: GpioIn, t_ns: int, *, scheduled: bool = False) -> None:
        self.session, frames = self.session.input(payload, monotonic_ns(), t_ns=t_ns, scheduled=scheduled)
        self._schedule_input_check()
        await self._write_inputs(frames)

    async def _drain_inputs(self) -> None:
        self.session, frames = self.session.drain_inputs(monotonic_ns())
        self._schedule_input_check()
        await self._write_inputs(frames)

    def _schedule_input_check(self) -> None:
        if self._input_wake is not None:
            self._input_wake.cancel()
            self._input_wake = None
        check, deadline = self.session.input_check_ns, self.session.input_deadline_ns
        if check is not None and deadline is not None and self.issue is None and not self._stopping:
            delay = max(0, min(check, deadline) - monotonic_ns()) / 1e9
            self._input_wake = asyncio.get_running_loop().call_later(delay, self._check_inputs)

    def _check_inputs(self) -> None:
        self._input_wake = None
        if self.issue is not None or self._stopping:
            return
        try:
            self.session, probe = self.session.check_inputs(monotonic_ns())
        except SessionError as error:
            self._fail(str(error))
            return
        if probe and not self._sync_lock.locked():
            job = asyncio.create_task(self._probe_inputs())
            self._jobs.add(job)
            job.add_done_callback(self._background_done)
        self._schedule_input_check()

    async def _probe_inputs(self) -> None:
        async with self._sync_lock:
            # A caller may have synchronized while this probe waited for the lock.
            if self.session.input_sync_due(monotonic_ns()):
                await self._exchange_sync()

    def _resume_inputs(self) -> None:
        self._schedule_input_check()
        if self.session.queued_gpio and not self.session.pending_gpio:
            job = asyncio.create_task(self._drain_inputs())
            self._jobs.add(job)
            job.add_done_callback(self._background_done)

    async def _write_inputs(self, frames: tuple[Frame, ...]) -> None:
        for frame in frames:
            if self.issue is not None or self._stopping:
                raise SessionError(self.issue or "CONNECTION_CLOSED")
            await self._write(frame)
            self.log(f"t_ns={frame.t_ns} TX {frame.type.name} seq={frame.seq} {frame.payload}")

    async def _reply_i2c(
        self, request: Frame, effect: I2cReply, name: str | None = None, *, evidence: bool = True
    ) -> None:
        try:
            if self.issue is not None or self._stopping:
                raise SessionError(self.issue or "CONNECTION_CLOSED")
            if effect.seq != request.seq:
                raise SessionError("I2cReply does not match its request seq")
            if not any(slot[0] == request.seq for slot in self.session.pending_i2c):
                self.log(f"t_ns={self.session.target_ns} I2C_REPLY_LATE seq={effect.seq} reply=suppressed")
                self.changed.set()
                return
            self.session, frame = self.session.reply_i2c(effect.seq, effect.payload, monotonic_ns(), t_ns=effect.t_ns)
            self._requests.pop(effect.seq, None)
            if frame is None:
                self.log(f"t_ns={self.session.target_ns} I2C_REPLY_LATE seq={effect.seq} reply=suppressed")
                self.changed.set()
                return
            await self._write(frame, f"I2C_REPLY_FAILED: seq={effect.seq} ")
            self.log(f"t_ns={frame.t_ns} TX {frame.type.name} seq={frame.seq} {frame.payload}")
            if evidence:
                self._emit(RuntimeEvent("i2c_reply", frame=frame, device=name))
            self.changed.set()
        except (ValueError, OSError) as error:
            self._fail(f"I2C_REPLY_FAILED: seq={effect.seq} {type(error).__name__}: {error}")
            raise SessionError(self.issue) from error

    async def _initialize(self) -> None:
        try:
            async with asyncio.timeout(self.timeout):
                await self._hello.wait()
            await self.synchronize()
            if not self.session.ready:
                raise SessionError("INCOMPLETE_SNAPSHOT")
            for name, due_ns in tuple(self._initial_wakes.items()):
                self._schedule(name, due_ns)
            for name, binding in self.bindings.items():
                if isinstance(binding.device.model, Hcsr04):
                    if self.session.capabilities & CAP_PHYS:
                        await self._step(name, Tick(), self.session.target_ns)
                    else:
                        self.log(f"PHYS_NOT_NEGOTIATED: device={name} target does not support physical state")
            self.log(f"t_ns={self.session.target_ns} BENCH_READY")
            if self.reconnected or self.cleared_faults:
                removed = json.dumps([asdict(record) for record in self.cleared_faults], separators=(",", ":"))
                self.log(
                    f"t_ns={self.session.target_ns} FAULT_RESET target=cleared model=cleared "
                    f"seed=reset faults={removed}"
                )
                self._emit(RuntimeEvent("fault_reset", cleared_faults=self.cleared_faults))
            self._ready.set()
            self._emit(RuntimeEvent("ready"))
        except (TimeoutError, SessionError) as error:
            self._fail(f"HANDSHAKE_FAILED: {error}")

    async def run(self) -> None:
        self._running = True
        initializer: asyncio.Task[None] | None = None
        try:
            await self._send(Hello(ROLE_HOST, GPIO_COUNT, PWM_RANGE, HOST_CAPABILITIES), t_ns=0)
            initializer = asyncio.create_task(self._initialize())
            initializer.add_done_callback(self._background_done)
            while True:
                # A stalled partial frame is an infrastructure error, too.
                header_start = await self.reader.readexactly(1)
                async with asyncio.timeout(self.timeout):
                    frame = await read_frame(self.reader, header_start)
                self.session = self.session.receive(frame, monotonic_ns())
                self.frames.append(frame)
                self.log(f"t_ns={frame.t_ns} RX {frame.type.name} seq={frame.seq} {frame.payload}")
                if isinstance(frame.payload, Hello):
                    self._hello.set()
                elif isinstance(frame.payload, TimeSync):
                    if self._sync_reply is not None and not self._sync_reply.done():
                        self._sync_reply.set_result(frame)
                    self._resume_inputs()
                else:
                    self._route(frame)
                self._emit(RuntimeEvent("frame", frame=frame))
                self.changed.set()
        except asyncio.IncompleteReadError as error:
            if not self._stopping:
                self._fail("TRUNCATED_FRAME" if error.partial else "LINK_DISCONNECTED: target closed connection")
        except CodecError as error:
            label = "INCOMPATIBLE_VERSION" if error.code == Error.VERSION else "BAD_FRAME"
            self._fail(f"{label}: {error}")
        except TimeoutError:
            self._fail("FRAME_TIMEOUT: incomplete frame")
        except OSError as error:
            if not self._stopping:
                self._fail(_transport_issue(error, "READ"))
        except SessionError as error:
            if not self._stopping:
                self._fail(str(error))
        except ValueError as error:
            self._fail(f"RUNTIME_ERROR: {error}")
        finally:
            self._stopping = True
            self._begin_close()
            for handle in self._wakes.values():
                handle.cancel()
            if self._input_wake is not None:
                self._input_wake.cancel()
                self._input_wake = None
            for job in self._jobs:
                job.cancel()
            if initializer is not None:
                initializer.cancel()
                await asyncio.gather(initializer, return_exceptions=True)
            await asyncio.gather(*self._jobs, return_exceptions=True)
            assert self._close_task is not None
            try:
                await self._close_task
            finally:
                self._ready.set()
                self.changed.set()
                self.closed.set()
                self._emit(RuntimeEvent("closed"))

    async def wait_ready(self) -> None:
        async with asyncio.timeout(self.timeout * 2):
            await self._ready.wait()
        if self.issue is not None or not self.session.ready:
            raise SessionError(self.issue or "CONNECTION_CLOSED")

    async def wait_for(self, condition: Callable[[Connection], bool], *, timeout: float = 3) -> None:
        """Wait for an observable state with a deadline, without polling pauses."""
        async with asyncio.timeout(timeout):
            while not condition(self):
                if self.issue is not None or self.closed.is_set():
                    raise SessionError(self.issue or "CONNECTION_CLOSED")
                self.changed.clear()
                await self.changed.wait()

    async def synchronize(self) -> Frame:
        async with self._sync_lock:
            return await self._exchange_sync()

    async def _exchange_sync(self) -> Frame:
        if self.issue is not None or self._stopping:
            raise SessionError(self.issue or "CONNECTION_CLOSED")
        self._sync_reply = asyncio.get_running_loop().create_future()
        try:
            now = monotonic_ns()
            # send() must receive the same host_ns retained in the request.
            self.session, frame = self.session.send(TimeSync(TIME_SYNC_REQUEST, now), now)
            self.sent.append(frame)
            self.writer.write(encode(frame))
            async with asyncio.timeout(self.timeout):
                await self.writer.drain()
                reply = await self._sync_reply
            if reply is None:
                raise SessionError(self.issue or "CONNECTION_CLOSED")
            return reply
        except TimeoutError as error:
            self._fail("TIME_SYNC_FAILED: response deadline expired")
            raise SessionError(self.issue) from error
        except OSError as error:
            self._fail(_transport_issue(error, "WRITE"))
            raise SessionError(self.issue) from error
        finally:
            self._sync_reply = None

    def _route(self, frame: Frame) -> None:
        payload = frame.payload
        self._resume_inputs()
        self._requests = {
            seq: request
            for seq, request in self._requests.items()
            if any(slot[0] == seq for slot in self.session.pending_i2c)
        }
        if isinstance(payload, I2cRequest):
            self._requests[frame.seq] = frame
            active = self.target_faults.get((2, payload.bus, payload.address))
            if active is not None and active.kind == "disconnect":
                self._target_completed(frame, active.device)
                return
        if isinstance(payload, Notice) and payload.kind == INPUT_APPLIED:
            self.applied[payload.pin] = frame
        if isinstance(payload, Pwm):
            self.pwm[payload.pin] = frame
        matched = False
        for name, binding in self.bindings.items():
            if isinstance(binding.device.model, Hcsr04) and (
                not self._ready.is_set() or not self.session.capabilities & CAP_PHYS
            ):
                continue
            if binding.adapter.accepts(payload):
                matched = True
                # Device backpressure must not stall RX or session validation.
                self._step(name, frame, frame.t_ns)
        if isinstance(payload, I2cRequest) and not matched:
            job = asyncio.create_task(self._reply_i2c(frame, I2cReply(frame.t_ns, frame.seq, I2cResponse(1, b""))))
            self._jobs.add(job)
            job.add_done_callback(self._background_done)

    def _step(
        self,
        name: str,
        event: ModelInput,
        t_ns: int,
        setting: tuple[str, Reading] | None = None,
        fault: FaultChange | None = None,
    ) -> asyncio.Task[None]:
        binding = self.bindings[name]
        # Reserve the order before yielding, including buffered RX frames.
        job = asyncio.create_task(self._apply_step(name, event, t_ns, binding.pending, setting, fault))
        binding.pending = job
        self._jobs.add(job)
        job.add_done_callback(self._background_done)
        return job

    async def _apply_step(
        self,
        name: str,
        event: ModelInput,
        t_ns: int,
        previous: asyncio.Task[None] | None,
        setting: tuple[str, Reading] | None = None,
        fault: FaultChange | None = None,
    ) -> None:
        try:
            if previous is not None:
                await asyncio.shield(previous)
            if self.issue is not None or self._stopping:
                raise SessionError(self.issue or "CONNECTION_CLOSED")
            if fault is not None and fault.payload is not None:
                await self._target_fault(fault)
                return
            if (
                isinstance(event, Frame)
                and isinstance(event.payload, I2cRequest)
                and not any(slot[0] == event.seq for slot in self.session.pending_i2c)
            ):
                # RX accepted this queued request; a target NOTICE closed it meanwhile.
                self.log(f"t_ns={self.session.target_ns} I2C_REPLY_LATE seq={event.seq} reply=suppressed")
                self.changed.set()
                return
            handle = self._wakes.pop(name, None)
            self._initial_wakes.pop(name, None)
            if handle is not None:
                handle.cancel()
            try:
                binding = self.bindings[name]
                deferred = binding.running.deferred_replies
                if setting is not None:
                    field, value = setting
                    configuration = replace(binding.device.model, **{field: value})
                    binding.running.configure(configuration)
                    binding.device = Device(name, configuration)
                    binding.adapter = binding.device.adapter
                if fault is not None:
                    assert fault.event is not None
                    effects = binding.running.fault(fault.event, t_ns, fault.seed)
                else:
                    effects = binding.step(event, t_ns)
                self._validate_effects(event, effects, binding.running, deferred)
            except Exception as error:
                if isinstance(error, ModelError):
                    self.model_errors[name] = f"MODEL_ERROR: device={name} {error}"
                    self.log(f"ERROR {self.model_errors[name]} verdict=INCONCLUSIVE")
                    self._emit(RuntimeEvent("model_error", device=name))
                    # Unblock the client, but retain a model error rather than
                    # presenting the recovery response as device evidence.
                    if isinstance(event, Frame) and isinstance(event.payload, I2cRequest):
                        await self._reply_i2c(
                            event, I2cReply(t_ns, event.seq, I2cResponse(1, b"")), name, evidence=False
                        )
                    self.changed.set()
                    return
                if isinstance(event, Frame) and isinstance(event.payload, I2cRequest):
                    await self._reply_i2c(event, I2cReply(t_ns, event.seq, I2cResponse(1, b"")), name)
                self._fail(f"MODEL_ERROR: device={name} {type(error).__name__}: {error}")
                raise SessionError(self.issue) from error
            # State and the full effect sequence form one device step.
            for effect in effects:
                if isinstance(effect, Send):
                    if isinstance(effect.payload, GpioIn):
                        await self._input(effect.payload, effect.t_ns)
                    else:
                        frame = await self._send(effect.payload, t_ns=effect.t_ns)
                        self.log(f"t_ns={frame.t_ns} TX {frame.type.name} seq={frame.seq} {frame.payload}")
                elif isinstance(effect, ScheduledInput):
                    await self._input(effect.payload, effect.due_ns, scheduled=True)
                elif isinstance(effect, I2cReply):
                    request = self._requests.get(effect.seq)
                    if request is None:
                        self.log(f"t_ns={self.session.target_ns} I2C_REPLY_LATE seq={effect.seq} reply=suppressed")
                    else:
                        await self._reply_i2c(request, effect, name)
                elif isinstance(effect, Display):
                    self.displays[name] = effect
                    detail = ""
                    if isinstance(effect, Sg90Display):
                        detail = f" angle_deg={effect.angle_deg} pulse_us={effect.pulse_us}"
                    elif isinstance(effect, RelayDisplay):
                        detail = f" closed={effect.closed}"
                    elif isinstance(effect, SevenSegmentDisplay):
                        detail = (
                            f" mask={effect.mask} digit={effect.digit} symbol={effect.symbol}"
                            f" transitional={effect.transitional}"
                        )
                    elif isinstance(effect, RgbLedDisplay):
                        detail = f" red={effect.red} green={effect.green} blue={effect.blue} color={effect.color}"
                    elif isinstance(effect, RotaryEncoderDisplay):
                        detail = f" position={effect.position} a={effect.a} b={effect.b} pressed={effect.pressed}"
                    elif isinstance(effect, Hcsr04Display):
                        detail = (
                            f" distance_mm={effect.distance_mm} echo_us={effect.echo_us}"
                            f" measured_mm={effect.measured_mm}"
                        )
                    elif isinstance(effect, Drv8833Display):
                        detail = (
                            f" right={effect.right.direction} left={effect.left.direction}"
                            f" right_speed={effect.right.speed} left_speed={effect.left.speed}"
                        )
                    self.log(f"t_ns={effect.t_ns} DISPLAY {name} value={int(effect.value)}{detail}")
                    self._emit(RuntimeEvent("display", device=name, display=effect))
                elif isinstance(effect, I2cDisplay):
                    self.displays[name] = effect
                    detail = ""
                    if isinstance(effect, CustomI2cDisplay):
                        detail = f" readings={dict(effect.readings)!r}"
                    elif isinstance(effect, Sht3xDisplay):
                        detail = f" temperature_c={effect.temperature_c} humidity_pct={effect.humidity_pct}"
                    elif isinstance(effect, Bh1750Display):
                        detail = f" illuminance_lux={effect.illuminance_lux}"
                    elif isinstance(effect, Pcf8591Display):
                        detail = (
                            f" analog_output={effect.analog_output} output_enabled={effect.output_enabled}"
                            f" adc={effect.adc}"
                        )
                    elif isinstance(effect, Sn3218aDisplay):
                        detail = f" channels={effect.channels} shutdown={effect.shutdown}"
                    elif isinstance(effect, Lcd1602Display):
                        detail = f" lines={effect.lines!r} backlight={int(effect.backlight)}"
                    self.log(
                        f"t_ns={effect.t_ns} DISPLAY {name} value={int(effect.value)}"
                        f" bus={effect.bus} address={effect.address}{detail}"
                    )
                    self._emit(RuntimeEvent("display", device=name, display=effect))
                elif isinstance(effect, WakeAt):
                    self._schedule(name, effect.due_ns)
            if fault is not None:
                self._record_fault(fault, t_ns, t_ns)
            self.changed.set()
        except asyncio.CancelledError:
            if not self._stopping:
                self._fail(f"MODEL_STEP_CANCELLED: device={name}")
            raise

    def _validate_effects(
        self, event: ModelInput, effects: Effects, running: RunningModel, deferred: frozenset[int]
    ) -> None:
        request = event if isinstance(event, Frame) and isinstance(event.payload, I2cRequest) else None
        replies: set[int] = set()
        for effect in effects:
            if not isinstance(effect, (Send, Display, WakeAt, I2cReply, I2cDisplay, ScheduledInput)):
                raise ValueError(f"Unknown effect type: {type(effect).__name__}")
            if isinstance(effect, I2cReply):
                if (request is None or effect.seq != request.seq) and effect.seq not in deferred:
                    raise ValueError("I2cReply does not match its request seq")
                source = self._requests.get(effect.seq)
                if source is None and effect.seq not in deferred:
                    raise ValueError("I2cReply does not match its request seq")
                if source is not None:
                    assert isinstance(source.payload, I2cRequest)
                    if effect.payload.status == 0 and len(effect.payload.data) != source.payload.read_len:
                        raise ValueError("I2cReply read length does not match its request")
                encode(Frame(effect.seq, effect.t_ns, effect.payload))
                if effect.seq in replies:
                    raise ValueError("Duplicate I2cReply")
                replies.add(effect.seq)
            elif isinstance(effect, Send) and isinstance(effect.payload, I2cResponse):
                raise ValueError("I2C responses require I2cReply with the request seq")
            elif isinstance(effect, ScheduledInput):
                if effect.due_ns <= effect.t_ns:
                    raise ValueError("ScheduledInput requires a future target timestamp")
                encode(Frame(0, effect.due_ns, effect.payload))
        if request is not None and request.seq not in replies and not running.permits_missing_reply(request.seq):
            raise ValueError("Expected one I2cReply for the request")

    def _schedule(self, name: str, due_ns: int) -> None:
        previous = self._wakes.pop(name, None)
        if previous is not None:
            previous.cancel()
        offset = self.session.offset_ns
        if offset is None:
            # A reconnect snapshot can already contain configured outputs.
            self._initial_wakes[name] = due_ns
            return
        self._initial_wakes.pop(name, None)
        # Include current sync uncertainty to avoid firing before the target due time.
        delay_ns = due_ns - offset + (self.session.uncertainty_ns or 0) - monotonic_ns()
        self._wakes[name] = asyncio.get_running_loop().call_later(
            max(0, delay_ns) / 1_000_000_000, self._start_wake, name
        )

    def _start_wake(self, name: str) -> None:
        job = asyncio.create_task(self._wake(name))
        self._jobs.add(job)
        job.add_done_callback(self._background_done)

    def _background_done(self, job: asyncio.Task[None]) -> None:
        self._jobs.discard(job)
        if not job.cancelled() and (error := job.exception()) is not None:
            self._fail(f"BACKGROUND_FAILED: {type(error).__name__}: {error}")

    async def _wake(self, name: str) -> None:
        try:
            await self.synchronize()
            await self._step(name, Tick(), self.session.target_ns)
        except SessionError as error:
            self._fail(f"WAKE_FAILED: {error}")

    async def action(self, name: str, action: str, *, steps: int | None = None, direction: str | None = None) -> None:
        binding = self.bindings.get(name)
        if binding is None:
            raise ValueError(f"Unknown device: {name}")
        event: ModelInput
        if action != "rotate" and (steps is not None or direction is not None):
            raise ValueError("action: steps and direction require rotate")
        if isinstance(binding.device.model, (Button, RotaryEncoder)) and action in ("press", "release"):
            event = Press() if action == "press" else Release()
        elif isinstance(binding.device.model, Pir) and action == "motion":
            event = Motion()
        elif isinstance(binding.device.model, RotaryEncoder) and action == "rotate":
            from typing import Literal, cast

            if steps is None:
                raise ValueError("rotate.steps: required field")
            event = Rotate(steps, cast(Literal["cw", "ccw"], direction))
        else:
            raise ValueError(f"Unsupported action {action!r} for {name}")
        await self.wait_ready()
        await self.synchronize()
        await self._step(name, event, self.session.target_ns)

    async def configure(self, name: str, field: str, value: Reading) -> None:
        binding = self.bindings.get(name)
        if binding is None:
            raise ValueError(f"Unknown device: {name}")
        model = binding.device.model
        allowed = (
            set(model.config_types())
            if isinstance(model, CustomI2c)
            else {"temperature_c", "humidity_pct"}
            if isinstance(model, Sht3x)
            else {"illuminance_lux"}
            if isinstance(model, Bh1750)
            else {"ain0", "ain1", "ain2", "ain3"}
            if isinstance(model, Pcf8591)
            else {"distance_mm"}
            if isinstance(model, Hcsr04)
            else set()
        )
        if field not in allowed:
            raise ValueError(f"Unsupported sensor field {field!r} for {name}")
        if isinstance(model, CustomI2c):
            value = custom_value(value, model.config_types()[field])
        elif not isinstance(model, (Hcsr04, Pcf8591)):
            value = sensor_value(value)
        # Validate through the core model before waiting; the result is discarded
        # because the merge happens inside the FIFO, on the configuration current then.
        replace(model, **{field: value})
        await self.wait_ready()
        if isinstance(model, Hcsr04) and not self.session.capabilities & CAP_PHYS:
            raise ValueError("PHYS_NOT_NEGOTIATED: target does not support physical state")
        await self.synchronize()
        t_ns = self.session.target_ns
        await self._step(name, Tick(), t_ns, (field, value))
        self.log(f"t_ns={t_ns} CONFIG {name} {field}={value}")

    async def fault(
        self, name: str, scope: str, kind: str, seed: int | None, parameters: dict[str, object] | None = None
    ) -> None:
        binding = self.bindings.get(name)
        if binding is None:
            raise ValueError(f"Unknown device: {name}")
        change = validate_fault(binding.device, scope, kind, seed, parameters or {})
        await self.wait_ready()
        if change.payload is not None:
            if not self.session.capabilities & CAP_FAULT:
                raise ValueError("FAULT_NOT_NEGOTIATED: target does not support hardware faults")
            await self._step(name, Tick(), 0, fault=change)
        else:
            await self.synchronize()
            await self._step(name, Tick(), self.session.target_ns, fault=change)

    def _record_fault(self, change: FaultChange, lower_ns: int, upper_ns: int) -> None:
        payload = change.payload
        record = FaultRecord(
            change.device,
            change.scope,
            change.kind,
            change.seed,
            change.parameters,
            lower_ns,
            lower_ns,
            upper_ns,
            payload.resource if payload is not None else None,
            payload.address if payload is not None else None,
        )
        key = (
            (change.scope, str(payload.resource), str(payload.address))
            if payload is not None
            else (change.scope, change.device, str(change.parameters.get("field", "device")))
        )
        if change.kind == "clear":
            self._active_faults.pop(key, None)
        else:
            self._active_faults[key] = record
        parameters = json.dumps(record.parameters, separators=(",", ":"))
        self.log(
            f"t_ns={lower_ns} FAULT device={record.device} scope={record.scope} kind={record.kind} "
            f"resource={_log_field(record.resource)} address={_log_field(record.address)} "
            f"parameters={parameters} seed={record.seed} "
            f"lower_ns={lower_ns} upper_ns={upper_ns}"
        )
        self._emit(RuntimeEvent("fault", device=change.device, fault=record))
        self.changed.set()

    def _target_completed(self, request: Frame, name: str) -> None:
        seq = request.seq
        self.session = self.session.target_completed_i2c(seq)
        self._requests.pop(seq, None)
        self.log(f"t_ns={self.session.target_ns} I2C_TARGET_FAULT device={name} seq={seq} status=NAK")
        self._emit(RuntimeEvent("i2c_target_fault", frame=request, device=name))
        self.changed.set()

    async def _target_fault(self, change: FaultChange) -> None:
        payload = change.payload
        assert payload is not None
        lower = await self.synchronize()
        key = (payload.scope, payload.resource, payload.address)
        if change.kind == "clear":
            self.target_faults.pop(key, None)
        else:
            self.target_faults[key] = change
        # _send writes before yielding. Mark in-flight disconnects before RX can
        # deliver an already queued request whose native RPC is now completed.
        if payload.scope == 2 and change.kind == "disconnect":
            for request in tuple(self._requests.values()):
                if isinstance(request.payload, I2cRequest) and (request.payload.bus, request.payload.address) == (
                    payload.resource,
                    payload.address,
                ):
                    self._target_completed(request, change.device)
        frame = await self._send(payload, t_ns=lower.t_ns)
        self.log(f"t_ns={frame.t_ns} TX FAULT seq={frame.seq} {payload}")
        upper = await self.synchronize()
        self._record_fault(change, lower.t_ns, upper.t_ns)

    def timeline(self) -> Timeline:
        end = self._end_ns if self._complete else self.session.watermark_ns
        start = self.session.start_ns
        if start is not None and end is not None and end < start:
            end = None
        frames = tuple(frame for frame in self.frames if end is None or frame.t_ns <= end)
        return Timeline(frames, start, end, self._complete and not self.model_errors, self.issue or self.model_issue)

    @property
    def model_issue(self) -> str | None:
        return "; ".join(self.model_errors.values()) or None

    async def finish(self) -> Timeline:
        """End a scenario at a target barrier, excluding the unfinished timestamp batch."""
        if self._complete:
            return self.timeline()
        if self.issue is None:
            try:
                await self.synchronize()
                self._end_ns = self.session.watermark_ns
                self._complete = True
            except SessionError:
                # synchronize() retained and logged the infrastructure issue.
                assert self.issue is not None
        return self.timeline()

    async def close(self) -> None:
        if not self.closed.is_set():
            self._stopping = True
            if not self._complete and self.issue is None:
                self._fail("OBSERVATION_STOPPED: scenario was not completed")
            self._begin_close()
            await self.closed.wait()


class LinkServer:
    """Accept one active target; each later connection starts a fresh run."""

    def __init__(
        self,
        devices: tuple[Device, ...],
        *,
        host: str = "127.0.0.1",
        port: int = DEFAULT_PORT,
        log: Callable[[str], None] = print,
        timeout: float = 3,
        observe: Callable[[Connection, RuntimeEvent], None] | None = None,
    ) -> None:
        self.devices, self.host, self.port = devices, host, port
        self.log, self.timeout = log, timeout
        self.observe = observe
        self._server: asyncio.Server | None = None
        self._accepted: asyncio.Queue[Connection] = asyncio.Queue()
        self._active: Connection | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._closing = False

    async def __aenter__(self) -> LinkServer:
        self._server = await asyncio.start_server(self._accept, self.host, self.port)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.create_task(self._serve(reader, writer))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._closing or (self._active is not None and not self._active.closed.is_set()):
            if not self._closing:
                self.log("TARGET_BUSY: one target is already connected")
            await _close_writer(
                writer,
                min(self.timeout, MAX_CLOSE_TIMEOUT),
                lambda issue: self.log(f"ERROR {issue} verdict=INCONCLUSIVE"),
            )
            return
        connection = Connection(reader, writer, self.devices, self.log, self.timeout, self.observe)
        connection.reconnected = self._active is not None
        connection.cleared_faults = self._active.active_faults if self._active is not None else ()
        self._active = connection
        self._accepted.put_nowait(connection)
        connection._emit(RuntimeEvent("connected"))
        try:
            await connection.run()
        except Exception as error:
            connection._fail(f"RUNTIME_FAILED: {type(error).__name__}: {error}")

    async def next_connection(self) -> Connection:
        return await self._accepted.get()

    async def __aexit__(self, *_: object) -> None:
        assert self._server is not None
        self._closing = True
        self._server.close()
        if self._active is not None:
            await self._active.close()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        # Every accepted transport has finished its bounded flush before the
        # server waits for local connection_lost callbacks and listener cleanup.
        try:
            async with asyncio.timeout(min(self.timeout, MAX_CLOSE_TIMEOUT)):
                await self._server.wait_closed()
        except TimeoutError as error:
            self._server.abort_clients()
            issue = "LINK_CLOSE_TIMEOUT: server transports=aborted"
            self.log(f"ERROR {issue} verdict=INCONCLUSIVE")
            raise SessionError(issue) from error
