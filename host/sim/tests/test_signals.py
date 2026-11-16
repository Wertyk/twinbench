"""Shutdown signals: the handler tolerates an unbind from another thread."""

import signal
from collections.abc import Callable

from twinbench.signals import ShutdownSignals


class _UnbindAfterRead(ShutdownSignals):
    """Every read of the callback is followed by an unbind, as a finishing service thread does."""

    def __init__(self) -> None:
        self._bound: Callable[[], None] | None = None
        super().__init__()

    @property
    def _stop(self) -> Callable[[], None] | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        bound, self._bound = self._bound, None
        return bound

    @_stop.setter
    def _stop(self, stop: Callable[[], None] | None) -> None:  # pyright: ignore[reportIncompatibleVariableOverride]
        self._bound = stop


def test_handler_reads_the_bound_callback_once() -> None:
    calls: list[str] = []
    signals = _UnbindAfterRead()
    signals.bind(lambda: calls.append("stop"))

    signals._receive(signal.SIGINT, None)  # pyright: ignore[reportPrivateUsage]

    assert signals.requested
    assert calls == ["stop"]
