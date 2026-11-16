"""Live pytest runs keep the real twin serviced while synchronous user code blocks."""

import json
import signal

import pytest

from .test_pytest_fix1 import interrupt_pytest
from .test_pytest_plugin import OWNERSHIP, assert_outcome, assert_owned_reaped, child_pytest

# Keep stdout evidence independent of the loop being tested: a stopped loop
# must expose the twin's actual TIMEOUT rather than merely block the test reader.
TWIN_IO = """
import asyncio, os, pytest
from pathlib import Path
from threading import Event
from time import monotonic
from twinbench.run_targets import TwinTarget, ROOT, TWIN_BINARY
output = Path('twin-output.txt').open('w')
evidence = Path('twin-output.txt').open('r')
pending = {'RESULT': [], 'I2C_RESULT': []}
io_spawn, io_start = asyncio.create_subprocess_exec, TwinTarget.start
twin = None
async def redirected(*args, **kwargs):
    if args[0] == str(ROOT / TWIN_BINARY):
        kwargs['stdout'] = output
    return await io_spawn(*args, **kwargs)
async def launched(self, port):
    global twin
    twin = self
    await io_start(self, port)
async def exited(self):
    try:
        await self.process.wait()
    finally:
        self._results.put_nowait(None)
asyncio.create_subprocess_exec, TwinTarget.start, TwinTarget._read = redirected, launched, exited
def line(kind):
    deadline = monotonic() + 3
    while monotonic() < deadline:
        if pending[kind]:
            return pending[kind].pop(0)
        fields = evidence.readline().split()
        if fields and fields[0] in pending:
            pending[fields[0]].append(fields)
    raise AssertionError(f'Missing twin output: {kind}')
def command(text):
    os.write(twin.process.stdin.transport.get_extra_info('pipe').fileno(), (text + '\\n').encode())
    fields = line('RESULT')
    assert fields[2] == '0', fields
    return int(fields[3])
def reading(seq, temperature):
    fields = line('I2C_RESULT')
    assert fields[1:4] == [str(seq), '0', '6'], fields
    data = bytes.fromhex(fields[4])
    # SHT3x-DIS conversion, also exercised by test_i2c_integration.verify_sht.
    assert abs(-45 + 175 * int.from_bytes(data[:2], 'big') / 65535 - temperature) <= 175 / 65535 / 2
@pytest.hookimpl(specname='pytest_sessionfinish')
def pytest_twin_io_sessionfinish():
    output.close()
    evidence.close()
"""

CLEAN_SERVICE = """
import asyncio, json, threading, pytest
from pathlib import Path
import twinbench.scenario_api as api
runs, jobs = [], []
init, serve = api.LiveRun.__init__, api._ServiceLoop._serve
def tracked(self, *args):
    init(self, *args)
    runs.append(self)
def serving(self):
    def task(loop, coroutine, **options):
        job = asyncio.Task(coroutine, loop=loop, **options)
        jobs.append(job)
        return job
    self.runner.get_loop().set_task_factory(task)
    serve(self)
api.LiveRun.__init__, api._ServiceLoop._serve = tracked, serving
@pytest.hookimpl(specname='pytest_sessionfinish')
def pytest_service_sessionfinish():
    assert runs and jobs
    assert all(run.closed and run.task.done() and not run.loop.thread.is_alive() for run in runs)
    assert all(run.loop.runner._loop is None for run in runs)
    assert all(job.done() for job in jobs)
    assert not any(thread.name == 'twinbench-live' for thread in threading.enumerate())
    Path('service-clean.json').write_text(json.dumps(dict(
        runs=len(runs), tasks=len(jobs), verdicts=[run.result.verdict.value for run in runs])))
"""


def assert_service_clean(directory, verdict):
    clean = json.loads((directory / "service-clean.json").read_text())
    assert clean["runs"] == 1 and clean["tasks"] > 0
    assert clean["verdicts"] == [verdict]
    assert_owned_reaped(directory)


def test_sensor_replies_and_model_timer_runs_between_api_calls(tmp_path):
    result, xml = child_pytest(
        tmp_path,
        """
from conftest import command, reading
def test_sensor(bench, sample):
    with bench(devices=[dict(name='sensor',kind='sht3x',bus=1,address=68,
                            temperature_c=25.3,humidity_pct=63.7)], timeout=5).run(sample.twin()) as run:
        # Every command and blocking stdout wait below is ordinary user code.
        # No run.* call services the I2C request or its deferred measurement timer.
        start = command('NOW')
        timeout_ns = 200_000_000
        seq = command(f'I2C_SENDRECV 1 68 1 {timeout_ns} 6 2c06')
        reading(seq, 25.3)
        while command('NOW') < start + 2 * timeout_ns:
            pass
        run.eventually(name='Sensor answered',condition=dict(kind='i2c',bus=1,address=68,status='ok'))
""",
        conftest=OWNERSHIP + TWIN_IO + CLEAN_SERVICE,
    )
    assert_outcome(result, xml, "PASS")
    assert_service_clean(tmp_path, "PASS")


def test_incoming_request_reserves_device_fifo_before_next_api_call(tmp_path):
    result, xml = child_pytest(
        tmp_path,
        """
from conftest import command, reading, reserved
def test_fifo(bench, sample):
    with bench(devices=[dict(name='sensor',kind='sht3x',bus=1,address=68,
                            temperature_c=20)], timeout=5).run(sample.twin()) as run:
        first = command('I2C_SENDRECV 1 68 1 2000000000 6 2c06')
        assert reserved.wait(3), 'Request was not processed between API calls'
        run.set(name='New value',device='sensor',field='temperature_c',value=40)
        reading(first, 20)
        second = command('I2C_SENDRECV 1 68 1 2000000000 6 2c06')
        reading(second, 40)
        run.eventually(name='Sensor answered',condition=dict(kind='i2c',bus=1,address=68,status='ok'))
""",
        conftest=OWNERSHIP
        + TWIN_IO
        + CLEAN_SERVICE
        + """
from twinbench.runtime import Connection
from twinbench_core.link import Frame, I2cRequest
import twinbench.scenario_run as executor
reserved, gate = Event(), asyncio.Event()
stepped = Event()
apply, step, barrier = Connection._apply_step, Connection._step, executor._barrier
async def blocked(self, name, event, *args, **kwargs):
    if isinstance(event, Frame) and isinstance(event.payload, I2cRequest) and not reserved.is_set():
        reserved.set()
        await gate.wait()
    result = await apply(self, name, event, *args, **kwargs)
    if isinstance(event, Frame) and isinstance(event.payload, I2cRequest):
        stepped.set()
    return result
def queued(self, name, event, t_ns, setting=None, fault=None):
    if setting is not None:
        assert stepped.is_set(), 'Setting overtook the earlier request'
    return step(self, name, event, t_ns, setting, fault)
async def entering(connection):
    if reserved.is_set():
        gate.set()
    return await barrier(connection)
Connection._apply_step, Connection._step = blocked, queued
executor._barrier = entering
""",
    )
    assert_outcome(result, xml, "PASS")
    assert_service_clean(tmp_path, "PASS")


@pytest.mark.parametrize("next_step", [False, True])
def test_service_callback_failure_is_inconclusive_with_primary_cause(tmp_path, next_step):
    result, xml = child_pytest(
        tmp_path,
        f"""
from threading import Event
def test_broken_service(bench, sample):
    raised = Event()
    def broken():
        raised.set()
        raise RuntimeError('injected service callback failure')
    with bench(devices=[dict(name='led',kind='led',pin=16)],timeout=5).run(sample.twin()) as run:
        run.eventually(name='Low',condition=dict(kind='gpio',pin=16,level='low'))
        run.loop.get_loop().call_soon_threadsafe(broken)
        assert raised.wait(3)
        {'run.observe(name="Next step",duration_ms=5)' if next_step else "pass"}
""",
        conftest=OWNERSHIP + CLEAN_SERVICE,
    )
    assert_outcome(result, xml, "INCONCLUSIVE", "SERVICE_LOOP_FAILED: RuntimeError: injected service callback failure")
    assert_service_clean(tmp_path, "INCONCLUSIVE")
    assert xml.find("testsuite/testcase/properties/property").attrib["value"] == "INCONCLUSIVE"


def test_exception_in_user_code_stops_service_and_marks_run_inconclusive(tmp_path):
    result, xml = child_pytest(
        tmp_path,
        """
def test_user_error(bench, sample):
    with bench(devices=[dict(name='led',kind='led',pin=16)],timeout=5).run(sample.twin()) as run:
        run.eventually(name='Low',condition=dict(kind='gpio',pin=16,level='low'))
        raise ValueError('injected user error')
""",
        conftest=OWNERSHIP + CLEAN_SERVICE,
    )
    assert result.returncode == 1 and "injected user error" in result.stdout
    assert xml.find("testsuite/testcase/failure") is not None
    assert xml.find("testsuite/testcase/properties/property").attrib["value"] == "INCONCLUSIVE"
    assert_service_clean(tmp_path, "INCONCLUSIVE")


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_signal_in_user_code_stops_service_and_marks_run_inconclusive(tmp_path, sig):
    interrupt_pytest(
        tmp_path,
        """
import signal
def test_01_interrupt(bench,sample):
    with bench(devices=[dict(name='led',kind='led',pin=16)],timeout=60).run(sample.twin()) as run:
        run.eventually(name='Low',condition=dict(kind='gpio',pin=16,level='low'))
        print('INTERRUPT_READY', flush=True)
        signal.pause()
""",
        OWNERSHIP + CLEAN_SERVICE,
        sig,
    )
    assert_service_clean(tmp_path, "INCONCLUSIVE")


@pytest.mark.parametrize("crash", [False, True])
def test_abrupt_loop_exit_keeps_cause_and_reaps_owned_resources(tmp_path, crash):
    result, xml = child_pytest(
        tmp_path,
        """
from conftest import loop_returned
def test_loop_exit(bench, sample):
    with bench(devices=[dict(name='led',kind='led',pin=16)],timeout=5).run(sample.twin()) as run:
        run.eventually(name='Low',condition=dict(kind='gpio',pin=16,level='low'))
        loop = run.loop.get_loop()
        loop.call_soon_threadsafe(loop.stop)
        assert loop_returned.wait(3)
""",
        conftest=OWNERSHIP
        + CLEAN_SERVICE
        + f"""
from threading import Event
loop_returned = Event()
native_serve = api._ServiceLoop._serve
def abrupt(self):
    loop = self.runner.get_loop()
    run_forever = loop.run_forever
    first = True
    def interrupted():
        nonlocal first
        result = run_forever()
        if first:
            first = False
            loop_returned.set()
            if {crash!r}:
                raise RuntimeError('injected selector failure')
        return result
    loop.run_forever = interrupted
    native_serve(self)
api._ServiceLoop._serve = abrupt
""",
    )
    reason = "RuntimeError: injected selector failure" if crash else "event loop stopped unexpectedly"
    assert_outcome(result, xml, "INCONCLUSIVE", f"SERVICE_LOOP_FAILED: {reason}")
    assert_service_clean(tmp_path, "INCONCLUSIVE")
