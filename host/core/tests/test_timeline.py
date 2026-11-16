"""Target timestamp assertions, including absent evidence and tied events."""

from dataclasses import replace
from itertools import permutations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from twinbench_core.link import Frame, GpioIn, GpioOut, Notice, TimeSync
from twinbench_core.models import INPUT_APPLIED, OUTPUT
from twinbench_core.timeline import CheckResult, Timeline, Verdict, eventually, never, within

MS = 1_000_000


def applied(frame: Frame) -> bool:
    return isinstance(frame.payload, Notice) and frame.payload.kind == INPUT_APPLIED and frame.payload.pin == 20


def lit(frame: Frame) -> bool:
    return isinstance(frame.payload, GpioOut) and frame.payload == GpioOut(16, 1, OUTPUT, 0)


def start(t_ns: int) -> Frame:
    return Frame(1, t_ns, Notice(INPUT_APPLIED, 20, 0, 42))


def response(t_ns: int) -> Frame:
    return Frame(2, t_ns, GpioOut(16, 1, OUTPUT, 0))


@pytest.mark.parametrize("response_ns", [100, 110])
def test_within_includes_both_boundaries(response_ns: int) -> None:
    timeline = Timeline((start(100), response(response_ns)), 0, 110, complete=True)
    assert within(timeline, applied, lit, 10).verdict == Verdict.PASS


@pytest.mark.parametrize("response_ns", [99, 111])
def test_within_rejects_responses_outside_window(response_ns: int) -> None:
    timeline = Timeline((start(100), response(response_ns)), 0, 111)
    assert within(timeline, applied, lit, 10) == CheckResult(Verdict.FAIL, "No response within the target window", 110)


def test_within_satisfied_prefix_requires_scenario_completion() -> None:
    prefix = Timeline((start(100), response(105), start(120), response(125)), 0, 130)
    result = within(prefix, applied, lit, 10)
    assert result.verdict == Verdict.INCONCLUSIVE
    assert result.reason == "All observed triggers satisfied; scenario has not ended"
    assert within(replace(prefix, complete=True), applied, lit, 10).verdict == Verdict.PASS
    extended = replace(prefix, frames=(*prefix.frames, start(140)), end_ns=150)
    assert within(extended, applied, lit, 10).verdict == Verdict.FAIL


@pytest.mark.parametrize("complete", [False, True])
def test_short_target_coverage_is_inconclusive_even_after_scenario_end(complete: bool) -> None:
    timeline = Timeline((start(100),), 0, 109, complete)
    result = within(timeline, applied, lit, 10)
    assert result.verdict == Verdict.INCONCLUSIVE and result.t_ns == 110
    assert within(replace(timeline, end_ns=110), applied, lit, 10).verdict == Verdict.FAIL
    expected = Verdict.PASS if complete else Verdict.INCONCLUSIVE
    assert within(replace(timeline, frames=(start(100), response(105))), applied, lit, 10).verdict == expected


def test_missing_start_is_not_vacuous_pass_or_fail() -> None:
    for frames in ((), (response(100),)):
        assert within(Timeline(frames, 0, 200, True), applied, lit, 10).verdict == Verdict.INCONCLUSIVE


def test_each_start_has_its_own_obligation_and_fail_takes_precedence() -> None:
    timeline = Timeline((start(100), response(105), start(120)), 0, 130)
    assert within(timeline, applied, lit, 10).verdict == Verdict.FAIL
    timeline = replace(timeline, end_ns=125)
    assert within(timeline, applied, lit, 10).verdict == Verdict.INCONCLUSIVE
    timeline = replace(timeline, frames=(*timeline.frames, start(104), response(125)))
    assert within(timeline, applied, lit, 10).verdict == Verdict.INCONCLUSIVE
    assert within(replace(timeline, complete=True), applied, lit, 10).verdict == Verdict.PASS
    # A completed failing window is decisive even if a later one is unfinished.
    timeline = Timeline((start(100), start(120)), 0, 125)
    assert within(timeline, applied, lit, 10).verdict == Verdict.FAIL


@pytest.mark.parametrize("delta_ns", [0, 2**64])
def test_zero_duration_and_unrepresentable_future_deadline(delta_ns: int) -> None:
    timeline = Timeline((start(100), response(100)), 0, 100, complete=True)
    assert within(timeline, applied, lit, delta_ns).verdict == Verdict.PASS
    absent = replace(timeline, frames=(start(100),))
    expected = Verdict.FAIL if delta_ns == 0 else Verdict.INCONCLUSIVE
    assert within(absent, applied, lit, delta_ns).verdict == expected


def test_actual_application_time_is_start_not_requested_input_time() -> None:
    # Requested GPIO_IN at 1 ms actually applied at 200 ms; LED responds at 205 ms.
    requested = Frame(42, MS, GpioIn(20, 0))
    actual = Frame(1, 200 * MS, Notice(INPUT_APPLIED, 20, 0, requested.seq))
    observed = Timeline((actual, response(205 * MS)), 0, 210 * MS, complete=True)
    assert within(observed, applied, lit, 10 * MS).verdict == Verdict.PASS


@pytest.mark.parametrize(
    "frames,complete,eventual,forbidden",
    [
        ((), False, Verdict.INCONCLUSIVE, Verdict.INCONCLUSIVE),
        ((), True, Verdict.FAIL, Verdict.PASS),
        ((response(100),), False, Verdict.PASS, Verdict.FAIL),
        ((response(100),), True, Verdict.PASS, Verdict.FAIL),
    ],
)
def test_eventually_and_never_need_completion_to_decide_absence(
    frames: tuple[Frame, ...], complete: bool, eventual: Verdict, forbidden: Verdict
) -> None:
    timeline = Timeline(frames, 0, 100, complete)
    assert eventually(timeline, lit).verdict == eventual
    assert never(timeline, lit).verdict == forbidden


@pytest.mark.parametrize("bounds", [(None, None), (0, None), (None, 200)])
def test_missing_target_coverage_is_insufficient(bounds: tuple[int | None, int | None]) -> None:
    timeline = Timeline((start(100), response(100)), *bounds, complete=True)
    assert eventually(timeline, lit).verdict == Verdict.INCONCLUSIVE
    assert never(timeline, lit).verdict == Verdict.INCONCLUSIVE
    assert within(timeline, applied, lit, 0).verdict == Verdict.INCONCLUSIVE


@pytest.mark.parametrize("issue", ["Disconnected", "Sequence gap", "", "Target observations lost"])
def test_infrastructure_failure_overrides_witnesses(issue: str) -> None:
    timeline = Timeline((start(100), response(100)), 0, 100, True, issue)
    assert {
        eventually(timeline, lit).verdict,
        never(timeline, lit).verdict,
        within(timeline, applied, lit, 0).verdict,
    } == {Verdict.INCONCLUSIVE}


def test_equal_timestamps_do_not_imply_arrival_order() -> None:
    # Contradictory snapshots and multiple triggers at one instant must not use "last event wins".
    events = (start(100), response(100), Frame(3, 100, GpioOut(16, 0, OUTPUT, 0)), start(100))
    expected = (Verdict.PASS, Verdict.PASS, Verdict.FAIL)
    for order in permutations(events):
        timeline = Timeline(order, 0, 100, True)
        assert (
            within(timeline, applied, lit, 0).verdict,
            eventually(timeline, lit).verdict,
            never(timeline, lit).verdict,
        ) == expected


def test_predicate_errors_propagate() -> None:
    def broken(frame: Frame) -> bool:
        raise RuntimeError("Broken predicate")

    timeline = Timeline((start(100),), 0, 100)
    for check in (eventually, never):
        with pytest.raises(RuntimeError, match="Broken predicate"):
            check(timeline, broken)
    with pytest.raises(RuntimeError, match="Broken predicate"):
        within(timeline, broken, lit, 10)


@pytest.mark.parametrize("bounds", [(-1, 100), (0, 2**64), (100, 99)])
def test_invalid_bounds(bounds: tuple[int, int]) -> None:
    with pytest.raises(ValueError):
        Timeline((), *bounds)


@pytest.mark.parametrize("t_ns", [-1, 9, 21, 2**64])
def test_observations_must_be_inside_coverage(t_ns: int) -> None:
    with pytest.raises(ValueError):
        Timeline((start(t_ns),), 10, 20)


def test_mutable_observations_are_rejected() -> None:
    with pytest.raises(ValueError):
        Timeline([], 0, 100)  # type: ignore[arg-type]


@pytest.mark.parametrize("delta_ns", [-1, True, 1.5])
def test_invalid_window(delta_ns: int) -> None:
    with pytest.raises(ValueError):
        within(Timeline(), applied, lit, delta_ns)


def test_unrelated_target_time_sync_is_not_a_start() -> None:
    timeline = Timeline((Frame(3, 100, TimeSync(1, 999)),), 0, 100, True)
    assert within(timeline, applied, lit, 10).verdict == Verdict.INCONCLUSIVE
    assert eventually(timeline, lit).verdict == Verdict.FAIL
    assert never(timeline, lit).verdict == Verdict.PASS


@given(
    data=st.data(),
    kinds=st.lists(st.integers(0, 2), max_size=20),
    t_ns=st.integers(0, 2**64 - 1001),
    delta_ns=st.integers(0, 1000),
    complete=st.booleans(),
)
def test_tied_event_permutations_preserve_entire_results(
    data: st.DataObject, kinds: list[int], t_ns: int, delta_ns: int, complete: bool
) -> None:
    payloads = (Notice(INPUT_APPLIED, 20, 0, 42), GpioOut(16, 1, OUTPUT, 0), GpioOut(16, 0, OUTPUT, 0))
    events = tuple(Frame(index, t_ns, payloads[kind]) for index, kind in enumerate(kinds))
    reordered = data.draw(st.permutations(events))
    original = Timeline(events, t_ns, t_ns + delta_ns, complete)
    changed = replace(original, frames=tuple(reordered))
    assert within(original, applied, lit, delta_ns) == within(changed, applied, lit, delta_ns)
    assert eventually(original, lit) == eventually(changed, lit)
    assert never(original, lit) == never(changed, lit)


@given(
    data=st.data(),
    entries=st.lists(st.tuples(st.integers(0, 1000), st.integers(0, 2)), max_size=25),
    delta_ns=st.integers(0, 1000),
)
def test_any_arrival_order_preserves_witness_selection(
    data: st.DataObject, entries: list[tuple[int, int]], delta_ns: int
) -> None:
    payloads = (Notice(INPUT_APPLIED, 20, 0, 42), GpioOut(16, 1, OUTPUT, 0), GpioOut(16, 0, OUTPUT, 0))
    events = tuple(Frame(index, timestamp, payloads[kind]) for index, (timestamp, kind) in enumerate(entries))
    original = Timeline(events, 0, 1000, True)
    changed = replace(original, frames=tuple(data.draw(st.permutations(events))))
    assert within(original, applied, lit, delta_ns) == within(changed, applied, lit, delta_ns)
    assert eventually(original, lit) == eventually(changed, lit)
    assert never(original, lit) == never(changed, lit)
