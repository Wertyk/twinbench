"""A sim waiting for a target closes promptly on either shutdown signal."""

import asyncio
import fcntl
import os
import signal

import pytest


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_no_target_shutdown_reports_inconclusive_and_restores_stdin(cli_process, signum):
    async def scenario():
        descriptor, sender = os.pipe()
        original = fcntl.fcntl(descriptor, fcntl.F_GETFL)
        try:
            async with cli_process(stdin=descriptor) as client:
                await client.listening()
                assert fcntl.fcntl(descriptor, fcntl.F_GETFL) & os.O_NONBLOCK
                client.process.send_signal(signum)
                async with asyncio.timeout(5):
                    await client.wait(128 + signum)
                    output = "".join(client.logs) + (await client.process.stdout.read()).decode()
                    output += (await client.errors).decode()
                assert "verdict=INCONCLUSIVE" in output
                assert "Traceback" not in output
                assert fcntl.fcntl(descriptor, fcntl.F_GETFL) == original
                with pytest.raises(ProcessLookupError):
                    os.kill(client.process.pid, 0)
        finally:
            os.close(descriptor)
            os.close(sender)

    asyncio.run(scenario())
