"""Synchronous scenario adapters; execution and verdicts belong to the shared runner."""

import asyncio
import math
import signal
from collections.abc import Callable, Coroutine
from concurrent.futures import CancelledError
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Thread

from twinbench.run_targets import CLEANUP_TIMEOUT
from twinbench.scenario_run import (
    ScenarioFeed,
    public_text,
    read_scenario_data,
    run_files,
    run_scenario,
    validate_steps,
)
from twinbench.signals import ShutdownSignals
from twinbench_core.scenario import Scenario, ScenarioResult, parse_scenario
from twinbench_core.timeline import Verdict


class Inconclusive(RuntimeError):
    """The test cannot establish a result from covered target observations."""


def require_result(result: ScenarioResult) -> ScenarioResult:
    """Translate the core verdict, preserving its check name, reason and target stamp."""
    stamp = "-" if result.t_ns is None else str(result.t_ns)
    message = result.reason if "target t_ns=" in result.reason else f"{result.reason} (target t_ns={stamp})"
    if result.verdict == Verdict.FAIL:
        raise AssertionError(message)
    if result.verdict == Verdict.INCONCLUSIVE:
        raise Inconclusive(f"INCONCLUSIVE: {message}")
    return result


def _sync_test() -> None:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    raise RuntimeError("TwinBench fixtures do not support asynchronous tests")


class _ServiceLoop:
    """Own the live transport on one loop, including between synchronous calls."""

    def __init__(self, timeout: float, failed: Callable[[str], asyncio.Task[ScenarioResult] | None]) -> None:
        self.runner = asyncio.Runner(loop_factory=asyncio.new_event_loop)
        self.timeout = timeout + CLEANUP_TIMEOUT + 2
        self.failed = failed
        self.thread: Thread | None = None
        self.failure: str | None = None
        self.closing = False
        self._loop: asyncio.AbstractEventLoop | None = None

    def get_loop(self) -> asyncio.AbstractEventLoop:
        if self.failure is not None:
            raise Inconclusive(f"INCONCLUSIVE: {public_text(self.failure)}")
        loop = self.runner.get_loop()
        if self.thread is None:
            self._loop = loop
            loop.set_exception_handler(self._exception)
            self.thread = Thread(target=self._serve, name="twinbench-live")
            self.thread.start()
        return loop

    def _exception(self, loop: asyncio.AbstractEventLoop, context: dict) -> None:
        error = context.get("exception")
        detail = f"{type(error).__name__}: {error}" if error is not None else context["message"]
        self.failed(f"SERVICE_LOOP_FAILED: {detail}")

    def _serve(self) -> None:
        try:
            self.runner.get_loop().run_forever()
            if not self.closing:
                self.failure = "SERVICE_LOOP_FAILED: event loop stopped unexpectedly"
        except BaseException as error:
            self.failure = f"SERVICE_LOOP_FAILED: {type(error).__name__}: {error}"
        finally:
            if self.failure is not None:
                task = self.failed(self.failure)
                if task is not None:
                    try:
                        self.runner.run(self._settle(task))
                    except BaseException as error:
                        self.failure += f"; SERVICE_CLEANUP_FAILED: {type(error).__name__}: {error}"
            try:
                self.runner.close()
            except BaseException as error:
                self.failure = self.failure or f"SERVICE_LOOP_FAILED: {type(error).__name__}: {error}"

    async def _settle(self, task: asyncio.Task[ScenarioResult]) -> None:
        # Let the owner reap its children before Runner cancels their reader tasks.
        async with asyncio.timeout(CLEANUP_TIMEOUT + 1):
            await asyncio.shield(task)

    def run[T](self, coroutine: Coroutine[object, object, T]) -> T:
        try:
            pending = asyncio.run_coroutine_threadsafe(coroutine, self.get_loop())
        except BaseException:
            coroutine.close()
            raise
        try:
            return pending.result(timeout=self.timeout)
        except CancelledError as error:
            if self.failure is not None:
                raise Inconclusive(f"INCONCLUSIVE: {public_text(self.failure)}") from error
            raise
        except TimeoutError as error:
            pending.cancel()
            raise Inconclusive("INCONCLUSIVE: SERVICE_LOOP_TIMEOUT: live operation did not finish") from error

    def close(self) -> None:
        if self.thread is None:
            self.runner.close()
            return
        self.closing = True
        assert self._loop is not None
        if self.failure is None:
            self._loop.call_soon_threadsafe(self._loop.stop)
        self.thread.join(CLEANUP_TIMEOUT + 2)
        if self.thread.is_alive():
            raise Inconclusive("INCONCLUSIVE: SERVICE_LOOP_TIMEOUT: worker did not stop")
        if self.failure is not None:
            raise Inconclusive(f"INCONCLUSIVE: {public_text(self.failure)}")


class _RunControl:
    """Defer signals inside asyncio, then interrupt pytest after target cleanup."""

    def __init__(self) -> None:
        self.signals = ShutdownSignals()
        self.driving = False
        self.previous: dict = {}

    def install(self) -> None:
        self.driving = True
        try:
            for sig in (signal.SIGINT, signal.SIGTERM):
                self.previous[sig] = signal.getsignal(sig)
                signal.signal(sig, self.receive)
        finally:
            self.driving = False

    def receive(self, sig, frame) -> None:
        self.signals._receive(sig, frame)
        if not self.driving:
            self.check()

    def check(self) -> None:
        if self.signals.requested:
            raise KeyboardInterrupt("TwinBench run interrupted")

    def restore(self) -> None:
        for sig, handler in self.previous.items():
            signal.signal(sig, handler)
        self.previous.clear()

    def drive[T](
        self,
        runner: asyncio.Runner | _ServiceLoop,
        make: Callable[[], Coroutine[object, object, T]],
        *,
        cleanup: bool = False,
    ) -> T:
        self.driving = True
        try:
            # No coroutine exists until the loop is fully constructed. Signals
            # during construction only set a flag, avoiding partial-loop finalizers.
            runner.get_loop()
            if not cleanup:
                self.check()
            return runner.run(make())
        finally:
            self.driving = False

    def close_loop(self, runner: asyncio.Runner | _ServiceLoop) -> None:
        self.driving = True
        try:
            runner.close()
        finally:
            self.driving = False
            self.restore()


@dataclass(slots=True, frozen=True)
class Sample:
    target: str
    program: dict[str, object] | None = None


class Samples:
    def twin(self) -> Sample:
        return Sample("twin")

    def qemu(
        self, *, sample: str | None = None, binary: str | None = None, args: list[str] | None = None, i2c: bool = False
    ) -> Sample:
        program: dict[str, object] = {"args": args or [], "i2c": i2c}
        if sample is not None:
            program["sample"] = sample
        if binary is not None:
            program["binary"] = binary
        return Sample("qemu", program)


class BenchFactory:
    def __init__(
        self, *, qemu: bool, name: str, root: Path | None = None, record: Callable[[ScenarioResult], None] | None = None
    ) -> None:
        self.qemu, self.name = qemu, name
        self.root = root if root is not None else Path.cwd()
        self.record = record
        self.active: list[LiveRun] = []

    def __call__(
        self,
        path: str | Path | None = None,
        *,
        devices: list[dict[str, object]] | None = None,
        timeout: float = 30,
        port: int = 0,
        guest_command: str | Path = "tools/qnx-run.sh",
    ) -> Stand:
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be positive and finite")
        if path is not None and devices is not None:
            raise ValueError("provide a bench file or devices")
        try:
            data = read_scenario_data(self.root / path) if path is not None else {"devices": devices}
        except (OSError, ValueError) as error:
            raise Inconclusive(f"INCONCLUSIVE: SCENARIO_INPUT: {public_text(str(error))}") from error
        return Stand(self, data, timeout, port, self.root / guest_command)

    def close(self) -> None:
        for run in reversed(self.active):
            run.close(interrupted=True)


class Stand:
    def __init__(self, factory: BenchFactory, data: dict, timeout: float, port: int, access: Path) -> None:
        self.factory, self.data = factory, data
        self.timeout, self.port, self.access = timeout, port, access

    def run(self, program: Sample) -> LiveRun:
        expected = "qemu" if self.factory.qemu else "twin"
        if program.target != expected:
            raise Inconclusive(
                f"INCONCLUSIVE: TARGET_SELECTION: marker selects {expected}, sample selects {program.target}"
            )
        return LiveRun(self, program)


class LiveRun:
    """Execute each step immediately; evaluate checks only after closing coverage."""

    def __init__(self, stand: Stand, sample: Sample) -> None:
        self.stand = stand
        self.data: dict = {
            "name": stand.data.get("name", stand.factory.name),
            "target": sample.target,
            "devices": stand.data.get("devices"),
            "steps": [],
            "checks": [],
        }
        if sample.program is not None:
            self.data["program"] = sample.program
        self.result: ScenarioResult | None = None
        self.loop = _ServiceLoop(stand.timeout, self._service_failed)
        self.control = _RunControl()
        self.task: asyncio.Task[ScenarioResult] | None = None
        self.feed: ScenarioFeed | None = None
        self.closed = False

    def _service_failed(self, issue: str) -> asyncio.Task[ScenarioResult] | None:
        if self.feed is not None and self.feed.issue is None and self.task is not None and not self.task.done():
            self.feed.issue = issue
            self.task.cancel()
        return self.task

    def _parse(self) -> Scenario:
        # The parser requires checks; an empty interactive draft is not a final scenario.
        draft = dict(self.data)
        if not draft["checks"]:
            draft["checks"] = [{"name": "Draft", "kind": "eventually", "condition": {"kind": "gpio", "pin": 0}}]
        try:
            scenario = parse_scenario(draft)
            validate_steps(scenario)
        except ValueError as error:
            raise Inconclusive(f"INCONCLUSIVE: SCENARIO_INPUT: {error}") from error
        return scenario if self.data["checks"] else replace(scenario, checks=())

    async def _ready(self) -> None:
        assert self.task is not None and self.feed is not None
        ready = asyncio.create_task(self.feed.ready.wait())
        try:
            await asyncio.wait({self.task, ready}, return_when=asyncio.FIRST_COMPLETED)
            if self.task.done():
                self._result(self.task.result())
                assert self.result is not None
                if not self.control.signals.requested:
                    require_result(self.result)
        finally:
            ready.cancel()
            await asyncio.gather(ready, return_exceptions=True)

    async def _start(self) -> None:
        self.feed = ScenarioFeed(self._parse())
        self.task = asyncio.create_task(
            run_scenario(
                self.feed.scenario,
                port=self.stand.port,
                timeout=self.stand.timeout,
                access=self.stand.access,
                signals=self.control.signals,
                log=print,
                feed=self.feed,
            )
        )
        await self._ready()

    def __enter__(self) -> LiveRun:
        _sync_test()
        self.stand.factory.active.append(self)
        try:
            self.control.install()
            self.control.drive(self.loop, self._start)
            self.control.check()
        except BaseException:
            self.close(interrupted=True)
            raise
        return self

    def _step(self, kind: str, fields: dict) -> None:
        if self.closed or self.task is None or self.feed is None:
            raise RuntimeError("run context is not active")
        self.data["steps"].append({"kind": kind, **fields})
        scenario = self._parse()
        self.control.drive(self.loop, lambda: self._submit(scenario))
        self.control.check()

    async def _submit(self, scenario: Scenario) -> None:
        assert self.feed is not None and self.task is not None
        if self.task.done():
            await self._ready()
            return
        self.feed.scenario = scenario
        self.feed.ready.clear()
        self.feed.queue.put_nowait(scenario)
        await self._ready()

    def _check(self, kind: str, fields: dict) -> None:
        if self.closed or self.task is None:
            raise RuntimeError("run context is not active")
        self.data["checks"].append({"kind": kind, **fields})
        self._parse()

    def wait(self, **fields):
        self._step("wait", fields)

    def observe(self, **fields):
        self._step("observe", fields)

    def press(self, **fields):
        self._step("press", fields)

    def release(self, **fields):
        self._step("release", fields)

    def motion(self, **fields):
        self._step("motion", fields)

    def set(self, **fields):
        self._step("set", fields)

    def twin(self, **fields):
        self._step("twin", fields)

    def model_fault(self, **fields):
        self._step("model_fault", fields)

    def target_fault(self, **fields):
        self._step("target_fault", fields)

    def within(self, **fields):
        self._check("within", fields)

    def eventually(self, **fields):
        self._check("eventually", fields)

    def never(self, **fields):
        self._check("never", fields)

    def max_gap(self, **fields):
        self._check("max_gap", fields)

    async def _finish(self, interrupted: bool) -> None:
        assert self.task is not None and self.feed is not None
        if not self.task.done():
            if interrupted:
                if not self.control.signals.requested:
                    self.task.cancel()
            else:
                self.feed.scenario = self._parse()
                self.feed.queue.put_nowait(None)
        self._result(await self.task)

    def _result(self, result: ScenarioResult) -> None:
        if self.result is not result:
            self.result = result
            if self.stand.factory.record is not None:
                self.stand.factory.record(result)

    def close(self, *, interrupted: bool = False) -> None:
        if self.closed:
            return
        try:
            if self.task is not None and self.loop.failure is None:
                self.control.drive(self.loop, lambda: self._finish(interrupted), cleanup=True)
        finally:
            self.closed = True
            try:
                self.control.close_loop(self.loop)
            finally:
                if self.task is not None and self.task.done() and not self.task.cancelled():
                    self._result(self.task.result())

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close(interrupted=exc_type is not None)
        if exc_type is None:
            self.control.check()
            assert self.result is not None
            require_result(self.result)


def run_file(
    path: str | Path,
    *,
    timeout: float = 30,
    port: int = 0,
    guest_command: str | Path = "tools/qnx-run.sh",
    qemu: bool = False,
    record: Callable[[ScenarioResult], None] | None = None,
) -> ScenarioResult:
    _sync_test()
    path = Path(path)
    results: list[ScenarioResult] = []
    control, loop = _RunControl(), asyncio.Runner()
    try:
        control.install()
        control.drive(
            loop,
            lambda: run_files(
                [path],
                port=port,
                timeout=timeout,
                junit=None,
                html=None,
                access=Path(guest_command),
                signals=control.signals,
                log=print,
                collect=results,
                target="qemu" if qemu else "twin",
            ),
        )
    finally:
        control.close_loop(loop)
        if results and record is not None:
            record(results[0])
    control.check()
    return require_result(results[0])
