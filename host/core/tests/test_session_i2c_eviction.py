"""Host correlation bounds do not assert target slot occupancy."""

from dataclasses import replace

import pytest

from twinbench_core.link import I2cRequest, I2cResponse, Notice
from twinbench_core.session import I2C_HISTORY_LIMIT, I2C_PENDING_LIMIT, Session, SessionError

from .test_session_i2c import connected, incoming


def full_pending(*, base=71):
    session, requests = connected(base=base), []
    for length in range(I2C_PENDING_LIMIT):
        session, request = incoming(session, I2cRequest(1, 68, 1, length, b"x"))
        requests.append(request)
    return session, requests


def test_overflow_evicts_oldest_and_retained_requests_still_reply_out_of_order():
    previous, requests = full_pending()
    session, newest = incoming(previous)
    assert previous.pending_i2c == tuple((f.seq, f.payload.read_len) for f in requests)
    assert session.pending_i2c == (*previous.pending_i2c[1:], (newest.seq, newest.payload.read_len))
    assert session.expired_i2c == (requests[0].seq,)
    assert session.target_seq == newest.seq and session.next_seq == previous.next_seq
    for request in reversed([*requests[1:], newest]):
        session, reply = session.reply_i2c(request.seq, I2cResponse(0, bytes(request.payload.read_len)), 1000)
        assert reply.seq == request.seq
    assert not session.pending_i2c


def test_eviction_uses_receive_order_across_seq_wrap_including_zero():
    session, requests = full_pending(base=2**32 - 30)
    assert [f.seq for f in requests[:3]] == [2**32 - 1, 0, 1]
    for oldest in requests[:2]:
        session, _ = incoming(session)
        assert oldest.seq not in dict(session.pending_i2c)
        assert session.expired_i2c[-1] == oldest.seq
        session, reply = session.reply_i2c(oldest.seq, I2cResponse(1, b""), 1000)
        assert reply is None


@pytest.mark.parametrize("response", [I2cResponse(0, b""), I2cResponse(1, b""), I2cResponse(2, b"")])
def test_evicted_reply_is_suppressed_once_like_a_timeout_notice(response):
    session, requests = full_pending()
    session, _ = incoming(session)
    previous = session
    session, reply = session.reply_i2c(requests[0].seq, response, 1000)
    assert reply is None and not session.expired_i2c
    assert session.pending_i2c == previous.pending_i2c and session.next_seq == previous.next_seq
    with pytest.raises(SessionError, match="UNEXPECTED_I2C_RESPONSE"):
        session.reply_i2c(requests[0].seq, response, 1000)


def test_pending_and_shared_timeout_eviction_history_stay_bounded_without_replies():
    session, requests = full_pending()
    expired = []
    for index in range(100):
        expired.append(session.pending_i2c[0][0])
        session, _ = incoming(session)
        if index % 2 == 0:
            expired.append(session.pending_i2c[0][0])
            session, _ = incoming(session, Notice(2, 255, 0, expired[-1]))
            session, _ = incoming(session)
        assert len(session.pending_i2c) == I2C_PENDING_LIMIT
        assert session.expired_i2c == tuple(expired[-I2C_HISTORY_LIMIT:])
    assert requests[0].seq not in session.expired_i2c


def test_timeout_notice_after_eviction_preserves_other_requests_and_late_suppression():
    session, requests = full_pending()
    session, _ = incoming(session)
    before = session
    session, _ = incoming(session, Notice(2, 255, 0, requests[0].seq))
    assert session.pending_i2c == before.pending_i2c and session.expired_i2c == before.expired_i2c
    session, reply = session.reply_i2c(requests[0].seq, I2cResponse(1, b""), 1000)
    assert reply is None


def test_input_notice_with_evicted_related_seq_does_not_close_an_i2c_request():
    session, requests = full_pending()
    session, _ = incoming(session)
    before = session
    session, _ = incoming(session, Notice(1, 0, 0, requests[1].seq))
    assert session.pending_i2c == before.pending_i2c and session.expired_i2c == before.expired_i2c


def test_reused_evicted_seq_clears_tombstone_and_can_reply_normally():
    session, requests = full_pending()
    session, _ = incoming(session)
    session = replace(session, target_seq=requests[0].seq - 1)
    session, reused = incoming(session)
    assert reused.seq == requests[0].seq and reused.seq not in session.expired_i2c
    session, reply = session.reply_i2c(reused.seq, I2cResponse(0, b"123456"), 1000)
    assert reply.payload == I2cResponse(0, b"123456")


def test_reset_discards_both_evicted_and_pending_requests():
    session, _ = full_pending()
    session, _ = incoming(session)
    assert session.expired_i2c and session.pending_i2c
    assert session.reset() == Session()
