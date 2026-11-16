"""Controlled signal points in real matrix children, without QNX or Docker."""

import json
import os
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from . import run_matrix as runner
from .run_gpio_checks import ROOT

GATE = r"""
import time
def gate(stage):
    deadline = time.monotonic() + 8
    (base / 'ready').write_text(stage)
    # Stay in Python until released: a signal before a blocking FIFO open can
    # remain pending until a writer connects, while the parent waits for its ack.
    while not (base / 'release').exists():
        assert time.monotonic() < deadline, 'controlled gate release deadline expired'
"""

TOOL = r"""
import json, os, shutil, signal, subprocess, sys, tomllib
from pathlib import Path
from xml.etree import ElementTree as ET
base = Path(BASE)
guest = base / 'guest'
role = sys.argv[1]
(base / 'pids' / str(os.getpid())).write_text(role)

if role == 'access':
    args = sys.argv[2:]
    puts = []
    while args[:1] == ['--put']:
        path = Path(args[1])
        shutil.copy2(path, guest / path.name)
        puts.append(guest / path.name)
        args = args[2:]
    body = puts[-1].read_text()
    assert os.read(0, 1) == b''
    if STAGE == 'startup' and not (base / 'ready').exists():
        (base / 'ready').write_text('startup')
        signal.pause()  # The initial access has not returned any SSH response.
    if (STAGE == 'cleanup' and 'kill -0' in body and (base / 'current').read_text() == 'led-button'
            and not (base / 'ready').exists()):
        gate('cleanup')
    body = body.replace('/dev/gpio', str(guest / 'gpio')).replace('/dev/i2c1', str(guest / 'i2c1'))
    puts[-1].write_text(body)
    result = subprocess.run(['sh', puts[-1].name], cwd=guest, stdin=subprocess.DEVNULL)
    raise SystemExit(result.returncode)

if role == 'vm':
    print('running (pid 1, accel=tcg)')
elif role == 'build':
    if STAGE == 'build' and sys.argv[2:] == ['led-button']:
        (base / 'ready').write_text('build')
        try:
            signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
            signal.pause()
        except KeyboardInterrupt:
            raise SystemExit(2)
    print('COMPILER_PROBE_OK')
elif role == 'program':
    args = json.loads(sys.argv[2])
    spec = tomllib.loads(Path(args[2]).read_text())
    name = spec['program']['sample']
    (base / 'current').write_text(name)
    child = subprocess.Popen([sys.executable, '-c', 'import signal; signal.pause()'],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    (base / 'pids' / str(child.pid)).write_text('guest-program')
    node = guest / 'gpio'
    node.touch()
    config = Path(args[args.index('--guest-command') + 1]).with_name('access.json')
    state = json.loads(config.read_text())
    state['runs']['tb-run-fake'] = dict(labels=['program'],
                                      pids=dict(program=dict(child=child.pid, supervisor=os.getpid())))
    config.write_text(json.dumps(state))
    code = 0
    try:
        signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
        if STAGE == 'program' and name == 'led-button':
            (base / 'ready').write_text('program')
            signal.pause()
    except KeyboardInterrupt:
        code = 2
    finally:
        child.terminate()
        child.wait(timeout=3)
        node.unlink()
    suite = ET.Element('testsuite', tests='1', failures='0', errors='0')
    ET.SubElement(suite, 'testcase', name=spec['name'])
    ET.ElementTree(suite).write(Path(args[args.index('--junit') + 1]))
    for check in spec['checks']:
        print('t_ns=123 CHECK verdict=PASS name=' + json.dumps(check['name']))
    raise SystemExit(code)
"""

DRIVER = r"""
import asyncio, json, subprocess, sys, tomllib
from pathlib import Path
from target.tests.ontarget import run_matrix as runner
from twinbench_core.link import Frame, GpioOut, Hello, encode
base = Path(BASE)
tool = base / 'tool.py'
original = runner.command
create = asyncio.create_subprocess_exec
async def create_process(*args, **kwargs):
    process = await create(*args, **kwargs)
    (base / 'pids' / str(process.pid)).write_text('local-async')
    return process
asyncio.create_subprocess_exec = create_process

def command(argv, record, **kwargs):
    if argv[-1] == 'status':
        replacement = [sys.executable, str(tool), 'vm']
    elif 'run' in argv and '--junit' in argv:
        replacement = [sys.executable, str(tool), 'program', json.dumps(argv)]
    else:
        replacement = [sys.executable, str(tool), 'build', *(argv[1:] if argv[0] == 'fake-build' else [])]
    return original(replacement, record, **kwargs)

class Target(runner.QemuTarget):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.access = base / 'access'

    async def start(self, port):
        _, self.writer = await asyncio.open_connection('127.0.0.1', port)
        self.writer.write(encode(Frame(0, 1, Hello(1, 28, 1024, 31))))
        for pin in range(28):
            self.writer.write(encode(Frame(pin + 1, 1, GpioOut(pin, 0, 0, 0))))
        await self.writer.drain()

    async def program(self):
        self.child = await create_process(sys.executable, '-c', 'import signal; signal.pause()',
                                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        self.pids.append(self.child.pid)
        (base / 'guest/gpio').touch()
        registry = tomllib.loads(runner.REGISTRY.read_text())
        program = next(p for p in registry['programs'] if str(runner.SAMPLES / p['binary']) == self.spec.binary)
        for seq, fields in enumerate(program['gpio'], 29):
            self.writer.write(encode(Frame(seq, seq, GpioOut(**dict(fields, level=0)))))
        await self.writer.drain()
        (base / 'ready').write_text('observation')

    async def health(self, **_):
        return None

    async def close(self):
        await runner.stop_local(self.child)
        self.writer.close()
        await self.writer.wait_closed()
        (base / 'guest/gpio').unlink()

def build(program, record):
    command(['fake-build', program['name']], record)
    return runner.Evidence(), 'a' * 64

dispatch = runner.MatrixInterrupts.dispatch
def receive(self):
    dispatch(self)
    (base / ('signal-seen-' + str(self.signals.generation))).write_text(str(self.depth))

runner.MatrixInterrupts.dispatch = receive
runner.QemuTarget = Target
runner.command = command
runner.build_program = build
runner.provenance = lambda *_: None
runner.load_registry = lambda *_: None
render = runner.render
def report(data):
    if STAGE == 'report' and not (base / 'ready').exists():
        gate('report')
    return render(data)
runner.render = report
# RGB now has a model scenario; the interruption gate still covers the exchange-only branch.
names = ['led-blink', 'keypad-numeric'] if STAGE == 'observation' else ['led-blink', 'led-button', 'pir-sensor']
raise SystemExit(runner.main(['--report-dir', str(base / 'report'),
                             *(arg for name in names for arg in ('--only', name))]))
"""


def until(condition, process, seconds=8):
    deadline = time.monotonic() + seconds
    while not condition():
        assert process.poll() is None, f"child exited early: {process.returncode}"
        assert time.monotonic() < deadline, "controlled signal point deadline expired"


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_cleanup_error_after_interruption_does_not_rewrite_a_completed_program(tmp_path, monkeypatch):
    async def clean(*_, **__):
        current = runner.control()
        if current is not None and current.requested:
            raise runner.TargetError("guest access lost during cleanup")

    def run(self, program):
        if program["name"] == "led-button":
            signal.raise_signal(signal.SIGINT)
        return runner.Evidence(clean=True, scenario="PASS", target_stamped=True), "a" * 64

    monkeypatch.setattr(runner, "verify_clean", clean)
    monkeypatch.setattr(runner, "provenance", lambda *_: None)
    monkeypatch.setattr(runner, "load_registry", lambda *_: None)
    monkeypatch.setattr(runner, "compiler_probe", lambda *_: None)
    monkeypatch.setattr(
        runner, "command", lambda *_, **__: SimpleNamespace(returncode=0, stdout="running (pid 1, accel=tcg)")
    )
    monkeypatch.setattr(runner.Matrix, "run_one", run)
    output = tmp_path / "report"
    assert runner.main(["--report-dir", str(output), "--only", "led-blink", "--only", "led-button"]) == 2
    report = json.loads((output / "matrix.json").read_text())
    assert report["programs"][0]["status"] == "PASS"
    assert report["programs"][1]["status"] == "INCONCLUSIVE"
    assert "cleanup unconfirmed" in report["cleanup_issue"]
    assert not (output / "matrix.md").exists()


@pytest.mark.parametrize("point", ["json", "render", "markdown", "between"])
def test_repeated_report_signals_are_deferred_and_preserved(tmp_path, monkeypatch, point):
    monkeypatch.setattr(runner, "provenance", lambda *_: None)
    monkeypatch.setattr(runner, "load_registry", lambda *_: None)
    monkeypatch.setattr(runner, "compiler_probe", lambda *_: None)
    monkeypatch.setattr(
        runner, "command", lambda *_, **__: SimpleNamespace(returncode=0, stdout="running (pid 1, accel=tcg)")
    )
    monkeypatch.setattr(
        runner.Matrix,
        "run_one",
        lambda *_: (runner.Evidence(clean=True, scenario="PASS", target_stamped=True), "a" * 64),
    )
    fired, generations, between = [], [], False

    def interrupt():
        nonlocal between
        if fired:
            return
        fired.append(point)
        current = runner.control()
        assert current is not None and current.depth > 0
        signal.raise_signal(signal.SIGINT)
        if point == "between":
            between = True
        else:
            signal.raise_signal(signal.SIGTERM)
            generations.append(current.signals.generation)

    write_text, render, protected = type(tmp_path).write_text, runner.render, runner.protected

    def write(path, *args, **kwargs):
        if path.name == {"json": "matrix.json", "markdown": "matrix.md"}.get(point):
            interrupt()
        return write_text(path, *args, **kwargs)

    def fragment(report):
        if point in ("render", "between"):
            interrupt()
        return render(report)

    @contextmanager
    def protection():
        nonlocal between
        with protected():
            yield
        if between:
            between = False
            current = runner.control()
            assert current is not None and current.depth == 0
            try:
                signal.raise_signal(signal.SIGTERM)
            finally:
                generations.append(current.signals.generation)

    async def clean(*_):
        return None

    monkeypatch.setattr(runner, "verify_clean", clean)
    monkeypatch.setattr(type(tmp_path), "write_text", write)
    monkeypatch.setattr(runner, "render", fragment)
    monkeypatch.setattr(runner, "protected", protection)
    output = tmp_path / "report"
    assert runner.main(["--report-dir", str(output), "--only", "led-blink"]) == 2
    assert fired == [point] and generations == [2]
    report = json.loads((output / "matrix.json").read_text())
    assert report["interrupted"] is True
    assert report["programs"][0]["status"] == "PASS"
    assert not (output / "matrix.md").exists()
    assert (output / "report.txt").read_text().splitlines()[-1] == (
        "MATRIX_INTERRUPTED: interrupted; incomplete matrix is not a result"
    )


@pytest.mark.parametrize(
    "stage,number",
    [
        ("startup", signal.SIGINT),
        ("build", signal.SIGINT),
        ("program", signal.SIGINT),
        ("program", signal.SIGTERM),
        ("cleanup", signal.SIGINT),
        ("cleanup", signal.SIGTERM),
        ("report", signal.SIGINT),
        ("report", signal.SIGTERM),
        ("observation", signal.SIGINT),
        ("observation", signal.SIGTERM),
    ],
)
def test_matrix_child_interrupts_without_traceback_and_reaps_owned_processes(tmp_path, stage, number):
    (tmp_path / "guest").mkdir()
    (tmp_path / "pids").mkdir()
    values = dict(BASE=str(tmp_path), STAGE=stage)
    prefix = "\n".join(f"{key} = {value!r}" for key, value in values.items()) + "\n"
    (tmp_path / "tool.py").write_text(prefix + GATE + TOOL)
    access = tmp_path / "access"
    access.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{tmp_path / "tool.py"}" access "$@"\n')
    access.chmod(0o700)
    driver = tmp_path / "driver.py"
    driver.write_text(prefix + GATE + DRIVER)
    log = tmp_path / "console.txt"
    with log.open("w") as stream:
        process = subprocess.Popen(
            [sys.executable, str(driver)],
            cwd=ROOT,
            env=os.environ | {"PYTHONPATH": str(ROOT)},
            stdin=subprocess.DEVNULL,
            stdout=stream,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            ready = tmp_path / "ready"
            until(lambda: ready.exists() and ready.read_text() == stage, process)
            process.send_signal(number)
            if stage in ("cleanup", "report"):
                # A repeated signal must not cancel protected cleanup/reporting.
                for n in (1, 2):
                    seen = tmp_path / f"signal-seen-{n}"
                    until(lambda seen=seen: seen.exists() and seen.read_text().isdigit(), process)
                    assert int(seen.read_text()) > 0
                    if n == 1:
                        process.send_signal(number)
                (tmp_path / "release").touch()
            process.wait(timeout=5)
        finally:
            remaining = [int(file.name) for file in (tmp_path / "pids").iterdir() if alive(int(file.name))]
            if process.poll() is None:
                process.kill()
                process.wait(timeout=3)
            for file in (tmp_path / "pids").iterdir():
                pid = int(file.name)
                if alive(pid):
                    os.kill(pid, signal.SIGKILL)
    text = log.read_text()
    assert process.returncode == 2, text
    assert "Traceback" not in text and "KeyboardInterrupt" not in text, text
    report = json.loads((tmp_path / "report/matrix.json").read_text())
    assert report["interrupted"] is True
    assert len(report["programs"]) == (2 if stage == "observation" else 3)
    if stage == "startup":
        assert all(row["status"] == "INCONCLUSIVE" for row in report["programs"])
    elif stage == "report":
        assert all(row["status"] == "PASS" for row in report["programs"])
    else:
        assert report["programs"][0]["status"] == "PASS"
        assert all(row["status"] == "INCONCLUSIVE" for row in report["programs"][1:])
    assert all("interrupted" in row["reason"] for row in report["programs"] if row["status"] == "INCONCLUSIVE")
    assert "MATRIX_GUEST_CLEAN" in text
    assert text.splitlines()[-1] == "MATRIX_INTERRUPTED: interrupted; incomplete matrix is not a result"
    assert (tmp_path / "report/report.txt").is_file()
    assert not (tmp_path / "report/matrix.md").exists()
    assert not list((tmp_path / "guest").iterdir())
    assert remaining == [], f"runner left owned PIDs alive before test recovery: {remaining}"
    assert all(not alive(int(file.name)) for file in (tmp_path / "pids").iterdir())
