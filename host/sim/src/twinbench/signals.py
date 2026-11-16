"""Cooperative shutdown signals for CLI commands."""

import signal
from collections.abc import Callable
from types import FrameType


class ShutdownSignals:
    """Keep late interrupts harmless after the event loop and during atexit."""

    def __init__(self) -> None:
        self.requested = False
        self.signum: int | None = None
        self.generation = 0
        self._stop: Callable[[], None] | None = None

    def install(self) -> None:
        # Deliberately not restored: up owns these handlers until process exit.
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, self._receive)

    def _receive(self, sig: int, frame: FrameType | None) -> None:
        if self.signum is None:
            self.signum = sig
        self.generation += 1
        self.requested = True
        # Read once: a service thread may unbind between a check and the call.
        stop = self._stop
        if stop is not None:
            stop()

    def bind(self, stop: Callable[[], None] | None) -> None:
        self._stop = stop
        if self.requested and stop is not None:
            stop()

    def bind_after(self, stop: Callable[[], None], generation: int) -> None:
        """Bind to later signals, including one received before registration."""
        self._stop = stop
        if self.generation != generation:
            stop()

    def seal(self) -> None:
        """Keep a published exit verdict stable through interpreter finalization."""
        self._stop = None
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, signal.SIG_IGN)


_run_signals: ShutdownSignals | None = None


def install_run_signals() -> ShutdownSignals:
    """Install before importing the run command's heavy dependencies."""
    global _run_signals
    if _run_signals is None:
        _run_signals = ShutdownSignals()
        _run_signals.install()
    return _run_signals
