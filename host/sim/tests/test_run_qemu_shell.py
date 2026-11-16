"""Execute the product guest scripts with sh, real processes and the C twin."""

import asyncio
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import twinbench.run_targets as targets
import twinbench.scenario_run as runner
from twinbench.bench import Device
from twinbench.runtime import LinkServer
from twinbench.signals import ShutdownSignals
from twinbench_core.models import Led
from twinbench_core.scenario import Program, parse_scenario
from twinbench_core.timeline import Verdict

from .test_scenario_run import bounded

ACCESS = r"""
import json, os, re, shutil, subprocess, sys
from pathlib import Path
state = Path(__file__).with_suffix('.json')
s = json.loads(state.read_text())
guest = Path(s['guest'])
argv = sys.argv[1:]
puts = []
while argv[:1] == ['--put']:
    source = Path(argv[1])
    shutil.copy2(source, guest / source.name)
    puts.append(guest / source.name)
    argv = argv[2:]
assert argv[:2] == ['--', 'sh'] and argv[2] == puts[-1].name
body = puts[-1].read_text()
meta = json.loads(body.splitlines()[1].removeprefix('# TwinBench '))
s['operations'].append(meta)
def remember():
    for f in guest.glob('*.pid'):
        value = f.read_text().strip()
        if value.isdigit(): s['pids'][f.name] = int(value)
    state.write_text(json.dumps(s))
remember()
if s.get('unavailable'): sys.exit(255)
body = body.replace('/dev/gpio', str(guest / 'dev/gpio')).replace('/dev/i2c1', str(guest / 'dev/i2c1'))
body = body.replace('10.0.2.2', '127.0.0.1')
if s['hold_supervisor'] and meta['operation'] == 'launch' and meta['label'] == 'program':
    # Pause the real supervisor between wait and writing status, without a sleep.
    gate = guest / 'supervisor-gate'
    if not gate.exists(): os.mkfifo(gate)
    body = body.replace('wait "$child";', 'wait "$child"; read token <' + str(gate) + ';')
if s['fast_exit_race'] and meta['operation'] == 'launch' and meta['label'] == 'program':
    # Enter the first readiness-loop body after the fast child already exited.
    gate = guest / 'fast-exit-gate'
    os.mkfifo(gate)
    status = meta['prefix'] + '-program.status'
    body = body.replace('echo $? >' + status, 'echo $? >' + status + '; echo done >' + str(gate))
    body = body.replace('deadline=$(', 'read token <' + str(gate) + '\nfirst=1\ndeadline=$(', 1)
    body = body.replace('until test -s ', 'until test "$first" = 0 && test -s ', 1)
    body = body.replace('; do\n', '; do\nfirst=0\n', 1)
puts[-1].write_text(body)
env = os.environ.copy()
env['PATH'] = str(guest) + os.pathsep + env['PATH']
result = subprocess.run(['sh', puts[-1].name], cwd=guest, env=env)
remember()
s['returncodes'].append(result.returncode)
state.write_text(json.dumps(s))
sys.exit(result.returncode)
"""

SERVICE = r"""
import json, os, signal, subprocess, sys
from pathlib import Path
config = Path(CONFIG)
s = json.loads(config.read_text())
guest = Path(s['guest'])
driver = 'i2c-twinbench' in Path(__file__).name
node = guest / ('dev/i2c1' if driver else 'dev/gpio/msg')
node.parent.mkdir(parents=True, exist_ok=True)
node.touch()
identity = guest / ('name-' + str(os.getpid()))
identity.write_text(str(Path(__file__).resolve()))
child = None
def stop(*_):
    if child is not None and child.poll() is None: child.terminate()
    if driver: raise SystemExit(0)
signal.signal(signal.SIGTERM, stop)
try:
    if driver:
        # Reproduce the live QNX detach acknowledgement with a still-live PID.
        Path(__file__).with_suffix('.status').write_text('0\n')
        signal.pause()
    else:
        fifo = guest / 'hostsim-input'
        if not fifo.exists(): os.mkfifo(fifo)
        fd = os.open(fifo, os.O_RDWR)
        child = subprocess.Popen([TWIN, '--host', sys.argv[1], '--port', sys.argv[2]], stdin=fd)
        (guest / ('hostsim-' + Path(__file__).name + '.pid')).write_text(str(child.pid))
        os.close(fd)
        code = child.wait()
        if code not in (0, -signal.SIGTERM): raise SystemExit(code)
finally:
    identity.unlink(missing_ok=True)
    if child is not None and child.poll() is None:
        child.terminate()
        child.wait(timeout=3)
    if not s['keep_nodes']:
        node.unlink(missing_ok=True)
        if not driver: node.parent.rmdir()
"""

PROGRAM = r"""
import atexit, json, os, signal, sys
from pathlib import Path
s = json.loads(Path(CONFIG).read_text())
identity = Path.cwd() / ('name-' + str(os.getpid()))
identity.write_text(str(Path(__file__).resolve()))
atexit.register(identity.unlink, missing_ok=True)
print('x' * 10000)
print('Temp: 31.25 C, Humidity: 65.00%', flush=True)
if s['control_output']:
    print('safe\rFORGED\vFORGED\fFORGED\x1cFORGED\x1dFORGED\x1eFORGED\x85FORGED\u2028FORGED', flush=True)
    print('payload\rSTOPPED pid=987654321', flush=True)
if s['program_exit'] is not None: sys.exit(s['program_exit'])
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
if s['program_detach']: Path(__file__).with_suffix('.status').write_text('0\n')
signal.pause()
"""

PIDIN = r"""
import json, sys
from pathlib import Path
s = json.loads(Path(CONFIG).read_text())
if s['identity_unavailable']: sys.exit(1)
pid = sys.argv[sys.argv.index('-p') + 1]
# Each stand-in reports its executable name while alive, like QNX pidin.
identity = Path(s['guest']) / ('name-' + pid)
path = identity.read_text() if identity.exists() else 'unrelated-process'
print('pid name\n' + pid + ' ' + path)
"""


@pytest.fixture
def shell_guest(tmp_path, monkeypatch):
    actual = targets.ROOT
    twin = actual / targets.TWIN_BINARY
    assert twin.is_file(), "build the C target twin with tools/check.sh"
    root, guest = tmp_path / "repo", tmp_path / "guest"
    guest.mkdir()
    (guest / "dev").mkdir()
    access = tmp_path / "access"
    config = access.with_suffix(".json")
    config.write_text(
        json.dumps(
            dict(
                guest=str(guest),
                operations=[],
                returncodes=[],
                pids={},
                keep_nodes=False,
                program_exit=None,
                hold_supervisor=False,
                fast_exit_race=False,
                program_detach=False,
                identity_unavailable=False,
                control_output=False,
            )
        )
    )
    access.write_text(f"#!{sys.executable}\n" + ACCESS)
    access.chmod(0o755)
    pidin = guest / "pidin"
    pidin.write_text(f"#!{sys.executable}\n" + PIDIN.replace("CONFIG", repr(str(config))))
    pidin.chmod(0o755)
    service = SERVICE.replace("CONFIG", repr(str(config))).replace("TWIN", repr(str(twin)))
    for name, text in (
        (targets.QNX_BUILD / "twinbenchd/twinbenchd", service),
        (targets.QNX_BUILD / "i2c-twinbench/i2c-twinbench", service),
        (Path("program"), PROGRAM.replace("CONFIG", repr(str(config)))),
    ):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!{sys.executable}\n" + text)
        path.chmod(0o755)
    status = root / "tools/qnx-vm.sh"
    status.parent.mkdir()
    status.write_text('#!/bin/sh\necho "running (pid 1, accel=tcg)"\n')
    status.chmod(0o755)
    monkeypatch.setattr(targets, "ROOT", root)

    def configure(**changes):
        data = json.loads(config.read_text())
        data.update(changes)
        config.write_text(json.dumps(data))

    h = SimpleNamespace(access=access, config=config, guest=guest, root=root, configure=configure)
    yield h
    # Recover only PIDs recorded by these executed scripts, including a mutant
    # that removed supervisor cleanup and then deleted its PID file.
    recorded = json.loads(config.read_text())["pids"].values()
    for pid in set(recorded):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            continue


async def session(h, check, *, i2c=False):
    logs = []
    target = targets.QemuTarget(Program(None, "program", (), i2c), h.access, logs.append)
    async with LinkServer((Device("led", Led(16)),), host="127.0.0.1", port=0) as server:
        try:
            await target.start(server.port)
            connection = await server.next_connection()
            await connection.wait_ready()
            await target.program()
            await check(target, logs)
        finally:
            await target.close()
    return logs


def assert_nodes_absent(h):
    assert not (h.guest / "dev/gpio").exists()
    assert not (h.guest / "dev/i2c1").exists()


async def program_exited(target):
    async with asyncio.timeout(3):
        while target.program_status is None:
            await target.health(force=True)


def test_real_sh_scripts_run_c_twin_and_clean_detached_i2c_service(shell_guest):
    async def check(target, _):
        await target.health(force=True)
        assert (shell_guest.guest / f"{target.prefix}-i2c-twinbench.status").read_text().strip() == "0"
        target.service_timeout = 0.000001

    logs = bounded(session(shell_guest, check, i2c=True), timeout=20)
    assert "TARGET_CONFIGURATION target=qemu platform=QEMU accelerator=tcg" in logs
    assert any(line.startswith("PROGRAM_OUTPUT Temp: 31.25") for line in logs)
    assert sum(len(line.removeprefix("PROGRAM_OUTPUT ")) for line in logs if line.startswith("PROGRAM_OUTPUT ")) <= 8192
    assert_nodes_absent(shell_guest)
    assert not list(shell_guest.guest.glob("tb-run-*"))


def test_executed_busy_check_exits_before_launching_any_owned_process(shell_guest):
    (shell_guest.guest / "dev/gpio").mkdir()
    (shell_guest.guest / "dev/gpio/foreign").touch()

    async def check():
        target = targets.QemuTarget(Program(None, "program", (), False), shell_guest.access, lambda _: None)
        try:
            with pytest.raises(targets.TargetError, match="GUEST_DEVICE_BUSY"):
                await target.start(12345)
        finally:
            await target.close()

    bounded(check(), timeout=15)
    data = json.loads(shell_guest.config.read_text())
    assert not data["pids"]
    assert data["returncodes"][0] == 20
    assert (shell_guest.guest / "dev/gpio/foreign").exists()


def test_executed_health_observes_program_exit_without_treating_it_as_service(shell_guest):
    shell_guest.configure(program_exit=7)

    async def check(target, logs):
        await program_exited(target)
        assert target.program_status == 7
        assert "PROGRAM_EXITED status=7" in logs

    bounded(session(shell_guest, check), timeout=20)
    assert_nodes_absent(shell_guest)


def test_completed_program_pid_is_not_signalled_if_number_is_reused(shell_guest):
    shell_guest.configure(program_exit=7)
    sentinel = subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"])

    async def check(target, _):
        await program_exited(target)
        path = shell_guest.guest / f"{target.prefix}-program.pid"
        old = int(path.read_text())
        path.write_text(str(sentinel.pid))
        target.pids[target.pids.index(old)] = sentinel.pid

    try:
        with pytest.raises(targets.TargetError, match="GUEST_PID_IDENTITY_UNCONFIRMED"):
            bounded(session(shell_guest, check), timeout=20)
        assert sentinel.poll() is None, "completed program PID must never receive TERM"
    finally:
        if sentinel.poll() is None:
            sentinel.terminate()
        sentinel.wait(timeout=3)


def test_executed_health_fails_if_service_died(shell_guest):
    async def check(target, _):
        daemon = int((shell_guest.guest / f"{target.prefix}-twinbenchd.pid").read_text())
        os.kill(daemon, signal.SIGTERM)
        with pytest.raises(targets.TargetError, match="TARGET_EXITED: twinbenchd"):
            async with asyncio.timeout(3):
                while True:
                    await target.health(force=True)

    bounded(session(shell_guest, check), timeout=20)


def test_executed_cleanup_rejects_nodes_left_by_a_stopped_service(shell_guest):
    shell_guest.configure(keep_nodes=True)

    async def check(*_):
        return None

    with pytest.raises(targets.TargetError, match="GUEST_DEVICE_CLEANUP_FAILED"):
        bounded(session(shell_guest, check), timeout=20)


def test_executed_cleanup_stops_supervisor_that_has_not_written_status(shell_guest):
    shell_guest.configure(hold_supervisor=True)
    supervisor = []

    async def check(target, _):
        supervisor.append(int((shell_guest.guest / f"{target.prefix}-program.supervisor.pid").read_text()))

    bounded(session(shell_guest, check), timeout=20)
    with pytest.raises(ProcessLookupError):
        os.kill(supervisor[0], 0)
    assert_nodes_absent(shell_guest)


def test_qemu_diagnostic_preserves_access_failure_with_unfinished_steps(shell_guest):
    shell_guest.configure(unavailable=True)
    scenario = parse_scenario(
        dict(
            name="Unavailable real access",
            target="qemu",
            program=dict(binary="program", i2c=False),
            devices=[dict(name="led", kind="led", pin=16)],
            steps=[
                dict(
                    name="Program ready",
                    kind="wait",
                    deadline_ms=1000,
                    condition=dict(kind="gpio", pin=16, select="output"),
                )
            ],
            checks=[dict(name="LED high", kind="eventually", condition=dict(kind="gpio", pin=16, level="high"))],
        )
    )
    result = bounded(
        runner.run_scenario(
            scenario, port=0, timeout=2, access=shell_guest.access, signals=ShutdownSignals(), log=lambda _: None
        ),
        timeout=20,
    )
    assert result.verdict == Verdict.INCONCLUSIVE and "GUEST_UNAVAILABLE" in result.reason


def test_fast_program_exit_inside_first_startup_loop_is_observation(shell_guest):
    shell_guest.configure(program_exit=7, fast_exit_race=True)

    async def check(target, _):
        await program_exited(target)
        assert target.program_status == 7

    logs = bounded(session(shell_guest, check), timeout=20)
    assert "PROGRAM_EXITED status=7" in logs
    assert_nodes_absent(shell_guest)


@pytest.mark.parametrize("identity_unavailable", [False, True])
def test_detached_program_liveness_and_identity_before_signal(shell_guest, identity_unavailable):
    shell_guest.configure(program_detach=True, identity_unavailable=identity_unavailable)
    child = []

    async def check(target, logs):
        pid = int((shell_guest.guest / f"{target.prefix}-program.pid").read_text())
        child.append(pid)
        async with asyncio.timeout(3):
            while not (shell_guest.guest / f"{target.prefix}-program.status").exists():
                await target.health(force=True)
        await target.health(force=True)
        assert target.program_status is None
        assert f"PROGRAM_DETACHED pid={pid}" in logs

    if identity_unavailable:
        with pytest.raises(targets.TargetError, match="GUEST_PID_IDENTITY_UNCONFIRMED"):
            bounded(session(shell_guest, check), timeout=20)
        os.kill(child[0], 0)  # Unproven identity must never be signalled.
    else:
        logs = bounded(session(shell_guest, check), timeout=20)
        assert f"PROGRAM_DETACHED_STOPPED pid={child[0]}" in logs
        with pytest.raises(ProcessLookupError):
            os.kill(child[0], 0)
        assert_nodes_absent(shell_guest)


def test_completed_program_status_retires_supervisor_without_signalling_reused_pid(shell_guest):
    shell_guest.configure(program_exit=7)
    sentinel = subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"])

    async def check(target, _):
        await program_exited(target)
        path = shell_guest.guest / f"{target.prefix}-program.supervisor.pid"
        old = int(path.read_text())
        path.write_text(str(sentinel.pid))
        target.pids[target.pids.index(old)] = sentinel.pid

    try:
        bounded(session(shell_guest, check), timeout=20)
        assert sentinel.poll() is None
    finally:
        if sentinel.poll() is None:
            sentinel.terminate()
        sentinel.wait(timeout=3)


def test_detached_service_status_does_not_authorize_signalling_a_reused_pid(shell_guest):
    sentinel = subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"])

    async def check(target, _):
        path = shell_guest.guest / f"{target.prefix}-i2c-twinbench.pid"
        old = int(path.read_text())
        os.kill(old, signal.SIGTERM)
        path.write_text(str(sentinel.pid))
        target.pids[target.pids.index(old)] = sentinel.pid

    try:
        with pytest.raises(targets.TargetError, match="GUEST_PID_IDENTITY_UNCONFIRMED"):
            bounded(session(shell_guest, check, i2c=True), timeout=20)
        assert sentinel.poll() is None
    finally:
        if sentinel.poll() is None:
            sentinel.terminate()
        sentinel.wait(timeout=3)


def test_cleanup_rejects_missing_pid_confirmation(shell_guest):
    async def check(target, _):
        target.pids.append(987654321)

    with pytest.raises(targets.TargetError, match="GUEST_PID_CLEANUP_UNCONFIRMED"):
        bounded(session(shell_guest, check), timeout=20)
    assert_nodes_absent(shell_guest)


def test_program_controls_cannot_inject_unprefixed_log_lines(shell_guest):
    shell_guest.configure(control_output=True)

    async def check(*_):
        return None

    logs = bounded(session(shell_guest, check), timeout=20)
    assert "TARGET_STOPPED target=qemu pid=987654321" not in logs
    assert not any(line.startswith("FORGED") for line in logs)
    line = next(line for line in logs if "safe" in line)
    assert line.startswith("PROGRAM_OUTPUT safe\\rFORGED")
    assert all(char.isprintable() for char in line)
