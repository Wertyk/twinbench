"""Target completions retire only host correlation and suppress late replies."""

from dataclasses import replace

import pytest

from twinbench_core.link import I2cResponse
from twinbench_core.session import I2C_HISTORY_LIMIT, Session

from .test_session_i2c import connected, incoming


def test_target_completion_is_immutable_and_preserves_other_session_state():
    original, first = incoming(connected())
    original, second = incoming(original)
    updated = original.target_completed_i2c(first.seq)
    assert updated == replace(original, pending_i2c=((second.seq, 6),), expired_i2c=(first.seq,))
    assert original.pending_i2c == ((first.seq, 6), (second.seq, 6)) and not original.expired_i2c
    suppressed, reply = updated.reply_i2c(first.seq, I2cResponse(0, b"123456"), 1000)
    assert reply is None and suppressed.pending_i2c == ((second.seq, 6),)
    completed, reply = suppressed.reply_i2c(second.seq, I2cResponse(0, b"abcdef"), 1000)
    assert reply.seq == second.seq and not completed.pending_i2c
    assert completed.next_seq == original.next_seq


def test_target_completion_unknown_or_repeated_is_a_noop():
    session, request = incoming(connected())
    assert session.target_completed_i2c(request.seq + 1) is session
    completed = session.target_completed_i2c(request.seq)
    assert completed.target_completed_i2c(request.seq) is completed
    assert Session().target_completed_i2c(0) == Session()


def test_target_completion_history_is_bounded_and_does_not_reopen_old_seq():
    session = connected()
    retired = []
    for _ in range(3 * I2C_HISTORY_LIMIT):
        session, request = incoming(session)
        session = session.target_completed_i2c(request.seq)
        retired.append(request.seq)
        assert not session.pending_i2c and len(session.expired_i2c) <= I2C_HISTORY_LIMIT
    assert session.expired_i2c == tuple(retired[-I2C_HISTORY_LIMIT:])
    assert session.target_completed_i2c(retired[0]) is session
    assert session.reset() == Session()


def test_target_completion_accepts_wrapped_zero_sequence():
    session, request = incoming(replace(connected(), target_seq=2**32 - 1))
    assert request.seq == 0
    session = session.target_completed_i2c(0)
    assert session.expired_i2c == (0,) and not session.pending_i2c
    _, reply = session.reply_i2c(0, I2cResponse(1, b""), 1000)
    assert reply is None


@pytest.mark.parametrize("seq", [-1, 2**32, True, 1.5])
def test_target_completion_rejects_invalid_seq(seq):
    with pytest.raises(ValueError, match="SEQ"):
        Session().target_completed_i2c(seq)
