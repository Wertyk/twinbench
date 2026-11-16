"""Every I2C session rule uses caller-supplied frames and clocks, without I/O."""

from dataclasses import replace

import pytest

from twinbench_core.link import GPIO_COUNT, PWM_RANGE, Frame, GpioOut, Hello, I2cRequest, I2cResponse, Notice, TimeSync
from twinbench_core.session import CAP_I2C, HOST_CAPABILITIES, I2C_SLOT_COUNT, Session, SessionError


def connected(capabilities=7, *, base=71):
    session, hello = Session().send(Hello(2, GPIO_COUNT, PWM_RANGE, HOST_CAPABILITIES), 0)
    assert hello.payload.capabilities == 31
    session = session.receive(Frame(base, 100, Hello(1, GPIO_COUNT, PWM_RANGE, capabilities)), 1000)
    for pin in range(GPIO_COUNT):
        session = session.receive(Frame((base + pin + 1) % 2**32, 100, GpioOut(pin, 0, 0, 0)), 1000)
    return session


def incoming(session, payload=None):
    seq = (session.target_seq + 1) % 2**32
    frame = Frame(seq, session.target_ns + 1, payload or I2cRequest(1, 68, 1, 6, b"\x2c\x06"))
    return session.receive(frame, 1000), frame


@pytest.mark.parametrize("target", [0, 3, 4, 7, 31])
def test_i2c_capability_is_always_advertised_and_negotiated_by_intersection(target):
    session = connected(target)
    assert HOST_CAPABILITIES & CAP_I2C
    assert session.capabilities == target & 31


def test_unnegotiated_i2c_request_is_a_session_error():
    with pytest.raises(SessionError, match="I2C_NOT_NEGOTIATED"):
        incoming(connected(3))


def test_unnegotiated_i2c_response_is_a_session_error():
    session = connected(3)
    with pytest.raises(SessionError, match="I2C_NOT_NEGOTIATED"):
        session.reply_i2c(100, I2cResponse(1, b""), 1000)
    with pytest.raises(SessionError, match="I2C_NOT_NEGOTIATED"):
        session.send(I2cResponse(1, b""), 1000)


def test_i2c_request_cannot_be_sent_by_the_host():
    with pytest.raises(SessionError, match="UNEXPECTED_DIRECTION"):
        connected().send(I2cRequest(1, 68, 1, 6, b""), 1000)


def test_i2c_response_cannot_be_received_from_the_target():
    with pytest.raises(SessionError, match="UNEXPECTED_DIRECTION"):
        incoming(connected(), I2cResponse(1, b""))


def test_generic_send_cannot_bypass_request_correlation():
    session, _ = incoming(connected())
    with pytest.raises(SessionError, match="I2C_REQUEST_SEQ_REQUIRED"):
        session.send(I2cResponse(0, b"123456"), 1000)


def test_unknown_seq_cannot_complete_a_different_request():
    session, request = incoming(connected())
    with pytest.raises(SessionError, match="UNEXPECTED_I2C_RESPONSE"):
        session.reply_i2c(request.seq + 1, I2cResponse(0, b"123456"), 1000)
    assert session.pending_i2c == ((request.seq, 6),)


def test_duplicate_response_is_rejected():
    session, request = incoming(connected())
    session, reply = session.reply_i2c(request.seq, I2cResponse(0, b"123456"), 1000, t_ns=105)
    assert reply == Frame(request.seq, 105, I2cResponse(0, b"123456"))
    with pytest.raises(SessionError, match="UNEXPECTED_I2C_RESPONSE"):
        session.reply_i2c(request.seq, I2cResponse(0, b"123456"), 1000)


@pytest.mark.parametrize("read_len,data", [(0, b""), (2, b"ab"), (512, bytes(range(256)) * 2)])
def test_ok_reply_has_exact_read_length_and_does_not_consume_host_seq(read_len, data):
    session, request = incoming(connected(), I2cRequest(1, 68, 1, read_len, b"x"))
    previous = session
    session, reply = session.reply_i2c(request.seq, I2cResponse(0, data), 1000)
    assert reply.seq == request.seq and reply.payload.data == data
    assert session.next_seq == previous.next_seq and not session.pending_i2c
    assert previous.pending_i2c == ((request.seq, read_len),)  # Immutable predecessor.


@pytest.mark.parametrize("length", [0, 5, 7])
def test_wrong_ok_length_is_rejected_without_consuming_the_request(length):
    session, request = incoming(connected())
    with pytest.raises(SessionError, match="I2C_RESPONSE_LENGTH"):
        session.reply_i2c(request.seq, I2cResponse(0, bytes(length)), 1000)
    assert session.pending_i2c == ((request.seq, 6),)


@pytest.mark.parametrize("status", [1, 2])
def test_nak_and_timeout_complete_without_read_data(status):
    session, request = incoming(connected())
    session, reply = session.reply_i2c(request.seq, I2cResponse(status, b""), 1000)
    assert reply.payload == I2cResponse(status, b"") and not session.pending_i2c


def test_eight_open_requests_allow_out_of_order_replies_and_slot_reuse():
    session = connected()
    requests = []
    for _ in range(I2C_SLOT_COUNT):
        session, request = incoming(session)
        requests.append(request)
    assert len(session.pending_i2c) == 8
    for request in reversed(requests):
        session, reply = session.reply_i2c(request.seq, I2cResponse(1, b""), 1000)
        assert reply.seq == request.seq
    assert not session.pending_i2c
    session, _ = incoming(session)
    assert len(session.pending_i2c) == 1


def test_seq_wrap_cannot_reuse_an_occupied_request_seq():
    session, request = incoming(connected())
    session = replace(session, target_seq=(request.seq - 1) % 2**32)
    with pytest.raises(SessionError, match="I2C_SEQ_BUSY"):
        incoming(session)


def test_request_seq_can_wrap_to_zero():
    session, request = incoming(connected(base=2**32 - GPIO_COUNT - 1))
    assert request.seq == 0
    session, reply = session.reply_i2c(0, I2cResponse(1, b""), 1000)
    assert reply.seq == 0 and not session.pending_i2c


def test_timeout_notice_closes_only_its_related_request_and_releases_slot():
    session, first = incoming(connected())
    session, second = incoming(session)
    session, notice = incoming(session, Notice(2, 255, 0, first.seq))
    assert session.pending_i2c == ((second.seq, 6),) and session.expired_i2c == (first.seq,)
    assert session.target_seq == notice.seq and notice.seq != first.seq
    session, _ = incoming(session)
    assert len(session.pending_i2c) == 2


def test_known_late_reply_is_suppressed_without_a_session_error():
    session, request = incoming(connected())
    session, _ = incoming(session, Notice(2, 255, 0, request.seq))
    previous = session.next_seq
    session, reply = session.reply_i2c(request.seq, I2cResponse(0, b"123456"), 1000)
    assert reply is None and not session.pending_i2c and not session.expired_i2c
    assert session.next_seq == previous
    with pytest.raises(SessionError, match="UNEXPECTED_I2C_RESPONSE"):
        session.reply_i2c(request.seq, I2cResponse(0, b"123456"), 1000)


def test_timeout_notice_after_sent_reply_does_not_reopen_or_poison_the_session():
    session, request = incoming(connected())
    session, _ = session.reply_i2c(request.seq, I2cResponse(1, b""), 1000)
    session, _ = incoming(session, Notice(2, 255, 0, request.seq))
    assert not session.pending_i2c and not session.expired_i2c
    with pytest.raises(SessionError, match="UNEXPECTED_I2C_RESPONSE"):
        session.reply_i2c(request.seq, I2cResponse(1, b""), 1000)


def test_unknown_timeout_notice_is_accepted_as_observation_not_as_a_reply():
    session, request = incoming(connected())
    session, _ = incoming(session, Notice(2, 255, 0, 999))
    assert session.pending_i2c == ((request.seq, 6),) and not session.expired_i2c


def test_timeout_history_is_bounded_even_if_the_shell_never_steps_queued_requests():
    session = connected()
    for _ in range(100):
        session, request = incoming(session)
        session, _ = incoming(session, Notice(2, 255, 0, request.seq))
    assert not session.pending_i2c and len(session.expired_i2c) == 8


@pytest.mark.parametrize("capabilities", [0, 3])
def test_timeout_notice_requires_i2c_not_gpio(capabilities):
    with pytest.raises(SessionError, match="NOTICE_NOT_NEGOTIATED"):
        incoming(connected(capabilities), Notice(2, 255, 0, 99))


def test_timeout_notice_is_legal_without_gpio_when_i2c_is_negotiated():
    session, request = incoming(connected(CAP_I2C))
    session, _ = incoming(session, Notice(2, 255, 0, request.seq))
    assert not session.pending_i2c


@pytest.mark.parametrize("notice", [False, True])
def test_reset_and_new_sessions_discard_all_i2c_bookkeeping(notice):
    session, request = incoming(connected())
    if notice:
        session, _ = incoming(session, Notice(2, 255, 0, request.seq))
    for fresh in (session.reset(), Session()):
        assert not fresh.pending_i2c and not fresh.expired_i2c and not fresh.hello_sent
        assert fresh == Session()
    with pytest.raises(SessionError, match="UNEXPECTED_I2C_RESPONSE"):
        connected().reply_i2c(request.seq, I2cResponse(1, b""), 1000)


def test_i2c_cannot_precede_the_mandatory_gpio_snapshot():
    session, _ = Session().send(Hello(2, GPIO_COUNT, PWM_RANGE, 31), 0)
    session = session.receive(Frame(71, 100, Hello(1, GPIO_COUNT, PWM_RANGE, 7)), 1000)
    with pytest.raises(SessionError, match="SNAPSHOT_ORDER"):
        incoming(session)


def test_sync_reply_does_not_close_or_count_as_an_i2c_reply_even_when_seq_collides():
    session, request = incoming(connected())
    session = replace(session, next_seq=request.seq)
    session, sync = session.send(TimeSync(0, 1000), 1000)
    session = session.receive(Frame(sync.seq, 200, TimeSync(1, 1000)), 1100)
    assert session.pending_i2c == ((request.seq, 6),)
    session, reply = session.reply_i2c(request.seq, I2cResponse(1, b""), 1100)
    assert reply.seq == sync.seq and session.next_seq == sync.seq + 1
