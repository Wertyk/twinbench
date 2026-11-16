"""Pure scenario decisions and assertions in target time.

The shell parses TOML, calls parse_scenario, retains target observations and
calls advance. An action decision carries start_ns = the current target
watermark, before dispatch. Return that same decision to acknowledge only after
successful execution, with a new TIME_SYNC watermark at or after start_ns.
NamedResult.start_ns retains the start; result.t_ns retains confirmation.
Shell failures become Timeline.issue. State waits accept the latest state at
entry or a later matching state. Event waits consume events from the start of
the immediately preceding action chain, or from the last wait/observe witness.
Each event can close only one wait; a GPIO edge shares its source frame's key.
A witness before confirmation never moves
the next entry backwards: deadlines, state waits and observe still start at
confirmation. The shell also bounds waits if the target stops responding.
Finish the timeline only after all steps and final timestamp batches are closed.
Initialize RunState.event_start_ns with the certified watermark BEFORE launching
a QEMU program (for the twin, the start of coverage), and entered_ns with the
watermark after readiness. Without an explicit event boundary it equals entry.
The boundary must be covered and no later than entry. The shell never computes
an action's start itself.
Imperative callers use enter_imperative_step before each new wait/observe to
move deadline/state entry to the current watermark after caller code has run.
This preserves the event boundary and all previously consumed evidence.

Complete TOML example (the core receives tomllib.loads's return value)::

    name = "Button lights the LED"
    target = "qemu"

    [program]
    sample = "led-button"
    args = []
    i2c = false

    [[devices]]
    name = "led"
    kind = "led"
    pin = 16

    [[devices]]
    name = "button"
    kind = "button"
    pin = 20
    contact_level = 0

    [[steps]]
    name = "Observe input pull configuration"
    kind = "wait"
    deadline_ms = 3000
    condition = { kind = "gpio", pin = 20, pull = "up" }

    [[steps]]
    name = "Observe LED output configuration"
    kind = "wait"
    deadline_ms = 3000
    condition = { kind = "gpio", pin = 16, select = "output" }

    [[steps]]
    name = "Press button"
    kind = "press"
    device = "button"

    [[steps]]
    name = "Observe reaction"
    kind = "observe"
    duration_ms = 100

    [[checks]]
    name = "LED reacts within 20 ms of actual input application"
    kind = "within"
    within_ms = 20
    trigger = { kind = "notice", notice = "input_applied", pin = 20, level = "low" }
    condition = { kind = "gpio", pin = 16, select = "output", level = "high" }

GPIO edges use adjacent target timestamp batches, never frame seq. Tied,
contradictory levels leave checks needing that edge INCONCLUSIVE.

DisplayObservation wraps existing Display/I2cDisplay subclasses. Numeric
conditions support inclusive op="between", min/max, or eq/ne with tolerance.
Model fault names are the wrapper's names: silence, stuck, noise, drift, etc.
Clear with a field removes that sensor fault; clear without a field removes
an I2C-model fault or button bounce. An optional noise seed is supplied to the
shell for initialization of the sensor wrapper's PRNG, not a wire parameter.

For target="qemu", [program] contains exactly one of sample/binary, args and
an explicit i2c boolean. Sample-name resolution and process I/O are shell work.
For target="twin", a step kind="twin", command="WRITE 16 1" returns that one
protocol line for the shell to send; [program] is forbidden.

I2C timeout evidence is derived from a target request's seq and an I2C_TIMEOUT
NOTICE's related_seq, at the NOTICE timestamp. OK/NAK mean HOST MODEL REPLIES
to a request: supply the model's existing I2cReply in observations. These
conditions use the REQUEST's target timestamp, never the estimated reply time;
they do not measure target completion or reaction latency. Missing evidence
makes only the check needing it INCONCLUSIVE. Target FAULT may prevent a
request from reaching the host at all, so I2C conditions cannot observe that
fault; test the program's visible behavior instead.

An optional check after="Step name" starts at an action's start, otherwise at
the wait/observe witness. Changes and events inside this window retain their
timestamps, including edges relative to the state before the window. A state
established before an action window is a witness at confirmation only if it
still holds at confirmation. max_gap includes the head from the action's start.
max_gap/max_gap_ms measures adjacent matches plus the tail;
without after it starts at the first match, with after it includes the head.
No matching event can produce PASS. observe/duration_ms keeps observation
open for a target interval without deliberately timing out a wait.
Unfinished steps force incomplete observation even if the shell marks the
timeline complete. Proven violations still FAIL; absence stays INCONCLUSIVE.

Checks project matching observations into private timestamp carriers, then
call timeline.eventually/never/within. Carriers are never sent on the link;
coverage, completion and issue semantics remain owned by timeline.
"""

from dataclasses import dataclass, replace
from typing import cast

from twinbench_core.link import Frame, GpioIn, GpioOut, I2cRequest, Notice, Pwm
from twinbench_core.models import INPUT_APPLIED, CustomI2cDisplay, Display, I2cDisplay, I2cReply
from twinbench_core.scenario_schema import (
    ActionStep,
    Check,
    Condition,
    ModelFaultStep,
    ObserveStep,
    Program,
    Scenario,
    Step,
    TargetFaultStep,
    TwinStep,
    WaitStep,
    parse_scenario,
)
from twinbench_core.timeline import CheckResult, Predicate, Timeline, Verdict, eventually, max_gap, never, within

__all__ = [
    "ActionStep",
    "Check",
    "Condition",
    "Decision",
    "DisplayObservation",
    "I2cReply",
    "ModelFaultStep",
    "NamedResult",
    "ObserveStep",
    "Program",
    "ProgramOutputLine",
    "RunState",
    "Scenario",
    "ScenarioResult",
    "TargetFaultStep",
    "TwinStep",
    "WaitStep",
    "acknowledge",
    "advance",
    "enter_imperative_step",
    "evaluate_check",
    "evaluate_scenario",
    "parse_scenario",
]


@dataclass(slots=True, frozen=True)
class DisplayObservation:
    device: str
    display: Display | I2cDisplay

    @property
    def t_ns(self) -> int:
        return self.display.t_ns


type Observation = DisplayObservation | I2cReply
type EventKey = Frame


@dataclass(slots=True, frozen=True)
class NamedResult:
    name: str
    result: CheckResult
    start_ns: int | None = None


@dataclass(slots=True, frozen=True)
class RunState:
    index: int = 0
    entered_ns: int | None = None
    results: tuple[NamedResult, ...] = ()
    stopped: bool = False
    consumed_events: frozenset[EventKey] = frozenset()
    event_start_ns: int | None = None


@dataclass(slots=True, frozen=True)
class Decision:
    state: RunState
    step: Step | None = None
    deadline_ns: int | None = None
    start_ns: int | None = None


@dataclass(slots=True, frozen=True)
class ScenarioResult:
    name: str
    verdict: Verdict
    reason: str
    t_ns: int | None
    steps: tuple[NamedResult, ...]
    checks: tuple[NamedResult, ...]


def _validate_observations(timeline: Timeline, observations: tuple[Observation, ...]) -> None:
    if type(observations) is not tuple:
        raise ValueError("observations: expected an immutable tuple")
    for observation in observations:
        t_ns = observation.t_ns
        if type(t_ns) is not int or not 0 <= t_ns < 2**64:
            raise ValueError("observations.t_ns: invalid target timestamp")
        if isinstance(observation, I2cReply):
            continue  # A model reply timestamp is an estimate, not target coverage.
        if timeline.start_ns is not None and t_ns < timeline.start_ns:
            raise ValueError("observations.t_ns: precedes target coverage")
        if timeline.end_ns is not None and t_ns > timeline.end_ns:
            raise ValueError("observations.t_ns: exceeds target coverage")


def _fields_match(condition: Condition, payload: object, *, omit: tuple[str, ...] = ()) -> bool:
    return all(getattr(payload, key, None) == value for key, value in condition.fields if key not in omit)


def _compare(actual: object, condition: Condition) -> bool:
    expected, op = condition.get("value"), condition.get("op")
    if isinstance(actual, bool) and isinstance(expected, bool):
        return actual == expected if op == "eq" else actual != expected
    if isinstance(actual, str) and isinstance(expected, str):
        return expected in actual if op == "contains" else actual == expected if op == "eq" else actual != expected
    if isinstance(actual, tuple):
        if not isinstance(expected, tuple):
            return False
        values = cast(tuple[object, ...], actual)
        return values == expected if op == "eq" else values != expected
    if type(actual) not in (int, float):
        return False
    a = cast(int | float, actual)
    if op == "between":
        return cast(float, condition.get("min")) <= a <= cast(float, condition.get("max"))
    if type(expected) not in (int, float):
        return False
    b = cast(int | float, expected)
    equal = abs(a - b) <= cast(float, condition.get("tolerance", 0))
    return {"eq": equal, "ne": not equal, "lt": a < b, "le": a <= b, "gt": a > b, "ge": a >= b}.get(
        cast(str, op), False
    )


def _reading(display: Display | I2cDisplay, field: str) -> object:
    if isinstance(display, CustomI2cDisplay) and field != "value":
        return dict(display.readings).get(field)
    if field in ("lines[0]", "lines[1]"):
        lines: object = getattr(display, "lines", None)
        if isinstance(lines, tuple):
            items = cast(tuple[object, ...], lines)
            if len(items) == 2:
                return items[int(field[6])]
        return None
    if field.startswith("channels[") and field.endswith("]"):
        channels: object = getattr(display, "channels", None)
        if isinstance(channels, tuple):
            values = cast(tuple[object, ...], channels)
            index = int(field[9:-1])
            return values[index] if 0 <= index < len(values) else None
        return None
    result: object = display
    for part in field.split("."):
        result = getattr(result, part, None)
    return result


@dataclass(slots=True, frozen=True)
class _Evidence:
    times: frozenset[int]
    unknown: frozenset[int] = frozenset()
    reason: str = ""
    events: frozenset[tuple[int, EventKey]] = frozenset()


def _edge_evidence(condition: Condition, timeline: Timeline) -> _Evidence:
    levels: dict[int, set[int]] = {}
    frames: list[Frame] = []
    pin, source = condition.get("pin"), condition.get("source")
    for frame in timeline.frames:
        payload = frame.payload
        if (source == "out" and isinstance(payload, GpioOut) and payload.pin == pin) or (
            source == "applied" and isinstance(payload, Notice) and payload.kind == INPUT_APPLIED and payload.pin == pin
        ):
            levels.setdefault(frame.t_ns, set()).add(payload.level)
            frames.append(frame)
    previous: int | None = None
    ambiguous = False
    matches: set[int] = set()
    unknown: set[int] = set()
    for t_ns, batch in sorted(levels.items()):
        current = next(iter(batch)) if len(batch) == 1 else None
        if current is None or ambiguous:
            unknown.add(t_ns)
        if (
            previous is not None
            and current is not None
            and previous != current
            and condition.get("edge") in ("either", "rising" if current else "falling")
        ):
            matches.add(t_ns)
        previous, ambiguous = current, current is None
    events: frozenset[tuple[int, EventKey]] = frozenset(
        (frame.t_ns, frame) for frame in frames if frame.t_ns in matches
    )
    return _Evidence(
        frozenset(matches), frozenset(unknown), "Contradictory GPIO observations at one target timestamp", events
    )


def _i2c_evidence(condition: Condition, timeline: Timeline, observations: tuple[Observation, ...]) -> _Evidence:
    requests = [
        frame
        for frame in timeline.frames
        if isinstance(frame.payload, I2cRequest) and _fields_match(condition, frame.payload, omit=("status",))
    ]
    status = condition.get("status")
    if status is None or not requests:
        return _Evidence(
            frozenset(frame.t_ns for frame in requests), events=frozenset((frame.t_ns, frame) for frame in requests)
        )
    matches: set[int] = set()
    unknown: set[int] = set()
    events: set[tuple[int, EventKey]] = set()
    for request in requests:
        assert isinstance(request.payload, I2cRequest)
        if status == 2:
            notices = [
                frame
                for frame in timeline.frames
                if isinstance(frame.payload, Notice)
                and frame.payload.kind == 2
                and frame.payload.related_seq == request.seq
                and frame.t_ns >= request.t_ns
            ]
            matches.update(frame.t_ns for frame in notices)
            events.update((frame.t_ns, frame) for frame in notices)
            if any(
                isinstance(frame.payload, Notice)
                and frame.payload.kind == 2
                and frame.payload.related_seq == request.seq
                and frame.t_ns < request.t_ns
                for frame in timeline.frames
            ):
                unknown.add(request.t_ns)
        else:
            replies = [reply for reply in observations if isinstance(reply, I2cReply) and reply.seq == request.seq]
            statuses = {reply.payload.status for reply in replies}
            valid = (
                bool(replies)
                and len({reply.payload for reply in replies}) == 1
                and all(
                    reply.payload.status in (0, 1)
                    and len(reply.payload.data) == (request.payload.read_len if reply.payload.status == 0 else 0)
                    for reply in replies
                )
            )
            if not valid:
                unknown.add(request.t_ns)
            elif status in statuses:
                matches.add(request.t_ns)
                events.add((request.t_ns, request))
    if status == 2:
        known_seqs = {frame.seq for frame in timeline.frames if isinstance(frame.payload, I2cRequest)}
        unknown.update(
            frame.t_ns
            for frame in timeline.frames
            if isinstance(frame.payload, Notice)
            and frame.payload.kind == 2
            and frame.payload.related_seq not in known_seqs
        )
    label = "Target timeout NOTICE" if status == 2 else "Host model reply to target request"
    return _Evidence(
        frozenset(matches), frozenset(unknown), f"{label} evidence is missing or ambiguous", frozenset(events)
    )


def _state_records(
    condition: Condition, timeline: Timeline, observations: tuple[Observation, ...]
) -> list[tuple[int, bool]]:
    records: list[tuple[int, bool]] = []
    for frame in timeline.frames:
        payload = frame.payload
        if (
            (condition.kind == "gpio" and isinstance(payload, GpioOut))
            or (condition.kind == "pwm" and isinstance(payload, Pwm))
        ) and payload.pin == condition.get("pin"):
            records.append((frame.t_ns, _fields_match(condition, payload)))
    if condition.kind == "display":
        for observation in observations:
            if isinstance(observation, DisplayObservation) and observation.device == condition.get("device"):
                records.append(
                    (
                        observation.t_ns,
                        _compare(_reading(observation.display, cast(str, condition.get("field"))), condition),
                    )
                )
    return records


def _evidence(condition: Condition, timeline: Timeline, observations: tuple[Observation, ...]) -> _Evidence:
    if condition.kind == "gpio_edge":
        return _edge_evidence(condition, timeline)
    if condition.kind == "i2c":
        return _i2c_evidence(condition, timeline, observations)
    if condition.kind in ("gpio", "pwm", "display"):
        return _Evidence(
            frozenset(t_ns for t_ns, matches in _state_records(condition, timeline, observations) if matches)
        )
    events = frozenset(
        (frame.t_ns, frame)
        for frame in timeline.frames
        if isinstance(frame.payload, Notice)
        and frame.payload.kind == condition.get("notice")
        and _fields_match(condition, frame.payload, omit=("notice",))
    )
    return _Evidence(frozenset(t_ns for t_ns, _ in events), events=events)


def _state_wait(
    condition: Condition, timeline: Timeline, observations: tuple[Observation, ...], entered: int, deadline: int
) -> int | None:
    batches: dict[int, set[bool]] = {}
    for t_ns, matches in _state_records(condition, timeline, observations):
        batches.setdefault(t_ns, set()).add(matches)
    previous = [t_ns for t_ns in batches if t_ns <= entered]
    if previous and batches[max(previous)] == {True}:
        return entered
    future = [t_ns for t_ns, values in batches.items() if entered < t_ns <= deadline and values == {True}]
    return min(future) if future else None


@dataclass(slots=True, frozen=True)
class _Marker(Predicate):
    tag: int

    def __call__(self, frame: Frame, /) -> bool:
        return isinstance(frame.payload, GpioIn) and frame.payload.level == self.tag


def _project(timeline: Timeline, matches: set[int], triggers: set[int] | None = None) -> Timeline:
    frames = tuple(
        Frame(0, t_ns, GpioIn(0, tag))
        for tag, times in enumerate((matches, triggers or set()))
        for t_ns in sorted(times)
    )
    return replace(timeline, frames=frames)


def evaluate_check(
    check: Check, timeline: Timeline, observations: tuple[Observation, ...] = (), *, steps: tuple[NamedResult, ...] = ()
) -> CheckResult:
    """Reuse timeline checks; evidence uncertainty affects this check only."""
    _validate_observations(timeline, observations)
    window = timeline
    confirmation: int | None = None
    if check.after is not None:
        named = next((step for step in steps if step.name == check.after), None)
        if named is None or named.result.verdict != Verdict.PASS or named.result.t_ns is None:
            return CheckResult(Verdict.INCONCLUSIVE, f"Step '{check.after}' has no certified confirmation")
        confirmation = named.result.t_ns
        beginning = named.start_ns if named.start_ns is not None else confirmation
        if (
            timeline.start_ns is None
            or timeline.end_ns is None
            or not timeline.start_ns <= beginning <= confirmation <= timeline.end_ns
        ):
            return CheckResult(Verdict.INCONCLUSIVE, "Step confirmation is outside target coverage", confirmation)
        window = replace(
            timeline,
            start_ns=beginning,
            frames=tuple(frame for frame in timeline.frames if frame.t_ns >= beginning),
        )
    evidence = _evidence(check.condition, timeline, observations)
    trigger = _evidence(check.trigger, timeline, observations) if check.trigger is not None else _Evidence(frozenset())
    start = window.start_ns or 0
    matches, triggers = {t for t in evidence.times if t >= start}, {t for t in trigger.times if t >= start}
    if check.after is not None:
        for condition, times in ((check.condition, matches), (check.trigger, triggers)):
            if (
                condition is not None
                and condition.kind in ("gpio", "pwm", "display")
                and confirmation is not None
                and _state_wait(condition, timeline, observations, start, start) is not None
                and _state_wait(condition, timeline, observations, confirmation, confirmation) is not None
            ):
                times.add(confirmation)
    projected = _project(window, matches, triggers)
    if check.kind == "within":
        if check.trigger is None:
            raise ValueError("check.trigger: within requires a trigger")
        result = within(projected, _Marker(1), _Marker(0), check.delta_ns)
    elif check.kind == "max_gap":
        result = max_gap(projected, _Marker(0), check.delta_ns, from_start=check.after is not None)
    else:
        result = never(projected, _Marker(0)) if check.kind == "never" else eventually(projected, _Marker(0))
    decisive = (check.kind == "eventually" and result.verdict == Verdict.PASS) or (
        check.kind == "never" and result.verdict == Verdict.FAIL
    )
    if not decisive and window.issue is None:
        for source in (evidence, trigger):
            unknown = [t for t in source.unknown if t >= start]
            if unknown:
                return CheckResult(Verdict.INCONCLUSIVE, source.reason, min(unknown))
    if check.condition.kind == "i2c" and check.condition.get("status") in (0, 1):
        result = replace(result, reason=f"Host model reply at target request timestamp: {result.reason}")
    return result


def enter_imperative_step(state: RunState, timeline: Timeline, watermark_ns: int) -> RunState:
    """Enter a caller-supplied step at the current certified target watermark.

    Host code may run between imperative steps. Move only the deadline/state
    entry forward; retain the event boundary, consumed events and all results.
    A historical timestamp is not the current watermark, even inside coverage.
    """
    if state.stopped:
        raise ValueError("state: scenario has stopped")
    if (
        type(watermark_ns) is not int
        or timeline.start_ns is None
        or timeline.end_ns is None
        or not timeline.start_ns <= watermark_ns <= timeline.end_ns
        or timeline.issue is not None
    ):
        raise ValueError("watermark_ns: outside certified target coverage")
    if state.entered_ns is not None and watermark_ns < state.entered_ns:
        raise ValueError("watermark_ns: entry cannot move backwards")
    if watermark_ns != timeline.end_ns:
        raise ValueError("watermark_ns: expected the current target watermark")
    return replace(state, entered_ns=watermark_ns)


def advance(
    scenario: Scenario, state: RunState, timeline: Timeline, observations: tuple[Observation, ...] = ()
) -> Decision:
    """Return the next timed wait/action; actions need explicit acknowledgment.

    Call only after target coverage exists. Before either bound is available,
    the run stops INCONCLUSIVE; start a fresh RunState after target readiness.
    The shell must bound connection/startup waits independently. GPIO/PWM/display
    waits use the latest state at entry; event waits use event_start_ns. An
    action records the current coverage before dispatch, independently of entry.
    """
    _validate_observations(timeline, observations)
    if state.stopped:
        return Decision(state)
    if not 0 <= state.index <= len(scenario.steps) or len(state.results) != state.index:
        raise ValueError("state.index: inconsistent scenario progress")
    # A boundary supplied by the shell marks the program launch: a leading action chain keeps it.
    launch_boundary = state.index == 0 and state.event_start_ns is not None
    while state.index < len(scenario.steps):
        step = scenario.steps[state.index]
        entered = state.entered_ns if state.entered_ns is not None else timeline.start_ns
        if timeline.issue is not None or entered is None or timeline.end_ns is None:
            result = CheckResult(
                Verdict.INCONCLUSIVE,
                f"Infrastructure: {timeline.issue}"
                if timeline.issue is not None
                else "Target coverage bounds are missing",
                timeline.end_ns,
            )
            return Decision(replace(state, stopped=True, results=(*state.results, NamedResult(step.name, result))))
        if timeline.start_ns is None or entered < timeline.start_ns or entered > timeline.end_ns:
            raise ValueError("state.entered_ns: outside target coverage")
        boundary = state.event_start_ns if state.event_start_ns is not None else entered
        if type(boundary) is not int or not timeline.start_ns <= boundary <= entered:
            raise ValueError("state.event_start_ns: outside coverage or later than entry")
        state = replace(state, entered_ns=entered, event_start_ns=boundary)
        if isinstance(step, ObserveStep):
            deadline = entered + step.duration_ns
            if timeline.end_ns >= deadline:
                completed = NamedResult(
                    step.name, CheckResult(Verdict.PASS, "Target observation interval covered", deadline)
                )
                state = replace(
                    state,
                    index=state.index + 1,
                    entered_ns=deadline,
                    event_start_ns=deadline,
                    results=(*state.results, completed),
                )
                continue
            if timeline.complete:
                result = CheckResult(
                    Verdict.INCONCLUSIVE, "Scenario ended before observation interval", timeline.end_ns
                )
                return Decision(replace(state, stopped=True, results=(*state.results, NamedResult(step.name, result))))
            return Decision(state, step, deadline)
        if not isinstance(step, WaitStep):
            previous = scenario.steps[state.index - 1] if state.index else None
            beginning = timeline.end_ns
            if isinstance(previous, (WaitStep, ObserveStep)) or (previous is None and not launch_boundary):
                boundary = beginning
            state = replace(state, entered_ns=beginning, event_start_ns=boundary)
            return Decision(state, step, start_ns=beginning)
        deadline = entered + step.deadline_ns
        available: frozenset[tuple[int, EventKey]] = frozenset()
        if step.condition.kind in ("gpio", "pwm", "display"):
            witness = _state_wait(step.condition, timeline, observations, entered, deadline)
            matches: set[int] = set() if witness is None else {witness}
        else:
            available = frozenset(
                (t_ns, key)
                for t_ns, key in _evidence(step.condition, timeline, observations).events
                if boundary <= t_ns <= deadline and key not in state.consumed_events
            )
            matches = {t_ns for t_ns, _ in available}
        result = eventually(_project(timeline, matches), _Marker(0))
        if result.verdict == Verdict.PASS:
            completed = NamedResult(step.name, result)
            consumed = state.consumed_events
            if available:
                key = min((key for t_ns, key in available if t_ns == result.t_ns), key=repr)
                consumed = consumed | {key}
            state = replace(
                state,
                index=state.index + 1,
                entered_ns=max(entered, result.t_ns if result.t_ns is not None else entered),
                event_start_ns=result.t_ns,
                results=(*state.results, completed),
                consumed_events=consumed,
            )
            continue
        if timeline.end_ns >= deadline or timeline.complete:
            reason = "Wait deadline expired" if timeline.end_ns >= deadline else "Scenario ended before wait completed"
            result = CheckResult(Verdict.INCONCLUSIVE, reason, min(deadline, timeline.end_ns))
            return Decision(replace(state, stopped=True, results=(*state.results, NamedResult(step.name, result))))
        return Decision(state, step, deadline)
    return Decision(state)


def acknowledge(scenario: Scenario, decision: Decision, t_ns: int) -> RunState:
    """The shell certifies a successful action at the supplied target watermark.

    t_ns MUST be a certified target watermark at or after decision.start_ns,
    never a host estimate or outbound timestamp. It records action confirmation,
    not physical application. Reaction timing
    must still start from observed INPUT_APPLIED or another target witness.
    """
    state = decision.state
    if decision.step is None or isinstance(decision.step, (WaitStep, ObserveStep)) or state.stopped:
        raise ValueError("decision.step: expected a pending action")
    if state.index >= len(scenario.steps) or decision.step != scenario.steps[state.index]:
        raise ValueError("decision.step: does not match scenario progress")
    if (
        decision.start_ns is None
        or type(decision.start_ns) is not int
        or type(t_ns) is not int
        or not decision.start_ns <= t_ns < 2**64
    ):
        raise ValueError("t_ns: invalid action target watermark")
    result = NamedResult(
        decision.step.name, CheckResult(Verdict.PASS, "Action acknowledged by shell", t_ns), decision.start_ns
    )
    return replace(state, index=state.index + 1, entered_ns=t_ns, results=(*state.results, result))


def _reason(kind: str, named: NamedResult) -> str:
    stamp = "unknown" if named.result.t_ns is None else str(named.result.t_ns)
    return f"{kind} '{named.name}' at target t_ns={stamp}: {named.result.reason}"


def evaluate_scenario(
    scenario: Scenario,
    timeline: Timeline,
    observations: tuple[Observation, ...] = (),
    *,
    steps: tuple[NamedResult, ...] = (),
) -> ScenarioResult:
    """FAIL has precedence over unresolved checks and infrastructure issues."""
    if len(steps) > len(scenario.steps) or any(
        result.name != step.name for result, step in zip(steps, scenario.steps, strict=False)
    ):
        raise ValueError("steps: results must be a prefix of scenario steps")
    steps_complete = len(steps) == len(scenario.steps) and all(step.result.verdict == Verdict.PASS for step in steps)
    timeline = replace(timeline, complete=timeline.complete and steps_complete)
    checks = tuple(
        NamedResult(check.name, evaluate_check(check, timeline, observations, steps=steps)) for check in scenario.checks
    )
    pending = tuple(
        NamedResult(step.name, CheckResult(Verdict.INCONCLUSIVE, "Step has not completed", timeline.end_ns))
        for step in scenario.steps[len(steps) :]
    )
    step_results = (*steps, *pending)
    verdict, reason, t_ns = Verdict.PASS, "All checks passed on a complete target timeline", timeline.end_ns
    failures = [result for result in checks if result.result.verdict == Verdict.FAIL]
    unresolved = [("Step", result) for result in step_results if result.result.verdict != Verdict.PASS]
    unresolved += [("Check", result) for result in checks if result.result.verdict == Verdict.INCONCLUSIVE]
    if failures:
        verdict, reason, t_ns = Verdict.FAIL, _reason("Check", failures[0]), failures[0].result.t_ns
    elif unresolved:
        verdict = Verdict.INCONCLUSIVE
        reason = "; ".join(_reason(label, result) for label, result in unresolved)
        t_ns = unresolved[0][1].result.t_ns
    elif timeline.issue is not None:
        verdict, reason = Verdict.INCONCLUSIVE, f"Infrastructure at target t_ns={t_ns}: {timeline.issue}"
    elif not timeline.complete or timeline.start_ns is None or timeline.end_ns is None:
        verdict, reason = Verdict.INCONCLUSIVE, f"Target timeline is incomplete at target t_ns={t_ns}"
        if checks:
            reason += f"; {_reason('Check', checks[-1])}"
    elif not checks:
        verdict, reason = Verdict.INCONCLUSIVE, "Scenario has no checks"
    else:
        reason = _reason("Check", checks[-1])
    return ScenarioResult(scenario.name, verdict, reason, t_ns, step_results, checks)


@dataclass(slots=True, frozen=True)
class ProgramOutputLine:
    """One captured stdout line; terminated records a real LF in the source.

    text excludes the LF. An unterminated tail is retained for diagnostics,
    but cannot certify a fragment, even when the entire file was captured.
    """

    text: str
    terminated: bool


def evaluate_program_output(
    result: ScenarioResult, program: Program, output: tuple[ProgramOutputLine, ...], *, complete: bool
) -> ScenarioResult:
    """Check ordered stdout fragments after cleanup; output has no target clock.

    A truncated/missing capture is not evidence of absence. The shell certifies
    complete capture only after successful owned-process cleanup and log read.
    Model checks retain their target timestamps; output checks have t_ns=None.
    """
    complete = complete and all(step.result.verdict == Verdict.PASS for step in result.steps)
    checks: list[NamedResult] = []
    text = "".join(line.text + "\n" for line in output if line.terminated)
    cursor = 0
    for index, expected in enumerate(program.output_contains):
        position = text.find(expected, cursor)
        verdict = Verdict.PASS if position >= 0 else Verdict.FAIL if complete else Verdict.INCONCLUSIVE
        reason = (
            f"Program output contains {expected!r} in order"
            if position >= 0
            else f"Program output missing {expected!r} in order"
        )
        checks.append(NamedResult(f"Program output {index + 1}", CheckResult(verdict, reason)))
        if position >= 0:
            cursor = position + len(expected)
    verdict, reason = result.verdict, result.reason
    failed = next((item for item in checks if item.result.verdict == Verdict.FAIL), None)
    unresolved = next((item for item in checks if item.result.verdict == Verdict.INCONCLUSIVE), None)
    if failed is not None and verdict != Verdict.FAIL:
        verdict, reason = Verdict.FAIL, failed.result.reason
    elif unresolved is not None and verdict == Verdict.PASS:
        verdict, reason = Verdict.INCONCLUSIVE, unresolved.result.reason
    return replace(result, verdict=verdict, reason=reason, checks=(*result.checks, *checks))
