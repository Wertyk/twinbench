"""Deferred queue occupancy follows target time, independently of pin faults."""

import pytest

from twinbench_core.link import Fault, Frame, GpioIn, GpioOut, Notice, TimeSync
from twinbench_core.session import GPIO_INPUT_WINDOW, SessionError

from .test_session import connected


@pytest.mark.parametrize("kind", [2, 3])  # STUCK_HIGH, DISCONNECT (LINK v1).
@pytest.mark.parametrize("sync", [False, True])
def test_faulted_encoder_releases_other_device_at_due_time_without_notice(kind, sync):
    session = connected(capabilities=31)
    session, _ = session.send(Fault(1, 18, 0, kind), 1000)
    session, first = session.input(GpioIn(18, 0), 1000, t_ns=200, scheduled=True)
    session, _ = session.input(GpioIn(2, 0), 1000, t_ns=250, scheduled=True)
    assert len(session.pending_gpio) == GPIO_INPUT_WINDOW
    for stamp in (199, 200):
        if sync:
            session, request = session.send(TimeSync(0, 1000 + stamp), 1000 + stamp)
            frame = Frame(request.seq, stamp, TimeSync(1, request.payload.host_ns))
        else:
            frame = Frame(session.target_seq + 1, stamp, GpioOut(5, 0, 0, 0))
        session = session.receive(frame, 2000)
        session, sent = session.drain_inputs(2000)
        if stamp < first[0].t_ns:
            assert not sent and session.pending_gpio == first
        else:
            assert [(f.t_ns, f.payload) for f in sent] == [(250, GpioIn(2, 0))]


def test_silent_target_is_probed_at_bounded_intervals_and_wait_has_deadline():
    session = connected()
    session, _ = session.input(GpioIn(18, 0), 1000, t_ns=200)
    check, deadline = session.input_check_ns, session.input_deadline_ns
    assert 1000 < check < deadline
    unchanged, probe = session.check_inputs(check - 1)
    assert unchanged == session and not probe
    session, probe = session.check_inputs(check)
    assert probe
    session, request = session.send(TimeSync(0, check), check)
    session, probe = session.check_inputs(session.input_check_ns)
    assert not probe  # Never overlap an unanswered TIME_SYNC.
    with pytest.raises(SessionError, match=r"GPIO_INPUT_TIMEOUT:.*due_ns=200.*target_ns=100"):
        session.check_inputs(deadline)
    assert session.pending_sync == (request.seq, check)


def test_sync_replies_with_frozen_target_time_do_not_renew_deadline():
    session = connected()
    session, _ = session.input(GpioIn(18, 0), 1000, t_ns=200)
    deadline = session.input_deadline_ns
    for _ in range(3):
        check = session.input_check_ns
        session, probe = session.check_inputs(check)
        assert probe
        session, request = session.send(TimeSync(0, check), check)
        session = session.receive(Frame(request.seq, 199, TimeSync(1, check)), check + 1)
        assert session.input_deadline_ns == deadline
    with pytest.raises(SessionError, match="GPIO_INPUT_TIMEOUT"):
        session.check_inputs(deadline)


def test_deadline_allows_future_due_time_and_reset_discards_timer_state():
    session = connected()
    session, _ = session.send(TimeSync(0, 1000), 1000)
    session = session.receive(Frame(1, 200, TimeSync(1, 1000)), 1000)
    session, _ = session.input(GpioIn(18, 0), 1000, t_ns=20_000_000_200)
    assert session.input_deadline_ns > 20_000_001_000
    reset = session.reset()
    assert reset.input_check_ns is None and reset.input_deadline_ns is None


def test_host_estimate_and_unvalidated_target_time_cannot_release_window():
    session = connected()
    session, first = session.input(GpioIn(18, 0), 1000, t_ns=200, scheduled=True)
    session, _ = session.input(GpioIn(2, 0), 1000, t_ns=250, scheduled=True)
    # Even the matching notice cannot certify application before the deadline.
    session = session.receive(Frame(session.target_seq + 1, 199, Notice(1, 18, 0, first[0].seq)), 2000)
    session, sent = session.drain_inputs(2_000_000_000)
    assert not sent and session.pending_gpio == first
    with pytest.raises(SessionError, match="SEQ_GAP"):
        session.receive(Frame(session.target_seq + 2, 300, GpioOut(5, 0, 0, 0)), 2000)
    assert session.pending_gpio == first


def test_recent_manual_sync_limits_probes_and_empty_window_needs_no_timer():
    session = connected()
    session, first = session.input(GpioIn(18, 0), 1000, t_ns=200)
    check = session.input_check_ns
    session, request = session.send(TimeSync(0, check - 1), check - 1)
    session = session.receive(Frame(request.seq, 199, TimeSync(1, check - 1)), check)
    session, probe = session.check_inputs(check)
    assert not probe
    session = session.receive(Frame(session.target_seq + 1, first[0].t_ns, GpioOut(5, 0, 0, 0)), check)
    assert not session.pending_gpio
    assert session.input_check_ns is None and session.input_deadline_ns is None
    assert session.check_inputs(2**63) == (session, False)
