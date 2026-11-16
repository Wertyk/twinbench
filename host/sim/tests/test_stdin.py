"""Inherited descriptor flags survive failures during transport setup, too."""

import asyncio
import fcntl
import os

import pytest

from twinbench.stdin import command_input


@pytest.mark.parametrize("nonblocking", [False, True])
def test_setup_failure_restores_stdin_flags(nonblocking, monkeypatch) -> None:
    async def scenario() -> None:
        descriptor, sender = os.pipe()
        try:
            flags = fcntl.fcntl(descriptor, fcntl.F_GETFL)
            flags = flags | os.O_NONBLOCK if nonblocking else flags & ~os.O_NONBLOCK
            fcntl.fcntl(descriptor, fcntl.F_SETFL, flags)

            async def fail_setup(protocol_factory, pipe):
                fcntl.fcntl(pipe.fileno(), fcntl.F_SETFL, flags | os.O_NONBLOCK)
                raise OSError("injected transport setup failure")

            monkeypatch.setattr(asyncio.get_running_loop(), "connect_read_pipe", fail_setup)
            with os.fdopen(descriptor, "r", closefd=False) as source:
                with pytest.raises(OSError, match="injected transport setup failure"):
                    async with command_input(source):
                        pytest.fail("transport setup must fail")
                assert source.fileno() == descriptor
                assert fcntl.fcntl(descriptor, fcntl.F_GETFL) == flags
        finally:
            os.close(descriptor)
            os.close(sender)

    asyncio.run(scenario())
