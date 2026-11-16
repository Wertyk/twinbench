"""HTTP/WebSocket adapters over the shared live-bench runtime."""

import asyncio
import json
import math
import signal
import socket
from collections.abc import Callable
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field, fields, is_dataclass
from types import FrameType
from typing import Literal

import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.websockets import WebSocketState
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, TypeAdapter, ValidationError

from twinbench.bench import Device
from twinbench.runtime import DEFAULT_PORT, MAX_CLOSE_TIMEOUT, Connection, LinkServer, RuntimeEvent
from twinbench.signals import ShutdownSignals
from twinbench.web import mount_page
from twinbench_core.models import CustomI2c

DEFAULT_HTTP_PORT = 8000
CLIENT_QUEUE_SIZE = 256


def _record(value: object) -> dict[str, object]:
    # Avoid asdict's deepcopy of opaque values before the wire fallback can run.
    if not is_dataclass(value) or isinstance(value, type):
        return {"unavailable": type(value).__name__}
    return {entry.name: getattr(value, entry.name) for entry in fields(value)}


def _wire(value: object, key: str = "", *, seen: frozenset[int] = frozenset(), depth: int = 0) -> object:
    # JavaScript numbers cannot represent every target nanosecond timestamp.
    if value is None or type(value) in (str, bool):
        return value
    if isinstance(value, int):
        if value.bit_length() > 4096:
            return "[unavailable: oversized integer]"
        return str(value) if key.endswith("_ns") or key == "seed" else value
    if isinstance(value, float):
        return value if math.isfinite(value) else "[unavailable: non-finite float]"
    if isinstance(value, bytes):
        return value.hex()
    if id(value) in seen or depth >= 32:
        return "[unavailable: recursive or deeply nested value]"
    seen = seen | {id(value)}
    if is_dataclass(value) and not isinstance(value, type):
        value = _record(value)
    if isinstance(value, dict):
        if any(type(name) is not str for name in value):
            return "[unavailable: non-string mapping key]"
        return {name: _wire(item, name, seen=seen, depth=depth + 1) for name, item in value.items()}
    if isinstance(value, (list, tuple, frozenset)):
        return [_wire(item, key, seen=seen, depth=depth + 1) for item in value]
    return f"[unavailable: {type(value).__name__}]"


def _encode(message: dict[str, object]) -> str:
    return json.dumps(_wire(message), separators=(",", ":"), allow_nan=False)


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    type: Literal["action"]
    id: str = Field(min_length=1, max_length=64)
    session_id: int = Field(ge=1)
    device: str = Field(min_length=1, max_length=64)
    action: Literal["press", "release", "motion"]


class SetAction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    type: Literal["action"]
    id: str = Field(min_length=1, max_length=64)
    session_id: int = Field(ge=1)
    device: str = Field(min_length=1, max_length=64)
    action: Literal["set"]
    field: Literal["temperature_c", "humidity_pct", "illuminance_lux"]
    value: FiniteFloat


class CustomSetAction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    type: Literal["action"]
    id: str = Field(min_length=1, max_length=64)
    session_id: int = Field(ge=1)
    device: str = Field(min_length=1, max_length=64)
    action: Literal["set"]
    field: str = Field(min_length=1)
    value: int | FiniteFloat | bool | str


class FaultAction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    type: Literal["action"]
    id: str = Field(min_length=1, max_length=64)
    session_id: int = Field(ge=1)
    device: str = Field(min_length=1, max_length=64)
    action: Literal["fault"]
    scope: Literal["model", "gpio", "i2c"]
    kind: str
    seed: int = Field(ge=0, lt=2**64)
    parameters: dict[str, object] = Field(default_factory=dict)


class DistanceAction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    type: Literal["action"]
    id: str = Field(min_length=1, max_length=64)
    session_id: int = Field(ge=1)
    device: str = Field(min_length=1, max_length=64)
    action: Literal["set"]
    field: Literal["distance_mm", "ain0", "ain1", "ain2", "ain3"]
    value: int


class RotateAction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    type: Literal["action"]
    id: str = Field(min_length=1, max_length=64)
    session_id: int = Field(ge=1)
    device: str = Field(min_length=1, max_length=64)
    action: Literal["rotate"]
    steps: int = Field(ge=1, le=16)
    direction: Literal["cw", "ccw"]


CLIENT_ACTION = TypeAdapter(Action | SetAction | DistanceAction | FaultAction | RotateAction)


@dataclass(eq=False, slots=True)
class Client:
    queue: asyncio.Queue[str]
    lagged: asyncio.Event = field(default_factory=asyncio.Event)

    def offer(self, message: str) -> None:
        if self.lagged.is_set():
            return
        try:
            self.queue.put_nowait(message)
        except asyncio.QueueFull:
            self.lagged.set()


class Board:
    """Fan out immutable messages without awaiting any browser on the link path."""

    def __init__(
        self,
        devices: tuple[Device, ...],
        *,
        timeout: float = 3,
        queue_size: int = CLIENT_QUEUE_SIZE,
        log: Callable[[str], None] = print,
    ) -> None:
        if queue_size < 1:
            raise ValueError("Client queue size must be positive")
        self.devices, self.timeout, self.queue_size, self.log = devices, timeout, queue_size, log
        self.connection: Connection | None = None
        self.session_id = 0
        self.status = "waiting"
        self.last_session: dict[str, object] | None = None
        self.cursor = 0
        self.clients: set[Client] = set()
        self.link: LinkServer | None = None

    def session(self) -> dict[str, object]:
        connection = self.connection
        return {
            "id": self.session_id or None,
            "status": self.status,
            "ready": self.status == "ready",
            "t_ns": connection.session.target_ns if connection else None,
            "start_ns": connection.session.start_ns if connection else None,
            "issue": (connection.issue or connection.model_issue) if connection else None,
            "complete": False,
            "verdict": "INCONCLUSIVE"
            if self.status in ("failed", "disconnected") or (connection and connection.model_errors)
            else None,
        }

    def snapshot(self) -> dict[str, object]:
        devices = []
        for device in self.devices:
            binding = self.connection.bindings[device.name] if self.connection else None
            display = self.connection.displays.get(device.name) if self.connection else None
            model_name = type(device.model).__name__
            kind = {"SevenSegment": "seven_segment", "RgbLed": "rgb_led", "RotaryEncoder": "rotary_encoder"}.get(
                model_name, model_name.lower()
            )
            if isinstance(device.model, CustomI2c):
                kind = "custom"
            devices.append(
                {
                    "name": device.name,
                    "kind": kind,
                    "config": _record(binding.device.model if binding else device.model),
                    "state": (
                        {"t_ns": binding.state.t_ns, "user": "[not exposed: custom model state]"}
                        if isinstance(device.model, CustomI2c)
                        else _record(binding.state)
                    )
                    if binding
                    else None,
                    "display": _record(display) if display else None,
                }
            )
        snapshot: dict[str, object] = {
            "type": "snapshot",
            "version": 1,
            "cursor": self.cursor,
            "devices": devices,
            "session": self.session(),
            "last_session": self.last_session,
            "live": True,
        }
        if self.connection is not None and self.connection.active_faults:
            snapshot["faults"] = [_record(record) for record in self.connection.active_faults]
        return snapshot

    def subscribe(self) -> Client:
        client = Client(asyncio.Queue(self.queue_size))
        # No await between the snapshot and subscription: no event can slip through.
        client.offer(_encode(self.snapshot()))
        self.clients.add(client)
        return client

    def publish(self, message: dict[str, object]) -> None:
        self.cursor += 1
        encoded = _encode({**message, "cursor": self.cursor, "session_id": self.session_id})
        for client in tuple(self.clients):
            client.offer(encoded)
            if client.lagged.is_set():
                self.clients.discard(client)

    def observe(self, connection: Connection, event: RuntimeEvent) -> None:
        if event.kind == "connected":
            self.connection = connection
            self.session_id += 1
            self.status = "connecting"
            self.publish({"type": "session", "session": self.session()})
        elif event.kind == "frame":
            assert event.frame is not None
            frame = event.frame
            self.publish(
                {
                    "type": "frame",
                    "frame_type": frame.type.name,
                    "seq": frame.seq,
                    "t_ns": frame.t_ns,
                    "payload": _record(frame.payload),
                }
            )
        elif event.kind == "display":
            assert event.display is not None
            self.publish({"type": "display", "device": event.device, **_record(event.display)})
        elif event.kind == "i2c_reply":
            assert event.frame is not None
            frame = event.frame
            self.publish(
                {
                    "type": "i2c_reply",
                    "device": event.device,
                    "seq": frame.seq,
                    "t_ns": frame.t_ns,
                    "payload": _record(frame.payload),
                }
            )
        elif event.kind == "fault":
            assert event.fault is not None
            self.publish({"type": "fault", **_record(event.fault)})
        elif event.kind == "fault_reset":
            self.publish(
                {
                    "type": "fault_reset",
                    "t_ns": connection.session.target_ns,
                    "target": "cleared",
                    "model": "cleared",
                    "seed": "reset",
                    "faults": [_record(record) for record in event.cleared_faults],
                }
            )
        elif event.kind == "i2c_target_fault":
            assert event.frame is not None
            self.publish(
                {
                    "type": "i2c_target_fault",
                    "device": event.device,
                    "seq": event.frame.seq,
                    "t_ns": event.frame.t_ns,
                    "status": "NAK",
                    "scope": "target",
                }
            )
        elif event.kind == "ready":
            self.status = "ready"
            self.publish(self.snapshot())
        elif event.kind == "issue":
            self.status = "failed"
            self.publish({"type": "session", "session": self.session()})
        elif event.kind == "model_error":
            self.publish({"type": "session", "session": self.session()})
        elif event.kind == "closed":
            self.status = "disconnected"
            self.last_session = self.session()
            self.publish({"type": "session", "session": self.last_session})

    async def action(
        self, action: Action | SetAction | CustomSetAction | DistanceAction | FaultAction | RotateAction
    ) -> dict[str, object]:
        connection = self.connection
        code, detail = "OK", "Model action completed; target application requires INPUT_APPLIED evidence."
        if action.session_id != self.session_id:
            code, detail = "STALE_SESSION", "Refresh the session before sending an action."
        elif connection is None or self.status != "ready" or connection.issue is not None:
            code, detail = "NO_TARGET", "Target is not connected or ready."
        else:
            try:
                async with asyncio.timeout(self.timeout * 3):
                    if isinstance(action, FaultAction):
                        await connection.fault(action.device, action.scope, action.kind, action.seed, action.parameters)
                        detail = "Fault updated; see the fault event for target time bounds."
                    elif isinstance(action, (SetAction, CustomSetAction, DistanceAction)):
                        await connection.configure(action.device, action.field, action.value)
                        detail = "Sensor setting updated; applies to the next measurement."
                    elif isinstance(action, RotateAction):
                        await connection.action(action.device, "rotate", steps=action.steps, direction=action.direction)
                    else:
                        await connection.action(action.device, action.action)
            except TimeoutError:
                code, detail = "ACTION_TIMEOUT", "Model action exceeded its deadline; observation is inconclusive."
            except ValueError as error:
                code, detail = "ACTION_FAILED", str(error)
        return {
            "type": "action_result",
            "id": action.id,
            "session_id": action.session_id,
            "code": code,
            "detail": detail,
        }

    @asynccontextmanager
    async def running(self, host: str, port: int):
        async with LinkServer(
            self.devices,
            host=host,
            port=port,
            timeout=self.timeout,
            log=self.log,
            observe=self.observe,
        ) as link:
            self.link = link

            async def drain_connections() -> None:
                while True:
                    await link.next_connection()

            consumer = asyncio.create_task(drain_connections())
            try:
                yield
            finally:
                consumer.cancel()
                await asyncio.gather(consumer, return_exceptions=True)


def _origin_allowed(websocket: WebSocket, http_host: str | None) -> bool:
    origins = websocket.headers.getlist("origin") if websocket.scope.get("headers") else []
    if not origins:
        return True
    server = websocket.scope.get("server")
    if len(origins) != 1 or server is None:
        return False
    # Use the actual local endpoint, including port 0's assigned port, never Host.
    address, port = server
    hosts = {address}
    if address in ("127.0.0.1", "::1"):
        hosts.add("localhost")
    if http_host is not None:
        hosts.add(http_host.lower())
    scheme = "https" if websocket.scope["scheme"] == "wss" else "http"
    authorities = {f"[{host}]" if ":" in host else host for host in hosts}
    allowed = {f"{scheme}://{authority}:{port}" for authority in authorities}
    if port == (443 if scheme == "https" else 80):
        allowed.update(f"{scheme}://{authority}" for authority in authorities)
    return origins[0] in allowed


async def _websocket(board: Board, websocket: WebSocket, *, http_host: str | None = None) -> None:
    async with asyncio.timeout(board.timeout):
        if not _origin_allowed(websocket, http_host):
            await websocket.close(code=1008, reason="Origin is not allowed.")
            return
        await websocket.accept()
    client = board.subscribe()

    async def send() -> None:
        while True:
            message = await client.queue.get()
            async with asyncio.timeout(board.timeout):
                await websocket.send_text(message)

    async def receive() -> None:
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                raise WebSocketDisconnect(message["code"])
            raw = message.get("text")
            try:
                if not isinstance(raw, str) or len(raw) > 4096:
                    raise ValueError("Expected a JSON text action of at most 4096 characters")
                payload = json.loads(raw)
                if (
                    isinstance(payload, dict)
                    and payload.get("action") == "set"
                    and any(
                        device.name == payload.get("device") and isinstance(device.model, CustomI2c)
                        for device in board.devices
                    )
                ):
                    action = CustomSetAction.model_validate_json(raw)
                else:
                    action = CLIENT_ACTION.validate_json(raw)
            except ValidationError, ValueError:
                client.offer(_encode({"type": "error", "code": "BAD_ACTION", "detail": "Invalid action message."}))
                continue
            # Finish an accepted action even if this browser disconnects mid-send.
            job = asyncio.create_task(board.action(action))
            try:
                result = await asyncio.shield(job)
            finally:
                if not job.done():
                    await job
            client.offer(_encode(result))

    tasks = [asyncio.create_task(send()), asyncio.create_task(receive()), asyncio.create_task(client.lagged.wait())]
    close_code, reason = 1000, ""
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
        if client.lagged.is_set():
            close_code, reason = 1013, "CLIENT_LAGGED: reconnect for a fresh snapshot"
    except TimeoutError:
        close_code, reason = 1013, "CLIENT_SEND_TIMEOUT: reconnect for a fresh snapshot"
    except WebSocketDisconnect, OSError:
        return
    finally:
        board.clients.discard(client)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if (
            websocket.application_state == WebSocketState.CONNECTED
            and websocket.client_state == WebSocketState.CONNECTED
        ):
            try:
                async with asyncio.timeout(board.timeout):
                    await websocket.close(code=close_code, reason=reason)
            except WebSocketDisconnect, OSError, TimeoutError:
                if close_code != 1000:
                    board.log("CLIENT_CLOSE_FAILED: browser disconnected before close completed")


def create_app(
    board: Board,
    *,
    host: str = "127.0.0.1",
    port: int = DEFAULT_PORT,
    manage_link: bool = True,
    http_host: str | None = None,
) -> FastAPI:
    """Create the live board API and local page routes."""

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if manage_link:
            async with board.running(host, port):
                yield
        else:
            yield

    app = FastAPI(title="TwinBench", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/api/snapshot")
    async def snapshot() -> object:
        return _wire(board.snapshot())

    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket) -> None:
        await _websocket(board, websocket, http_host=http_host)

    mount_page(app)
    return app


class BoardServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config, board: Board, signals: ShutdownSignals | None = None) -> None:
        super().__init__(config)
        self.board = board
        self.listening = asyncio.Event()
        self.signals = signals

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        # Repeated Ctrl-C must not skip cleanup or cancel ASGI lifespan tasks.
        self.should_exit = True

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets)
        if self.started:
            assert self.board.link is not None
            address, port = self.servers[0].sockets[0].getsockname()[:2]
            url_host = f"[{address}]" if ":" in address else address
            self.board.log(f"Link listening on {self.board.link.host}:{self.board.link.port}")
            self.board.log(f"HTTP listening on http://{url_host}:{port}; WebSocket ws://{url_host}:{port}/ws")
            self.listening.set()

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        try:
            await super().shutdown(sockets)
        finally:
            # Uvicorn's graceful timeout cancels ASGI tasks but can leave a
            # transport flushing a response to a client that stopped reading.
            if self.server_state.connections:
                self.board.log("ERROR HTTP_CLOSE_TIMEOUT: transport=aborted verdict=INCONCLUSIVE")
            for server in self.servers:
                server.abort_clients()
            tasks = tuple(self.server_state.tasks)
            for task in tasks:
                if not task.done() and not task.cancelling():
                    task.cancel()
            async with asyncio.timeout(min(self.board.timeout, MAX_CLOSE_TIMEOUT)):
                await asyncio.gather(*(server.wait_closed() for server in self.servers))
                await asyncio.gather(*tasks, return_exceptions=True)

    @contextmanager
    def capture_signals(self):
        if self.signals is not None:
            self.signals.bind(lambda: self.handle_exit(signal.SIGTERM, None))
            try:
                yield
            finally:
                self.signals.bind(None)
            return
        # The CLI owns signal exit status; do not re-raise SIGTERM after cleanup.
        previous = {sig: signal.signal(sig, self.handle_exit) for sig in (signal.SIGINT, signal.SIGTERM)}
        try:
            yield
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)


async def run_board(
    devices: tuple[Device, ...],
    host: str,
    port: int,
    http_port: int,
    timeout: float,
    log: Callable[[str], None],
    signals: ShutdownSignals,
) -> None:
    board = Board(devices, timeout=timeout, log=log)
    config = uvicorn.Config(
        create_app(board, manage_link=False, http_host=host),
        host=host,
        port=http_port,
        access_log=False,
        log_config=None,
        log_level="warning",
        ws="websockets-sansio",
        lifespan="off",
        timeout_graceful_shutdown=math.ceil(timeout * 4),
        ws_max_size=4096,
        ws_max_queue=16,
    )
    # Bind once, including port 0; keep the same socket through HTTP startup.
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.create_server((host, http_port), family=family) as listener:
        listener.setblocking(False)
        # Bind the link before ASGI startup so bind errors reach the CLI handler.
        async with board.running(host, port):
            await BoardServer(config, board, signals).serve(sockets=[listener])
    board.log("SERVER_STOPPED verdict=INCONCLUSIVE reason=live_observation_stopped")
