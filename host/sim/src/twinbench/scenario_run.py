"""Execute core scenario decisions; retain evidence and report shell failures."""

import asyncio
import errno
import json
import os
import platform
import re
import stat
import sys
import tomllib
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from twinbench.bench import Device
from twinbench.custom import resolve_devices
from twinbench.fault_control import scenario_fault
from twinbench.run_targets import CLEANUP_TIMEOUT, ROOT, QemuTarget, TargetError, TwinTarget
from twinbench.runtime import Connection, LinkServer, RuntimeEvent
from twinbench.signals import ShutdownSignals
from twinbench_core.link import I2cResponse
from twinbench_core.models import Hcsr04
from twinbench_core.report import html_report, junit_report
from twinbench_core.scenario import (
    ActionStep,
    DisplayObservation,
    I2cReply,
    ModelFaultStep,
    ObserveStep,
    RunState,
    Scenario,
    ScenarioResult,
    TargetFaultStep,
    TwinStep,
    WaitStep,
    acknowledge,
    advance,
    enter_imperative_step,
    evaluate_program_output,
    evaluate_scenario,
    parse_scenario,
)
from twinbench_core.scenario_schema import Step
from twinbench_core.session import SessionError
from twinbench_core.timeline import Timeline, Verdict

type Observation = DisplayObservation | I2cReply

REPORT_TIMEOUT = 2.0
REPORT_WORKER = "from twinbench.scenario_run import _report_worker; _report_worker()"


def _report_stat(path: Path) -> os.stat_result | None:
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise OSError(errno.EINVAL, "expected a regular report file")
    return info


def _report_worker() -> None:
    """Keep potentially blocking filesystem operations outside the command process."""
    path, temporary = map(Path, sys.argv[1:3])
    try:
        text = sys.stdin.buffer.read().decode("utf-8")
        original = _report_stat(path)
        original_identity = None if original is None else (original.st_dev, original.st_ino)
        destination = path.resolve()
        if destination.parent != temporary.parent:
            raise OSError(errno.EBUSY, "report path changed during write")
        if original is not None:
            # Check write permission without truncating or waiting on a substituted FIFO.
            fd = os.open(destination, os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise OSError(errno.EINVAL, "expected a regular report file")
            finally:
                os.close(fd)
        with temporary.open("x", encoding="utf-8") as stream:
            stream.write(text)
            if original is not None:
                os.fchmod(stream.fileno(), stat.S_IMODE(original.st_mode))
        current = _report_stat(path)
        identity = None if current is None else (current.st_dev, current.st_ino)
        if identity != original_identity or path.resolve() != destination:
            raise OSError(errno.EBUSY, "report path changed during write")
        # Replacement never opens the destination, even if it changes after the check.
        temporary.replace(destination)
    except OSError as error:
        print(json.dumps([error.errno, error.strerror or "I/O error"]))


async def _write_report(path: Path, text: str, signals: ShutdownSignals) -> None:
    generation = signals.generation
    temporary = path.resolve().with_name(f".twinbench-report-{uuid4().hex}.tmp")
    process: asyncio.subprocess.Process | None = None
    loop = asyncio.get_running_loop()
    current = asyncio.current_task()
    assert current is not None

    def stop() -> None:
        loop.call_soon_threadsafe(current.cancel)

    signals.bind_after(stop, generation)
    try:
        async with asyncio.timeout(REPORT_TIMEOUT):
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                REPORT_WORKER,
                str(path),
                str(temporary),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            output, _ = await process.communicate(text.encode("utf-8"))
        if process.returncode != 0:
            raise OSError(errno.EIO, "report writer process failed")
        if output:
            code, reason = json.loads(output)
            raise OSError(code, reason)
    except TimeoutError:
        raise OSError(errno.ETIMEDOUT, "report write deadline expired") from None
    except asyncio.CancelledError:
        raise OSError(errno.EINTR, "report write interrupted by shutdown") from None
    finally:
        signals.bind(None)
        try:
            if process is not None and process.returncode is None:
                process.kill()
                async with asyncio.timeout(1):
                    await process.communicate()
        finally:
            temporary.unlink(missing_ok=True)


class ScenarioFeed:
    """Pause the shared executor between steps supplied by a synchronous caller."""

    def __init__(self, scenario: Scenario) -> None:
        self.scenario = scenario
        self.queue: asyncio.Queue[Scenario | None] = asyncio.Queue()
        self.ready = asyncio.Event()
        self.issue: str | None = None

    async def next(self) -> Scenario | None:
        self.ready.set()
        return await self.queue.get()


def public_text(text: str) -> str:
    """Remove local host paths from diagnostics and report metadata."""
    text = text.replace(str(ROOT), "<repository>").replace(str(Path.home()), "<home>").replace("t_ns=None", "t_ns=-")
    return re.sub(r"/(?:Users|home|private|tmp|var)/[^\s'\"<>;]+", "<host-path>", text)


def line_text(text: str, limit: int = 700) -> str:
    """One physical output line; bound fields before the verdict is assembled."""
    escaped = json.dumps(public_text(text), ensure_ascii=True)[1:-1]
    data = escaped.encode("ascii")
    return escaped if len(data) <= limit else data[: limit - 3].decode("ascii") + "..."


def json_name(value: str) -> str:
    raw_name = public_text(value)[:160]
    while len(name := json.dumps(raw_name, ensure_ascii=True)) > 180:
        raw_name = raw_name[:-1]
    return name


def summary_line(result: ScenarioResult) -> str:
    parts = result.reason.split("; ")
    status = parts[-1] if re.fullmatch(r"PROGRAM_EXITED status=\d+", parts[-1]) else None
    details = "; ".join(part for part in parts[:3] if part != status)
    suffix = f"; {status}" if status is not None else ""
    reason = line_text(details, 500 - len(suffix)) + suffix
    return f"SCENARIO verdict={result.verdict.value} name={json_name(result.name)} reason={reason}"


def _entry(label, item) -> str:
    stamp = "-" if item.result.t_ns is None else str(item.result.t_ns)
    return (
        f"t_ns={stamp} {label} verdict={item.result.verdict.value} name={json_name(item.name)} "
        f"reason={line_text(item.result.reason)}"
    )


def _public_result(result: ScenarioResult) -> ScenarioResult:
    def entries(items):
        return tuple(
            replace(
                item, name=public_text(item.name), result=replace(item.result, reason=public_text(item.result.reason))
            )
            for item in items
        )

    return replace(
        result,
        name=public_text(result.name),
        reason=public_text(result.reason),
        steps=entries(result.steps),
        checks=entries(result.checks),
    )


def _input_error(name: str, reason: str) -> ScenarioResult:
    return ScenarioResult(public_text(name), Verdict.INCONCLUSIVE, public_text(reason), None, (), ())


def read_scenario_data(path: Path) -> dict:
    """Read a regular TOML input without allowing a pipe to block the runner."""
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("expected a regular scenario file")
    with path.open("rb") as source:
        return resolve_devices(tomllib.load(source), path.parent)


def validate_steps(scenario: Scenario) -> None:
    devices = tuple(Device(device.name, device.model) for device in scenario.devices)
    for index, step in enumerate(scenario.steps):
        if isinstance(step, (ModelFaultStep, TargetFaultStep)):
            try:
                scenario_fault(step, devices)
            except ValueError as error:
                field = (
                    "device" if isinstance(step, ModelFaultStep) else "pin" if step.payload.scope == 1 else "address"
                )
                raise ValueError(f"steps[{index}].{field}: {error}") from error


async def _barrier(connection: Connection) -> int:
    await connection.synchronize()
    pending = tuple(binding.pending for binding in connection.bindings.values() if binding.pending is not None)
    if pending:
        await asyncio.gather(*(asyncio.shield(job) for job in pending))
    if connection.model_issue is not None:
        raise SessionError(connection.model_issue)
    await connection.synchronize()
    watermark = connection.session.watermark_ns
    if watermark is None:
        raise TargetError("TARGET_WATERMARK_MISSING")
    return watermark


async def _execute(step: Step, connection: Connection, target: TwinTarget | QemuTarget) -> None:
    if isinstance(step, TwinStep):
        await target.command(step.command)
    elif isinstance(step, ActionStep):
        if step.action == "set":
            assert step.field is not None and step.value is not None
            await connection.configure(step.device, step.field, step.value)
        elif step.action == "rotate":
            await connection.action(step.device, step.action, steps=step.steps, direction=step.direction)
        else:
            await connection.action(step.device, step.action)
    elif isinstance(step, (ModelFaultStep, TargetFaultStep)):
        devices = tuple(binding.device for binding in connection.bindings.values())
        await connection.fault(*scenario_fault(step, devices))
    else:
        raise TargetError("SCENARIO_DECISION_UNSUPPORTED")


async def _changed_or_tick(connection: Connection, deadline_ns: int | None) -> None:
    delay = 0.02
    if deadline_ns is not None and connection.session.watermark_ns is not None:
        delay = min(delay, max(0.000001, (deadline_ns - connection.session.watermark_ns) / 1e9))
    try:
        async with asyncio.timeout(delay):
            await connection.changed.wait()
    except TimeoutError:
        return


async def _connect(server: LinkServer, target: TwinTarget | QemuTarget) -> Connection:
    accepted = asyncio.create_task(server.next_connection())
    try:
        while not accepted.done():
            await asyncio.wait({accepted}, timeout=0.05)
            if not accepted.done():
                await target.health()
        return accepted.result()
    finally:
        accepted.cancel()
        await asyncio.gather(accepted, return_exceptions=True)


async def run_scenario(
    scenario: Scenario,
    *,
    port: int,
    timeout: float,
    access: Path,
    signals: ShutdownSignals,
    log: Callable[[str], None],
    environment: dict[str, str] | None = None,
    feed: ScenarioFeed | None = None,
) -> ScenarioResult:
    source_feed = feed
    state = RunState()
    timeline = Timeline()
    observations: list[Observation] = []
    connection: Connection | None = None
    try:
        validate_steps(scenario)
    except ValueError as error:
        return _input_error(scenario.name, f"SCENARIO_INPUT: {error}")
    target: TwinTarget | QemuTarget
    sensors = tuple(
        (device.model.trigger, device.model.echo) for device in scenario.devices if isinstance(device.model, Hcsr04)
    )
    if scenario.target == "twin":
        target = TwinTarget(lambda message: log(line_text(message, 950)), hcsr04=sensors)
    else:
        assert scenario.program is not None
        target = QemuTarget(
            scenario.program, access, lambda message: log(line_text(message, 950)), timeout=timeout, hcsr04=sensors
        )
    issue: str | None = None
    cleanup_issue: str | None = None
    cleaned = False
    stage = "target startup"
    current = asyncio.current_task()
    assert current is not None
    loop = asyncio.get_running_loop()

    def stop() -> None:
        # A Python signal handler may interrupt a restarted selector wait.
        # Wake its self-pipe instead of only scheduling cancellation callbacks.
        loop.call_soon_threadsafe(current.cancel)

    signals.bind(stop)

    def observe(source: Connection, event: RuntimeEvent) -> None:
        if event.kind == "display" and event.display is not None and event.device is not None:
            observations.append(DisplayObservation(event.device, event.display))
        if event.kind == "i2c_reply" and event.frame is not None:
            frame = event.frame
            assert isinstance(frame.payload, I2cResponse)
            observations.append(I2cReply(frame.t_ns, frame.seq, frame.payload))

    def link_log(message: str) -> None:
        if message.startswith("ERROR LINK_CLOSE_"):
            log(line_text(message, 950))

    def covered() -> tuple[Observation, ...]:
        return tuple(
            observation
            for observation in observations
            if isinstance(observation, I2cReply)
            or (
                timeline.start_ns is not None
                and timeline.end_ns is not None
                and timeline.start_ns <= observation.t_ns <= timeline.end_ns
            )
        )

    def progress(previous: int) -> None:
        for item in state.results[previous:]:
            log(_entry("STEP", item))

    async def cleanup() -> None:
        nonlocal cleaned, cleanup_issue
        signals.bind(None)
        if not cleaned:
            try:
                async with asyncio.timeout(CLEANUP_TIMEOUT + 1):
                    await target.close()
            except TimeoutError:
                cleanup_issue = f"CLEANUP_TIMEOUT: target={scenario.target} owned_pids={getattr(target, 'pids', [])}"
            except Exception as error:
                cleanup_issue = f"CLEANUP_FAILED: {error}"
            cleaned = True

    try:
        async with LinkServer(
            tuple(Device(device.name, device.model) for device in scenario.devices),
            host="127.0.0.1",
            port=port,
            timeout=min(timeout, 3.0),
            log=link_log,
            observe=observe,
        ) as server:
            try:
                async with asyncio.timeout(timeout):
                    log(f"RUN_STARTED name={json_name(scenario.name)} target={scenario.target} port={server.port}")
                    await target.start(server.port)
                    stage = "target connection"
                    connection = await _connect(server, target)
                    stage = "target readiness"
                    await connection.wait_ready()
                    before_program = await _barrier(connection)
                    event_boundary = connection.session.start_ns if scenario.target == "twin" else before_program
                    stage = "program startup"
                    await target.program()
                    while True:
                        await target.health()
                        await _barrier(connection)
                        timeline = connection.timeline()
                        if state.entered_ns is None:
                            state = RunState(entered_ns=timeline.end_ns, event_start_ns=event_boundary)
                        if feed is not None and state.index == len(scenario.steps):
                            update = await feed.next()
                            scenario = feed.scenario
                            if update is not None:
                                watermark = await _barrier(connection)
                                timeline = connection.timeline()
                                if isinstance(scenario.steps[state.index], (WaitStep, ObserveStep)):
                                    state = enter_imperative_step(state, timeline, watermark)
                                continue
                            feed = None
                        previous = len(state.results)
                        decision = advance(scenario, state, timeline, covered())
                        state = decision.state
                        progress(previous)
                        if not state.stopped and decision.step is None and feed is not None:
                            continue
                        if state.stopped or decision.step is None:
                            await target.health(force=True)
                            break
                        stage = f"step '{decision.step.name}'"
                        if isinstance(decision.step, (WaitStep, ObserveStep)):
                            connection.changed.clear()
                            await _changed_or_tick(connection, decision.deadline_ns)
                        else:
                            await _execute(decision.step, connection, target)
                            watermark = await _barrier(connection)
                            previous = len(state.results)
                            state = acknowledge(scenario, decision, watermark)
                            progress(previous)
                    if not state.stopped and state.index == len(scenario.steps):
                        stage = "final target barrier"
                        await _barrier(connection)
                        timeline = await connection.finish()
            except SessionError as error:
                if scenario.target == "qemu" and str(error).startswith("LINK_"):
                    # Diagnose service death while the owned processes still exist.
                    # A broken link alone cannot distinguish it from transport loss.
                    await target.health(force=True)
                raise
            finally:
                if connection is not None:
                    timeline = connection.timeline()
                await cleanup()
    except asyncio.CancelledError:
        issue = (source_feed.issue if source_feed is not None else None) or "INTERRUPTED: shutdown requested"
    except TimeoutError:
        issue = f"SCENARIO_TIMEOUT: host deadline expired during {stage}"
    except (TargetError, SessionError) as error:
        issue = str(error)
    except OSError as error:
        issue = (
            f"LINK_PORT_IN_USE: port={port} is already in use"
            if error.errno == errno.EADDRINUSE
            else f"RUNNER_IO_ERROR: {error.strerror}"
        )
    except Exception as error:
        issue = f"RUNNER_ERROR: {type(error).__name__}: {error}"
    finally:
        await cleanup()
        if connection is not None and connection.close_issue is not None:
            # The observation snapshot predates target cleanup. Retain a flush
            # failure discovered on context exit without treating normal EOF
            # from stopping the owned target as a failed scenario.
            close_issue = connection.close_issue
            if timeline.issue is not None:
                close_issue = f"{timeline.issue}; {close_issue}"
            timeline = replace(timeline, issue=close_issue)
        if environment is not None:
            environment["configuration"] = target.configuration
    if cleanup_issue is not None:
        issue = f"{issue}; {cleanup_issue}" if issue else cleanup_issue
    if issue is not None:
        combined = timeline.issue or issue
        if timeline.issue is not None and issue != timeline.issue:
            combined += "; " + issue
        timeline = replace(timeline, complete=False, issue=combined)
    try:
        result = _public_result(evaluate_scenario(scenario, timeline, covered(), steps=state.results))
    except Exception as error:
        return _input_error(scenario.name, f"RUNNER_EVALUATION_FAILED: {type(error).__name__}: {error}")
    if issue is not None:
        cause = public_text(issue)
        details = [part for part in result.reason.split("; ") if not any(item in part for item in cause.split("; "))]
        result = replace(result, reason="; ".join([cause, *details]))
    if connection is not None and connection.model_issue is not None:
        result = replace(result, verdict=Verdict.INCONCLUSIVE)
    if isinstance(target, QemuTarget) and scenario.program is not None and scenario.program.output_contains:
        result = evaluate_program_output(
            result,
            scenario.program,
            tuple(target.output),
            complete=issue is None and target.output_complete and timeline.complete,
        )
    if target.program_status is not None and result.verdict == Verdict.INCONCLUSIVE:
        result = replace(result, reason=f"{result.reason}; PROGRAM_EXITED status={target.program_status}")
    for item in result.steps[len(state.results) :]:
        log(_entry("STEP", item))
    return result


async def run_files(
    paths: list[Path],
    *,
    port: int,
    timeout: float,
    junit: Path | None,
    html: Path | None,
    access: Path,
    signals: ShutdownSignals,
    log: Callable[[str], None],
    finals: list[str] | None = None,
    diagnostics: list[str] | None = None,
    collect: list[ScenarioResult] | None = None,
    target: str | None = None,
) -> int:
    def report_error(option: str, error: OSError) -> None:
        message = (
            f"REPORT_WRITE_FAILED option={option} verdict=INCONCLUSIVE "
            f"reason={line_text(error.strerror or 'I/O error')}"
        )
        if diagnostics is not None:
            diagnostics.append(message)
            # Retain independent stderr evidence without duplicating merged output.
            if os.path.samestat(os.fstat(1), os.fstat(2)):
                return
        if finals is not None:
            finals.append(message)
        else:
            log(message)

    invalid_report = False
    for option, path in (("--junit", junit), ("--html", html)):
        if path is not None:
            try:
                _report_stat(path)
            except OSError as error:
                if error.errno == errno.EINVAL:
                    report_error(option, error)
                    invalid_report = True
                # Other I/O errors retain their post-scenario report-write handling.
    if invalid_report:
        return 2
    started = asyncio.get_running_loop().time()
    timestamp = datetime.now(UTC).isoformat()
    results: list[ScenarioResult] = []
    configurations: set[str] = set()
    for path in paths:
        try:
            scenario = parse_scenario(read_scenario_data(path))
            validate_steps(scenario)
            if target is not None and scenario.target != target:
                raise ValueError(f"TARGET_SELECTION: marker selects {target}, scenario selects {scenario.target}")
        except OSError as error:
            result = _input_error(path.name, f"SCENARIO_INPUT: {path.name}: {error.strerror}")
        except (ValueError, RecursionError) as error:
            result = _input_error(path.name, f"SCENARIO_INPUT: {path.name}: {error}")
        else:
            if signals.requested:
                result = _input_error(scenario.name, "INTERRUPTED: shutdown requested")
            else:
                environment: dict[str, str] = {}
                result = await run_scenario(
                    scenario,
                    port=port,
                    timeout=timeout,
                    access=access,
                    signals=signals,
                    log=log,
                    environment=environment,
                )
                if environment:
                    configurations.add(environment["configuration"])
        results.append(result)
        if collect is not None:
            collect.append(result)
        for item in result.checks:
            log(_entry("CHECK", item))
        if finals is not None:
            finals.append(summary_line(result))
        else:
            log(summary_line(result))
    elapsed_s = asyncio.get_running_loop().time() - started
    hostname = f"{platform.system()} {platform.machine()}"
    report_issue = False
    for option, path in (("--junit", junit), ("--html", html)):
        if path is None:
            continue
        try:
            text = (
                junit_report(tuple(results), hostname=hostname, timestamp=timestamp, elapsed_s=elapsed_s)
                if option == "--junit"
                else html_report(
                    tuple(results),
                    hostname=hostname,
                    timestamp=timestamp,
                    elapsed_s=elapsed_s,
                    configuration=", ".join(sorted(configurations)) or "No target started",
                )
            )
            await _write_report(path, text, signals)
        except OSError as error:
            report_issue = True
            report_error(option, error)
    if any(result.verdict == Verdict.FAIL for result in results):
        return 1
    return 2 if report_issue or any(result.verdict == Verdict.INCONCLUSIVE for result in results) else 0
