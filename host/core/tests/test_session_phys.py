"""PHYS capability bit/direction from LINK.md; legacy capability masks remain usable."""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from twinbench_core.link import GPIO_COUNT, PWM_RANGE, Frame, GpioIn, GpioOut, Hello, Phys, TimeSync, decode, encode
from twinbench_core.session import (
    CAP_FAULT,
    CAP_GPIO,
    CAP_I2C,
    CAP_PHYS,
    CAP_PWM,
    HOST_CAPABILITIES,
    Session,
    SessionError,
)


def connected(capabilities: int) -> Session:
    session, hello = Session().send(Hello(2, GPIO_COUNT, PWM_RANGE, HOST_CAPABILITIES), 100)
    assert hello.payload.capabilities == 31  # LINK.md HELLO bits 0..4.
    session = session.receive(Frame(40, 1, Hello(1, GPIO_COUNT, PWM_RANGE, capabilities)), 200)
    for pin in range(GPIO_COUNT):
        session = session.receive(Frame(41 + pin, 1, GpioOut(pin, 0, 0, 0)), 200)
    session, sync = session.send(TimeSync(0, 300), 300)
    return session.receive(Frame(sync.seq, 2, TimeSync(1, 300)), 400)


@given(st.integers(0, 31))
def test_phys_capability_intersection_and_immutable_send_gate(target: int) -> None:
    assert CAP_PHYS == 1 << 3
    assert HOST_CAPABILITIES == CAP_GPIO | CAP_PWM | CAP_I2C | CAP_PHYS | CAP_FAULT
    session = connected(target)
    assert session.ready and session.capabilities == target & HOST_CAPABILITIES
    before = repr(session)
    physical = Phys(13, 1, 1234)
    if target & CAP_PHYS:
        updated, frame = session.send(physical, 401, t_ns=3)
        assert frame == decode(encode(Frame(session.next_seq, 3, physical)))
        assert updated.next_seq == session.next_seq + 1
    else:
        with pytest.raises(SessionError, match=r"^PHYS_NOT_NEGOTIATED$"):
            session.send(physical, 401, t_ns=3)
    assert repr(session) == before


@pytest.mark.parametrize("capabilities", [3, 7, 23])
def test_legacy_peer_stays_usable_after_phys_rejection(capabilities: int) -> None:
    session = connected(capabilities)
    with pytest.raises(SessionError, match="PHYS_NOT_NEGOTIATED"):
        session.send(Phys(13, 1, 100), 401)
    updated, frame = session.send(GpioIn(20, 0), 402)
    assert frame.payload == GpioIn(20, 0) and frame.seq == session.next_seq
    assert updated.ready and updated.capabilities == capabilities


def test_phys_reset_validation_and_incoming_direction() -> None:
    session = connected(31)
    for physical in (Phys(28, 1, 100), Phys(13, 0, 100), Phys(13, 1, -1)):
        with pytest.raises(ValueError):
            session.send(physical, 401)
    with pytest.raises(SessionError, match="UNEXPECTED_DIRECTION: PHYS"):
        session.receive(Frame(69, 3, Phys(13, 1, 100)), 401)
    with pytest.raises(SessionError, match="HELLO_REQUIRED"):
        session.reset().send(Phys(13, 1, 100), 402)
    assert session.reset().capabilities == 0
