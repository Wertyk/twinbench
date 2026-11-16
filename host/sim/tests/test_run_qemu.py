"""Executable guest-access stand-in: real latency, PID ownership and batched scripts."""

import asyncio
import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

import twinbench.run_targets as targets
import twinbench.scenario_run as runner
from twinbench.runtime import read_frame
from twinbench.signals import ShutdownSignals
from twinbench_core.link import Frame, GpioOut, TimeSync, encode
from twinbench_core.scenario import Program, parse_scenario
from twinbench_core.timeline import Verdict

from .test_scenario_run import bounded, spec

FAKE = r"""
import json
import os
import re
import signal
import sys
import threading
from pathlib import Path

state = Path(__file__).with_suffix('.json')
s = json.loads(state.read_text())
argv = sys.argv[1:]
puts = []
while argv[:1] == ['--put']:
    puts.append(Path(argv[1]))
    assert puts[-1].is_file()
    argv = argv[2:]
assert argv[:3] == ['--', 'sh', puts[-1].name]
assert os.read(0, 1) == b''
body = puts[-1].read_text()
meta = json.loads(body.splitlines()[1].removeprefix('# TwinBench '))
op, label, prefix = meta['operation'], meta['label'], meta['prefix']
s['operations'].append(meta)
s['scripts'].append(body)
s['puts'].extend(p.name for p in puts)
s['access_pids'].append(os.getpid())
s['files'][puts[-1].name] = 'script'

def save():
    temp = state.with_suffix('.new')
    temp.write_text(json.dumps(s))
    temp.replace(state)

save()
# This models access latency requested by the review, not a readiness wait.
threading.Event().wait(s['latency'])
code, lines = 0, []
if s['mode'] == 'unavailable':
    code = 255
elif op == 'launch':
    if label == 'twinbenchd' and s['nodes'] and 'GUEST_DEVICE_BUSY' in body:
        lines = ['GUEST_DEVICE_BUSY: /dev/gpio']
        code = 20
    else:
        assert 'sh -c ' in body and '< /dev/null > /dev/null 2>&1 & supervisor=$!' in body
        assert 'wait "$child"; echo $? >' in body
        stem = prefix + '-' + label
        for suffix, role in (('supervisor.pid', 'supervisor'), ('pid', 'child')):
            pid = str(1000 + len(s['pids']))
            s['pids'][pid] = [label, role]
            s['alive'].append(pid)
            s['files'][stem + '.' + suffix] = pid
        s['files'][stem + '.bin'] = 'binary'
        s['files'][stem + '.log'] = 'log'
        if label == 'twinbenchd':
            s['files'][prefix + '-owned'] = ''
            s['nodes'] += ['/dev/gpio', '/dev/gpio/msg']
        elif label == 'i2c-twinbench':
            s['nodes'].append('/dev/i2c1')
        elif s['mode'] in ('program-exit', 'program-error'):
            s['files'][stem + '.status'] = '0' if s['mode'] == 'program-exit' else '7'
            s['alive'] = [p for p in s['alive'] if s['pids'][p][0] != 'program']
        lines = [f"LAUNCHED {label} child={s['files'][stem + '.pid']} "
                 f"supervisor={s['files'][stem + '.supervisor.pid']}"]
        if s['mode'] == 'failed' and label == 'twinbenchd':
            lines, code = ['GUEST_LAUNCH_FAILED: injected'], 21
        save()
        if s['mode'] == 'hung' and label == 'twinbenchd':
            signal.pause()
        if s['mode'] == 'unconfirmed':
            lines = []
elif op == 'health':
    if s['mode'] == 'service-dead':
        lines, code = ['TARGET_EXITED: twinbenchd'], 24
    else:
        status = s['files'].get(prefix + '-program.status')
        if status is not None:
            lines.append('PROGRAM_EXITED status=' + status)
        lines.append('HEALTH_OK run=' + prefix)
elif op == 'cleanup':
    for label in ('program', 'i2c-twinbench', 'twinbenchd'):
        for suffix in ('pid', 'supervisor.pid'):
            file = prefix + '-' + label + '.' + suffix
            if file not in s['files']:
                continue
            pid = s['files'][file]
            if 'kill -TERM "$pid"' in body:
                if pid in s['alive']:
                    s['alive'].remove(pid)
                s['killed'].append(pid)
                lines.append('STOPPED pid=' + pid)
                if s['pids'][pid][1] == 'child' and s['mode'] != 'nodes-remain':
                    if label == 'twinbenchd':
                        s['nodes'] = [n for n in s['nodes'] if not n.startswith('/dev/gpio')]
                    elif label == 'i2c-twinbench':
                        s['nodes'] = [n for n in s['nodes'] if n != '/dev/i2c1']
    if prefix + '-owned' in s['files']:
        for node in ('/dev/gpio', '/dev/i2c1'):
            if node in s['nodes']:
                lines.append('GUEST_DEVICE_CLEANUP_FAILED: ' + node)
                code = 25
            else:
                lines.append('DEVICE_REMOVED node=' + node)
    if not code:
        if 'rm -f ' + prefix + '-*' in body:
            s['files'] = {k: v for k, v in s['files'].items() if not k.startswith(prefix + '-')}
        lines.append('CLEANUP_OK run=' + prefix)
else:
    raise AssertionError(op)
s['completed_access_pids'].append(os.getpid())
save()
print('\n'.join(lines))
sys.exit(code)
"""


@pytest.fixture
def guest(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    for binary in (
        targets.QNX_BUILD / "twinbenchd/twinbenchd",
        targets.QNX_BUILD / "i2c-twinbench/i2c-twinbench",
        Path("program"),
        Path("third_party/qnx/rpi-hw-samples/led-button/c/build/aarch64le-debug/led-button"),
    ):
        path = root / binary
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("stand-in executable")
        path.chmod(0o755)
    status = root / "tools/qnx-vm.sh"
    status.parent.mkdir()
    status.write_text('#!/bin/sh\necho "running (pid 987, accel=hvf)"\n')
    status.chmod(0o755)
    command = tmp_path / "guest-command"
    command.write_text(f"#!{sys.executable}\n" + FAKE)
    command.chmod(0o755)
    state = command.with_suffix(".json")
    state.write_text(
        json.dumps(
            dict(
                mode="ok",
                latency=0,
                operations=[],
                scripts=[],
                puts=[],
                pids={},
                alive=[],
                nodes=[],
                files={},
                killed=[],
                access_pids=[],
                completed_access_pids=[],
            )
        )
    )
    monkeypatch.setattr(targets, "ROOT", root)
    return command, state, root


def update_state(state, **kwargs):
    data = json.loads(state.read_text())
    data.update(kwargs)
    state.write_text(json.dumps(data))


def assert_access_reaped(state):
    for pid in json.loads(state.read_text())["access_pids"]:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


def test_guest_lifecycle_batches_operations_and_preserves_arguments(guest):
    command, state, _ = guest

    async def run():
        target = targets.QemuTarget(Program(None, "program", ("argument with spaces",), True), command, lambda _: None)
        try:
            await target.start(12345)
            await target.program()
            await target.health(force=True)
            await target.health()
        finally:
            await target.close()

    bounded(run())
    data = json.loads(state.read_text())
    assert not data["alive"] and not data["nodes"] and not data["files"]
    assert [row["operation"] for row in data["operations"]] == ["launch", "launch", "launch", "health", "cleanup"]
    assert len(data["pids"]) == len(data["killed"]) == 6
    assert "10.0.2.2 12345" in data["scripts"][0] and "--u1" in data["scripts"][1]
    assert "argument with spaces" in data["scripts"][2]
    for script in data["scripts"]:
        checked = subprocess.run(["sh", "-n"], input=script, text=True, capture_output=True, timeout=2)
        assert checked.returncode == 0, checked.stderr
    for label in ("program", "i2c-twinbench", "twinbenchd"):
        assert [data["pids"][pid][1] for pid in data["killed"] if data["pids"][pid][0] == label] == [
            "child",
            "supervisor",
        ]
    assert_access_reaped(state)


@pytest.mark.parametrize(
    "mode,reason",
    [
        ("unavailable", "GUEST_UNAVAILABLE"),
        ("failed", "GUEST_LAUNCH_FAILED"),
        ("hung", "GUEST_COMMAND_TIMEOUT"),
        ("unconfirmed", "GUEST_LAUNCH_UNCONFIRMED"),
    ],
)
def test_access_failures_invalidate_run_and_cleanup_recovers_pids(guest, tmp_path, monkeypatch, mode, reason):
    command, state, _ = guest
    update_state(state, mode=mode)
    scenario = parse_scenario(
        tomllib.loads(spec(tmp_path, target="qemu", program='[program]\nbinary="program"\ni2c=true\n').read_text())
    )
    original = runner.QemuTarget

    class ShortCommand(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.service_timeout = 0.5

    monkeypatch.setattr(runner, "QemuTarget", ShortCommand)
    result = bounded(
        runner.run_scenario(scenario, port=0, timeout=5, access=command, signals=ShutdownSignals(), log=lambda _: None)
    )
    assert result.verdict == Verdict.INCONCLUSIVE and reason in result.reason
    data = json.loads(state.read_text())
    assert not data["alive"] and not data["nodes"]
    if mode != "unavailable":
        assert not data["files"] and len(data["killed"]) == 2
    assert_access_reaped(state)


async def fake_run(scenario, command, fake_handshake, *, gap=False, emit_event=False, drop_link=False, timeout=8):
    link = None
    port = 0
    program_started = False
    logs = []
    environment = {}

    async def emulate():
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            seq = await fake_handshake(reader, writer)
            stamp = 200
            emitted = False
            while True:
                request = await read_frame(reader)
                assert isinstance(request.payload, TimeSync)
                if program_started and drop_link:
                    return
                stamp += 5_000_000
                if program_started and not emitted and (emit_event or gap):
                    seq = (seq + (2 if gap else 1)) % 2**32
                    writer.write(encode(Frame(seq, stamp, GpioOut(16, 1, 1, 0))))
                    emitted = True
                    stamp += 1
                writer.write(encode(Frame(request.seq, stamp, TimeSync(1, request.payload.host_ns))))
                await writer.drain()
        except asyncio.IncompleteReadError, ConnectionError:
            return
        finally:
            writer.close()
            # The host may reset the link first (sequence gap, shutdown); for this fake peer that is the end.
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()

    def log(line):
        nonlocal link, port, program_started
        logs.append(line)
        if line.startswith("RUN_STARTED"):
            port = int(re.search(r"port=(\d+)", line)[1])
        if line.startswith("GUEST_LAUNCH target=twinbenchd"):
            link = asyncio.create_task(emulate())
        if line.startswith("GUEST_LAUNCH target=program"):
            program_started = True

    try:
        result = await runner.run_scenario(
            scenario,
            port=0,
            timeout=timeout,
            access=command,
            signals=ShutdownSignals(),
            log=log,
            environment=environment,
        )
        if link is not None:
            await link
        return result, logs, environment
    finally:
        if link is not None and not link.done():
            link.cancel()
            await asyncio.gather(link, return_exceptions=True)


@pytest.mark.parametrize("latency", [0, 0.6])
def test_qemu_run_with_real_access_latency_cleans_up(guest, tmp_path, fake_handshake, latency, monkeypatch):
    command, state, _ = guest
    update_state(state, latency=latency)
    enter = runner.LinkServer.__aenter__

    async def checked_enter(server):
        assert server.host == "127.0.0.1"
        result = await enter(server)
        assert result._server.sockets[0].getsockname()[0] == "127.0.0.1"
        return result

    monkeypatch.setattr(runner.LinkServer, "__aenter__", checked_enter)
    scenario = parse_scenario(
        tomllib.loads(
            spec(
                tmp_path,
                target="qemu",
                program='[program]\nsample="led-button"\ni2c=true\n',
                steps='[[steps]]\nname="Observe"\nkind="observe"\nduration_ms=30\n',
            ).read_text()
        )
    )
    result, logs, environment = bounded(fake_run(scenario, command, fake_handshake, timeout=12), timeout=20)
    assert len([line for line in logs if line.startswith("TARGET_STOPPED")]) == 6
    assert result.verdict == Verdict.PASS, result.reason
    assert environment["configuration"] == "QEMU accelerator=hvf"
    data = json.loads(state.read_text())
    assert not data["alive"] and not data["nodes"] and not data["files"]
    assert len(data["operations"]) == 5
    assert [row["operation"] for row in data["operations"]].count("health") == 1
    assert_access_reaped(state)


def test_first_event_wait_sees_program_startup_before_step_entry(guest, tmp_path, fake_handshake):
    command, state, _ = guest
    scenario = parse_scenario(
        tomllib.loads(
            spec(
                tmp_path,
                target="qemu",
                program='[program]\nbinary="program"\ni2c=false\n',
                steps="""
[[steps]]
name="Fast program event"
kind="wait"
deadline_ms=30
condition={kind="gpio_edge", pin=16, edge="rising"}
""",
            ).read_text()
        )
    )
    result, _, _ = bounded(fake_run(scenario, command, fake_handshake, emit_event=True))
    assert result.verdict == Verdict.PASS, result.reason
    assert result.steps[0].result.t_ns is not None
    assert not json.loads(state.read_text())["alive"]


def test_sequence_gap_is_inconclusive(guest, tmp_path, fake_handshake):
    command, state, _ = guest
    scenario = parse_scenario(
        tomllib.loads(
            spec(
                tmp_path,
                target="qemu",
                program='[program]\nbinary="program"\ni2c=false\n',
                steps='[[steps]]\nname="Observe"\nkind="observe"\nduration_ms=30\n',
            ).read_text()
        )
    )
    result, _, _ = bounded(fake_run(scenario, command, fake_handshake, gap=True))
    assert result.verdict == Verdict.INCONCLUSIVE and "SEQ_GAP" in result.reason
    assert not json.loads(state.read_text())["alive"]


@pytest.mark.parametrize("mode,status", [("program-exit", 0), ("program-error", 7)])
def test_program_exit_is_observation_not_infrastructure(guest, tmp_path, fake_handshake, mode, status):
    command, state, _ = guest
    update_state(state, mode=mode)
    scenario = parse_scenario(
        tomllib.loads(
            spec(
                tmp_path,
                target="qemu",
                program='[program]\nbinary="program"\ni2c=false\n',
                steps='[[steps]]\nname="Observe"\nkind="observe"\nduration_ms=30\n',
            ).read_text()
        )
    )
    result, logs, _ = bounded(fake_run(scenario, command, fake_handshake))
    assert result.verdict == Verdict.PASS, result.reason
    assert logs.count(f"PROGRAM_EXITED status={status}") == 1


def test_expired_wait_includes_program_exit_status(guest, tmp_path, fake_handshake):
    command, state, _ = guest
    update_state(state, mode="program-error")
    scenario = parse_scenario(
        tomllib.loads(
            spec(
                tmp_path,
                target="qemu",
                program='[program]\nbinary="program"\ni2c=false\n',
                steps="""
[[steps]]
name="Missing output"
kind="wait"
deadline_ms=30
condition={kind="gpio", pin=16, level="high"}
""",
            ).read_text()
        )
    )
    result, logs, _ = bounded(fake_run(scenario, command, fake_handshake))
    assert result.verdict == Verdict.INCONCLUSIVE and "PROGRAM_EXITED status=7" in result.reason
    assert logs.count("PROGRAM_EXITED status=7") == 1


def test_service_death_still_invalidates_run(guest, tmp_path, fake_handshake):
    command, state, _ = guest
    update_state(state, mode="service-dead")
    scenario = parse_scenario(
        tomllib.loads(spec(tmp_path, target="qemu", program='[program]\nbinary="program"\ni2c=false\n').read_text())
    )
    result, _, _ = bounded(fake_run(scenario, command, fake_handshake))
    assert result.verdict == Verdict.INCONCLUSIVE and "TARGET_EXITED: twinbenchd" in result.reason
    assert not json.loads(state.read_text())["alive"]


def test_cleanup_failure_changes_passing_verdict_to_inconclusive(guest, tmp_path, fake_handshake):
    command, state, _ = guest
    update_state(state, mode="nodes-remain")
    scenario = parse_scenario(
        tomllib.loads(spec(tmp_path, target="qemu", program='[program]\nbinary="program"\ni2c=false\n').read_text())
    )
    result, _, _ = bounded(fake_run(scenario, command, fake_handshake))
    assert result.verdict == Verdict.INCONCLUSIVE and "GUEST_DEVICE_CLEANUP_FAILED" in result.reason
    assert not json.loads(state.read_text())["alive"]


def test_busy_guest_is_not_touched(guest):
    command, state, _ = guest
    update_state(state, nodes=["/dev/gpio"])

    async def run():
        target = targets.QemuTarget(Program(None, "program", (), False), command, lambda _: None)
        try:
            with pytest.raises(targets.TargetError, match="GUEST_DEVICE_BUSY"):
                await target.start(12345)
        finally:
            await target.close()

    bounded(run())
    data = json.loads(state.read_text())
    assert not data["pids"] and data["nodes"] == ["/dev/gpio"] and not data["files"]


def test_all_missing_artifacts_are_reported_before_access(guest, tmp_path):
    command, state, root = guest
    for path in (root / targets.QNX_BUILD).rglob("*"):
        if path.is_file():
            path.unlink()
    scenario = parse_scenario(
        tomllib.loads(
            spec(tmp_path, target="qemu", program='[program]\nbinary="missing-program"\ni2c=true\n').read_text()
        )
    )
    result = bounded(
        runner.run_scenario(scenario, port=0, timeout=2, access=command, signals=ShutdownSignals(), log=lambda _: None)
    )
    assert result.verdict == Verdict.INCONCLUSIVE
    for item in (
        "program.binary",
        "tools/qnx-build.sh --target twinbenchd",
        "tools/qnx-build.sh --target i2c-twinbench",
    ):
        assert item in result.reason
    assert not json.loads(state.read_text())["operations"]


@pytest.mark.parametrize(
    "sample,binary",
    [
        ("motor-controller", "drv8833-motor-driver"),
        ("hc-sr04_ultrasonic_sensor", "hcsr04"),
        ("led-rgb-4-wire", "rgb"),
        ("adafruit-imu-bno055", "bno055"),
        ("imu-icm20948", "imu"),
        ("eletromagnet-relay", "relay"),
    ],
)
def test_sample_uses_sole_executable_without_name_table(guest, sample, binary):
    command, state, root = guest
    directory = root / f"third_party/qnx/rpi-hw-samples/{sample}/c/build/aarch64le-debug"
    directory.mkdir(parents=True)
    path = directory / binary
    path.write_text("stand-in executable")
    path.chmod(0o755)
    target = targets.QemuTarget(Program(sample, None, (), False), command, lambda _: None)
    target._resolve()
    assert target._binaries["program"] == path.relative_to(root)
    assert not json.loads(state.read_text())["operations"]
    (directory / "other").write_text("not executable")
    target._resolve()
    (directory / "other").chmod(0o755)
    with pytest.raises(targets.TargetError, match="found") as error:
        target._resolve()
    assert binary in str(error.value) and "other" in str(error.value)


def test_sigint_kills_hung_access_command_then_recovers_guest_pids(guest, tmp_path):
    command, state, root = guest
    update_state(state, mode="hung")
    path = spec(tmp_path, target="qemu", program='[program]\nbinary="program"\ni2c=false\n')
    bootstrap = (
        "from pathlib import Path; import twinbench.run_targets as targets; "
        f"targets.ROOT=Path({str(root)!r}); from twinbench.cli import main; main()"
    )

    async def run():
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            bootstrap,
            "run",
            str(path),
            "--guest-command",
            str(command),
            "--timeout",
            "30",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        exited = asyncio.create_task(process.wait())
        try:
            async with asyncio.timeout(5):
                while not json.loads(state.read_text())["pids"]:
                    assert process.returncode is None
                    await asyncio.wait({exited}, timeout=0.01)
                process.send_signal(signal.SIGINT)
                output, errors = await process.communicate()
            assert process.returncode == 2 and b"INTERRUPTED" in output
            assert b"Traceback" not in errors
            assert not json.loads(state.read_text())["alive"]
            assert_access_reaped(state)
        finally:
            if process.returncode is None:
                process.kill()
            await process.wait()
            exited.cancel()
            await asyncio.gather(exited, return_exceptions=True)
            for pid in json.loads(state.read_text())["access_pids"]:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    continue
                os.kill(pid, signal.SIGKILL)

    bounded(run())


def test_daemon_exit_is_diagnosed_before_cleanup_even_when_link_closes(guest, tmp_path, fake_handshake):
    command, state, _ = guest
    update_state(state, mode="service-dead")
    scenario = parse_scenario(
        tomllib.loads(
            spec(
                tmp_path,
                target="qemu",
                program='[program]\nbinary="program"\ni2c=false\n',
                steps='[[steps]]\nname="Observe"\nkind="observe"\nduration_ms=30\n',
            ).read_text()
        )
    )
    result, _, _ = bounded(fake_run(scenario, command, fake_handshake, drop_link=True))
    assert result.verdict == Verdict.INCONCLUSIVE and "TARGET_EXITED: twinbenchd" in result.reason
    assert "RUNNER_ERROR" not in result.reason
    assert not json.loads(state.read_text())["alive"]
