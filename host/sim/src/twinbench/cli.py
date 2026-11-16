"""Command-line entry point: ``uv run twinbench ...``."""

import sys

from twinbench.signals import install_run_signals

if len(sys.argv) > 1 and sys.argv[1] == "run":
    install_run_signals()

import asyncio
import json
import math
import os
import signal
from collections.abc import Callable
from pathlib import Path
from typing import Annotated

import typer

from twinbench import __version__
from twinbench.bench import Device, load_bench
from twinbench.doctor import run_doctor
from twinbench.fault_control import parse_fault_command
from twinbench.runtime import DEFAULT_PORT, Connection, LinkServer
from twinbench.signals import ShutdownSignals
from twinbench.stdin import command_input
from twinbench_core import __version__ as core_version
from twinbench_core.models import CustomI2c, Reading

app = typer.Typer(no_args_is_help=True, add_completion=False)
DEFAULT_CONNECT_TIMEOUT = 3.0


def _positive_seconds(value: float) -> float:
    if not math.isfinite(value) or value <= 0:
        raise typer.BadParameter("must be a positive finite number of seconds")
    return value


@app.callback()
def _root() -> None:
    """TwinBench: run the official QNX 8.0 hardware samples with no hardware."""


@app.command()
def version() -> None:
    """Print the TwinBench version."""
    typer.echo(f"twinbench {__version__} (core {core_version})")


@app.command()
def doctor(
    timeout: Annotated[
        float, typer.Option(callback=_positive_seconds, help="Deadline in seconds for each external probe.")
    ] = 3,
) -> None:
    """Check common tools and the optional QNX environment without changing it.

    Statuses: OK, MISSING, PROBLEM, UNKNOWN (unrecognized reply), SKIPPED.
    Exit codes: 1 if any MISSING/PROBLEM; otherwise 2 if UNKNOWN; otherwise 0 all ready.
    Doctor failure or interruption also leaves readiness unknown.
    The target twin works without SDP, Docker or QEMU. No license contents are read.
    """
    run_doctor(timeout)


def main() -> None:
    try:
        app()
    except (Exception, KeyboardInterrupt) as error:
        if len(sys.argv) <= 1 or sys.argv[1] != "run":
            raise
        _run_error(error)
        raise SystemExit(2) from None


def _run_error(error: BaseException) -> None:
    message = f'SCENARIO verdict=INCONCLUSIVE name="command" reason=COMMAND_FAILED: {type(error).__name__}\n'
    try:
        os.write(2, message.encode("ascii"))
    except OSError:
        raise SystemExit(2) from None
    install_run_signals().seal()


@app.command()
def run(
    scenarios: Annotated[list[Path], typer.Argument(readable=False, help="One or more scenario TOML files.")],
    junit: Annotated[Path | None, typer.Option(help="Write a combined JUnit XML report.")] = None,
    html: Annotated[Path | None, typer.Option(help="Write a standalone HTML report.")] = None,
    timeout: Annotated[
        float, typer.Option(callback=_positive_seconds, help="Host deadline in seconds for each scenario.")
    ] = 30,
    port: Annotated[int, typer.Option(min=0, max=65535, help="Link port; 0 selects a free port.")] = 0,
    guest_command: Annotated[Path, typer.Option(hidden=True)] = Path("tools/qnx-run.sh"),
) -> None:
    """Run scenarios on their declared twin or qemu target, with target-time checks.

    Exit codes: 0 all PASS, 1 any FAIL, otherwise 2 INCONCLUSIVE.
    Build missing binaries separately; this command never builds or starts QEMU.
    """
    try:
        from twinbench.output import QueuedLog, write_final_lines
        from twinbench.scenario_run import run_files

        signals = install_run_signals()
        finals: list[str] = []
        diagnostics: list[str] = []
        with QueuedLog(sys.stdout, sys.stderr) as log:
            code = asyncio.run(
                run_files(
                    scenarios,
                    port=port,
                    timeout=timeout,
                    junit=junit,
                    html=html,
                    access=guest_command,
                    signals=signals,
                    log=log,
                    finals=finals,
                    diagnostics=diagnostics,
                )
            )
        if diagnostics:
            write_final_lines(diagnostics, fd=2)
        drained = log.finish()
        losses = log.loss_lines()
        if not drained or not write_final_lines(finals, signals=signals):
            write_final_lines(
                [
                    *losses,
                    'SCENARIO verdict=INCONCLUSIVE name="command" reason=FINAL_OUTPUT_INTERRUPTED output=incomplete',
                ],
                fd=2,
            )
            code = 1 if code == 1 else 2
        signals.seal()
    except (Exception, KeyboardInterrupt) as error:
        _run_error(error)
        raise typer.Exit(2) from None
    raise typer.Exit(code)


@app.command()
def up(
    bench: Annotated[Path, typer.Option(help="Bench TOML file with devices.")],
    host: Annotated[str, typer.Option(help="TCP and HTTP listen address (default: loopback only).")] = "127.0.0.1",
    port: Annotated[int, typer.Option(min=0, max=65535, help="TCP link port; 0 selects a free port.")] = DEFAULT_PORT,
    http_port: Annotated[
        int, typer.Option(min=0, max=65535, help="HTTP/WebSocket port; 0 selects a free port.")
    ] = 8000,
    timeout: Annotated[
        float, typer.Option(callback=_positive_seconds, help="Seconds for link handshake, frames and browser sends.")
    ] = 3,
) -> None:
    """Serve a live bench until SIGINT/SIGTERM, accepting target reconnections.

    Defaults: TCP 127.0.0.1:4242, HTTP http://127.0.0.1:8000,
    WebSocket ws://127.0.0.1:8000/ws, snapshot /api/snapshot.
    Actual addresses are printed after startup. No target or browser is required.
    Device kinds: led, button, pir, sg90, drv8833, sht3x, bh1750, lcd1602;
    see sim --help for TOML options.
    """
    signals = ShutdownSignals()
    signals.install()
    from twinbench.board import run_board
    from twinbench.output import QueuedLog, write_final_lines

    code = 0
    with QueuedLog(sys.stdout, sys.stderr) as log:
        try:
            asyncio.run(run_board(load_bench(bench), host, port, http_port, timeout, log, signals))
        except (OSError, ValueError) as error:
            log.error(f"ERROR SERVER_FAILED: {error} verdict=INCONCLUSIVE")
            code = 2
    drained = log.finish()
    if losses := log.loss_lines():
        write_final_lines(
            [*losses, "SERVER_STOPPED verdict=INCONCLUSIVE reason=output_incomplete"], fd=2, signals=signals
        )
    if not drained or code:
        raise typer.Exit(2)


@app.command()
def sim(
    bench: Annotated[Path, typer.Option(help="Bench TOML file with \\[\\[devices]] tables.")],
    host: Annotated[str, typer.Option(help="Listen address; QEMU reaches the Mac as 10.0.2.2.")] = "127.0.0.1",
    port: Annotated[int, typer.Option(min=0, max=65535, help="TCP link port; 0 selects a free port.")] = DEFAULT_PORT,
    connect_timeout: Annotated[
        float,
        typer.Option(callback=_positive_seconds, help="Maximum seconds for wait to connect and receive the snapshot."),
    ] = DEFAULT_CONNECT_TIMEOUT,
) -> None:
    r"""Run a live bench. Commands: wait \[target], press NAME, release NAME, motion NAME,
    rotate NAME STEPS cw|ccw, set NAME FIELD VALUE, fault NAME SCOPE KIND SEED [KEY=JSON ...], quit.
    Fault scopes: model, gpio, i2c. Use kind clear to remove a fault.
    Example: fault climate model noise 42 field="temperature_c" value=2.
    JSON values must have no spaces. Commands also work with redirected stdin.

    Actions require a ready target; otherwise they are ignored with NO_TARGET.
    Use wait (or wait target) before script actions. It waits for connection and
    the complete snapshot, bounded by --connect-timeout (default 3 seconds).
    Quit or EOF as the next command interrupts wait. Later script commands keep
    their order after wait completes.

    TOML: each \[\[devices]] table requires name, kind (led/button/pir/sg90/drv8833)
    and pin (0..27). Names and all bound pins must be unique. Button options: contact_level=0
    (GND) or 1 (3V3), bounce_ns=[] (even-length increasing positive offsets).
    PIR option: hold_ns=1000000000. Example: scenarios/led-button.toml.
    SG90 uses pin for PWM. DRV8833 uses pin for enable PWM; options:
    right_pins=[10,9], left_pins=[8,11], reverse_left=true.
    Examples: scenarios/servo.toml, scenarios/motor.toml.
    I2C kinds sht3x, bh1750, lcd1602 require bus (0..255) and address (0..127)
    instead of pin. Each bus/address pair must be unique. SHT3x options:
    temperature_c=25.0 (-45..130), humidity_pct=50.0 (0..100).
    BH1750 option: illuminance_lux=100.0 (0..54612.5).
    Use set NAME temperature_c VALUE, set NAME humidity_pct VALUE or
    set NAME illuminance_lux VALUE to change readings for this target session.
    Changes preserve pending sensor data and bus state; the next measurement
    samples the new configuration. LCD displays include both 16-character lines.
    Examples: scenarios/sht3x.toml, scenarios/bh1750.toml, scenarios/lcd1602.toml.
    HC-SR04 kind hcsr04 uses trigger and echo pins instead of pin, plus
    distance_mm=1000 (integer 20..4000). Use set NAME distance_mm INTEGER.
    The target must negotiate PHYS and be started with --hcsr04 TRIGGER:ECHO.
    Example: scenarios/hcsr04.toml. Echo readings use target NOTICE timestamps.
    Displays include commanded angle/pulse width or direction/normalized speed.
    Event timestamps are target nanoseconds. Offset uncertainty includes half RTT.
    """
    try:
        devices = load_bench(bench)
    except (OSError, ValueError) as error:
        typer.echo(f"ERROR {error}", err=True)
        raise typer.Exit(2) from error
    from twinbench.output import QueuedLog, write_final_lines

    signals = ShutdownSignals()
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    signals.install()
    code = 0
    finals: list[str] = []
    try:
        with QueuedLog(sys.stdout, sys.stderr) as log:
            try:
                issue = asyncio.run(_run_sim(devices, host, port, connect_timeout, log, signals))
                code = 2 if issue is not None else 0
            except (OSError, ValueError) as error:
                finals.append(f"ERROR {error}")
                code = 2
        incomplete = not log.finish()
        if incomplete:
            code = 2
            finals.extend(log.loss_lines())
        if signals.signum is not None or incomplete:
            detail = f" reason=output_incomplete dropped={log.dropped}" if incomplete else ""
            finals.append(f"OBSERVATION_STOPPED verdict=INCONCLUSIVE{detail}")
        if finals:
            try:
                write_final_lines(finals, fd=2, signals=signals)
            except OSError:
                code = 2
        if signals.signum is not None:
            code = 128 + signals.signum
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    if code:
        raise typer.Exit(code)


async def _run_sim(
    devices: tuple[Device, ...],
    host: str,
    port: int,
    connect_timeout: float,
    log: Callable[[str], None] = typer.echo,
    signals: ShutdownSignals | None = None,
) -> str | None:
    loop = asyncio.get_running_loop()
    current = asyncio.current_task()
    assert current is not None
    previous = {}
    if signals is None:
        signals = ShutdownSignals()
        previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
        signals.install()

    def stop() -> None:
        # Repeated signals must not cancel cleanup after its first cancellation.
        signals.bind(None)
        loop.call_soon_threadsafe(current.cancel)

    signals.bind(stop)
    try:
        return await _sim_loop(devices, host, port, connect_timeout, log)
    except asyncio.CancelledError:
        if not signals.requested:
            raise
        return None
    finally:
        signals.bind(None)
        for sig, handler in previous.items():
            signal.signal(sig, handler)


async def _sim_loop(
    devices: tuple[Device, ...], host: str, port: int, connect_timeout: float, log: Callable[[str], None]
) -> str | None:
    async with (
        LinkServer(devices, host=host, port=port, log=log) as server,
        command_input(sys.stdin) as reader,
    ):
        log(f"Listening on {host}:{server.port}; waiting for target")
        commands = (
            "wait [target] | press NAME | release NAME | motion NAME | set NAME FIELD VALUE | "
            "rotate NAME STEPS cw|ccw | fault NAME SCOPE KIND SEED [KEY=JSON ...] | quit"
        )
        log(f"Commands: {commands}")
        loop = asyncio.get_running_loop()
        connection_task = asyncio.create_task(server.next_connection())
        line_task = asyncio.create_task(reader.readline())
        closed_task: asyncio.Task[bool] | None = None
        ready_task: asyncio.Task[None] | None = None
        wait_deadline: asyncio.Future[None] | None = None
        wait_timer: asyncio.TimerHandle | None = None
        deferred_line = False
        connection: Connection | None = None

        def end_wait() -> None:
            nonlocal wait_deadline, wait_timer, deferred_line
            if wait_timer is not None:
                wait_timer.cancel()
            if wait_deadline is not None:
                wait_deadline.cancel()
            wait_deadline = None
            wait_timer = None
            deferred_line = False

        try:
            while True:
                pending: set[asyncio.Task[object] | asyncio.Future[None]] = {closed_task or connection_task}
                if not deferred_line:
                    pending.add(line_task)
                if ready_task is not None:
                    pending.add(ready_task)
                if wait_deadline is not None:
                    pending.add(wait_deadline)
                done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                if connection_task in done:
                    connection = connection_task.result()
                    closed_task = asyncio.create_task(connection.closed.wait())
                    ready_task = asyncio.create_task(connection.wait_ready())
                    log("Target connected; synchronizing bench")
                if closed_task in done:
                    assert connection is not None
                    return connection.issue
                if ready_task is not None and ready_task in done:
                    try:
                        ready_task.result()
                    except ValueError:
                        assert connection is not None and connection.issue is not None
                        return connection.issue
                    ready_task = None
                    if wait_deadline is not None:
                        end_wait()
                        log("TARGET_READY")
                if line_task.done() and not deferred_line:
                    line = line_task.result()
                    command = line.decode("utf-8", errors="replace").strip().split()
                    if command and command[0] == "set":
                        command = line.decode("utf-8", errors="replace").strip().split(maxsplit=3)
                    if not line or command == ["quit"]:
                        if connection is not None and connection.issue is None and connection.session.ready:
                            timeline = await connection.finish()
                            log(
                                f"t_ns={timeline.end_ns} OBSERVATION_COMPLETE "
                                "verdict=INCONCLUSIVE reason=no_scenario_assertion"
                            )
                        elif connection is None:
                            log("OBSERVATION_STOPPED verdict=INCONCLUSIVE reason=no_target_connected")
                        elif connection.issue is None:
                            log("OBSERVATION_STOPPED verdict=INCONCLUSIVE reason=target_not_ready")
                        return (
                            (connection.issue or getattr(connection, "model_issue", None))
                            if connection is not None
                            else None
                        )
                    if wait_deadline is not None:
                        # Keep one following command behind the explicit wait barrier.
                        deferred_line = True
                    elif command in (["wait"], ["wait", "target"]):
                        if connection is not None and connection.session.ready:
                            log("TARGET_READY")
                        else:
                            wait_deadline = loop.create_future()
                            wait_timer = loop.call_later(connect_timeout, wait_deadline.set_result, None)
                            log("WAITING_FOR_TARGET")
                        line_task = asyncio.create_task(reader.readline())
                    elif not (
                        (len(command) == 2 and command[0] in ("press", "release", "motion"))
                        or (len(command) == 4 and command[0] == "set")
                        or (len(command) == 4 and command[0] == "rotate")
                        or (len(command) >= 5 and command[0] == "fault")
                    ):
                        log(f"ERROR Expected: {commands}")
                        line_task = asyncio.create_task(reader.readline())
                    else:
                        if connection is None or not connection.session.ready:
                            log("ERROR NO_TARGET target is not connected or ready; command ignored")
                            line_task = asyncio.create_task(reader.readline())
                            continue
                        try:
                            async with asyncio.timeout(connection.timeout * 3):
                                if command[0] == "fault":
                                    await connection.fault(*parse_fault_command(command))
                                elif command[0] == "set":
                                    binding = connection.bindings.get(command[1])
                                    value: Reading
                                    if binding is not None and isinstance(binding.device.model, CustomI2c):
                                        value = json.loads(command[3])
                                    else:
                                        value = (
                                            int(command[3])
                                            if command[2] in ("distance_mm", "ain0", "ain1", "ain2", "ain3")
                                            else float(command[3])
                                        )
                                    await connection.configure(command[1], command[2], value)
                                elif command[0] == "rotate":
                                    await connection.action(
                                        command[1], "rotate", steps=int(command[2]), direction=command[3]
                                    )
                                else:
                                    await connection.action(command[1], command[0])
                        except TimeoutError:
                            log("ERROR ACTION_TIMEOUT verdict=INCONCLUSIVE")
                        except ValueError as error:
                            log(f"ERROR {error}")
                        line_task = asyncio.create_task(reader.readline())
                if wait_deadline is not None and wait_deadline.done():
                    log("OBSERVATION_STOPPED verdict=INCONCLUSIVE reason=no_target_connected")
                    return None
        finally:
            end_wait()
            cleanup: list[asyncio.Task[object]] = [connection_task, line_task]
            if closed_task is not None:
                cleanup.append(closed_task)
            if ready_task is not None:
                cleanup.append(ready_task)
            for task in cleanup:
                task.cancel()
            await asyncio.gather(*cleanup, return_exceptions=True)
