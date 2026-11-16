"""I2C contracts from QNX samples fb1f9dfeeee15b5e1fbc0b986a141633ebe44775.

temp-humidity-sht3x/c/src/temp-humidity-sht3x.c: 3093/30a2/2c06, read6,
T=-45+175*raw/65535, RH=100*raw/65535, high byte first.
light-sensor-bh-1750/c/src/light-sensor-bh-1750.c: 10, read2, int(raw/1.2).
lcd-1602/c/src/lcd-1602.c: init33/32/06/0c/28/01, rows80/c0, RS1/E4/BL8.
common/rpi_i2c/rpi_i2c.c: write_byte_data sends [register,value], including
the sample's zero register; raw reads have no write bytes. All use stop=1.
Fixtures preserve transactions, without importing or reading third_party.

Additional primary sources (URLs in model docstrings): Sensirion SHT3x-DIS
v7 table20 (BEEF->92), ROHM BH1750FVI Rev.D instruction set and H-mode
conversion, Hitachi HD44780U Rev.0 table6/figures9/24, NXP PCF8574 Rev.5
section8.2 (every byte writes the port). Expectations do not call the model's
conversion/nibble helpers. CRC oracle uses polynomial division independently.
"""

from dataclasses import FrozenInstanceError, replace

import pytest
from hypothesis import given
from hypothesis import strategies as st

from twinbench_core.link import Frame, GpioOut, I2cRequest, I2cResponse, decode, encode
from twinbench_core.models import (
    Bh1750,
    Bh1750Display,
    Bh1750State,
    Effects,
    I2cDisplay,
    I2cModel,
    I2cReply,
    Lcd1602,
    Lcd1602Display,
    Lcd1602State,
    ModelInput,
    Sht3x,
    Sht3xDisplay,
    Sht3xState,
    Tick,
    sht3x_crc,
)


def transfer[S](
    model: I2cModel[S, ModelInput], state: S, data: bytes = b"", read_len: int = 0, *, t_ns: int = 1, seq: int = 123
) -> tuple[S, Effects]:
    frame = decode(encode(Frame(seq, t_ns, I2cRequest(model.bus, model.address, 1, read_len, data))))
    return model.step(state, frame, t_ns)


def reply(effects: Effects, *, seq: int = 123, t_ns: int = 1) -> I2cResponse:
    replies = [effect for effect in effects if isinstance(effect, I2cReply)]
    assert len(replies) == 1
    effect = replies[0]
    assert effect.seq == seq and effect.t_ns == t_ns
    # The shell must echo seq rather than allocating a Send sequence number.
    frame = Frame(effect.seq, effect.t_ns, effect.payload)
    assert decode(encode(frame)) == frame
    return effect.payload


def crc_by_division(word: bytes) -> int:
    dividend = (0xFF << 16) ^ (int.from_bytes(word, "big") << 8)
    while dividend.bit_length() > 8:
        dividend ^= 0x131 << (dividend.bit_length() - 9)
    return dividend


def test_sht3x_datasheet_crc_vector_on_helper_and_measurement_wire() -> None:
    assert sht3x_crc(bytes.fromhex("beef")) == 0x92
    assert crc_by_division(bytes.fromhex("beef")) == 0x92
    raw = 0xBEEF
    model = Sht3x(temperature_c=-45 + 175 * raw / 65535, humidity_pct=100 * raw / 65535)
    state, effects = transfer(model, Sht3xState(), b"\x2c\x06", 6, seq=0xFFFFFFFF)
    assert reply(effects, seq=0xFFFFFFFF) == I2cResponse(0, bytes.fromhex("beef92beef92"))
    assert not state.pending


@pytest.mark.parametrize("temperature,humidity", [(-45, 0), (130, 100), (0, 50), (25.3, 63.7), (-12.7, 0.1)])
def test_sht3x_official_reset_measure_read_sequence_and_sample_formulas(temperature: float, humidity: float) -> None:
    model = Sht3x(temperature_c=temperature, humidity_pct=humidity)
    state = Sht3xState()
    for command in (b"\x30\x93", b"\x30\xa2"):
        state, effects = transfer(model, state, command)
        assert reply(effects) == I2cResponse(0, b"")
    state, effects = transfer(model, state, b"\x2c\x06", t_ns=2)
    assert reply(effects, t_ns=2) == I2cResponse(0, b"")
    assert len(state.pending) == 6
    pending = state.pending
    state, effects = transfer(model, state, read_len=6, t_ns=15_000_002)
    data = reply(effects, t_ns=15_000_002).data
    assert data == pending and not state.pending
    raw_temp = (data[0] << 8) | data[1]
    raw_humidity = (data[3] << 8) | data[4]
    actual_temp = -45 + 175 * raw_temp / 65535
    actual_humidity = 100 * raw_humidity / 65535
    assert abs(actual_temp - temperature) <= 175 / (2 * 65535) + 1e-12
    assert abs(actual_humidity - humidity) <= 100 / (2 * 65535) + 1e-12
    assert data[2] == crc_by_division(data[:2])
    assert data[5] == crc_by_division(data[3:5])
    _, effects = transfer(model, state, read_len=6, t_ns=15_000_003)
    assert reply(effects, t_ns=15_000_003) == I2cResponse(1, b"")


def test_sht3x_latches_host_values_at_measurement_and_reset_discards_result() -> None:
    model = Sht3x(temperature_c=25, humidity_pct=50)
    state, effects = transfer(model, Sht3xState(), b"\x2c\x06")
    raw_t, raw_rh = 26214, 32768  # Invert the sample's formula independently for 25 C/50%.
    assert effects[1] == Sht3xDisplay(1, 1, 0x44, True, 25, 100 * raw_rh / 65535)
    assert state.pending[:2] == raw_t.to_bytes(2, "big")
    warmer = replace(model, temperature_c=100, humidity_pct=80)
    _, effects = transfer(warmer, state, read_len=6)
    assert reply(effects).data == state.pending
    for command in (b"\x30\x93", b"\x30\xa2"):
        reset, _ = transfer(model, state, command)
        assert reset.pending == b""
        _, effects = transfer(model, reset, read_len=6)
        assert reply(effects).status == 1


@pytest.mark.parametrize("lux", [0, 0.1, 0.7, 15, 215, 1234.5, 65535 / 1.2])
def test_bh1750_official_mode_then_repeated_reads_decode_like_sample(lux: float) -> None:
    model = Bh1750(illuminance_lux=lux)
    # The C sample intentionally omits Power On, as allowed by ROHM p.4.
    state, effects = transfer(model, Bh1750State(), b"\x10")
    assert reply(effects) == I2cResponse(0, b"") and state.powered and state.measuring
    for t_ns in (2, 200_000_002):
        state, effects = transfer(model, state, read_len=2, t_ns=t_ns)
        response = reply(effects, t_ns=t_ns)
        assert response.status == 0 and len(response.data) == 2
        raw = (response.data[0] << 8) | response.data[1]
        decoded = raw / 1.2
        assert -1e-11 <= decoded - lux < 1 / 1.2 + 1e-11
        assert abs(int(decoded) - lux) < 1
        assert effects[1] == Bh1750Display(t_ns, 1, 0x23, True, decoded)


def test_bh1750_power_mode_and_big_endian_reference_word() -> None:
    model = Bh1750(illuminance_lux=215)  # 215*1.2=258 -> 01 02, not 02 01.
    state, effects = transfer(model, Bh1750State(), read_len=2)
    assert reply(effects) == I2cResponse(1, b"")
    state, effects = transfer(model, state, b"\x01")
    assert state.powered and not state.measuring and reply(effects).status == 0
    _, effects = transfer(model, state, read_len=2)
    assert reply(effects).status == 1
    state, effects = transfer(model, state, b"\x10", 2)
    assert reply(effects) == I2cResponse(0, b"\x01\x02")
    _, effects = transfer(replace(model, illuminance_lux=430), state, read_len=2)
    assert reply(effects) == I2cResponse(0, b"\x02\x04")
    state, effects = transfer(model, state, b"\x00")
    assert not state.powered and not state.measuring and reply(effects).status == 0
    _, effects = transfer(model, state, read_len=2)
    assert reply(effects).status == 1


def test_bh1750_sample_prints_every_representable_integer_lux_exactly() -> None:
    state, _ = transfer(Bh1750(), Bh1750State(), b"\x10")
    # The sample returns int(raw/1.2), with raw limited to a 16-bit word.
    for lux in range(int(65535 / 1.2) + 1):
        _, effects = transfer(Bh1750(illuminance_lux=lux), state, read_len=2)
        response = reply(effects)
        assert response.status == 0 and len(response.data) == 2
        raw = (response.data[0] << 8) | response.data[1]
        assert int(raw / 1.2) == lux, (lux, raw)


# Literal port writes from lcd_init/lcd_byte/lcd_toggle_enable; BL=0, RS=0.
# Each value is preceded by 00 on the wire (rpi_i2c.c write_byte_data).
LCD_INIT_PORTS = bytes.fromhex(
    "30 34 30 30 34 30 "  # 33
    "30 34 30 20 24 20 "  # 32
    "00 04 00 60 64 60 "  # 06
    "00 04 00 c0 c4 c0 "  # 0c
    "20 24 20 80 84 80 "  # 28
    "00 04 00 10 14 10"  # 01
)


def lcd_sample_byte(byte: int, *, data: bool = False, backlight: bool = True) -> tuple[bytes, ...]:
    # Reproduce the sample's *wire transactions*, including the extra zero byte.
    mode = int(data) | (8 if backlight else 0)
    high = mode | (byte & 0xF0)
    low = mode | ((byte << 4) & 0xF0)
    return tuple(bytes((0, port)) for port in (high, high | 4, high & ~4, low, low | 4, low & ~4))


def lcd_writes(state: Lcd1602State, writes: tuple[bytes, ...]) -> Lcd1602State:
    for write in writes:
        state, effects = transfer(Lcd1602(), state, write, t_ns=state.t_ns + 1)
        assert reply(effects, t_ns=state.t_ns) == I2cResponse(0, b"")
    return state


def lcd_init() -> Lcd1602State:
    state = lcd_writes(Lcd1602State(), tuple(bytes((0, port)) for port in LCD_INIT_PORTS))
    assert state.four_bit and state.high is None and state.display_on and state.increment
    assert state.lines == (" " * 16, " " * 16) and not state.backlight
    return state


def lcd_string(state: Lcd1602State, message: str, ddram_address: int) -> Lcd1602State:
    state = lcd_writes(state, lcd_sample_byte(ddram_address))
    for byte in message.ljust(16)[:16].encode("ascii"):
        state = lcd_writes(state, lcd_sample_byte(byte, data=True))
    return state


def test_lcd_official_init_both_rows_full_marquee_and_final_clear() -> None:
    # Independent literal anchor for A (41) in the C sample's byte helper.
    assert b"".join(lcd_sample_byte(0x41, data=True)) == bytes.fromhex("0049004d00490019001d0019")
    state = lcd_string(lcd_init(), "Hello, world!", 0x80)
    assert state.lines == ("Hello, world!   ", " " * 16)
    scroll_text = "C on QNX!" + " " * 16
    for _ in range(3):
        for pos in range(25):
            window = "".join(scroll_text[(pos + i) % 25] for i in range(16))
            state = lcd_string(state, window, 0xC0)
            assert state.lines == ("Hello, world!   ", window)
            assert state.backlight
    state = lcd_writes(state, lcd_sample_byte(1, backlight=False))
    assert state.lines == (" " * 16, " " * 16) and not state.backlight and state.ddram_address == 0


def test_lcd_latches_only_complete_enable_pulses_and_byte_pairs_across_transactions() -> None:
    state = lcd_init()
    # Plain PCF writes have no register prefix; a single E-high is not a byte.
    state, _ = transfer(Lcd1602(), state, b"\x49\x4d", t_ns=100)
    assert state.high is None and state.lines == (" " * 16, " " * 16)
    state, _ = transfer(Lcd1602(), state, b"\x49", t_ns=101)
    assert state.high is not None and state.lines == (" " * 16, " " * 16)
    state, effects = transfer(Lcd1602(), state, b"\x19\x1d\x19", t_ns=102)
    assert state.high is None and state.lines == ("A" + " " * 15, " " * 16)
    assert effects == (
        I2cReply(102, 123, I2cResponse(0, b"")),
        Lcd1602Display(102, 1, 0x27, True, state.lines, True),
    )
    # Neither unchanged E nor low port writes can create another character.
    state = lcd_writes(state, (b"\x19\x19\x19",))
    assert state.ddram_address == 1


def test_lcd_display_enable_home_entry_direction_and_unmodeled_instructions() -> None:
    state = lcd_string(lcd_init(), "AB", 0x80)
    state = lcd_writes(state, lcd_sample_byte(8))
    assert state.lines == (" " * 16, " " * 16) and state.ddram[:2] == b"AB" and state.backlight
    state = lcd_writes(state, lcd_sample_byte(12))
    assert state.lines[0] == "AB" + " " * 14
    state = lcd_writes(state, lcd_sample_byte(2))
    assert state.ddram_address == 0
    state = lcd_writes(state, lcd_sample_byte(4))
    state = lcd_writes(state, lcd_sample_byte(ord("Z"), data=True))
    assert state.ddram_address == 0x67 and state.lines[0] == "ZB" + " " * 14
    previous = state
    state = lcd_writes(state, lcd_sample_byte(0))  # Undefined HD44780 command: ACK/no-op.
    assert state == replace(previous, t_ns=state.t_ns, port=8)


@pytest.mark.parametrize("high,low", [(0x48, 0x19), (0x89, 0x18)])
def test_lcd_discards_byte_when_nibble_rs_differs(high: int, low: int) -> None:
    state = lcd_init()
    previous = state
    # Mixed RS would otherwise write 'A' or set DDRAM address 01.
    state = lcd_writes(state, (bytes((high, high | 4, high)), bytes((low, low | 4, low))))
    assert state == replace(previous, t_ns=state.t_ns, port=low)
    state = lcd_writes(state, lcd_sample_byte(ord("B"), data=True))
    assert state.lines == ("B" + " " * 15, " " * 16) and state.ddram_address == 1


@pytest.mark.parametrize("pending_nibble", [False, True])
def test_lcd_ignores_rw_pulses_without_consuming_pending_nibble(pending_nibble: bool) -> None:
    state = lcd_init()
    if pending_nibble:
        state = lcd_writes(state, (b"\x49\x4d\x49",))  # First half of a data byte.
    previous = state
    # RS=1, R/W=1: these pulses must neither write 'A' nor advance the byte phase.
    state = lcd_writes(state, (b"\x4b\x4f\x4b\x1b\x1f\x1b",))
    assert state == replace(previous, t_ns=state.t_ns, port=0x1B)
    writes = (b"\x29\x2d\x29",) if pending_nibble else lcd_sample_byte(ord("B"), data=True)
    state = lcd_writes(state, writes)
    assert state.lines == ("B" + " " * 15, " " * 16) and state.ddram_address == 1


def test_lcd_clear_resets_entry_direction_to_increment() -> None:
    state = lcd_string(lcd_init(), "Old text", 0x80)
    state = lcd_writes(state, lcd_sample_byte(4))  # Entry mode I/D=0.
    state = lcd_writes(state, lcd_sample_byte(0x85))
    state = lcd_writes(state, lcd_sample_byte(ord("Z"), data=True))
    assert not state.increment and state.ddram_address == 4
    state = lcd_writes(state, lcd_sample_byte(1))  # Clear sets I/D=1 and DDRAM address 00.
    assert state.increment and state.ddram_address == 0 and state.ddram == b" " * 80
    for byte in b"AB":
        state = lcd_writes(state, lcd_sample_byte(byte, data=True))
    assert state.lines == ("AB" + " " * 14, " " * 16) and state.ddram_address == 2


@pytest.mark.parametrize(
    "data,read_len",
    [(b"", 0), (b"\x2c", 0), (b"\x2c\x06\x00", 0), (b"\xff\xff", 0), (b"\x2c\x06", 5), (b"", 512)],
)
def test_sht3x_bad_command_or_length_naks_without_consuming_pending(data: bytes, read_len: int) -> None:
    model = Sht3x()
    state, _ = transfer(model, Sht3xState(), b"\x2c\x06")
    frame = Frame(9, 2, I2cRequest(1, 0x44, 1, read_len, data))
    updated, effects = model.step(state, frame, 2)
    assert updated == replace(state, t_ns=2)
    assert reply(effects, seq=9, t_ns=2) == I2cResponse(1, b"")


@pytest.mark.parametrize("data,read_len", [(b"\xff", 0), (b"\x10\x10", 0), (b"\x10", 1), (b"\x00", 2), (b"", 3)])
def test_bh1750_bad_command_or_length_naks_without_leaving_mode(data: bytes, read_len: int) -> None:
    model = Bh1750()
    state, _ = transfer(model, Bh1750State(), b"\x10")
    updated, effects = transfer(model, state, data, read_len, t_ns=2)
    assert updated == replace(state, t_ns=2) and reply(effects, t_ns=2) == I2cResponse(1, b"")


@pytest.mark.parametrize("data,read_len,stop", [(b"", 0, 1), (b"\x34", 1, 1), (b"\x34", 0, 2), (b"\x34" * 513, 0, 1)])
def test_lcd_rejects_entire_bad_transfer_before_applying_port(data: bytes, read_len: int, stop: int) -> None:
    state = lcd_init()
    updated, effects = Lcd1602().step(state, Frame(9, 100, I2cRequest(1, 0x27, stop, read_len, data)), 100)
    assert updated == replace(state, t_ns=100)
    assert reply(effects, seq=9, t_ns=100) == I2cResponse(1, b"")


@pytest.mark.parametrize(
    "model,state", [(Sht3x(), Sht3xState()), (Bh1750(), Bh1750State()), (Lcd1602(), Lcd1602State())]
)
def test_i2c_binding_isolation_irrelevant_inputs_and_target_time[S](model: I2cModel[S, ModelInput], state: S) -> None:
    for request in (
        I2cRequest(model.bus + 1, model.address, 1, 2, b""),
        I2cRequest(model.bus, model.address ^ 1, 1, 2, b""),
        GpioOut(16, 1, 1, 0),
        I2cResponse(0, b""),
    ):
        assert model.step(state, Frame(10, 1, request), 1) == model.step(state, Tick(), 1)
    with pytest.raises(ValueError, match="frame"):
        model.step(state, Frame(10, 1, I2cRequest(model.bus, model.address, 1, 0, b"\x10")), 2)
    newer, _ = model.step(state, Tick(), 2)
    with pytest.raises(ValueError, match="backwards"):
        model.step(newer, Tick(), 1)


@pytest.mark.parametrize("factory", [Sht3x, Bh1750, Lcd1602])
@pytest.mark.parametrize("bus,address", [(-1, 0), (256, 0), (True, 0), (0, -1), (0, 128), (0, True)])
def test_invalid_i2c_bindings(factory: type[Sht3x] | type[Bh1750] | type[Lcd1602], bus: int, address: int) -> None:
    with pytest.raises(ValueError, match="I2C"):
        factory(bus=bus, address=address)


@pytest.mark.parametrize("temperature,humidity", [(-46, 0), (131, 0), (0, -1), (0, 101), (float("nan"), 50)])
def test_sht3x_invalid_physical_config(temperature: float, humidity: float) -> None:
    with pytest.raises(ValueError):
        Sht3x(temperature_c=temperature, humidity_pct=humidity)


@pytest.mark.parametrize("lux", [-1, 65535 / 1.2 + 1, float("nan"), float("inf")])
def test_bh1750_invalid_physical_config(lux: float) -> None:
    with pytest.raises(ValueError):
        Bh1750(illuminance_lux=lux)


@pytest.mark.parametrize(
    "model,state,data,read_len",
    [
        (Sht3x(bus=255, address=127), Sht3xState(), b"\x2c\x06", 6),
        (Bh1750(bus=0, address=0), Bh1750State(), b"\x10", 2),
        (Lcd1602(bus=255, address=127), Lcd1602State(), b"\x00", 0),
    ],
)
def test_custom_bindings_reply_correlation_and_frozen_slots[S](
    model: I2cModel[S, ModelInput], state: S, data: bytes, read_len: int
) -> None:
    updated, effects = transfer(model, state, data, read_len, seq=0xFFFFFFFE, t_ns=2**64 - 1)
    assert reply(effects, seq=0xFFFFFFFE, t_ns=2**64 - 1).status == 0
    for effect in effects:
        if isinstance(effect, I2cDisplay):
            assert (effect.bus, effect.address) == (model.bus, model.address)
    for instance in (model, state, updated, *effects):
        assert not hasattr(instance, "__dict__")
        field = next(name for name in ("t_ns", "bus") if hasattr(instance, name))
        with pytest.raises(FrozenInstanceError):
            setattr(instance, field, 7)


TRANSACTIONS = st.tuples(
    st.one_of(st.sampled_from((b"", b"\x10", b"\x01", b"\x00", b"\x2c\x06", b"\x30\xa2")), st.binary(max_size=513)),
    st.one_of(st.sampled_from((0, 2, 6)), st.integers(min_value=-1, max_value=513)),
    st.integers(min_value=-1, max_value=2),
)


@given(transactions=st.lists(TRANSACTIONS, min_size=1, max_size=20))
def test_arbitrary_transactions_are_deterministic_and_reply_without_exceptions(
    transactions: list[tuple[bytes, int, int]],
) -> None:
    def check[S](model: I2cModel[S, ModelInput], initial: S) -> None:
        state = initial
        for t_ns, (data, read_len, stop) in enumerate(transactions, start=1):
            frame = Frame(t_ns, t_ns, I2cRequest(model.bus, model.address, stop, read_len, data))
            result = model.step(state, frame, t_ns)
            assert result == model.step(state, frame, t_ns)
            state, effects = result
            response = reply(effects, seq=t_ns, t_ns=t_ns)
            assert response.status in (0, 1)
            assert len(response.data) == read_len if response.status == 0 else response.data == b""
            assert all(effect.t_ns == t_ns for effect in effects)

    check(Sht3x(), Sht3xState())
    check(Bh1750(), Bh1750State())
    check(Lcd1602(), Lcd1602State())


@given(ports=st.binary(min_size=1, max_size=512))
def test_lcd_port_stream_is_independent_of_transaction_boundaries(ports: bytes) -> None:
    model = Lcd1602()
    initial = lcd_init()
    bulk, _ = transfer(model, initial, ports, t_ns=1000)
    split = initial
    for port in ports:
        split, _ = transfer(model, split, bytes((port,)), t_ns=1000)
    assert bulk == split
