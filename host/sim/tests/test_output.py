"""Live readers retain ordered evidence; only a stalled reader loses records."""

import fcntl
import logging
import os
import select
import threading
from time import monotonic

from twinbench.output import QueuedLog

from .test_sim_output import _fill_pipe


def test_log_counts_drops_reports_recovery_without_changing_flags(monkeypatch):
    read_fd, write_fd = os.pipe()
    stalled, recovered = threading.Event(), threading.Event()
    try:
        _fill_pipe(write_fd)
        original_flags = fcntl.fcntl(write_fd, fcntl.F_GETFL)
        with os.fdopen(write_fd, "w", closefd=False) as stream:
            log = QueuedLog(stream, capacity=2)
            write = log._write

            def observed_write(fd, data):
                write(fd, data)
                if data == b"blocked\n":
                    stalled.set()
                if data == b"last\n":
                    recovered.set()

            monkeypatch.setattr(log, "_write", observed_write)
            with log:
                started = monotonic()
                log("blocked")
                log("pending 1")
                log("pending 2")
                assert stalled.wait(4)
                assert monotonic() - started >= log.stall_timeout
                deadline = monotonic() + 1
                while log.dropped < 3:
                    log._worker.join(max(0, min(0.01, deadline - monotonic())))
                    assert monotonic() < deadline
                assert log.dropped == log.unreported == 3
                assert fcntl.fcntl(write_fd, fcntl.F_GETFL) == original_flags
                while select.select([read_fd], [], [], 0)[0]:
                    os.read(read_fd, 4096)
                logging.getLogger("uvicorn.error").warning("queued warning")
                log("last")
                assert recovered.wait(1)
                assert log.unreported == 0 and log.dropped == 3
            assert not log.finish()
            assert log.loss_lines() == [
                "LOG_DROPPED count=3 reason=stdout_backpressure",
                "OUTPUT_INCOMPLETE dropped=3 verdict=INCONCLUSIVE",
            ]
            assert os.read(read_fd, 4096).splitlines() == [
                b"LOG_DROPPED count=3 reason=stdout_backpressure",
                b"WARNING queued warning",
                b"last",
            ]
            assert fcntl.fcntl(write_fd, fcntl.F_GETFL) == original_flags
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_slow_live_reader_receives_every_line_in_order_at_memory_limit(monkeypatch):
    read_fd, write_fd = os.pipe()
    changed = threading.Condition()
    pressure = 0
    submitted = False
    errors = []
    lines = [f"{i:06d} " + "x" * 890 for i in range(600)]
    expected = ("\n".join(lines) + "\n").encode()
    producer = None
    try:
        with os.fdopen(write_fd, "w", closefd=False) as stream:
            log = QueuedLog(stream, capacity=2)
            put = log._queue.put

            def observed_put(*args, **kwargs):
                nonlocal pressure
                if log._queue.full():
                    with changed:
                        pressure += 1
                        changed.notify_all()
                return put(*args, **kwargs)

            monkeypatch.setattr(log._queue, "put", observed_put)

            def produce():
                nonlocal submitted
                try:
                    with log:
                        for line in lines:
                            log(line)
                except Exception as error:
                    errors.append(error)
                finally:
                    with changed:
                        submitted = True
                        changed.notify_all()

            producer = threading.Thread(target=produce)
            producer.start()
            received = b""
            seen = 0
            deadline = monotonic() + 8
            while len(received) < len(expected):
                # Pause the reader until another burst fills the tiny queue.
                with changed:
                    assert changed.wait_for(
                        lambda seen=seen: pressure > seen or submitted, max(0, deadline - monotonic())
                    )
                    seen = pressure
                remaining = deadline - monotonic()
                assert remaining > 0 and select.select([read_fd], [], [], remaining)[0], (
                    len(received),
                    len(expected),
                    log.dropped,
                )
                received += os.read(read_fd, 4096)
            producer.join(max(0, deadline - monotonic()))
            assert not producer.is_alive() and not errors
            assert log.finish() and log.dropped == 0 and not log.loss_lines()
            assert pressure > 1 and received == expected and b"LOG_DROPPED" not in received
            assert os.get_blocking(write_fd)
    finally:
        os.close(read_fd)
        if producer is not None:
            producer.join(4)
        os.close(write_fd)


def test_reader_pause_beyond_stall_threshold_uses_available_buffer(monkeypatch):
    read_fd, write_fd = os.pipe()
    paused = threading.Event()
    original_select = select.select
    try:
        _fill_pipe(write_fd)
        with os.fdopen(write_fd, "w", closefd=False) as stream:
            log = QueuedLog(stream, capacity=4)

            def observed_select(read, write, errors, timeout):
                result = original_select(read, write, errors, timeout)
                if write == [log.fd] and not result[1] and timeout > 1:
                    paused.set()
                return result

            monkeypatch.setattr(select, "select", observed_select)
            with log:
                log("retained")
                assert paused.wait(4)
                assert log.dropped == 0
                log("last")
                received = b""
                deadline = monotonic() + 2
                while not received.endswith(b"retained\nlast\n"):
                    remaining = deadline - monotonic()
                    assert remaining > 0 and original_select([read_fd], [], [], remaining)[0]
                    received += os.read(read_fd, 4096)
            assert log.finish() and log.loss_lines() == []
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_broken_pipe_counts_every_unwritten_record_as_incomplete():
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    with os.fdopen(write_fd, "w") as stream:
        with QueuedLog(stream, capacity=2) as log:
            for index in range(10):
                log(f"record {index}")
        assert not log.finish()
        assert log.dropped == 10 and log.stalled_dropped == 0
        assert log.issue.startswith("LOG_WRITE_FAILED: BrokenPipeError")
        assert not any(line.startswith("LOG_DROPPED") for line in log.loss_lines())
        assert log.loss_lines()[-1] == "OUTPUT_INCOMPLETE dropped=10 verdict=INCONCLUSIVE"


def test_close_retains_an_offer_already_accepted_by_another_thread(monkeypatch):
    read_fd, write_fd = os.pipe()
    entered, release = threading.Event(), threading.Event()
    producer = None
    errors = []
    try:
        with os.fdopen(write_fd, "w", closefd=False) as stream:
            log = QueuedLog(stream, capacity=2)
            put = log._queue.put

            def paused_put(*args, **kwargs):
                entered.set()
                assert release.wait(2)
                return put(*args, **kwargs)

            monkeypatch.setattr(log._queue, "put", paused_put)

            def produce():
                try:
                    log("accepted before close")
                except Exception as error:
                    errors.append(error)

            with log:
                producer = threading.Thread(target=produce)
                producer.start()
                assert entered.wait(1)
            release.set()
            producer.join(1)
            assert not producer.is_alive() and not errors
            assert log.finish() and log.loss_lines() == []
            assert select.select([read_fd], [], [], 1)[0]
            assert os.read(read_fd, 4096) == b"accepted before close\n"
    finally:
        release.set()
        if producer is not None:
            producer.join(2)
        os.close(read_fd)
        os.close(write_fd)


def test_blocked_log_writer_does_not_extend_shutdown_deadline(monkeypatch):
    read_fd, write_fd = os.pipe()
    blocked, release = threading.Event(), threading.Event()
    try:
        with os.fdopen(write_fd, "w", closefd=False) as stream:
            log = QueuedLog(stream, close_timeout=0.05)

            def write(fd, data):
                blocked.set()
                assert release.wait(2)

            monkeypatch.setattr(log, "_write", write)
            with log:
                log("blocked")
                assert blocked.wait(1)
                start = monotonic()
            assert monotonic() - start < 0.5
            assert log._worker.is_alive() and os.get_blocking(write_fd)
            release.set()
            log._worker.join(1)
            assert not log._worker.is_alive()
    finally:
        release.set()
        os.close(read_fd)
        os.close(write_fd)
