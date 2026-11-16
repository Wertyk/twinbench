"""FAULT capability intersection, direction, validation and legacy peers."""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from twinbench_core.link import GPIO_COUNT, PWM_RANGE, Fault, Frame, GpioIn, GpioOut, Hello, TimeSync, decode, encode
from twinbench_core.session import CAP_FAULT, CAP_GPIO, CAP_I2C, CAP_PWM, HOST_CAPABILITIES, Session, SessionError


def connected(capabilities: int) -> Session:
    session, hello = Session().send(Hello(2, GPIO_COUNT, PWM_RANGE, HOST_CAPABILITIES), 0)
    assert hello.payload.capabilities == 0b11111
    session = session.receive(Frame(0, 1, Hello(1, GPIO_COUNT, PWM_RANGE, capabilities)), 0)
    for pin in range(GPIO_COUNT):
        session = session.receive(Frame(pin + 1, 1, GpioOut(pin, 0, 0, 0)), 0)
    session, sync = session.send(TimeSync(0, 10), 10)
    return session.receive(Frame(sync.seq, 2, TimeSync(1, 10)), 12)


@given(st.integers(0, 31))
def test_fault_capability_intersection_and_send_gate(target: int) -> None:
    assert CAP_FAULT == 1 << 4
    assert HOST_CAPABILITIES == CAP_GPIO | CAP_PWM | CAP_I2C | CAP_FAULT | 0b01000
    session = connected(target)
    assert session.ready
    assert session.capabilities == target & 0b11111
    fault = Fault(2, 1, 0x44, 4)
    if target & 0b10000:
        updated, frame = session.send(fault, 13, t_ns=3)
        assert frame == decode(encode(Frame(session.next_seq, 3, fault)))
        assert updated.next_seq == session.next_seq + 1
    else:
        with pytest.raises(SessionError, match=r"^FAULT_NOT_NEGOTIATED$"):
            session.send(fault, 13, t_ns=3)


@pytest.mark.parametrize("capabilities", [3, 7])
def test_target_without_fault_remains_ready_and_usable(capabilities: int) -> None:
    session = connected(capabilities)
    updated, frame = session.send(GpioIn(20, 0), 13)
    assert updated.ready and updated.capabilities == capabilities
    assert frame.payload == GpioIn(20, 0)
    with pytest.raises(SessionError, match="FAULT_NOT_NEGOTIATED"):
        updated.send(Fault(1, 20, 0, 1), 14)


@pytest.mark.parametrize("fault", [Fault(1, 20, 0, 0), Fault(1, 20, 0, 2), Fault(2, 1, 127, 3)])
def test_fault_uses_normal_host_sequence_and_reset_revokes_negotiation(fault: Fault) -> None:
    session = connected(23)
    updated, frame = session.send(fault, 13)
    assert frame.seq == session.next_seq and frame.payload == fault
    assert updated.reset().capabilities == 0
    with pytest.raises(SessionError, match="HELLO_REQUIRED"):
        updated.reset().send(fault, 14)
    legacy = connected(7)
    with pytest.raises(SessionError, match="FAULT_NOT_NEGOTIATED"):
        legacy.send(fault, 14)


def test_fault_still_validates_wire_fields_and_cannot_arrive_from_target() -> None:
    session = connected(23)
    with pytest.raises(ValueError):
        session.send(Fault(1, 28, 0, 1), 13)
    with pytest.raises(SessionError, match="UNEXPECTED_DIRECTION: FAULT"):
        session.receive(Frame(GPIO_COUNT + 1, 3, Fault(1, 20, 0, 1)), 13)
