"""Signal-aware work, bounded cleanup and report protection for the matrix."""

import asyncio
import signal
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from twinbench.signals import ShutdownSignals

_current: ContextVar[MatrixInterrupts | None] = ContextVar("matrix_interrupts", default=None)


class MatrixInterrupts:
    def __init__(self):
        self.signals = ShutdownSignals()
        self.stop: Callable[[], object] = self._interrupt
        self.delivered = False
        self.depth = 0
        self.guest_attempted = False
        self.probes: set[str] = set()
        self.report: dict[str, Any] | None = None
        self.selected: list[dict[str, Any]] = []

    @property
    def requested(self):
        return self.signals.requested

    def _interrupt(self):
        raise KeyboardInterrupt

    def dispatch(self):
        if not self.depth and not self.delivered:
            self.delivered = True
            stop = self.stop
            stop()

    def checkpoint(self):
        if self.requested and not self.depth:
            self.delivered = True
            raise KeyboardInterrupt

    def __enter__(self):
        self.previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
        self.token = _current.set(self)
        self.signals.install()
        self.signals.bind(self.dispatch)
        return self

    def __exit__(self, *_):
        self.signals.bind(None)
        for sig, handler in self.previous.items():
            signal.signal(sig, handler)
        _current.reset(self.token)


def control():
    return _current.get()


def checkpoint():
    current = control()
    if current is not None:
        current.checkpoint()


@contextmanager
def protected():
    current = control()
    if current is not None:
        current.depth += 1
    try:
        yield
    finally:
        if current is not None:
            current.depth -= 1


def run_async(coroutine) -> Any:
    current = control()
    if current is None or current.depth:
        return asyncio.run(coroutine)

    previous = current.stop
    # During loop setup/teardown, remember the request without raising inside
    # asyncio internals. Once armed, wake the selector as well as canceling.
    current.stop = lambda: None

    async def run():
        task = asyncio.create_task(coroutine)
        loop = asyncio.get_running_loop()
        current.stop = lambda: loop.call_soon_threadsafe(task.cancel)
        if current.requested:
            task.cancel()
        try:
            try:
                return await task
            except asyncio.CancelledError:
                if not current.requested:
                    raise
                return None
        finally:
            current.stop = lambda: None

    try:
        result = asyncio.run(run())
    finally:
        current.stop = previous
    current.checkpoint()
    return result
