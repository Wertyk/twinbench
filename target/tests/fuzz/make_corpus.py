"""Build the starting inputs of both harnesses from the link golden vectors.

uv run python target/tests/fuzz/make_corpus.py protocol/vectors/link-v1.txt target/build/fuzz/corpus
"""

import sys
from pathlib import Path

# Vector columns: name error type seq t_ns a b c d e data_hex frame_hex.
GPIO_OUT, GPIO_IN, PWM, I2C_REQUEST, PHYS = 2, 3, 4, 5, 7
SET_SELECT, WRITE, PUD, PWM_SETUP = 1, 3, 5, 7
INPUT_OPERATION, I2C_BEGIN, I2C_COMPLETE, I2C_TAKE, ADVANCE, PHYS_FRAME, ECHO_EXPIRE = 4, 8, 9, 10, 15, 16, 17
I2C_BYTES, COMMAND_BYTES = 8, 12
SENSOR_BOUND, TRIGGER = 0x20, 13


def record(frame: bytes) -> bytes:
    """One fuzz_link record: 16-bit little-endian length, then the frame bytes."""
    return len(frame).to_bytes(2, "little") + frame


def command(kind: int, pin: int, argument: bytes) -> bytes:
    """One fuzz_client command record: operation 0, pin, kind, then a fixed-size argument."""
    return bytes([0, pin & 0xFF, kind]) + argument.ljust(COMMAND_BYTES, b"\0")


def echo(distance_mm: int) -> bytes:
    """Give the bound sensor a distance, pulse its trigger, then let the rise and the fall come due in turn."""
    phys = bytes([PHYS_FRAME, TRIGGER, 1]) + (distance_mm & 0xFFFFFFFF).to_bytes(4, "little") + bytes([0])
    # The trigger must stay HIGH for at least 10 us: advance the clock by 20 << 10 ns between the two writes.
    pulse = command(SET_SELECT, TRIGGER, b"\x01") + command(WRITE, TRIGGER, b"\x01")
    pulse += bytes([ADVANCE, 10, 20]) + command(WRITE, TRIGGER, b"\0")
    # The fall is planned from the applied rise, so each edge needs its own step of 60 << 20 ns (about 63 ms).
    return phys + pulse + bytes([ADVANCE, 20, 60, ECHO_EXPIRE, 0]) * 2


def transfer(bus: int, address: int, stop: int, read_len: int, data: bytes) -> bytes:
    """Open an I2C transfer, answer it with the host and take the result."""
    head = data[:I2C_BYTES]
    begin = bytes([I2C_BEGIN, bus & 0xFF, address & 0xFF, stop & 0xFF])
    begin += len(data).to_bytes(2, "little") + (read_len & 0xFFFF).to_bytes(2, "little") + head + bytes([200])
    reply = bytes([I2C_COMPLETE, 0, 0]) + (read_len & 0xFFFF).to_bytes(2, "little") + bytes(min(read_len, I2C_BYTES))
    return begin + reply + bytes([I2C_TAKE, 0])


def main(vectors: Path, output: Path) -> int:
    link, client = output / "link", output / "client"
    link.mkdir(parents=True, exist_ok=True)
    client.mkdir(parents=True, exist_ok=True)
    session = bytearray([0])
    count = 0
    for line in vectors.read_text(encoding="ascii").splitlines():
        if not line or line.startswith("#"):
            continue
        name, _error, kind, _seq, _t_ns, a, b, c, d, _e, data_hex, frame_hex = line.split()
        frame = b"" if frame_hex == "-" else bytes.fromhex(frame_hex)
        # Setup byte 0: both ports succeed and a host session with every capability exists.
        (link / name).write_bytes(bytes([0]) + record(frame))
        session += record(frame)
        count += 1
        pin, first, second = int(a) & 0xFF, int(b), int(c)
        if int(kind) == GPIO_OUT:
            seed = command(WRITE, pin, bytes([first & 1])) + command(PUD, pin, bytes([int(d) & 0xFF]))
        elif int(kind) == GPIO_IN:
            seed = bytes([INPUT_OPERATION, pin, first & 0xFF, 0])
        elif int(kind) == PWM:
            pwm_range, duty = (first & 0xFFFF).to_bytes(2, "little"), (second & 0xFFFF).to_bytes(2, "little")
            seed = command(PWM_SETUP, pin, pwm_range + duty)
        elif int(kind) == I2C_REQUEST:
            payload = b"" if data_hex == "-" else bytes.fromhex(data_hex)
            seed = transfer(int(a), first, second, int(d), payload)
        elif int(kind) == PHYS:
            (client / name).write_bytes(bytes([SENSOR_BOUND]) + echo(second))
            continue
        else:
            continue
        (client / name).write_bytes(bytes([0]) + seed)
    (link / "all_vectors_in_one_session").write_bytes(bytes(session))
    print(f"{count} vectors -> {len(list(link.iterdir()))} link inputs, {len(list(client.iterdir()))} client inputs")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print(__doc__, file=sys.stderr)
        raise SystemExit(2)
    raise SystemExit(main(Path(sys.argv[1]), Path(sys.argv[2])))
