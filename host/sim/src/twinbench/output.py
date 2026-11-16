"""Ordered CLI evidence with bounded memory and a stalled-reader deadline."""

import logging
import os
import queue
import select
import threading
import time
from collections.abc import Callable
from typing import TextIO

from twinbench.signals import ShutdownSignals

MAX_LOG_BYTES = 1024
LOG_QUEUE_SIZE = 16384
LOG_CLOSE_TIMEOUT = 0.1
LOG_STALL_TIMEOUT = 3.0
FINAL_OUTPUT_TIMEOUT = 2.0


def _wait_output(
    done: Callable[[float], bool],
    signals: ShutdownSignals | None,
    *,
    progress: Callable[[], int] = lambda: 0,
    timeout: float = FINAL_OUTPUT_TIMEOUT,
) -> bool:
    previous = progress()
    deadline = time.monotonic() + timeout
    while True:
        if done(0.02):
            return True
        current = progress()
        if current != previous:
            previous = current
            deadline = time.monotonic() + timeout
        if (signals is not None and signals.requested) or time.monotonic() >= deadline:
            return False
        done(min(0.02, max(0, deadline - time.monotonic())))


def write_final_lines(lines: list[str], *, fd: int = 1, signals: ShutdownSignals | None = None) -> bool:
    """Bound final writes without changing inherited file-description flags."""
    completed = threading.Event()
    errors: list[OSError] = []
    progress = 0

    def write() -> None:
        nonlocal progress
        try:
            for line in lines:
                data = (line + "\n").encode("utf-8", errors="replace")
                while data:
                    count = os.write(fd, data)
                    if count == 0:
                        raise OSError("zero-byte final output write")
                    data = data[count:]
                    progress += count
        except OSError as error:
            errors.append(error)
        finally:
            completed.set()

    threading.Thread(target=write, name="twinbench-final", daemon=True).start()
    success = _wait_output(completed.wait, signals, progress=lambda: progress)
    if errors:
        raise errors[0]
    return success


class _LogHandler(logging.Handler):
    def __init__(self, output: QueuedLog) -> None:
        super().__init__()
        self.output = output
        self.setFormatter(logging.Formatter("%(levelname)s %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        self.output.error(self.format(record))


class QueuedLog:
    """Keep bursts lossless; apply backpressure at the memory limit until a write stalls."""

    def __init__(
        self,
        stream: TextIO,
        stderr: TextIO | None = None,
        *,
        capacity: int = LOG_QUEUE_SIZE,
        close_timeout: float = LOG_CLOSE_TIMEOUT,
        stall_timeout: float = LOG_STALL_TIMEOUT,
    ) -> None:
        if capacity < 1:
            raise ValueError("Log queue capacity must be positive")
        if stall_timeout <= 0:
            raise ValueError("Log stall timeout must be positive")
        self.fd = os.dup(stream.fileno())
        self.error_fd = os.dup(stderr.fileno()) if stderr is not None else self.fd
        if self.error_fd != self.fd and os.fstat(self.fd) == os.fstat(self.error_fd):
            os.close(self.error_fd)
            self.error_fd = self.fd
        self.close_timeout = close_timeout
        self.stall_timeout = stall_timeout
        self.dropped = 0
        self.unreported = 0
        self.stalled_dropped = 0
        self.issue: str | None = None
        self._queue: queue.Queue[tuple[int, bytes]] = queue.Queue(capacity)
        self._lock = threading.Lock()
        self._closed = False
        self._producers = 0
        self._failed: set[int] = set()
        self._stalled: set[int] = set()
        self._progress = 0
        self._loggers: list[tuple[logging.Logger, list[logging.Handler], bool, int]] = []
        self._worker = threading.Thread(target=self._run, name="twinbench-log", daemon=True)

    def __enter__(self) -> QueuedLog:
        handler = _LogHandler(self)
        for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
            logger = logging.getLogger(name)
            self._loggers.append((logger, logger.handlers[:], logger.propagate, logger.level))
            logger.handlers = [handler]
            logger.propagate = False
            logger.setLevel(logging.WARNING)
        self._worker.start()
        return self

    def __exit__(self, *_: object) -> None:
        with self._lock:
            self._closed = True
        self._worker.join(self.close_timeout)
        for logger, handlers, propagate, level in self._loggers:
            logger.handlers, logger.propagate = handlers, propagate
            logger.setLevel(level)

    def finish(self) -> bool:
        """Drain live readers; each stalled destination has its own write deadline."""

        def done(timeout: float) -> bool:
            self._worker.join(timeout)
            return not self._worker.is_alive()

        drained = _wait_output(
            done, None, progress=lambda: self._progress, timeout=self.stall_timeout + self.close_timeout + 0.1
        )
        if not drained:
            self.issue = "LOG_DRAIN_STALLED verdict=INCONCLUSIVE"
        return drained and self.issue is None and self.dropped == 0

    def loss_lines(self) -> list[str]:
        """Repeat loss totals on independent stderr, including an unrecovered stall."""
        lines = []
        if self.stalled_dropped:
            lines.append(f"LOG_DROPPED count={self.stalled_dropped} reason=stdout_backpressure")
        if self.issue is not None:
            lines.append(self.issue)
        if self.dropped or self.issue:
            lines.append(f"OUTPUT_INCOMPLETE dropped={self.dropped} verdict=INCONCLUSIVE")
        return lines

    def _offer(self, fd: int, message: str) -> None:
        data = message.encode("utf-8", errors="replace")
        if len(data) >= MAX_LOG_BYTES:
            data = data[: MAX_LOG_BYTES - 16] + b"...[truncated]"
        with self._lock:
            if self._closed:
                raise RuntimeError("Log is closed")
            self._producers += 1
        try:
            # Queue.get frees a slot within the write deadline, even on an unread pipe.
            progress = self._progress
            deadline = time.monotonic() + self.stall_timeout + self.close_timeout + 0.1
            while True:
                try:
                    self._queue.put((fd, data + b"\n"), timeout=0.02)
                    return
                except queue.Full as error:
                    if self._progress != progress:
                        progress = self._progress
                        deadline = time.monotonic() + self.stall_timeout + self.close_timeout + 0.1
                    if time.monotonic() >= deadline:
                        raise OSError("Log writer did not release queue capacity before its deadline") from error
        finally:
            with self._lock:
                self._producers -= 1

    def __call__(self, message: str) -> None:
        self._offer(self.fd, message)

    def error(self, message: str) -> None:
        self._offer(self.error_fd, message)

    def _write_bytes(self, fd: int, data: bytes) -> bool:
        if fd in self._failed:
            return False
        deadline = time.monotonic() + (0 if fd in self._stalled else self.stall_timeout)
        try:
            while data:
                remaining = deadline - time.monotonic()
                wait = 0 if fd in self._stalled else max(0.02, remaining)
                if not select.select([], [fd], [], wait)[1]:
                    if time.monotonic() >= deadline and (fd in self._stalled or self._closed or self._queue.full()):
                        self._stalled.add(fd)
                        return False
                    continue
                written = os.write(fd, data)
                if written == 0:
                    raise OSError("zero-byte log write")
                data = data[written:]
                self._progress += written
                self._stalled.discard(fd)
                deadline = time.monotonic() + self.stall_timeout
        except OSError as error:
            self._failed.add(fd)
            self._stalled.discard(fd)
            with self._lock:
                self.issue = f"LOG_WRITE_FAILED: {type(error).__name__}: {error}"
            return False
        return True

    def _write(self, fd: int, data: bytes) -> None:
        if not self._write_bytes(fd, data):
            with self._lock:
                self.dropped += 1
                if fd not in self._stalled:
                    return
                self.stalled_dropped += 1
                self.unreported += 1

    def _run(self) -> None:
        try:
            while True:
                try:
                    item = self._queue.get(timeout=0.02)
                except queue.Empty:
                    with self._lock:
                        if self._closed and not self._producers:
                            return
                    continue
                with self._lock:
                    count = self.unreported
                if count and self._write_bytes(
                    self.fd, f"LOG_DROPPED count={count} reason=stdout_backpressure\n".encode()
                ):
                    with self._lock:
                        self.unreported -= count
                self._write(*item)
                self._progress += 1
        finally:
            for fd in {self.fd, self.error_fd}:
                os.close(fd)
