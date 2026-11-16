"""Fault parameter validation and PRNG policy belong to the pure core."""

import pytest

from twinbench_core.faults import ClearSensorFault, SensorFaults, SetSensorFault, SplitMix64
from twinbench_core.link import Frame, I2cRequest
from twinbench_core.models import I2cReply, Sht3x


@pytest.mark.parametrize("kind", ["noise", "stuck", "drift"])
@pytest.mark.parametrize("value", [10**400, -(10**400)])
def test_huge_physical_value_is_a_named_validation_error(kind, value):
    with pytest.raises(ValueError, match="value"):
        SetSensorFault("temperature_c", kind, value)


def measurement(seq, t_ns):
    return Frame(seq, t_ns, I2cRequest(1, 68, 1, 6, b"\x2c\x06"))


@pytest.mark.parametrize("kind,value", [("stuck", 60), ("drift", 1)])
def test_deterministic_fault_on_other_field_preserves_noise_stream(kind, value):
    model = SensorFaults(Sht3x())
    state, _ = model.step(model.initial_state(), SetSensorFault("temperature_c", "noise", 5, seed=42), 0)
    state, _ = model.step(state, measurement(1, 1), 1)
    changed, _ = model.step(state, SetSensorFault("humidity_pct", kind, value), 2)
    assert changed.rng == state.rng
    for seq in range(2, 6):
        request = measurement(seq, seq * 1_000_000_000)
        state, expected = model.step(state, request, request.t_ns)
        changed, actual = model.step(changed, request, request.t_ns)
        expected_reply = next(effect for effect in expected if isinstance(effect, I2cReply))
        actual_reply = next(effect for effect in actual if isinstance(effect, I2cReply))
        assert actual_reply.payload.data[:3] == expected_reply.payload.data[:3]
        assert changed.rng == state.rng
    cleared, _ = model.step(changed, ClearSensorFault("humidity_pct"), request.t_ns)
    assert cleared.rng == changed.rng


@pytest.mark.parametrize("kind", ["stuck", "drift"])
def test_seed_is_rejected_for_nonrandom_sensor_faults(kind):
    with pytest.raises(ValueError, match=r"seed.*noise"):
        SetSensorFault("humidity_pct", kind, 1, seed=77)


@pytest.mark.parametrize("seed", [-1, 2**64, True, 1.5])
def test_noise_seed_is_validated(seed):
    with pytest.raises(ValueError, match="seed"):
        SetSensorFault("temperature_c", "noise", 1, seed=seed)


def test_only_explicit_noise_seed_restarts_rng():
    model = SensorFaults(Sht3x())
    state, _ = model.step(model.initial_state(100), SetSensorFault("temperature_c", "noise", 5), 0)
    assert state.rng == SplitMix64(100)
    state, _ = model.step(state, measurement(1, 1), 1)
    previous = state.rng
    state, _ = model.step(state, SetSensorFault("temperature_c", "noise", 2), 2)
    assert state.rng == previous
    state, _ = model.step(state, SetSensorFault("temperature_c", "noise", 2, seed=42), 3)
    assert state.rng == SplitMix64(42)
    state, actual = model.step(state, measurement(2, 4), 4)
    reference, _ = model.step(model.initial_state(42), SetSensorFault("temperature_c", "noise", 2), 3)
    reference, expected = model.step(reference, measurement(2, 4), 4)
    assert state.rng == reference.rng and actual == expected
