"""Shared wire oracles and generated legal frames; no target or wall clock needed."""

from dataclasses import dataclass
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from twinbench_core.link import (
    HEADER_SIZE,
    I2C_MAX_DATA,
    CodecError,
    Error,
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
    Type,
    decode,
    encode,
)

VECTORS = Path(__file__).resolve().parents[3] / "protocol" / "vectors" / "link-v1.txt"


@dataclass(slots=True, frozen=True)
class Vector:
    name: str
    error: Error
    frame: Frame | None
    wire: bytes


def _unhex(text: str) -> bytes:
    return b"" if text == "-" else bytes.fromhex(text)


def _read_vectors() -> list[Vector]:
    vectors: list[Vector] = []
    for line in VECTORS.read_text(encoding="ascii").splitlines():
        if not line or line.startswith("#"):
            continue
        name, err, type_, seq, t_ns, a, b, c, d, e, data_hex, wire_hex = line.split()
        error = Error(int(err))
        frame = None
        if error == Error.OK:
            values = tuple(map(int, (a, b, c, d, e)))
            a_, b_, c_, d_, _ = values
            data = _unhex(data_hex)
            payload: Payload
            match Type(int(type_)):
                case Type.HELLO:
                    payload = Hello(*values[:4])
                case Type.GPIO_OUT:
                    payload = GpioOut(*values[:4])
                case Type.GPIO_IN:
                    payload = GpioIn(a_, b_)
                case Type.PWM:
                    payload = Pwm(*values)
                case Type.I2C_XFER_REQ:
                    payload = I2cRequest(a_, b_, c_, d_, data)
                case Type.I2C_XFER_RESP:
                    payload = I2cResponse(a_, data)
                case Type.PHYS:
                    payload = Phys(a_, b_, c_)
                case Type.TIME_SYNC:
                    payload = TimeSync(a_, b_)
                case Type.FAULT:
                    payload = Fault(*values[:4])
                case Type.NOTICE:
                    payload = Notice(*values[:4])
            frame = Frame(int(seq), int(t_ns), payload)
        vectors.append(Vector(name, error, frame, _unhex(wire_hex)))
    return vectors


ALL_VECTORS = _read_vectors()
VALID = [v for v in ALL_VECTORS if v.error == Error.OK]


def test_vector_coverage() -> None:
    assert len(VALID) == 30
    assert len(ALL_VECTORS) == 85
    assert len({v.name for v in ALL_VECTORS}) == len(ALL_VECTORS)
    assert {v.frame.type for v in VALID if v.frame} == set(Type)
    assert {v.error for v in ALL_VECTORS} >= {
        Error.OK,
        Error.SHORT,
        Error.MAGIC,
        Error.VERSION,
        Error.TYPE,
        Error.LENGTH,
        Error.PAYLOAD,
    }


@pytest.mark.parametrize("vector", ALL_VECTORS, ids=lambda v: v.name)
def test_golden(vector: Vector) -> None:
    if vector.frame is not None:
        assert encode(vector.frame) == vector.wire
        assert decode(vector.wire) == vector.frame
    else:
        with pytest.raises(CodecError) as exc:
            decode(vector.wire)
        assert exc.value.code == vector.error
        assert exc.value.received_version == (vector.wire[2] if vector.error == Error.VERSION else None)


@pytest.mark.parametrize("vector", VALID, ids=lambda v: v.name)
def test_all_prefixes_and_trailing_bytes(vector: Vector) -> None:
    for length in range(len(vector.wire)):
        with pytest.raises(CodecError) as exc:
            decode(vector.wire[:length])
        assert exc.value.code == Error.SHORT
    with pytest.raises(CodecError) as exc:
        decode(vector.wire + b"\x00")
    assert exc.value.code == Error.LENGTH


@pytest.mark.parametrize("vector", VALID, ids=lambda v: v.name)
def test_every_byte_mutation_breaks_oracle(vector: Vector) -> None:
    for offset in range(len(vector.wire)):
        changed = bytearray(vector.wire)
        changed[offset] ^= 1
        try:
            decoded = decode(bytes(changed))
        except CodecError as exc:
            assert exc.code != Error.OK
        else:
            assert decoded != vector.frame, f"undetected mutation at {offset}"


# Every type gets its own Hypothesis run; edge cases are independent of fixtures.
u8 = st.integers(0, 255)
u32 = st.integers(0, 2**32 - 1)
u64 = st.integers(0, 2**64 - 1)
pins = st.integers(0, 27)
levels = st.integers(0, 1)
blobs = st.binary(max_size=I2C_MAX_DATA)
PAYLOADS: dict[Type, st.SearchStrategy[Payload]] = {
    Type.HELLO: st.builds(Hello, st.integers(1, 2), st.just(28), st.just(1024), st.integers(0, 31)),
    Type.GPIO_OUT: st.builds(GpioOut, pins, levels, st.integers(0, 7), st.integers(0, 2)),
    Type.GPIO_IN: st.builds(GpioIn, pins, st.integers(0, 2)),
    Type.PWM: st.builds(Pwm, pins, st.just(1024), st.integers(0, 1024), st.integers(1, 2**32 - 1), st.integers(1, 2)),
    Type.I2C_XFER_REQ: st.builds(I2cRequest, u8, st.integers(0, 127), levels, st.integers(0, 512), blobs).filter(
        lambda p: bool(p.read_len or p.data)
    ),
    Type.I2C_XFER_RESP: st.one_of(
        st.builds(I2cResponse, st.just(0), blobs), st.builds(I2cResponse, st.integers(1, 2), st.just(b""))
    ),
    Type.PHYS: st.builds(Phys, pins, st.just(1), u32),
    Type.TIME_SYNC: st.builds(TimeSync, levels, u64),
    Type.FAULT: st.one_of(
        st.builds(Fault, st.just(1), pins, st.just(0), st.integers(0, 3)),
        st.builds(Fault, st.just(2), u8, st.integers(0, 127), st.sampled_from([0, 3, 4])),
    ),
    Type.NOTICE: st.one_of(
        st.builds(Notice, st.just(1), pins, levels, u32),
        st.builds(Notice, st.just(2), st.just(255), st.just(0), u32),
    ),
}


@pytest.mark.parametrize("type_", list(Type))
@given(data=st.data(), seq=u32, t_ns=u64)
def test_roundtrip(type_: Type, data: st.DataObject, seq: int, t_ns: int) -> None:
    frame = Frame(seq, t_ns, data.draw(PAYLOADS[type_]))
    wire = encode(frame)
    assert frame.type == type_
    assert decode(wire) == frame
    assert encode(decode(wire)) == wire
    assert len(wire) == HEADER_SIZE + int.from_bytes(wire[16:18], "little")


@pytest.mark.parametrize(
    "payload",
    [
        Hello(0, 28, 1024, 31),
        Hello(1, 27, 1024, 31),
        Hello(1, 28, 1023, 31),
        Hello(1, 28, 1024, 32),
        GpioOut(28, 0, 0, 0),
        GpioOut(0, 2, 0, 0),
        GpioOut(0, 0, 8, 0),
        GpioOut(0, 0, 0, 3),
        GpioIn(-1, 0),
        GpioIn(28, 0),
        GpioIn(0, 3),
        Pwm(28, 1024, 0, 1, 1),
        Pwm(0, 1023, 0, 1, 1),
        Pwm(0, 1024, 1025, 1, 1),
        Pwm(0, 1024, 0, 0, 1),
        Pwm(0, 1024, 0, 2**32, 1),
        Pwm(0, 1024, 0, 1, 0),
        Pwm(0, 1024, 0, 1, 3),
        I2cRequest(256, 0, 1, 1, b""),
        I2cRequest(0, 128, 1, 1, b""),
        I2cRequest(0, 0, 2, 1, b""),
        I2cRequest(0, 0, 1, 513, b""),
        I2cRequest(0, 0, 1, 0, bytes(513)),
        I2cRequest(0, 0, 1, 0, b""),
        I2cResponse(3, b""),
        I2cResponse(0, bytes(513)),
        I2cResponse(1, b"x"),
        I2cResponse(2, b"x"),
        Phys(28, 1, 0),
        Phys(0, 2, 0),
        Phys(0, 1, -1),
        Phys(0, 1, 2**32),
        TimeSync(2, 0),
        TimeSync(0, -1),
        TimeSync(0, 2**64),
        Fault(0, 0, 0, 0),
        Fault(1, 28, 0, 0),
        Fault(1, 0, 1, 0),
        Fault(1, 0, 0, 4),
        Fault(2, 256, 0, 0),
        Fault(2, 0, 128, 0),
        Fault(2, 0, 0, 1),
        Notice(0, 0, 0, 0),
        Notice(3, 0, 0, 0),
        Notice(1, 28, 0, 0),
        Notice(1, 0, 2, 0),
        Notice(1, 0, 0, -1),
        Notice(1, 0, 0, 2**32),
        Notice(2, 0, 0, 0),
        Notice(2, 255, 1, 0),
    ],
)
def test_invalid_payload_encode(payload: Payload) -> None:
    with pytest.raises(CodecError) as exc:
        encode(Frame(0, 0, payload))
    assert exc.value.code == Error.PAYLOAD


@pytest.mark.parametrize("seq,t_ns", [(-1, 0), (2**32, 0), (0, -1), (0, 2**64)])
def test_invalid_header_encode(seq: int, t_ns: int) -> None:
    with pytest.raises(CodecError) as exc:
        encode(Frame(seq, t_ns, GpioIn(0, 0)))
    assert exc.value.code == Error.PAYLOAD


@given(version=st.integers(0, 255).filter(lambda v: v != 1))
def test_version_error_reports_peer_version(version: int) -> None:
    wire = bytearray(encode(Frame(0, 0, Hello(2, 28, 1024, 31))))
    wire[2] = version
    with pytest.raises(CodecError) as exc:
        decode(bytes(wire))
    assert exc.value.code == Error.VERSION
    assert exc.value.received_version == version
    assert f"peer version {version}" in str(exc.value)


@pytest.mark.parametrize("version", [0, 2, 255])
def test_unsupported_encode_version(version: int) -> None:
    with pytest.raises(CodecError) as exc:
        encode(Frame(0, 0, GpioIn(0, 0), version))
    assert exc.value.code == Error.VERSION
    assert exc.value.received_version is None


@given(data=st.binary(max_size=1100))
def test_arbitrary_bytes_raise_only_codec_error_or_decode(data: bytes) -> None:
    try:
        decoded = decode(data)
    except CodecError as exc:
        assert exc.code != Error.OK
    else:
        assert encode(decoded) == data


@pytest.mark.parametrize("vector", VALID, ids=lambda v: v.name)
@given(length=st.integers(0, 0xFFFF))
def test_untrusted_outer_length(vector: Vector, length: int) -> None:
    changed = vector.wire[:16] + length.to_bytes(2, "little") + vector.wire[18:]
    if length == len(vector.wire) - HEADER_SIZE:
        assert decode(changed) == vector.frame
    else:
        with pytest.raises(CodecError) as exc:
            decode(changed)
        expected = Error.LENGTH if length > 1024 or length < len(vector.wire) - HEADER_SIZE else Error.SHORT
        assert exc.value.code == expected
