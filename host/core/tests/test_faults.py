"""Fault behavior on immutable models, using explicit target timestamps only.

Sensor wire expectations use the original model as the quantization/CRC
authority; independent CRC division and sample formulas also check the wire.
"""

import os
import subprocess
import sys
from dataclasses import FrozenInstanceError, fields, is_dataclass, replace

import pytest
from hypothesis import given
from hypothesis import strategies as st

from twinbench_core.faults import (
    MAX_STRETCH_NS,
    ButtonFaultInput,
    ButtonFaults,
    ButtonFaultState,
    ClearBounce,
    ClearI2cFault,
    ClearSensorFault,
    I2cFaultInput,
    I2cFaults,
    I2cFaultState,
    SensorFaults,
    SensorFaultState,
    SetBounce,
    SetI2cFault,
    SetSensorFault,
    SplitMix64,
)
from twinbench_core.link import Frame, GpioIn, GpioOut, I2cRequest, I2cResponse, decode, encode
from twinbench_core.models import (
    RELEASE,
    Bh1750,
    Bh1750State,
    Button,
    Display,
    Effects,
    I2cDisplay,
    I2cModel,
    I2cReply,
    Lcd1602,
    Lcd1602State,
    Model,
    Press,
    Release,
    Send,
    Sht3x,
    Sht3xState,
    Tick,
    WakeAt,
)


def request(model, data=b"\x2c\x06", read_len=6, t_ns=10, seq=123):
    return Frame(seq, t_ns, I2cRequest(model.bus, model.address, 1, read_len, data))


def response(effects: Effects, seq=123, t_ns=10) -> I2cResponse:
    replies = [effect for effect in effects if isinstance(effect, I2cReply)]
    assert len(replies) == 1
    reply = replies[0]
    assert (reply.seq, reply.t_ns) == (seq, t_ns)
    assert decode(encode(Frame(reply.seq, reply.t_ns, reply.payload))).payload == reply.payload
    return reply.payload


def crc_division(word: bytes) -> int:
    dividend = (0xFF << 16) ^ (int.from_bytes(word, "big") << 8)
    while dividend.bit_length() > 8:
        dividend ^= 0x131 << (dividend.bit_length() - 9)
    return dividend


def assert_sensor_wire(effects: Effects, t_ns=10, seq=123) -> tuple[float, ...]:
    data = response(effects, seq, t_ns).data
    assert len(data) in (2, 6)
    if len(data) == 6:
        assert data[2] == crc_division(data[:2]) and data[5] == crc_division(data[3:5])
        temperature = -45 + 175 * int.from_bytes(data[:2], "big") / 65535
        humidity = 100 * int.from_bytes(data[3:5], "big") / 65535
        assert -45 <= temperature <= 130 and 0 <= humidity <= 100
        return temperature, humidity
    lux = int.from_bytes(data, "big") / 1.2
    assert 0 <= lux <= 65535 / 1.2
    return (lux,)


@pytest.mark.parametrize("fault", [SetI2cFault("nak"), SetI2cFault("silence"), SetI2cFault("disconnect")])
@given(st.integers(0, 2**32 - 1), st.integers(10, 2**40))
def test_i2c_reject_enable_clear_preserves_device_state(fault, seq, t_ns) -> None:
    original = Sht3x(bus=9, address=0x45)
    wrapper: I2cModel[I2cFaultState[Sht3xState], I2cFaultInput] = I2cFaults(original)
    initial = I2cFaultState(Sht3xState())
    measured, effects = wrapper.step(initial, request(wrapper, read_len=0, t_ns=1), 1)
    assert response(effects, t_ns=1).status == 0
    frozen = measured
    state, _ = wrapper.step(measured, fault, 2)
    state, effects = wrapper.step(state, request(wrapper, b"", 6, t_ns, seq), t_ns)
    assert state.inner == measured.inner
    if fault.kind == "silence":
        assert effects == ()
    else:
        assert response(effects, seq, t_ns) == I2cResponse(1, b"")
    state, effects = wrapper.step(state, Tick(), t_ns + 1)
    assert not any(isinstance(effect, I2cReply) for effect in effects)
    state, _ = wrapper.step(state, ClearI2cFault(), t_ns + 2)
    state, effects = wrapper.step(state, request(wrapper, b"", 6, t_ns + 3, seq), t_ns + 3)
    assert response(effects, seq, t_ns + 3).data == measured.inner.pending
    assert not state.inner.pending and measured == frozen and initial.inner == Sht3xState()


@given(st.integers(1, 2**30), st.integers(0, 2**32 - 1))
def test_stretch_exact_target_deadline_and_original_seq(delay: int, seq: int) -> None:
    model = I2cFaults(Sht3x())
    state, _ = model.step(I2cFaultState(Sht3xState()), SetI2cFault("stretch", delay), 0)
    state, effects = model.step(state, request(model, t_ns=10, seq=seq), 10)
    assert not any(isinstance(effect, I2cReply) for effect in effects)
    assert any(isinstance(effect, I2cDisplay) for effect in effects)
    assert WakeAt(10, 10 + delay) in effects
    state, effects = model.step(state, Tick(), 10 + delay - 1)
    assert effects == (WakeAt(10 + delay - 1, 10 + delay),)
    state, effects = model.step(state, Tick(), 10 + delay)
    assert_sensor_wire(effects, 10 + delay, seq)
    assert state.pending == ()
    assert model.step(state, Tick(), 11 + delay)[1] == ()
    state, _ = model.step(state, ClearI2cFault(), 11 + delay)
    _, effects = model.step(state, request(model, t_ns=12 + delay), 12 + delay)
    assert_sensor_wire(effects, 12 + delay)


def test_stretch_fifo_mode_changes_clear_disconnect_and_late_tick() -> None:
    model = I2cFaults(Bh1750())
    state, _ = model.step(I2cFaultState(Bh1750State()), SetI2cFault("stretch", 100), 0)
    state, _ = model.step(state, request(model, b"\x10", 2, 10, 1), 10)
    state, _ = model.step(state, SetI2cFault("stretch", 10), 11)
    state, _ = model.step(state, request(model, b"", 2, 12, 2), 12)
    state, _ = model.step(state, request(model, b"", 2, 12, 3), 12)
    assert [reply.seq for _, reply in state.pending] == [2, 3, 1]
    pending = state
    for event, status in [(ClearI2cFault(), 0), (SetI2cFault("disconnect"), 1)]:
        changed, effects = model.step(pending, event, 13)
        assert [effect.seq for effect in effects] == [2, 3, 1]
        assert all(effect.t_ns == 13 and effect.payload.status == status for effect in effects)
        assert not changed.pending
        assert model.step(changed, Tick(), 111)[1] == ()
    state, effects = model.step(pending, Tick(), 23)
    assert [effect.seq for effect in effects if isinstance(effect, I2cReply)] == [2, 3]
    assert all(effect.t_ns == 23 for effect in effects)
    assert effects[-1] == WakeAt(23, 110)
    _, effects = model.step(state, Tick(), 200)
    assert response(effects, 1, 200).status == 0


@pytest.mark.parametrize("activation", [11, 110])
def test_silence_discards_previously_stretched_reply_even_when_due(activation: int) -> None:
    model = I2cFaults(Sht3x())
    state, _ = model.step(I2cFaultState(Sht3xState()), SetI2cFault("stretch", 100), 0)
    state, _ = model.step(state, request(model), 10)
    state, effects = model.step(state, SetI2cFault("silence"), activation)
    assert effects == () and state.pending == ()
    state, effects = model.step(state, Tick(), 111)
    assert effects == ()
    state, effects = model.step(state, ClearI2cFault(), 112)
    assert effects == ()
    _, effects = model.step(state, request(model, t_ns=113), 113)
    assert_sensor_wire(effects, 113)


@pytest.mark.parametrize(
    "device,inner,data,size",
    [
        (Sht3x(bus=8, address=0x45), Sht3xState(), b"\x2c\x06", 6),
        (Bh1750(bus=8, address=0x45), Bh1750State(), b"\x10", 2),
        (Lcd1602(bus=8, address=0x45), Lcd1602State(), b"\x08", 0),
    ],
)
def test_i2c_wrapper_transparent_contract_all_devices(device, inner, data, size) -> None:
    model = I2cFaults(device)
    state = I2cFaultState(inner)
    assert (model.bus, model.address) == (device.bus, device.address)
    frame = request(model, data, size)
    expected, effects = device.step(inner, frame, 10)
    updated, actual = model.step(state, frame, 10)
    assert updated.inner == expected and actual == effects
    assert response(actual).status == 0
    for wrong in [replace(frame.payload, bus=9), replace(frame.payload, address=0x44), GpioOut(20, 0, 0, 0)]:
        assert model.step(state, Frame(123, 10, wrong), 10)[1] == ()
    malformed = Frame(123, 10, replace(frame.payload, stop=2))
    assert response(model.step(state, malformed, 10)[1]).status == 1


@pytest.mark.parametrize(
    "device,field,command,size,bounds",
    [
        (Sht3x(), "temperature_c", b"\x2c\x06", 6, (-45, 130)),
        (Sht3x(), "humidity_pct", b"\x2c\x06", 6, (0, 100)),
        (Bh1750(), "illuminance_lux", b"\x10", 2, (0, 65535 / 1.2)),
    ],
)
@pytest.mark.parametrize("kind", ["noise", "drift", "stuck"])
@given(st.integers(0, 2**64 - 1), st.integers(0, 10000))
def test_sensor_faults_quantize_crc_clamp_and_clear(device, field, command, size, bounds, kind, seed, seconds) -> None:
    model = SensorFaults(device)
    state = model.initial_state(seed)
    magnitude = {"noise": bounds[1] - bounds[0], "drift": -1e6, "stuck": bounds[1]}[kind]
    state, _ = model.step(state, SetSensorFault(field, kind, magnitude), 0)
    stamp = seconds * 1_000_000_000 + 10
    state, effects = model.step(state, request(model, command, size, stamp), stamp)
    readings = assert_sensor_wire(effects, stamp)
    index = 1 if field == "humidity_pct" else 0
    assert bounds[0] <= readings[index] <= bounds[1]
    if kind == "stuck":
        assert readings[index] == pytest.approx(bounds[1])
    if kind == "drift" and seconds:
        assert readings[index] == pytest.approx(bounds[0])
    state, _ = model.step(state, ClearSensorFault(field), stamp + 1)
    frame = request(model, command, size, stamp + 2)
    _, expected = device.step(state.inner, frame, stamp + 2)
    _, actual = model.step(state, frame, stamp + 2)
    assert actual == expected


@pytest.mark.parametrize("kind,value,expected", [("drift", 2, 28), ("drift", -2, 22), ("stuck", 7.25, 7.25)])
def test_physical_fault_uses_target_elapsed_time_and_original_model_encoding(kind, value, expected) -> None:
    base = Sht3x(temperature_c=25, humidity_pct=63.7)
    model = SensorFaults(base)
    state, _ = model.step(model.initial_state(), SetSensorFault("temperature_c", kind, value), 5_000_000_000)
    frame = request(model, t_ns=6_500_000_000)
    _, effects = model.step(state, frame, frame.t_ns)
    _, reference = replace(base, temperature_c=expected).step(Sht3xState(), frame, frame.t_ns)
    assert effects == reference


def test_stuck_ignores_later_configuration_clear_restores_it_and_sht_read_stays_latched() -> None:
    model = SensorFaults(Sht3x())
    state, _ = model.step(model.initial_state(1), SetSensorFault("temperature_c", "stuck", 5), 0)
    model = SensorFaults(replace(model.model, temperature_c=90))
    _, effects = model.step(state, request(model, t_ns=1), 1)
    assert assert_sensor_wire(effects, 1)[0] == pytest.approx(5, abs=175 / 65535)
    state, effects = model.step(state, request(model, read_len=0, t_ns=1), 1)
    assert response(effects, t_ns=1).data == b""
    latched = state.inner.pending
    state, _ = model.step(state, ClearSensorFault("temperature_c"), 2)
    state, effects = model.step(state, request(model, b"", 6, 3), 3)
    assert response(effects, t_ns=3).data == latched
    assert assert_sensor_wire(effects, 3)[0] == pytest.approx(5, abs=175 / 65535)
    _, effects = model.step(state, request(model, t_ns=4), 4)
    assert assert_sensor_wire(effects, 4)[0] == pytest.approx(90, abs=175 / 65535)


def test_noise_is_in_physical_units_before_quantization_and_crc() -> None:
    base = Sht3x()
    model = SensorFaults(base)
    state, _ = model.step(model.initial_state(0), SetSensorFault("temperature_c", "noise", 8), 0)
    # First SplitMix64(0) output from the documented integer recurrence/vector.
    expected = 25 + 8 * (0xE220A839 / 2**31 - 1)
    frame = request(model)
    _, reference = replace(base, temperature_c=expected).step(Sht3xState(), frame, 10)
    _, effects = model.step(state, frame, 10)
    assert effects == reference


def splitmix64_reference(seed: int, count: int) -> list[tuple[int, int]]:
    """Independent integer recurrence from the documented SplitMix64 contract."""
    outputs = []
    for _ in range(count):
        seed = (seed + 0x9E3779B97F4A7C15) % 2**64
        value = seed
        for shift, multiplier in [(30, 0xBF58476D1CE4E5B9), (27, 0x94D049BB133111EB)]:
            value = ((value ^ (value >> shift)) * multiplier) % 2**64
        outputs.append((seed, value ^ (value >> 31)))
    return outputs


@pytest.mark.parametrize("base", [Sht3x(), Bh1750()])
@pytest.mark.parametrize("seed", [0, 42, 2**64 - 1])
def test_noise_measurements_advance_rng_and_sample_temperature_before_humidity(base, seed: int) -> None:
    model = SensorFaults(base)
    state = model.initial_state(seed)
    sensor_fields = (
        [("temperature_c", 8), ("humidity_pct", 12)] if isinstance(base, Sht3x) else [("illuminance_lux", 40)]
    )
    # Reverse activation order to distinguish sampling order from insertion order.
    for name, amplitude in reversed(sensor_fields):
        state, _ = model.step(state, SetSensorFault(name, "noise", amplitude), 0)
    oracle = splitmix64_reference(seed, 4 * len(sensor_fields))
    history = []
    for measurement in range(4):
        values = {}
        for offset, (name, amplitude) in enumerate(sensor_fields):
            expected_state, word = oracle[measurement * len(sensor_fields) + offset]
            values[name] = getattr(base, name) + amplitude * (((word >> 32) - 2**31) / 2**31)
        stamp = 10 + measurement
        frame = request(model, t_ns=stamp) if isinstance(base, Sht3x) else request(model, b"\x10", 2, stamp)
        reference = replace(base, **values)
        _, expected_effects = reference.step(state.inner, frame, stamp)
        state, actual_effects = model.step(state, frame, stamp)
        assert actual_effects == expected_effects
        assert state.rng.state == expected_state
        history.append(response(actual_effects, t_ns=stamp).data)
    assert len(set(history)) > 1


def test_sensor_field_replacement_and_fixed_sampling_order() -> None:
    model = SensorFaults(Sht3x())
    a = model.initial_state(12)
    b = model.initial_state(12)
    faults = [SetSensorFault("temperature_c", "noise", 5), SetSensorFault("humidity_pct", "noise", 5)]
    for fault in faults:
        a, _ = model.step(a, fault, 0)
    for fault in reversed(faults):
        b, _ = model.step(b, fault, 0)
    assert model.step(a, request(model), 10)[1] == model.step(b, request(model), 10)[1]
    a, _ = model.step(a, SetSensorFault("temperature_c", "stuck", 10), 1)
    assert len(a.active) == 2
    _, effects = model.step(a, request(model), 10)
    assert assert_sensor_wire(effects)[0] == pytest.approx(10, abs=175 / 65535)


@pytest.mark.parametrize("device,command,size", [(Sht3x(), b"\x2c\x06", 6), (Bh1750(), b"\x10", 2)])
def test_sensor_no_rng_consumption_for_ticks_wrong_bindings_or_bad_requests(device, command, size) -> None:
    model = SensorFaults(device)
    field = "temperature_c" if isinstance(device, Sht3x) else "illuminance_lux"
    state, _ = model.step(model.initial_state(6), SetSensorFault(field, "noise", 10), 0)
    for event in [
        Tick(),
        Frame(1, 1, I2cRequest(2, model.address, 1, size, command)),
        Frame(1, 1, I2cRequest(model.bus, model.address, 2, size, command)),
        Frame(1, 1, I2cRequest(model.bus, model.address, 1, size, b"\xff")),
    ]:
        updated, _ = model.step(state, event, 1)
        assert updated.rng == state.rng
    state, _ = model.step(state, request(model, command, size), 10)
    rng = state.rng
    if isinstance(device, Sht3x):
        state, _ = model.step(state, request(model, command, 0, 11), 11)
        rng = state.rng
        state, _ = model.step(state, request(model, b"", 6, 12), 12)
        assert state.rng == rng
    else:
        state, _ = model.step(state, request(model, b"\x00", 0, 11), 11)
        state, _ = model.step(state, request(model, b"", 2, 12), 12)
        assert state.rng == rng


def trace(seed: int) -> bytes:
    model = I2cFaults(SensorFaults(Sht3x()))
    state = I2cFaultState(model.model.initial_state(seed))
    events = [
        (0, SetSensorFault("temperature_c", "noise", 8)),
        (0, SetSensorFault("humidity_pct", "noise", 12)),
        (0, SetI2cFault("stretch", 3)),
    ]
    for i in range(20):
        events.extend([(10 * i + 1, request(model, t_ns=10 * i + 1, seq=i)), (10 * i + 4, Tick())])
    result = []
    for stamp, event in events:
        state, effects = model.step(state, event, stamp)
        result.append(repr(effects).encode("ascii"))
        result.extend(encode(Frame(e.seq, e.t_ns, e.payload)) for e in effects if isinstance(e, I2cReply))
    return b"".join(result)


@given(st.integers(0, 2**64 - 1))
def test_replay_same_seed_is_bitwise_identical_different_seed_changes_noise(seed: int) -> None:
    assert trace(seed) == trace(seed)
    assert trace(seed) != trace(seed ^ 1)


def test_replay_independent_of_pythonhashseed() -> None:
    code = "from test_faults import trace; import hashlib; print(hashlib.sha256(trace(42)).hexdigest())"
    results = []
    for hash_seed in ["1", "98765"]:
        env = dict(os.environ, PYTHONHASHSEED=hash_seed)
        # Only tests use subprocess/environment. Core purity is checked separately.
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=__file__.rsplit("/", 1)[0],
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=20,
        )
        results.append(result.stdout)
    assert results[0] == results[1] and len(results[0].strip()) == 64


def test_splitmix64_documented_integer_vector_and_immutable_state() -> None:
    rng = SplitMix64(0)
    updated, word = rng.next_u64()
    assert updated.state == 0x9E3779B97F4A7C15 and word == 0xE220A8397B1DCDAF
    assert rng.state == 0
    with pytest.raises(FrozenInstanceError):
        rng.state = 1


@given(st.lists(st.integers(1, 10**6), min_size=1, max_size=5), st.booleans(), st.integers(0, 1))
def test_button_bounce_both_actions_finish_stable_and_clear_resumes_clean_button(gaps, pressed, contact) -> None:
    offsets = []
    for gap in gaps * 2:
        offsets.append((offsets[-1] if offsets else 0) + gap)
    base = Button(pin=7, contact_level=contact)
    model: Model[ButtonFaultState, ButtonFaultInput] = ButtonFaults(base)
    state, _ = model.step(ButtonFaultState(), SetBounce(tuple(offsets)), 0)
    state, _ = model.step(state, Press() if not pressed else Release(), 1)
    # Establish the opposite intent before starting the action under test.
    if not pressed:
        state, _ = model.step(state, Tick(), 1 + offsets[-1])
    start = 2 + offsets[-1]
    state, effects = model.step(state, Press() if pressed else Release(), start)
    desired = contact if pressed else RELEASE
    previous = RELEASE if pressed else contact
    assert effects[:2] == (Send(start, GpioIn(7, desired)), Display(start, 7, pressed))
    assert effects[-1] == WakeAt(start, start + offsets[0])
    for index, offset in enumerate(offsets):
        stamp = start + offset
        state, effects = model.step(state, Tick(), stamp - 1)
        assert effects == (WakeAt(stamp - 1, stamp),)
        state, effects = model.step(state, Tick(), stamp)
        assert effects[0] == Send(stamp, GpioIn(7, previous if index % 2 == 0 else desired))
    assert not state.inner.pending and state.inner.drive == desired
    state, _ = model.step(state, ClearBounce(), start + offsets[-1] + 1)
    stamp = start + offsets[-1] + 2
    _, effects = model.step(state, Release() if pressed else Press(), stamp)
    assert not any(isinstance(effect, WakeAt) for effect in effects)


def test_clear_bounce_midflight_settles_and_cancels_stale_wakeup() -> None:
    model = ButtonFaults()
    state, _ = model.step(ButtonFaultState(), SetBounce((2, 4)), 0)
    state, _ = model.step(state, Press(), 1)
    state, effects = model.step(state, Tick(), 3)
    assert state.inner.drive == RELEASE and effects[0].payload == GpioIn(20, RELEASE)
    state, effects = model.step(state, ClearBounce(), 4)
    assert effects == (Send(4, GpioIn(20, 0)),) and state.inner.drive == 0
    assert model.step(state, Tick(), 5)[1] == ()


@pytest.mark.parametrize(
    "wrapper,state",
    [
        (I2cFaults(Sht3x()), I2cFaultState(Sht3xState())),
        (SensorFaults(Sht3x()), SensorFaults(Sht3x()).initial_state()),
        (ButtonFaults(), ButtonFaultState()),
    ],
)
def test_wrapper_contract_time_errors_and_frozen_slots(wrapper, state) -> None:
    assert is_dataclass(state) and not hasattr(state, "__dict__")
    with pytest.raises(FrozenInstanceError):
        setattr(state, fields(state)[0].name, None)
    state, _ = wrapper.step(state, Tick(), 10)
    for stamp in [-1, True, 2**64, 9]:
        with pytest.raises(ValueError):
            wrapper.step(state, Tick(), stamp)
    with pytest.raises(ValueError, match="frame"):
        wrapper.step(state, Frame(0, 10, GpioOut(0, 0, 0, 0)), 11)


@pytest.mark.parametrize(
    "factory,args",
    [
        (SplitMix64, (-1,)),
        (SplitMix64, (2**64,)),
        (SplitMix64, (True,)),
        (SetI2cFault, ("bad",)),
        (SetI2cFault, ("stretch",)),
        (SetI2cFault, ("stretch", True)),
        (SetI2cFault, ("nak", 1)),
        (SetI2cFault, ("stretch", 2**64)),
        (SetSensorFault, ("bad", "noise", 1)),
        (SetSensorFault, ("humidity_pct", "bad", 1)),
        (SetSensorFault, ("humidity_pct", "noise", -1)),
        (SetSensorFault, ("humidity_pct", "drift", True)),
        (SetSensorFault, ("temperature_c", "noise", float("inf"))),
        (SetSensorFault, ("temperature_c", "drift", float("nan"))),
        (ClearSensorFault, ("bad",)),
        (SetBounce, ((1,),)),
        (SetBounce, ((2, 1),)),
        (SetBounce, ((0, 1),)),
        (SetBounce, ((True, 2),)),
        (SetBounce, ([1, 2],)),
    ],
)
def test_invalid_fault_parameters(factory, args) -> None:
    with pytest.raises(ValueError):
        factory(*args)


@given(st.integers(1, 10**10))
def test_negative_delay_and_bounce_parameters_rejected(offset: int) -> None:
    with pytest.raises(ValueError):
        SetI2cFault("stretch", -offset)
    with pytest.raises(ValueError):
        SetBounce((-offset, offset))


@pytest.mark.parametrize(
    "device,field,value",
    [
        (Sht3x(), "temperature_c", -46),
        (Sht3x(), "temperature_c", 131),
        (Sht3x(), "humidity_pct", -1),
        (Sht3x(), "humidity_pct", 101),
        (Bh1750(), "illuminance_lux", -1),
        (Bh1750(), "illuminance_lux", 65536 / 1.2),
        (Sht3x(), "illuminance_lux", 1),
        (Bh1750(), "temperature_c", 1),
    ],
)
def test_invalid_physical_stuck_and_sensor_field_rejected(device, field, value) -> None:
    model = SensorFaults(device)
    with pytest.raises(ValueError):
        model.step(model.initial_state(), SetSensorFault(field, "stuck", value), 0)


def test_stretch_deadline_saturates_without_overflow_or_early_reply() -> None:
    model = I2cFaults(Sht3x())
    state, _ = model.step(I2cFaultState(Sht3xState()), SetI2cFault("stretch", MAX_STRETCH_NS), 0)
    stamp = 2**64 - 2
    state, effects = model.step(state, request(model, t_ns=stamp), stamp)
    assert WakeAt(stamp, 2**64 - 1) in effects
    assert not any(isinstance(effect, I2cReply) for effect in effects)
    state, effects = model.step(state, Tick(), 2**64 - 1)
    assert_sensor_wire(effects, 2**64 - 1)
    assert not state.pending


def test_schedule_overflow_and_wrong_sensor_state_fail_without_mutation() -> None:
    model = I2cFaults(Sht3x())
    state, _ = model.step(I2cFaultState(Sht3xState()), SetI2cFault("stretch", 2), 0)
    assert not state.pending
    button = ButtonFaults(Button(bounce_ns=(1, 2)))
    with pytest.raises(ValueError):
        button.step(ButtonFaultState(), Press(), 2**64 - 1)
    sensor = SensorFaults(Sht3x())
    with pytest.raises(ValueError, match="state"):
        sensor.step(SensorFaultState(Bh1750State()), Tick(), 0)
    with pytest.raises(ValueError, match="requires SensorFaults"):
        model.step(state, SetSensorFault("temperature_c", "noise", 1), 0)


@pytest.mark.parametrize(
    "factory,args,parameter",
    [
        (SetBounce, ((),), "offsets_ns"),
        (SetI2cFault, ("stretch", -1), "delay_ns"),
        (SetI2cFault, ("stretch", 2**64 - 1), "delay_ns"),
        (SetI2cFault, ("stretch", MAX_STRETCH_NS + 1), "delay_ns"),
        (SplitMix64, (-1,), "seed"),
        (SensorFaults, (Lcd1602(),), "model"),
        (SetSensorFault, ("temperature_c", "noise", 1e300), "value"),
        (SetSensorFault, ("temperature_c", "noise", 175.1), "value"),
        (SetSensorFault, ("humidity_pct", "noise", 100.1), "value"),
        (SetSensorFault, ("illuminance_lux", "noise", 65535 / 1.2 + 1), "value"),
    ],
)
def test_review_parameter_boundaries_rejected_with_parameter_name(factory, args, parameter: str) -> None:
    with pytest.raises(ValueError, match=parameter):
        factory(*args)


@pytest.mark.parametrize(
    "name,maximum", [("temperature_c", 175), ("humidity_pct", 100), ("illuminance_lux", 65535 / 1.2)]
)
def test_noise_amplitude_boundaries_are_valid(name, maximum: float) -> None:
    for value in [0, maximum]:
        assert SetSensorFault(name, "noise", value).value == value


def test_seed_and_stretch_boundary_parameters_are_valid() -> None:
    assert SensorFaults(Sht3x()).initial_state(2**64 - 1).rng.state == 2**64 - 1
    assert SetI2cFault("stretch", 1).delay_ns == 1
    assert SetI2cFault("stretch", MAX_STRETCH_NS).delay_ns == MAX_STRETCH_NS
