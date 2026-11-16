"""Adapt inherited stdin without leaving changes on its open file description."""

import asyncio
import fcntl
import os
import stat
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import BinaryIO, Protocol, TextIO


class LineInput(Protocol):
    async def readline(self) -> bytes: ...


class FileInput:
    def __init__(self, source: BinaryIO) -> None:
        self.source = source

    async def readline(self) -> bytes:
        return await asyncio.to_thread(self.source.readline)


@asynccontextmanager
async def command_input(stream: TextIO) -> AsyncIterator[LineInput]:
    """Use readiness for pipes/ttys and a worker for regular files and /dev/null."""
    descriptor = stream.fileno()
    original_flags = fcntl.fcntl(descriptor, fcntl.F_GETFL)
    transport: asyncio.ReadTransport | None = None
    with os.fdopen(os.dup(descriptor), "rb") as source:
        try:
            mode = os.fstat(descriptor).st_mode
            if stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode) or os.isatty(descriptor):
                reader = asyncio.StreamReader()
                transport, _ = await asyncio.get_running_loop().connect_read_pipe(
                    lambda: asyncio.StreamReaderProtocol(reader), source
                )
                yield reader
            else:
                yield FileInput(source)
        finally:
            try:
                if transport is not None:
                    transport.close()
            finally:
                # dup() shares O_NONBLOCK with the inherited descriptor.
                fcntl.fcntl(descriptor, fcntl.F_SETFL, original_flags)
