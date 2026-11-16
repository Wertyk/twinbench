"""Pinned sample transactions; NXP PCF8591 Rev.7 §8 and SI-EN SN3218 pp.6-8."""

from dataclasses import FrozenInstanceError, replace

import pytest

from twinbench_core.faults import SensorFaults, SetI2cFault
from twinbench_core.link import Frame, GpioOut, I2cRequest, I2cResponse
from twinbench_core.models import (
    Pcf8591,
    Pcf8591Display,
    Pcf8591State,
    Sn3218a,
    Sn3218aDisplay,
    Sn3218aState,
    Tick,
)

from .test_models_i2c import reply, transfer


def pcf(state=None, control=b"\x40", count=1, model=None):
    state, effects = transfer(
        model or Pcf8591(ain0=17, ain1=63, ain2=129, ain3=241), state or Pcf8591State(), control, count
    )
    return state, reply(effects), effects[-1]


def test_adc_por_and_previous_conversion_across_stop_and_control_writes():
    state, response, display = pcf()
    assert response == I2cResponse(0, b"\x80")  # POR, NXP §8.4.
    assert display.adc == 0x80
    state, response, _ = pcf(state, b"\x41")
    assert response.data == bytes([17])
    _, response, _ = pcf(state, b"\x41")
    assert response.data == bytes([63])


@pytest.mark.parametrize("channel,expected", [(0, 17), (1, 63), (2, 129), (3, 241)])
def test_channel_selection(channel, expected):
    state, _, _ = pcf(control=bytes([0x40 + channel]))
    _, response, _ = pcf(state, bytes([0x40 + channel]))
    assert response.data == bytes([expected])


def test_auto_increment_wrap_and_last_conversion_retained_for_next_read():
    state, response, _ = pcf(control=b"\x46", count=6)
    assert response.data == bytes([0x80, 129, 241, 17, 63, 129])
    assert state.channel == 0 and state.previous == 241
    _, response, _ = pcf(state, b"", 2)
    assert response.data == bytes([241, 17])


def test_without_auto_increment_repeated_bytes_sample_same_channel():
    _, response, _ = pcf(control=b"\x42", count=5)
    assert response.data == bytes([0x80, 129, 129, 129, 129])


def test_live_configuration_does_not_rewrite_previous_conversion():
    state, _, _ = pcf()
    changed = Pcf8591(ain0=222)
    state, response, _ = pcf(state, model=changed)
    assert response.data == bytes([17])
    _, response, _ = pcf(state, model=changed)
    assert response.data == bytes([222])


def test_ggboard_double_reads_and_rotated_four_byte_batch():
    state = Pcf8591State()
    expected = [17, 63, 129, 241]
    for channel in range(4):
        state, _, _ = pcf(state, bytes([0x40 + channel]))
        state, response, _ = pcf(state, bytes([0x40 + channel]))
        assert response.data == bytes([expected[channel]])
    _, response, _ = pcf(state, b"\x44", 4)
    assert [response.data[i] for i in [1, 2, 3, 0]] == expected


def test_dac_latch_enable_high_impedance_and_last_data_byte():
    state, _, display = pcf(control=bytes([0, 85, 170]), count=0)
    assert state.dac == 170 and display.analog_output is None and not display.output_enabled
    state, _, display = pcf(state, b"\x40", 0)
    assert display.analog_output == 170 and display.output_enabled
    state, _, display = pcf(state, bytes([0x40, 222]), 0)
    assert display.analog_output == 222
    _, _, display = pcf(state, b"\x00", 0)
    assert display.analog_output is None and not display.output_enabled


@pytest.mark.parametrize("control", [8, 16, 32, 48, 128, 255])
def test_unsupported_input_modes_and_reserved_bits_nak_without_changes(control):
    initial = Pcf8591State(control=0x40, dac=42, previous=99)
    state, response, _ = pcf(initial, bytes([control, 200]))
    assert state == replace(initial, t_ns=1) and response == I2cResponse(1, b"")


def sn(state=None, data=b"\x00\x01", read_len=0):
    state, effects = transfer(Sn3218a(), state or Sn3218aState(), data, read_len)
    return state, reply(effects), effects[-1]


def test_pwm_and_enable_are_staged_until_update_then_gated_by_shutdown():
    state, _, _ = sn()
    state, _, display = sn(state, bytes([1, 42, 99]))
    assert display.channels == (0,) * 18 and not display.shutdown
    state, _, display = sn(state, bytes([0x13, 3]))
    assert display.channels == (0,) * 18
    state, _, display = sn(state, bytes([0x16, 77]))
    assert display.channels == (42, 99) + (0,) * 16
    state, _, display = sn(state, bytes([0, 0]))
    assert display.shutdown and display.channels == (0,) * 18
    state, _, display = sn(state, bytes([0, 1]))
    assert display.channels == (42, 99) + (0,) * 16
    state, _, _ = sn(state, bytes([0x13, 2]))
    _, _, display = sn(state, bytes([0x16, 0]))
    assert display.channels == (0, 99) + (0,) * 16


@pytest.mark.parametrize("reset_byte", [0, 17, 255])
def test_reset_any_byte_restores_pending_latched_and_shutdown(reset_byte):
    initial = Sn3218aState(shutdown=False, pending=(255,) * 21, latched=(255,) * 21)
    state, response, display = sn(initial, bytes([0x17, reset_byte]))
    assert state == Sn3218aState(t_ns=1) and response.status == 0
    assert display.shutdown and display.channels == (0,) * 18


def test_all_18_channels_enable_banks_and_reserved_bits():
    state, _, _ = sn(data=bytes([0, 0xFF]))
    state, _, _ = sn(state, bytes([1, *range(1, 19)]))
    state, _, _ = sn(state, bytes([0x13, 0x81, 0xA0, 0xC1]))
    _, _, display = sn(state, bytes([0x16, 0]))
    assert display.channels == (1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 12, 13, 0, 0, 0, 0, 0)


@pytest.mark.parametrize(
    "data,count", [(b"\x18\xff", 0), (b"\xff\xff", 0), (b"\x17\xff\xff", 0), (b"\x01", 0), (b"", 1), (b"\x01\xff", 1)]
)
def test_sn_outside_map_or_reads_are_atomic_nak(data, count):
    initial = Sn3218aState(shutdown=False, pending=(42,) * 21)
    state, response, _ = sn(initial, data, count)
    assert state == replace(initial, t_ns=1) and response == I2cResponse(1, b"")


@pytest.mark.parametrize(
    "model,state,display_type",
    [(Pcf8591(), Pcf8591State(), Pcf8591Display), (Sn3218a(), Sn3218aState(), Sn3218aDisplay)],
)
def test_binding_time_malformed_requests_immutability_and_model_fault_rejection(model, state, display_type):
    for event in [
        Tick(),
        Frame(1, 1, GpioOut(1, 1, 1, 0)),
        Frame(1, 1, I2cRequest(2, model.address, 1, 0, b"\x00\x01")),
    ]:
        updated, effects = model.step(state, event, 1)
        assert updated == replace(state, t_ns=1) and effects == ()
    updated, effects = model.step(state, Frame(1, 1, I2cRequest(1, model.address, 7, 0, b"\x00\x01")), 1)
    assert reply(effects, seq=1).status == 1 and updated == replace(state, t_ns=1)
    with pytest.raises(ValueError, match="timestamp"):
        model.step(state, Frame(1, 2, I2cRequest(1, model.address, 1, 0, b"\x00\x01")), 1)
    with pytest.raises(ValueError, match="backwards"):
        model.step(replace(state, t_ns=2), Tick(), 1)
    with pytest.raises(FrozenInstanceError):
        state.t_ns = 7
    with pytest.raises(ValueError, match="not modeled"):
        model.step(state, SetI2cFault("nak"), 1)
    with pytest.raises(ValueError, match="not modeled"):
        SensorFaults(model)


@pytest.mark.parametrize(
    "kwargs", [{"ain0": True}, {"ain1": 1.0}, {"ain2": -1}, {"ain3": 256}, {"address": 0x47}, {"bus": 256}]
)
def test_pcf_configuration_validation(kwargs):
    with pytest.raises(ValueError):
        Pcf8591(**kwargs)


def test_dac_is_unknown_until_first_data_write_even_when_enabled():
    state, _, display = pcf(control=b"\x40", count=0)
    assert state.dac is None
    assert display.output_enabled and display.analog_output is None
    state, _, display = pcf(state, b"\x00", 0)
    assert not display.output_enabled and display.analog_output is None
    state, _, display = pcf(state, b"\x40\x00", 0)
    assert state.dac == 0 and display.output_enabled and display.analog_output == 0
    _, _, display = pcf(state, b"\x40\xff", 0)
    assert display.analog_output == 255
