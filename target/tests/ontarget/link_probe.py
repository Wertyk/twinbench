"""Test-only TCP peer. Run with uv run python target/tests/ontarget/link_probe.py --help."""

import argparse
import json
import selectors
import signal
import socket
import struct
from dataclasses import asdict
from pathlib import Path

from twinbench_core.link import (
    GPIO_COUNT,
    HEADER_SIZE,
    MAX_PAYLOAD,
    PWM_RANGE,
    CodecError,
    Fault,
    Frame,
    GpioIn,
    Hello,
    I2cRequest,
    I2cResponse,
    Phys,
    TimeSync,
    decode,
    encode,
)


class Probe:
    def __init__(self, port: int, output: Path, commands: Path):
        self.port = port
        self.output = output.open("w", buffering=1)
        self.commands = commands.open("a+")
        self.commands.seek(0)
        self.selector = selectors.DefaultSelector()
        self.listener: socket.socket | None = None
        self.peer: socket.socket | None = None
        self.rx = bytearray()
        self.tx = bytearray()
        self.partial_size = 0
        self.session = 0
        self.host_seq = 0
        self.target_seq: int | None = None
        self.running = True
        self.i2c_mode = "silent"

    def log(self, event: str, **fields):
        line = json.dumps({"event": event, "session": self.session, **fields})
        self.output.write(line + "\n")
        print(line, flush=True)

    def listen(self):
        if self.listener is None:
            self.listener = socket.socket()
            self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.listener.bind(("127.0.0.1", self.port))
            self.listener.listen(1)
            self.listener.setblocking(False)
            self.selector.register(self.listener, selectors.EVENT_READ)
            self.log("listening", port=self.port)

    def disconnect(self):
        if self.peer is not None:
            self.selector.unregister(self.peer)
            self.peer.close()
            self.peer = None
            self.log("disconnected", verdict="INCONCLUSIVE")
        self.rx.clear()
        self.tx.clear()
        self.partial_size = 0
        self.target_seq = None

    def pause(self):
        self.disconnect()
        if self.listener is not None:
            self.selector.unregister(self.listener)
            self.listener.close()
            self.listener = None
        self.log("paused")

    def send(self, payload, t_ns=0, seq=None):
        frame = Frame(self.host_seq if seq is None else seq, t_ns, payload)
        self.tx.extend(encode(frame))
        self.host_seq = (frame.seq + 1) & 0xFFFFFFFF
        fields = asdict(payload)
        if "data" in fields:
            fields["data"] = fields["data"].hex()
        self.log("frame", direction="tx", type=frame.type.name, seq=frame.seq, t_ns=frame.t_ns, fields=fields)

    def command(self, row: dict):
        action = row.get("action")
        if action == "i2c_mode":
            mode = row["mode"]
            if mode not in {"ok", "nak", "silent"}:
                raise ValueError("I2C mode must be ok, nak or silent")
            self.i2c_mode = mode
            self.log("i2c_mode", mode=mode)
            return
        if action == "pause":
            self.pause()
            return
        if action == "resume":
            self.listen()
            return
        if action == "disconnect":
            self.disconnect()
            return
        if self.peer is None:
            self.log("command_error", code="NO_CONNECTION", detail="Connect a target before sending frames.")
            return
        if action == "partial_frame":
            data = bytes.fromhex(row["data"])
            self.tx.extend(data)
            self.partial_size = len(data)
            return
        name = row.pop("type")
        t_ns = row.pop("t_ns", 0)
        seq = row.pop("seq", None)
        payload_types = {
            "GPIO_IN": GpioIn,
            "TIME_SYNC": TimeSync,
            "PHYS": Phys,
            "FAULT": Fault,
            "I2C_XFER_RESP": I2cResponse,
            "HELLO": Hello,
        }
        if name == "I2C_XFER_RESP":
            row["data"] = bytes.fromhex(row["data"])
        self.send(payload_types[name](**row), t_ns, seq)

    def read_commands(self):
        while True:
            position = self.commands.tell()
            line = self.commands.readline()
            if not line.endswith("\n"):
                self.commands.seek(position)
                return
            if line.strip():
                self.command(json.loads(line))

    def receive(self):
        assert self.peer is not None
        data = self.peer.recv(65536)
        if not data:
            self.disconnect()
            return
        self.rx.extend(data)
        while len(self.rx) >= HEADER_SIZE:
            payload_size = struct.unpack_from("<H", self.rx, 16)[0]
            if payload_size > MAX_PAYLOAD:
                self.log("protocol_error", detail="Target sent an oversized frame", verdict="FAIL")
                self.disconnect()
                return
            size = HEADER_SIZE + payload_size
            if len(self.rx) < size:
                return
            try:
                frame = decode(bytes(self.rx[:size]))
            except CodecError as error:
                self.log("protocol_error", detail=str(error), verdict="FAIL")
                self.disconnect()
                return
            del self.rx[:size]
            sync_reply = isinstance(frame.payload, TimeSync) and frame.payload.mode == 1
            if self.target_seq is None:
                if not isinstance(frame.payload, Hello) or frame.payload.role != 1:
                    self.log("protocol_error", detail="Target session must start with HELLO", verdict="FAIL")
                    self.disconnect()
                    return
            elif not sync_reply and frame.seq != (self.target_seq + 1) & 0xFFFFFFFF:
                self.log(
                    "seq_gap", expected=(self.target_seq + 1) & 0xFFFFFFFF, actual=frame.seq, verdict="INCONCLUSIVE"
                )
            if not sync_reply:
                self.target_seq = frame.seq
            fields = asdict(frame.payload)
            if "data" in fields:
                fields["data"] = fields["data"].hex()
            self.log("frame", direction="rx", type=frame.type.name, seq=frame.seq, t_ns=frame.t_ns, fields=fields)
            if isinstance(frame.payload, I2cRequest) and self.i2c_mode != "silent":
                request = frame.payload
                data = bytes((index ^ request.address) & 0xFF for index in range(request.read_len))
                self.send(I2cResponse(0, data) if self.i2c_mode == "ok" else I2cResponse(1, b""), seq=frame.seq)

    def stop(self, _signum, _frame):
        self.running = False

    def run(self):
        self.listen()
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)
        try:
            while self.running:
                self.read_commands()
                if self.peer is not None:
                    events = selectors.EVENT_READ | (selectors.EVENT_WRITE if self.tx else 0)
                    self.selector.modify(self.peer, events)
                for key, events in self.selector.select(0.05):
                    listener = self.listener
                    if listener is not None and key.fileobj is listener:
                        peer, _ = listener.accept()
                        if self.peer is not None:
                            peer.close()
                            continue
                        self.peer = peer
                        peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                        peer.setblocking(False)
                        self.selector.register(peer, selectors.EVENT_READ)
                        self.session += 1
                        self.host_seq = 0
                        self.log("connected")
                        self.send(Hello(2, GPIO_COUNT, PWM_RANGE, 31))
                    elif key.fileobj is self.peer:
                        try:
                            if events & selectors.EVENT_READ:
                                self.receive()
                            if events & selectors.EVENT_WRITE and self.peer is not None and self.tx:
                                count = self.peer.send(self.tx)
                                del self.tx[:count]
                                if not self.tx and self.partial_size:
                                    self.log("partial_frame", bytes=self.partial_size)
                                    self.partial_size = 0
                        except BlockingIOError:
                            continue
                        except (ConnectionResetError, BrokenPipeError) as error:
                            self.log("socket_error", detail=str(error), verdict="INCONCLUSIVE")
                            self.disconnect()
        finally:
            self.pause()
            self.selector.close()
            self.commands.close()
            self.output.close()


def main():
    parser = argparse.ArgumentParser(description="Test-only QNX link peer; records live target timestamps as JSONL.")
    parser.add_argument("--port", type=int, required=True, help="Listen on 127.0.0.1 at this port")
    parser.add_argument("--output", type=Path, required=True, help="JSONL frame and session log")
    parser.add_argument(
        "--commands",
        type=Path,
        required=True,
        help='Append JSONL commands: {"type":"GPIO_IN","pin":20,"level":0}; '
        'level=2 releases, optional t_ns/seq; {"action":"pause"} or resume/disconnect',
    )
    args = parser.parse_args()
    Probe(args.port, args.output, args.commands).run()


if __name__ == "__main__":
    main()
