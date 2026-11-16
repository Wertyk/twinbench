"""Assertions over target observations, independent of arrival order or host time.

Only supply target-originated Frames. For reaction latency, start from a target
NOTICE INPUT_APPLIED, not an outbound GPIO_IN's requested timestamp. Predicates
must be pure functions of one Frame; tied observations are simultaneous and do
not imply an ordering. Exceptions in a predicate propagate to the caller.
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from twinbench_core.link import Frame


class Verdict(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    INCONCLUSIVE = "INCONCLUSIVE"


@dataclass(slots=True, frozen=True)
class CheckResult:
    """Verdict, stable explanation, and target witness/deadline if available."""

    verdict: Verdict
    reason: str
    t_ns: int | None = None


class Predicate(Protocol):
    """A pure, event-local test, e.g. GPIO_OUT pin 16 level 1."""

    def __call__(self, frame: Frame, /) -> bool: ...


@dataclass(slots=True, frozen=True)
class Timeline:
    """Immutable observations with explicit inclusive target coverage bounds.

    start_ns/end_ns certify gap-free observation over that interval, including
    every event tied at end_ns. They are target watermarks, never host elapsed
    time. The shell must finish a timestamp batch before advancing end_ns.
    Frames may arrive in any order. Missing either bound means insufficient
    coverage. Empty frames with known bounds represent observed silence.

    complete means the scenario has ended at end_ns; a live prefix is False.
    Eventually/never need completion to decide absence. Within also needs
    completion to PASS; a covered violation can FAIL a live prefix. issue marks
    missing data or an infrastructure failure (e.g. disconnect or seq gap);
    every check then gives INCONCLUSIVE. Detection belongs to the shell.
    """

    frames: tuple[Frame, ...] = ()
    start_ns: int | None = None
    end_ns: int | None = None
    complete: bool = False
    issue: str | None = None

    def __post_init__(self) -> None:
        if type(self.frames) is not tuple:
            raise ValueError("timeline: frames must be an immutable tuple")
        for bound in (self.start_ns, self.end_ns):
            if bound is not None and (type(bound) is not int or not 0 <= bound < 2**64):
                raise ValueError("timeline: target bound out of range")
        if self.start_ns is not None and self.end_ns is not None and self.start_ns > self.end_ns:
            raise ValueError("timeline: coverage ends before it starts")
        for frame in self.frames:
            if not 0 <= frame.t_ns < 2**64:
                raise ValueError("timeline: target timestamp out of range")
            if self.start_ns is not None and frame.t_ns < self.start_ns:
                raise ValueError("timeline: observation precedes coverage")
            if self.end_ns is not None and frame.t_ns > self.end_ns:
                raise ValueError("timeline: observation exceeds coverage")


def _coverage(timeline: Timeline) -> CheckResult | None:
    if timeline.issue is not None:
        return CheckResult(Verdict.INCONCLUSIVE, f"Infrastructure: {timeline.issue}")
    if timeline.start_ns is None or timeline.end_ns is None:
        return CheckResult(Verdict.INCONCLUSIVE, "Target coverage bounds are missing")
    return None


def eventually(timeline: Timeline, expected: Predicate) -> CheckResult:
    """PASS on a witness, FAIL on absence in a completed scenario, else INCONCLUSIVE."""
    insufficient = _coverage(timeline)
    if insufficient is not None:
        return insufficient
    matches = [frame.t_ns for frame in timeline.frames if expected(frame)]
    if matches:
        return CheckResult(Verdict.PASS, "Expected observation found", min(matches))
    if timeline.complete:
        return CheckResult(Verdict.FAIL, "Scenario ended without expected observation", timeline.end_ns)
    return CheckResult(Verdict.INCONCLUSIVE, "Scenario has not ended", timeline.end_ns)


def never(timeline: Timeline, forbidden: Predicate) -> CheckResult:
    """FAIL on a witness, PASS on absence in a completed scenario, else INCONCLUSIVE."""
    insufficient = _coverage(timeline)
    if insufficient is not None:
        return insufficient
    matches = [frame.t_ns for frame in timeline.frames if forbidden(frame)]
    if matches:
        return CheckResult(Verdict.FAIL, "Forbidden observation found", min(matches))
    if timeline.complete:
        return CheckResult(Verdict.PASS, "Scenario ended without forbidden observation", timeline.end_ns)
    return CheckResult(Verdict.INCONCLUSIVE, "Scenario has not ended", timeline.end_ns)


def within(timeline: Timeline, start: Predicate, expected: Predicate, delta_ns: int) -> CheckResult:
    """Require a response in [trigger.t_ns, trigger.t_ns + delta_ns] for EVERY trigger.

    A response at the same timestamp counts regardless of arrival order; one
    response may satisfy overlapping windows. Duplicate trigger timestamps have
    the same obligation. No start witness gives INCONCLUSIVE, never vacuous PASS.
    A fully observed missing response gives FAIL, including on a live prefix.
    Otherwise an unfinished window gives INCONCLUSIVE, even when the scenario
    ended early. All observed triggers satisfied gives PASS only when complete
    is True; a live prefix gives INCONCLUSIVE because more triggers may follow.
    """
    if type(delta_ns) is not int or delta_ns < 0:
        raise ValueError("within: delta_ns must be a nonnegative integer")
    insufficient = _coverage(timeline)
    if insufficient is not None:
        return insufficient
    starts = sorted({frame.t_ns for frame in timeline.frames if start(frame)})
    if not starts:
        return CheckResult(Verdict.INCONCLUSIVE, "Start observation is missing")
    responses = {frame.t_ns for frame in timeline.frames if expected(frame)}
    pending: int | None = None
    for trigger_ns in starts:
        deadline = trigger_ns + delta_ns
        if any(trigger_ns <= response_ns <= deadline for response_ns in responses):
            continue
        if timeline.end_ns is not None and timeline.end_ns >= deadline:
            return CheckResult(Verdict.FAIL, "No response within the target window", deadline)
        if pending is None:
            pending = deadline
    if pending is not None:
        return CheckResult(Verdict.INCONCLUSIVE, "Target coverage ends before the response deadline", pending)
    if not timeline.complete:
        return CheckResult(
            Verdict.INCONCLUSIVE, "All observed triggers satisfied; scenario has not ended", timeline.end_ns
        )
    return CheckResult(Verdict.PASS, "Every observed trigger has a response within its window", starts[-1])


def max_gap(timeline: Timeline, expected: Predicate, delta_ns: int, *, from_start: bool = False) -> CheckResult:
    """Bound adjacent event gaps and the tail; optionally include the covered head.

    Without from_start the first matching event opens the window. With it,
    start_ns is an explicit step-confirmation anchor. A covered excess can FAIL
    a live prefix; PASS requires completion and at least one matching event.
    The failure timestamp is the beginning of the offending gap, not its end.
    """
    if type(delta_ns) is not int or delta_ns < 0:
        raise ValueError("max_gap: delta_ns must be a nonnegative integer")
    insufficient = _coverage(timeline)
    if insufficient is not None:
        return insufficient
    times = sorted({frame.t_ns for frame in timeline.frames if expected(frame)})
    anchors = ([timeline.start_ns] if from_start else []) + times
    previous: int | None = None
    for timestamp in (*anchors, timeline.end_ns):
        if previous is not None and timestamp is not None and timestamp - previous > delta_ns:
            return CheckResult(Verdict.FAIL, "Maximum event gap exceeded", previous)
        previous = timestamp
    if not times:
        return CheckResult(Verdict.INCONCLUSIVE, "No matching event opens the observation window", timeline.end_ns)
    if not timeline.complete:
        return CheckResult(Verdict.INCONCLUSIVE, "Target timeline has not ended", timeline.end_ns)
    return CheckResult(Verdict.PASS, "Every event gap and the observed tail are within the limit", timeline.end_ns)
