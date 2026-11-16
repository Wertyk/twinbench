"""Infrastructure causes survive nine unfinished steps in console summaries."""

import asyncio
import json
import signal

import pytest

import twinbench.scenario_run as runner
from twinbench.signals import ShutdownSignals
from twinbench_core.scenario import parse_scenario
from twinbench_core.timeline import Verdict

from .test_run_qemu import guest as guest
from .test_run_qemu import update_state
from .test_scenario_run import bounded


@pytest.mark.parametrize("interrupt", [False, True])
def test_nine_step_access_failure_is_first_in_actual_console_summary(guest, interrupt):
    access, state, _ = guest
    update_state(state, mode="hung" if interrupt else "unavailable")
    scenario = parse_scenario(
        dict(
            name="Nine unfinished steps",
            target="qemu",
            program=dict(binary="program", i2c=False),
            devices=[dict(name="led", kind="led", pin=16)],
            steps=[dict(name=f"Observation {i}", kind="observe", duration_ms=100) for i in range(9)],
            checks=[dict(name="LED", kind="eventually", condition=dict(kind="gpio", pin=16, level="high"))],
        )
    )

    async def run():
        signals = ShutdownSignals()

        async def interrupt_launch():
            async with asyncio.timeout(5):
                while not json.loads(await asyncio.to_thread(state.read_text))["alive"]:
                    continue
            signals._receive(signal.SIGINT, None)

        control = asyncio.create_task(interrupt_launch()) if interrupt else None
        try:
            result = await runner.run_scenario(
                scenario, port=0, timeout=8, access=access, signals=signals, log=lambda _: None
            )
            assert result.verdict == Verdict.INCONCLUSIVE
            cause = "INTERRUPTED" if interrupt else "GUEST_UNAVAILABLE"
            assert runner.summary_line(result).split(" reason=", 1)[1].startswith(cause + ":")
            assert len(result.steps) == 9
        finally:
            if control is not None:
                await control

    bounded(run(), timeout=15)
