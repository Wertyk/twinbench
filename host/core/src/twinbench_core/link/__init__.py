"""Pure version 1 link codec. Wire layouts and validation order: protocol/LINK.md."""

import struct
from dataclasses import dataclass
from enum import IntEnum

MAGIC = 0x4254
VERSION = 1
HEADER_SIZE = 18
MAX_PAYLOAD = 1024
GPIO_COUNT = 28
PWM_RANGE = 1024
I2C_MAX_DATA = 512
_HEADER = struct.Struct("<HBBIQH")


class Error(IntEnum):
    OK = 0
    ARGUMENT = 1
    SHORT = 2
    MAGIC = 3
    VERSION = 4
    TYPE = 5
    LENGTH = 6
    PAYLOAD = 7
    CAPACITY = 8


class CodecError(ValueError):
    """A stable, language-neutral protocol error code."""

    code: Error
    received_version: int | None

    def __init__(self, code: Error, *, received_version: int | None = None) -> None:
        self.code = code
        self.received_version = received_version
        detail = f" (peer version {received_version})" if received_version is not None else ""
        super().__init__(f"link: {code.name}{detail}")


class Type(IntEnum):
    HELLO = 1
    GPIO_OUT = 2
    GPIO_IN = 3
    PWM = 4
    I2C_XFER_REQ = 5
    I2C_XFER_RESP = 6
    PHYS = 7
    TIME_SYNC = 8
    FAULT = 9
    NOTICE = 10


@dataclass(slots=True, frozen=True)
class Hello:
    role: int
    gpio_count: int
    pwm_range: int
    capabilities: int


@dataclass(slots=True, frozen=True)
class GpioOut:
    pin: int
    level: int
    select: int
    pull: int


@dataclass(slots=True, frozen=True)
class GpioIn:
    pin: int
    level: int


@dataclass(slots=True, frozen=True)
class Pwm:
    pin: int
    range: int
    duty: int
    frequency_hz: int
    mode: int


@dataclass(slots=True, frozen=True)
class I2cRequest:
    bus: int
    address: int
    stop: int
    read_len: int
    data: bytes


@dataclass(slots=True, frozen=True)
class I2cResponse:
    status: int
    data: bytes


@dataclass(slots=True, frozen=True)
class Phys:
    pin: int
    kind: int
    value: int


@dataclass(slots=True, frozen=True)
class TimeSync:
    mode: int
    host_ns: int


@dataclass(slots=True, frozen=True)
class Fault:
    scope: int
    resource: int
    address: int
    kind: int


@dataclass(slots=True, frozen=True)
class Notice:
    kind: int
    pin: int
    level: int
    related_seq: int


type Payload = Hello | GpioOut | GpioIn | Pwm | I2cRequest | I2cResponse | Phys | TimeSync | Fault | Notice


@dataclass(slots=True, frozen=True)
class Frame:
    seq: int
    t_ns: int
    payload: Payload
    version: int = VERSION

    @property
    def type(self) -> Type:
        """Derive type from payload so inconsistent type/payload pairs cannot encode."""
        match self.payload:
            case Hello():
                return Type.HELLO
            case GpioOut():
                return Type.GPIO_OUT
            case GpioIn():
                return Type.GPIO_IN
            case Pwm():
                return Type.PWM
            case I2cRequest():
                return Type.I2C_XFER_REQ
            case I2cResponse():
                return Type.I2C_XFER_RESP
            case Phys():
                return Type.PHYS
            case TimeSync():
                return Type.TIME_SYNC
            case Fault():
                return Type.FAULT
            case Notice():
                return Type.NOTICE


def _require(condition: bool, code: Error = Error.PAYLOAD) -> None:
    if not condition:
        raise CodecError(code)


def _uint(value: int, bits: int) -> bool:
    return type(value) is int and 0 <= value < (1 << bits)


def _encode_payload(payload: Payload) -> bytes:
    match payload:
        case Hello(role, gpio_count, pwm_range, capabilities):
            _require(role in (1, 2) and gpio_count == GPIO_COUNT and pwm_range == PWM_RANGE)
            _require(_uint(capabilities, 32) and capabilities & ~31 == 0)
            return struct.pack("<BBHI", role, gpio_count, pwm_range, capabilities)
        case GpioOut(pin, level, select, pull):
            _require(0 <= pin < GPIO_COUNT and level in (0, 1) and 0 <= select <= 7 and 0 <= pull <= 2)
            return struct.pack("<BBBB", pin, level, select, pull)
        case GpioIn(pin, level):
            _require(0 <= pin < GPIO_COUNT and level in (0, 1, 2))
            return struct.pack("<BB", pin, level)
        case Pwm(pin, range_, duty, frequency_hz, mode):
            _require(0 <= pin < GPIO_COUNT and range_ == PWM_RANGE and 0 <= duty <= range_)
            _require(_uint(frequency_hz, 32) and frequency_hz > 0 and mode in (1, 2))
            return struct.pack("<BHHIB", pin, range_, duty, frequency_hz, mode)
        case I2cRequest(bus, address, stop, read_len, data):
            _require(_uint(bus, 8) and 0 <= address <= 127 and stop in (0, 1))
            _require(0 <= read_len <= I2C_MAX_DATA and len(data) <= I2C_MAX_DATA)
            _require(read_len > 0 or len(data) > 0)
            return struct.pack("<BBBHH", bus, address, stop, len(data), read_len) + data
        case I2cResponse(status, data):
            _require(status in (0, 1, 2) and len(data) <= I2C_MAX_DATA and (status == 0 or not data))
            return struct.pack("<BH", status, len(data)) + data
        case Phys(pin, kind, value):
            _require(0 <= pin < GPIO_COUNT and kind == 1 and _uint(value, 32))
            return struct.pack("<BBI", pin, kind, value)
        case TimeSync(mode, host_ns):
            _require(mode in (0, 1) and _uint(host_ns, 64))
            return struct.pack("<BQ", mode, host_ns)
        case Fault(scope, resource, address, kind):
            if scope == 1:
                _require(0 <= resource < GPIO_COUNT and address == 0 and 0 <= kind <= 3)
            else:
                _require(scope == 2 and _uint(resource, 8) and 0 <= address <= 127 and kind in (0, 3, 4))
            return struct.pack("<BBBB", scope, resource, address, kind)
        case Notice(kind, pin, level, related_seq):
            _require(_uint(related_seq, 32))
            if kind == 1:
                _require(0 <= pin < GPIO_COUNT and level in (0, 1))
            else:
                _require(kind == 2 and pin == 255 and level == 0)
            return struct.pack("<BBBI", kind, pin, level, related_seq)


def encode(frame: Frame) -> bytes:
    """Encode one validated frame; out-of-range integers raise CodecError(PAYLOAD)."""
    _require(frame.version == VERSION, Error.VERSION)
    _require(_uint(frame.seq, 32) and _uint(frame.t_ns, 64))
    payload = _encode_payload(frame.payload)
    return _HEADER.pack(MAGIC, frame.version, frame.type, frame.seq, frame.t_ns, len(payload)) + payload


def _decode_payload(type_: Type, payload: bytes) -> Payload:
    size = len(payload)
    match type_:
        case Type.HELLO:
            _require(size == 8, Error.LENGTH)
            return Hello(
                payload[0], payload[1], int.from_bytes(payload[2:4], "little"), int.from_bytes(payload[4:8], "little")
            )
        case Type.GPIO_OUT:
            _require(size == 4, Error.LENGTH)
            return GpioOut(payload[0], payload[1], payload[2], payload[3])
        case Type.GPIO_IN:
            _require(size == 2, Error.LENGTH)
            return GpioIn(payload[0], payload[1])
        case Type.PWM:
            _require(size == 10, Error.LENGTH)
            return Pwm(
                payload[0],
                int.from_bytes(payload[1:3], "little"),
                int.from_bytes(payload[3:5], "little"),
                int.from_bytes(payload[5:9], "little"),
                payload[9],
            )
        case Type.I2C_XFER_REQ:
            _require(size >= 7, Error.LENGTH)
            write_len = int.from_bytes(payload[3:5], "little")
            read_len = int.from_bytes(payload[5:7], "little")
            _require(write_len <= I2C_MAX_DATA and read_len <= I2C_MAX_DATA)
            _require(size == 7 + write_len, Error.LENGTH)
            return I2cRequest(payload[0], payload[1], payload[2], read_len, payload[7:])
        case Type.I2C_XFER_RESP:
            _require(size >= 3, Error.LENGTH)
            read_len = int.from_bytes(payload[1:3], "little")
            _require(read_len <= I2C_MAX_DATA)
            _require(size == 3 + read_len, Error.LENGTH)
            return I2cResponse(payload[0], payload[3:])
        case Type.PHYS:
            _require(size == 6, Error.LENGTH)
            return Phys(payload[0], payload[1], int.from_bytes(payload[2:6], "little"))
        case Type.TIME_SYNC:
            _require(size == 9, Error.LENGTH)
            return TimeSync(payload[0], int.from_bytes(payload[1:9], "little"))
        case Type.FAULT:
            _require(size == 4, Error.LENGTH)
            return Fault(payload[0], payload[1], payload[2], payload[3])
        case Type.NOTICE:
            _require(size == 7, Error.LENGTH)
            return Notice(payload[0], payload[1], payload[2], int.from_bytes(payload[3:7], "little"))


def decode(data: bytes) -> Frame:
    """Decode exactly one frame, rejecting truncation, trailing bytes and invalid fields."""
    _require(len(data) >= HEADER_SIZE, Error.SHORT)
    magic, version, type_, seq, t_ns, length = _HEADER.unpack_from(data)
    _require(magic == MAGIC, Error.MAGIC)
    if version != VERSION:
        raise CodecError(Error.VERSION, received_version=version)
    _require(1 <= type_ <= 10, Error.TYPE)
    _require(length <= MAX_PAYLOAD, Error.LENGTH)
    _require(len(data) >= HEADER_SIZE + length, Error.SHORT)
    _require(len(data) == HEADER_SIZE + length, Error.LENGTH)
    payload = _decode_payload(Type(type_), data[HEADER_SIZE:])
    _encode_payload(payload)  # The same field constraints apply in both directions.
    return Frame(seq, t_ns, payload, version)
