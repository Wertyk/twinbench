"""Fault evidence and infrastructure verdict controls, without a QNX guest."""

import json
import shlex
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from . import run_fault_checks
from .live_samples import sample_launch_command, start_sample
from .run_fault_checks import (
    FAULT_REPLY_BOUND_NS,
    FaultRun,
    validate_disconnect_delivery,
    validate_disconnect_frames,
    validate_disconnect_timing,
    validate_nak,
    validate_timing,
    validate_writes,
)
from .run_gpio_checks import InfrastructureError, run_with_verdict, transcript_command


def frame(frame_type, **fields):
    return {"event": "frame", "direction": "rx", "type": frame_type, "fields": fields}


def baseline():
    return [frame("I2C_XFER_REQ", bus=1, address=0x44, stop=1, data="", read_len=1)]


def verdict(action):
    lines = []
    return run_with_verdict(action, lambda _: None, lines.append), lines


def test_nak_absence_has_same_address_positive_controls():
    assert verdict(lambda: validate_nak(baseline(), [], baseline()))[0] == 0


@pytest.mark.parametrize("mutation", ["leaked_request", "no_baseline", "no_clear", "wrong_address", "timeout"])
def test_nak_evidence_mutations_are_fail(mutation):
    before, during, after = baseline(), [], baseline()
    if mutation == "leaked_request":
        during = baseline()
    elif mutation == "no_baseline":
        before = []
    elif mutation == "no_clear":
        after = []
    elif mutation == "wrong_address":
        before[0]["fields"]["address"] = 0x45
    else:
        # Deliberately unrelated seq: a local result identifier is not wire seq.
        during = [frame("NOTICE", kind=2, related_seq=999)]
    assert verdict(lambda: validate_nak(before, during, after))[0] == 1


@pytest.mark.parametrize("levels", [[1, 1, 1], [1, 0, 1], [1, 1], [1, 1, 1, 1]])
def test_every_write_reports_effective_stuck_level(levels):
    rows = [frame("GPIO_OUT", pin=16, level=level) for level in levels]
    assert verdict(lambda: validate_writes(rows))[0] == (0 if levels == [1, 1, 1] else 1)


def timing(elapsed=10_000_000):
    return (
        f"# I2C start_ns=100 end_ns={100 + elapsed} elapsed_ns={elapsed} "
        "bound_ns=1500000000 core_deadline_ns=2000000000 status=5\n"
    )


@pytest.mark.parametrize("elapsed", [10_000_000, 1_500_000_000, 2_000_000_000, 3_000_000_000])
def test_target_time_bound_distinguishes_deadline_completion(elapsed):
    assert verdict(lambda: validate_timing(timing(elapsed)))[0] == (0 if elapsed < 1_500_000_000 else 1)


@pytest.fixture
def access_run(tmp_path):
    """An actual substitute access executable exercises execute_remote too."""
    settings = tmp_path / "settings.json"
    access = tmp_path / "access"
    access.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        f"settings = json.loads(pathlib.Path({str(settings)!r}).read_text())\n"
        "settings['calls'] += 1\n"
        f"pathlib.Path({str(settings)!r}).write_text(json.dumps(settings))\n"
        "command = sys.argv[sys.argv.index('--') + 1:]\n"
        "if settings['mode'] == 'guest_missing': sys.exit(255)\n"
        "if settings['mode'] == 'ssh_lost' and settings['calls'] > 2: sys.exit(255)\n"
        "if command[:2] == ['kill', '-0']:\n"
        "    sys.exit(1 if settings['mode'] == 'daemon_dead' and command[2] == '123' else 0)\n"
        "if command[:2] == ['sh', '-c']: print(str(settings['exit']) + '\\n' + settings['tap'])\n"
        "if command == ['cat', 'fault-daemon.log']: print(settings['daemon_log'])\n"
    )
    access.chmod(0o700)
    run = FaultRun(tmp_path, 1, lambda _: None, access=access)
    run.resources.probe = Mock()
    run.resources.probe.poll.return_value = None
    run.services = {"daemon": 123, "driver": 456}

    def configure(mode="ok", text=None, exit_code=0, daemon_log=""):
        settings.write_text(
            json.dumps(
                {
                    "mode": mode,
                    "tap": text or "ok 1 - fault result\n1..1\n" + timing(),
                    "exit": exit_code,
                    "calls": 0,
                    "daemon_log": daemon_log,
                }
            )
        )

    configure()
    yield run, configure
    run.frames.close()


@pytest.mark.parametrize("mode", ["guest_missing", "ssh_lost", "daemon_dead"])
def test_unavailable_guest_lost_ssh_or_crashed_daemon_is_inconclusive(access_run, mode):
    run, configure = access_run
    configure(mode)
    result, lines = verdict(lambda: run.completed("i2c-nak", timed=True))
    assert result == 2 and lines[-1] == "INCONCLUSIVE: live checks completed"
    assert not any(line.startswith("FAIL:") for line in lines)


@pytest.mark.parametrize(
    "text",
    [
        "not ok 1 - reply before core deadline\n1..1\n" + timing(2_000_000_000),
        "not ok 1 - input READ sees STUCK_LOW\n1..1\n",
        "not ok 1 - CLEAR restores LOW\n1..1\n",
        "not ok 1 - DISCONNECT releases pending client\n1..1\n" + timing(2_000_000_000),
    ],
)
def test_client_requirement_mutations_are_fail_with_reachable_services(access_run, text):
    run, configure = access_run
    configure(text=text, exit_code=1)
    assert verdict(lambda: run.completed("fault"))[0] == 1


def test_nak_completion_observation_sends_no_link_frame(access_run):
    run, _ = access_run

    def unexpected_send(**_):
        pytest.fail("LINK traffic could wake a stranded local result")

    run.send = unexpected_send
    assert verdict(lambda: run.completed("i2c-nak", timed=True))[0] == 0


def test_launch_arguments_are_quoted_and_observation_precedes_pid_collection():
    command = sample_launch_command("client", "test_fault", prefix="fault", arguments=("semi;colon", "two words"))
    shell_body = shlex.split(command)[2]
    assert "./test_fault 'semi;colon' 'two words'" in shell_body
    events, pids = [], []

    def remote(*command, **_):
        events.append(command)
        return SimpleNamespace(stdout="123\n", returncode=0)

    start_sample(
        remote,
        "client",
        "test_fault",
        pids,
        lambda _: None,
        now=lambda: 0,
        prefix="fault",
        arguments=("i2c-error",),
        on_launched=lambda: events.append(("observe-pending-and-fault",)),
    )
    assert events.index(("observe-pending-and-fault",)) < events.index(("cat", "fault-client.pid"))
    assert pids == [123]


def test_failed_launch_observation_still_recovers_pids():
    pids = []

    def remote(*_, **__):
        return SimpleNamespace(stdout="123\n", returncode=0)

    def failed():
        raise InfrastructureError("LINK unavailable")

    with pytest.raises(InfrastructureError, match="LINK unavailable"):
        start_sample(remote, "client", "test_fault", pids, lambda _: None, now=lambda: 0, on_launched=failed)
    assert pids == [123]


@pytest.mark.parametrize("joined", [False, True])
def test_fault_report_directory_does_not_expose_personal_paths(joined, tmp_path):
    path = tmp_path / "personal-user" / "evidence"
    option = [f"--report-dir={path}"] if joined else ["--report-dir", str(path)]
    command = transcript_command("target.tests.ontarget.run_fault_checks", ["runner", "--port", "18776", *option])
    assert "personal-user" not in command and str(tmp_path) not in command
    assert ("--report-dir=evidence" if joined else "--report-dir evidence") in command


def test_ssh_is_lost_only_after_two_successful_access_calls(access_run):
    run, configure = access_run
    configure("ssh_lost")
    assert verdict(lambda: run.completed("i2c-nak", timed=True))[0] == 2
    settings = json.loads((run.output / "settings.json").read_text())
    assert settings["calls"] == 3


@pytest.mark.parametrize(
    "daemon_log,expected",
    [
        ("TB_LINK_RECEIVE status=7 type=9 seq=4 INCONCLUSIVE session closed\n", 1),
        ("", 2),
        ("TB_LINK_RECEIVE status=7 type=6 seq=4 INCONCLUSIVE session closed\n", 2),
        ("TB_LINK_RECEIVE status=70 type=9 seq=4 INCONCLUSIVE session closed\n", 2),
    ],
)
def test_fault_rejection_is_product_failure_and_other_disconnects_are_inconclusive(access_run, daemon_log, expected):
    run, configure = access_run
    configure(daemon_log=daemon_log)
    run.frames.path.write_text(json.dumps({"event": "disconnected"}) + "\n")
    result, lines = verdict(run.health)
    assert result == expected
    if expected == 1:
        assert "daemon rejected advertised FAULT capability" in lines[0]


@pytest.mark.parametrize("delay", [FAULT_REPLY_BOUND_NS - 1, FAULT_REPLY_BOUND_NS, FAULT_REPLY_BOUND_NS + 1])
def test_disconnect_delivery_budget_uses_target_time_and_late_test_bed_is_inconclusive(delay):
    request = 100_000_000
    result, lines = verdict(lambda: validate_disconnect_delivery(request, request + delay))
    assert result == (0 if delay < FAULT_REPLY_BOUND_NS else 2)
    assert not any(line.startswith("FAIL:") for line in lines)


def test_disconnect_prints_total_blocking_and_reaction_upper_bound():
    lines = []
    validate_disconnect_timing(timing(), 1_000, 2_000, 3_000, lines.append)
    assert "client_blocking_ns=10000000 reaction_upper_ns=9998100" in lines[0]


def test_disconnect_order_from_recorded_qnx_tcg_run():
    # fix1 live run: I2C request seq45, client TAP and surrounding TIME_SYNC.
    text = (
        "# I2C start_ns=310489665338000 end_ns=310489775050000 elapsed_ns=109712000 "
        "bound_ns=1500000000 core_deadline_ns=2000000000 status=5\n"
    )
    lines = []
    validate_disconnect_timing(text, 310489665543008, 310489718221008, 310490340526000, lines.append)
    assert "client_blocking_ns=109712000 reaction_upper_ns=56828992" in lines[0]


def pending_run(run, *, lower=100):
    request = baseline()[0]
    request["t_ns"] = 100
    run.frames.wait = Mock(return_value=[request])
    run.wait_sync = Mock(return_value=lower)
    recorded = []

    def sent(*commands):
        for index, command in enumerate(commands):
            fields = {key: value for key, value in command.items() if key not in {"type", "seq", "host_ns", "mode"}}
            recorded.append(
                dict(event="frame", direction="tx", type=command["type"], seq=run.sync_seq + index, fields=fields)
            )

    run.send_batch = Mock(side_effect=sent)
    run.frames.rows = Mock(side_effect=lambda: list(recorded))
    return request


@pytest.mark.parametrize("mutation", ["none", "gap", "following", "no_fault"])
def test_disconnect_transcript_proves_host_frame_order(mutation):
    lower = dict(event="frame", direction="tx", type="TIME_SYNC", seq=60001, fields={})
    fault = dict(
        event="frame", direction="tx", type="FAULT", seq=60002, fields=dict(scope=2, resource=1, address=68, kind=3)
    )
    extra = dict(event="frame", direction="tx", type="TIME_SYNC", seq=60003, fields={})
    rows = [lower, fault]
    if mutation == "gap":
        rows.insert(1, extra)
    if mutation == "following":
        rows.append(extra)
    if mutation == "no_fault":
        rows.pop()
    assert verdict(lambda: validate_disconnect_frames(rows, 60001, 100, lambda _: None))[0] == (
        0 if mutation == "none" else 1
    )


def test_real_disconnect_callback_batches_dispatch_and_allows_late_upper(access_run):
    run, _ = access_run
    request = pending_run(run)
    lines = []
    run.record = lines.append

    def upper_after_exit():
        assert (run.output / "i2c-disconnect.tap").is_file()
        return 100 + 10 * FAULT_REPLY_BOUND_NS

    run.sync = Mock(side_effect=upper_after_exit)
    result = run.disconnect_pending(0)
    actual_request, lower, upper, text = result
    assert actual_request == request
    assert verdict(lambda: validate_disconnect_timing(text, 100, lower, upper, lambda _: None))[0] == 0
    commands = run.send_batch.call_args.args
    assert [row["type"] for row in commands] == ["TIME_SYNC", "FAULT"]
    assert run.send_batch.call_count == run.sync.call_count == 1
    assert any(line.startswith("DISCONNECT_TX_AT_CLIENT_EXIT end_ns=") for line in lines)


@pytest.mark.parametrize("position", ["gap", "following"])
def test_real_disconnect_callback_rejects_extra_host_frame_before_client_exit(access_run, position):
    run, _ = access_run
    pending_run(run)
    original = run.send_batch.side_effect

    def extra_frame(*commands):
        original(*commands)
        rows = run.frames.rows()
        rows.insert(
            1 if position == "gap" else 2, dict(event="frame", direction="tx", type="TIME_SYNC", seq=1, fields={})
        )
        run.frames.rows = Mock(return_value=rows)

    run.send_batch = Mock(side_effect=extra_frame)
    run.sync = Mock()
    assert verdict(lambda: run.disconnect_pending(0))[0] == 1
    run.sync.assert_not_called()


def test_real_disconnect_callback_classifies_delayed_batch_before_client_timeout(access_run):
    run, configure = access_run
    configure(text="not ok 1 - total client blocking\n1..1\n" + timing(3_000_000_000), exit_code=1)
    pending_run(run)
    clock = {"lower": 100}

    def delayed_dispatch(*commands):
        assert [row["type"] for row in commands] == ["TIME_SYNC", "FAULT"]
        clock["lower"] += FAULT_REPLY_BOUND_NS

    run.send_batch = Mock(side_effect=delayed_dispatch)
    run.wait_sync = Mock(side_effect=lambda _: clock["lower"])
    run.sync = Mock()
    assert verdict(lambda: run.disconnect_pending(0))[0] == 2
    run.sync.assert_not_called()
    assert json.loads((run.output / "settings.json").read_text())["calls"] == 0


def test_real_disconnect_callback_fails_stranded_reply_without_upper_barrier(access_run):
    run, configure = access_run
    configure(
        text="not ok 1 - DISCONNECT total client blocking below 1.5 seconds\n1..1\n" + timing(3_000_000_000),
        exit_code=1,
    )
    pending_run(run)
    run.sync = Mock()
    assert verdict(lambda: run.disconnect_pending(0))[0] == 1
    run.sync.assert_not_called()
    assert run.send_batch.call_count == 1


def test_launcher_duration_excludes_observation_callback():
    clock = {"now": 0}
    lines = []

    def remote(*command, **_):
        if command[:2] == ("sh", "-c"):
            clock["now"] = 1
        return SimpleNamespace(stdout="123\n", returncode=0)

    def observation():
        clock["now"] = 100

    start_sample(remote, "client", "test_fault", [], lines.append, now=lambda: clock["now"], on_launched=observation)
    assert lines[0] == "Launch test_fault: elapsed_s=1.000000 limit_s=5"


def test_existing_report_directory_preserves_previous_evidence(tmp_path, monkeypatch):
    output = tmp_path / "evidence"
    output.mkdir()
    report = output / "report.txt"
    frames = output / "frames.jsonl"
    report.write_text("previous report\n")
    frames.write_text("previous frames\n")
    monkeypatch.setattr(sys, "argv", ["runner", "--port", "18776", "--report-dir", str(output)])
    remote = Mock()
    monkeypatch.setattr(subprocess, "run", remote)
    assert run_fault_checks.entrypoint() == 2
    remote.assert_not_called()
    assert report.read_text() == "previous report\n"
    assert frames.read_text() == "previous frames\n"


def test_default_report_directory_is_announced_without_personal_path(tmp_path, monkeypatch, capsys):
    output = tmp_path / "temporary-evidence"
    output.mkdir()
    status = tmp_path / "status"
    status.write_text("running (pid 1, accel=tcg)\n")
    monkeypatch.setattr(sys, "argv", ["runner", "--port", "18776", "--vm-status-file", str(status)])
    monkeypatch.setattr(run_fault_checks.tempfile, "mkdtemp", lambda **_: str(output))
    fake_run = Mock()
    fake_run.cleanup.side_effect = lambda attempt: None
    monkeypatch.setattr(run_fault_checks, "FaultRun", lambda *args: fake_run)
    assert run_fault_checks.main() == 0
    text = capsys.readouterr().out
    assert f"Live evidence directory: {output.name}" in text
    assert str(tmp_path) not in text
