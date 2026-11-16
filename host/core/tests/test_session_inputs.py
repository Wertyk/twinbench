"""Session-wide input backpressure with deterministic target application evidence."""

from dataclasses import replace

import pytest

from twinbench_core.link import Fault, Frame, GpioIn, Notice, TimeSync
from twinbench_core.models import RotaryEncoder, RotaryEncoderState, Rotate
from twinbench_core.session import GPIO_INPUT_WINDOW, Session

from .test_session import connected


def applied(session, sent, *, late=7):
    notice = Frame(
        (session.target_seq + 1) % 2**32,
        max(session.target_ns, sent.t_ns + late),
        Notice(1, sent.payload.pin, sent.payload.level, sent.seq),
    )
    return session.receive(notice, 1000), notice


@pytest.mark.parametrize("turns", [3, 5])
@pytest.mark.parametrize("direction,sign", [("cw", 1), ("ccw", -1)])
def test_fast_maximum_rotations_keep_window_order_timestamps_and_position(turns, direction, sign):
    model, state, session = RotaryEncoder(), RotaryEncoderState(), connected()
    expected, sent = [], []
    for turn in range(turns):
        state, effects = model.step(state, Rotate(16, direction), 100 + turn)
        for effect in effects:
            expected.append((effect.due_ns, effect.payload))
            session, frames = session.input(effect.payload, 1000, t_ns=effect.due_ns, scheduled=True)
            sent.extend(frames)
            assert len(session.pending_gpio) <= GPIO_INPUT_WINDOW
    assert len(sent) == GPIO_INPUT_WINDOW == 1
    assert state.position == 0
    for index in range(turns * 64):
        session, notice = applied(session, sent[index])
        state, _ = model.step(state, notice, notice.t_ns)
        session, frames = session.drain_inputs(1000)
        sent.extend(frames)
        assert len(session.pending_gpio) <= GPIO_INPUT_WINDOW
        assert state.position == sign * ((index + 1) // 4)
    assert [(f.t_ns, f.payload) for f in sent] == expected
    assert state.position == sign * turns * 16
    assert not session.pending_gpio and not session.queued_gpio


def test_other_future_devices_share_window_and_due_inputs_bypass_it():
    session = connected()
    session, first = session.input(GpioIn(18, 0), 1000, t_ns=200)
    session, second = session.input(GpioIn(5, 1), 1000, t_ns=300)
    assert not second and len(session.pending_gpio) == 1
    # A known target timestamp cannot occupy the shell's future-input queue.
    session, button = session.input(GpioIn(27, 0), 1000, t_ns=session.target_ns)
    session, _ = applied(session, button[0])
    assert session.pending_gpio == first
    session, _ = applied(session, first[0])
    session, second = session.drain_inputs(1000)
    assert second[0].payload == GpioIn(5, 1)
    assert second[0].t_ns == 300


def test_late_waveform_submission_cannot_overtake_an_already_queued_edge():
    session = connected()
    session, first = session.input(GpioIn(18, 0), 1000, t_ns=200, scheduled=True)
    session, _ = session.input(GpioIn(17, 0), 1000, t_ns=210, scheduled=True)
    session, _ = applied(session, first[0], late=1000)
    # Backpressure delayed effect submission beyond all three target deadlines.
    session, frames = session.input(GpioIn(18, 1), 1000, t_ns=220, scheduled=True)
    assert [(f.t_ns, f.payload) for f in frames] == [(210, GpioIn(17, 0))]
    assert session.queued_gpio == ((220, GpioIn(18, 1)),)
    session, _ = applied(session, frames[0])
    session, frames = session.drain_inputs(1000)
    assert [(f.t_ns, f.payload) for f in frames] == [(220, GpioIn(18, 1))]


@pytest.mark.parametrize("kind,pin,seq", [(1, 18, 0), (1, 17, 1), (2, 255, 1)])
def test_unrelated_notices_and_time_sync_before_due_never_release_window(kind, pin, seq):
    session = connected(capabilities=7)
    session, sent = session.input(GpioIn(18, 0), 1000, t_ns=200)
    session, _ = session.input(GpioIn(17, 0), 1000, t_ns=250)
    session = session.receive(Frame(session.target_seq + 1, 198, Notice(kind, pin, 0, seq)), 1000)
    assert session.pending_gpio == sent
    session, request = session.send(TimeSync(0, 1000), 1000)
    session = session.receive(Frame(request.seq, 199, TimeSync(1, 1000)), 1100)
    session, frames = session.drain_inputs(1100)
    assert not frames and session.pending_gpio == sent
    session, request = session.send(TimeSync(0, 1100), 1100)
    session = session.receive(Frame(request.seq, 400, TimeSync(1, 1100)), 1200)
    assert not session.pending_gpio
    session, frames = session.drain_inputs(1200)
    assert frames[0].t_ns == 250  # Retain deadlines even when transport is late.


def test_fault_clear_can_pass_window_and_only_application_resumes_it():
    session = connected(capabilities=31)
    session, first = session.input(GpioIn(18, 0), 1000, t_ns=200)
    session, _ = session.input(GpioIn(17, 0), 1000, t_ns=250)
    for kind in (1, 0):
        session, frame = session.send(Fault(1, 18, 0, kind), 1000, t_ns=100)
        assert isinstance(frame.payload, Fault)
        assert session.pending_gpio == first
    session, _ = applied(session, first[0], late=1000)
    session, frames = session.drain_inputs(1000)
    assert frames[0].payload == GpioIn(17, 0)


def test_reset_discards_queued_inputs_and_wrap_cannot_alias_local_notice():
    session = replace(connected(), next_seq=2**32 - 1)
    session, first = session.input(GpioIn(18, 0), 1000, t_ns=200)
    session, _ = session.input(GpioIn(17, 0), 1000, t_ns=300)
    session, _ = applied(session, first[0])
    session, second = session.drain_inputs(1000)
    assert second[0].seq == 1
    session = session.receive(Frame(session.target_seq + 1, 299, Notice(1, 17, 0, 0)), 1000)
    assert session.pending_gpio == second
    assert session.reset() == Session()
