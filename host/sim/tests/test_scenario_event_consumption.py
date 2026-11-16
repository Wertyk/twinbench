"""One target event cannot satisfy two waits through different conditions."""

import asyncio
from pathlib import Path

import pytest

import twinbench.scenario_run as runner
from twinbench.signals import ShutdownSignals
from twinbench_core.link import Notice
from twinbench_core.models import INPUT_APPLIED
from twinbench_core.scenario import parse_scenario
from twinbench_core.timeline import Verdict


def button_scenario(presses, reverse=False):
    notice = {"kind": "notice", "notice": "input_applied", "pin": 20, "level": "high"}
    edge = {"kind": "gpio_edge", "source": "applied", "pin": 20, "edge": "rising"}
    conditions = (edge, notice) if reverse else (notice, edge)
    return parse_scenario(
        {
            "name": "Distinct button events",
            "target": "twin",
            "devices": [{"name": "button", "kind": "button", "pin": 20}],
            "steps": [
                {"name": "Configure pull up", "kind": "twin", "command": "PUD 20 2"},
                {
                    "name": "Input ready",
                    "kind": "wait",
                    "deadline_ms": 100,
                    "condition": {"kind": "gpio", "pin": 20, "pull": "up"},
                },
                *[
                    {"name": f"{action} {index}", "kind": action, "device": "button"}
                    for index in range(presses)
                    for action in ("press", "release")
                ],
                *[
                    {"name": f"Event {index}", "kind": "wait", "deadline_ms": 100, "condition": condition}
                    for index, condition in enumerate(conditions)
                ],
            ],
            "checks": [{"name": "Release reached target", "kind": "eventually", "condition": notice}],
        }
    )


@pytest.mark.parametrize("presses", [1, 2])
@pytest.mark.parametrize("reverse", [False, True], ids=["notice-edge", "edge-notice"])
def test_button_cycles_supply_distinct_events_on_actual_twin(monkeypatch, presses, reverse):
    original = runner.advance
    frames = ()

    def advance(scenario, state, timeline, observations):
        nonlocal frames
        frames = timeline.frames
        return original(scenario, state, timeline, observations)

    monkeypatch.setattr(runner, "advance", advance)

    async def run():
        async with asyncio.timeout(10):
            return await runner.run_scenario(
                button_scenario(presses, reverse),
                port=0,
                timeout=3,
                access=Path("unused"),
                signals=ShutdownSignals(),
                log=lambda _: None,
            )

    result = asyncio.run(run())
    releases = [
        frame
        for frame in frames
        if isinstance(frame.payload, Notice)
        and frame.payload.kind == INPUT_APPLIED
        and frame.payload.pin == 20
        and frame.payload.level == 1
        and frame.t_ns >= result.steps[2].start_ns
    ]
    assert len(releases) == presses
    assert result.checks[0].result.verdict == Verdict.PASS
    assert result.steps[-2].result.t_ns == releases[0].t_ns
    if presses == 1:
        # An unfinished event wait is incomplete observation, not a violation.
        assert result.verdict == Verdict.INCONCLUSIVE
        assert result.steps[-1].result.verdict == Verdict.INCONCLUSIVE
        assert "Wait deadline expired" in result.reason
    else:
        assert result.verdict == Verdict.PASS
        assert result.steps[-1].result.t_ns == releases[1].t_ns
        assert releases[0].t_ns < releases[1].t_ns
