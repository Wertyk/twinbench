"""Session invariants independent of clocks, sockets or target processes."""

from dataclasses import replace

import pytest
from hypothesis import given
from hypothesis import strategies as st

from twinbench_core.link import GPIO_COUNT, PWM_RANGE, Frame, GpioIn, GpioOut, Hello, Notice, Pwm, TimeSync
from twinbench_core.session import Session, SessionError

HOST = Hello(2, GPIO_COUNT, PWM_RANGE, 31)
TARGET = Hello(1, GPIO_COUNT, PWM_RANGE, 3)


def connected(base: int = 71, capabilities: int = 3) -> Session:
    session, hello = Session().send(HOST, 0)
    assert hello == Frame(0, 0, HOST)
    session = session.receive(Frame(base, 100, replace(TARGET, capabilities=capabilities)), 1000)
    for pin in range(GPIO_COUNT):
        session = session.receive(Frame((base + pin + 1) % 2**32, 100, GpioOut(pin, 0, 0, 0)), 1000)
    return session


@given(st.integers(0, 2**32 - 1), st.integers(1, 100))
def test_target_seq_wrap_and_sync_exception(base: int, count: int) -> None:
    session = connected(base)
    for i in range(count):
        seq = (base + GPIO_COUNT + i + 1) % 2**32
        session = session.receive(Frame(seq, 101 + i, Notice(1, 20, i % 2, 0)), 1000)
        previous = session.target_seq
        session, request = session.send(TimeSync(0, 1000 + i), 1000 + i)
        session = session.receive(Frame(request.seq, 101 + i, TimeSync(1, 1000 + i)), 1200 + i)
        assert session.target_seq == previous
    assert session.target_seq == (base + GPIO_COUNT + count) % 2**32


@given(st.integers(0, 2**32 - 1), st.integers(1, 2**32 - 1))
def test_every_noncontiguous_seq_is_loss(base: int, gap: int) -> None:
    session = connected(base)
    expected = (base + GPIO_COUNT + 1) % 2**32
    with pytest.raises(SessionError, match="SEQ_GAP"):
        session.receive(Frame((expected + gap) % 2**32, 101, GpioOut(16, 1, 1, 0)), 1000)


def test_explicit_wrap_at_uint32_boundary() -> None:
    session = connected(2**32 - GPIO_COUNT - 1)
    assert session.target_seq == 2**32 - 1
    assert session.receive(Frame(0, 101, GpioOut(16, 1, 1, 0)), 1000).target_seq == 0
    session = replace(session, next_seq=2**32 - 1)
    session, frame = session.send(GpioIn(20, 0), 1000, t_ns=100)
    assert frame.seq == 2**32 - 1 and session.next_seq == 0


def test_offset_signed_midpoint_uncertainty_and_watermark() -> None:
    session = connected()
    session, request = session.send(TimeSync(0, 1000), 1000)
    session = session.receive(Frame(request.seq, 200, TimeSync(1, 1000)), 1201)
    assert session.offset_ns == -900
    assert session.uncertainty_ns == 101
    assert session.watermark_ns == 199
    assert session.estimate(1500) == 600
    assert session.ready
    assert Session().estimate(1500) == 0


def test_offset_updates_from_next_sync() -> None:
    session = connected()
    for sent, received, target in ((1000, 1100, 200), (2000, 2100, 1300)):
        session, request = session.send(TimeSync(0, sent), sent)
        session = session.receive(Frame(request.seq, target, TimeSync(1, sent)), received)
    assert session.offset_ns == -750


@pytest.mark.parametrize(
    ("frame", "message"),
    [
        (Frame(0, 100, TARGET), "DUPLICATE_HELLO"),
        (Frame(100, 100, GpioIn(20, 0)), "UNEXPECTED_DIRECTION"),
        (Frame(100, 99, GpioOut(16, 1, 1, 0)), "TARGET_TIME_REVERSED"),
        (Frame(100, 100, GpioOut(16, 1, 1, 0), version=2), "INCOMPATIBLE_VERSION"),
        (Frame(0, 100, TimeSync(1, 1000)), "UNEXPECTED_TIME_SYNC"),
    ],
)
def test_session_errors(frame: Frame, message: str) -> None:
    with pytest.raises(SessionError, match=message):
        connected().receive(frame, 1000)


@pytest.mark.parametrize("payload", [HOST, GpioOut(0, 0, 0, 0), TimeSync(1, 0)])
def test_first_target_frame_must_be_target_hello(payload: Hello | GpioOut | TimeSync) -> None:
    session, _ = Session().send(HOST, 0)
    with pytest.raises(SessionError, match="HELLO_REQUIRED"):
        session.receive(Frame(0, 100, payload), 1000)


def test_host_must_send_hello_first_and_once() -> None:
    with pytest.raises(SessionError, match="HELLO_REQUIRED"):
        Session().receive(Frame(0, 100, TARGET), 1000)
    with pytest.raises(SessionError, match="HELLO_REQUIRED"):
        Session().send(GpioIn(20, 0), 0)
    session, _ = Session().send(HOST, 0)
    with pytest.raises(SessionError, match="DUPLICATE_HELLO"):
        session.send(HOST, 0)
    with pytest.raises(SessionError, match="HELLO_REQUIRED"):
        session.send(GpioIn(20, 0), 0)


@pytest.mark.parametrize(
    "seq, mode, host_ns, received", [(99, 1, 1000, 1100), (1, 0, 1000, 1100), (1, 1, 999, 1100), (1, 1, 1000, 999)]
)
def test_sync_correlation(seq: int, mode: int, host_ns: int, received: int) -> None:
    session, request = connected().send(TimeSync(0, 1000), 1000)
    assert request.seq == 1
    with pytest.raises(SessionError):
        session.receive(Frame(seq, 200, TimeSync(mode, host_ns)), received)


def test_no_overlapping_sync_requests() -> None:
    session, _ = connected().send(TimeSync(0, 1000), 1000)
    with pytest.raises(SessionError, match="INVALID_TIME_SYNC_REQUEST"):
        session.send(TimeSync(0, 2000), 2000)


def test_sync_detects_missing_snapshot_even_without_seq_gap() -> None:
    session, _ = Session().send(HOST, 0)
    session = session.receive(Frame(71, 100, TARGET), 1000)
    session, request = session.send(TimeSync(0, 1000), 1000)
    with pytest.raises(SessionError, match="INCOMPLETE_SNAPSHOT"):
        session.receive(Frame(request.seq, 200, TimeSync(1, 1000)), 1100)


def test_snapshot_independent_of_capabilities_and_unnegotiated_gpio_rejected() -> None:
    session = connected(capabilities=0)
    session = session.receive(Frame(100, 100, Pwm(16, PWM_RANGE, 1, 50, 1)), 1000)
    session, request = session.send(TimeSync(0, 1000), 1000)
    session = session.receive(Frame(request.seq, 200, TimeSync(1, 1000)), 1100)
    assert session.ready
    with pytest.raises(SessionError, match="GPIO_NOT_NEGOTIATED"):
        session.send(GpioIn(20, 0), 1100)
    with pytest.raises(SessionError, match="PWM_NOT_NEGOTIATED"):
        session.receive(Frame(101, 200, Pwm(16, PWM_RANGE, 1, 50, 1)), 1100)


@pytest.mark.parametrize("before", [0, 1, GPIO_COUNT - 1])
@pytest.mark.parametrize("payload", [Pwm(16, PWM_RANGE, 1, 50, 1), Notice(1, 20, 0, 0)])
def test_gpio_snapshot_must_precede_pwm_and_other_traffic(before: int, payload: Pwm | Notice) -> None:
    session, _ = Session().send(HOST, 0)
    session = session.receive(Frame(71, 100, TARGET), 1000)
    for pin in range(before):
        session = session.receive(Frame(72 + pin, 100, GpioOut(pin, 0, 0, 0)), 1000)
    with pytest.raises(SessionError, match=r"^SNAPSHOT_ORDER:"):
        session.receive(Frame(72 + before, 100, payload), 1000)


def test_repeated_pin_cannot_count_as_another_gpio_snapshot() -> None:
    session, _ = Session().send(HOST, 0)
    session = session.receive(Frame(71, 100, TARGET), 1000)
    session = session.receive(Frame(72, 100, GpioOut(0, 0, 0, 0)), 1000)
    with pytest.raises(SessionError, match=r"^SNAPSHOT_ORDER: duplicate GPIO_OUT"):
        session.receive(Frame(73, 100, GpioOut(0, 1, 1, 0)), 1000)
