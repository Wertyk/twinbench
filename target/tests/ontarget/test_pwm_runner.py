"""Host-only negative controls for the live PWM evidence runner."""

import errno
import os
import signal
import subprocess
from copy import deepcopy
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from .run_gpio_checks import InfrastructureError, ProductFailure, run_with_verdict, wait_for_condition
from .run_pwm_checks import (
    LAUNCH_MAX_SECONDS,
    SimLog,
    check_sample_exit,
    motor_commands,
    runner_remote,
    servo_commands,
    sim_row,
    start_sample,
    validate_sample,
)


def sample_rows(kind):
    # Independent count fixtures from the pinned sample expressions/client cast.
    servo = (25, 31, 36, 42, 48, 54, 59, 65, 71, 76, 82, 88, 93, 99, 105, 110, 116, 122, 128)
    ramp = (0, 102, 204, 307, 409, 512, 614, 716, 819, 921, 1024)
    if kind == "servo":
        duties = (0, *servo, *reversed(servo))
        directions = []
    else:
        duties = (0, 0, *ramp, *reversed(ramp), 512, 0, 307, 0, 307, 0, 0)
        directions = [
            *(("forward", "forward") if duty else ("coast", "coast") for duty in duties[:24]),
            ("reverse", "reverse"),
            ("coast", "coast"),
            ("forward", "reverse"),
            ("coast", "coast"),
            ("reverse", "forward"),
            ("coast", "coast"),
            ("coast", "coast"),
        ]
    rows = []
    previous = None
    for seq, duty in enumerate(duties):
        t_ns = (seq + 1) * 1000
        frequency = 50 if kind == "servo" else 1000
        rows.append(
            sim_row(
                f"t_ns={t_ns} RX PWM seq={seq} Pwm(pin=18, range=1024, duty={duty}, frequency_hz={frequency}, mode=1)"
            )
        )
        if previous == duty:
            continue
        previous = duty
        if kind == "servo":
            pulse = duty * 20_000 / 1024
            angle = min(180, max(0, (pulse - 500) * 0.09)) if duty else None
            rows.append(
                sim_row(f"t_ns={t_ns} DISPLAY servo value=1 angle_deg={angle} pulse_us={pulse if duty else None}")
            )
        else:
            right, left = directions[seq]
            rows.append(
                sim_row(
                    f"t_ns={t_ns} DISPLAY motor value=1 right={right} left={left} "
                    f"right_speed={duty / 1024} left_speed={duty / 1024}"
                )
            )
    return rows


@pytest.mark.parametrize("kind,count", [("servo", 39), ("motor", 31)])
def test_full_sample_is_required(kind, count):
    rows = sample_rows(kind)
    records = []
    validate_sample(rows, kind, records.append)
    assert f"{count} PWM frames" in records[-1]
    for incomplete in ([], rows[:-2], rows + rows[-2:]):
        with pytest.raises(ProductFailure):
            validate_sample(incomplete, kind, lambda _: None)


@pytest.mark.parametrize("kind", ["servo", "motor"])
@pytest.mark.parametrize("field,value", [("frequency_hz", 51), ("pin", 17), ("duty", 22), ("range", 512), ("mode", 2)])
def test_wrong_pwm_is_product_failure(kind, field, value):
    rows = sample_rows(kind)
    frames = [row for row in rows if row["event"] == "frame"]
    frames[10]["fields"][field] = value
    with pytest.raises(ProductFailure):
        validate_sample(rows, kind, lambda _: None)


@pytest.mark.parametrize("kind", ["servo", "motor"])
def test_missing_numeric_display_is_product_failure(kind):
    rows = [row for row in sample_rows(kind) if row["event"] != "display"]
    with pytest.raises(ProductFailure):
        validate_sample(rows, kind, lambda _: None)


@pytest.mark.parametrize("field,value", [("angle_deg", "45"), ("pulse_us", "1500")])
def test_wrong_servo_calibration_is_product_failure(field, value):
    rows = sample_rows("servo")
    [row for row in rows if row["event"] == "display"][10]["fields"][field] = value
    with pytest.raises(ProductFailure):
        validate_sample(rows, "servo", lambda _: None)


@pytest.mark.parametrize(
    "field,value", [("right", "reverse"), ("left", "reverse"), ("right_speed", "0.8"), ("left_speed", "0.8")]
)
def test_wrong_motor_wiring_or_speed_is_product_failure(field, value):
    rows = sample_rows("motor")
    [row for row in rows if row["event"] == "display"][10]["fields"][field] = value
    with pytest.raises(ProductFailure):
        validate_sample(rows, "motor", lambda _: None)


def test_future_display_cannot_hide_wrong_current_direction():
    rows = sample_rows("motor")
    frames = [row for row in rows if row["event"] == "frame"]
    display = next(row for row in rows if row["event"] == "display" and row["t_ns"] == frames[24]["t_ns"])
    future = deepcopy(display)
    future["t_ns"] += 1
    display["fields"]["right"] = "forward"
    rows.append(future)
    with pytest.raises(ProductFailure):
        validate_sample(rows, "motor", lambda _: None)


def test_source_command_counts_include_duplicates_setup_stop_and_disable():
    servo, motor = servo_commands(), motor_commands()
    assert len(servo) == 38 and servo[18:20] == [(180, 128), (180, 128)]
    assert servo[9] == (90, 76) and servo[-1] == (0, 25)
    assert len(motor) == 30 and motor[11:13] == [(1024, "forward", "forward")] * 2
    assert motor[-7:] == [
        (512, "reverse", "reverse"),
        (0, "coast", "coast"),
        (307, "forward", "reverse"),
        (0, "coast", "coast"),
        (307, "reverse", "forward"),
        (0, "coast", "coast"),
        (0, "coast", "coast"),
    ]


@pytest.mark.parametrize(
    "code,event", [("SEQ_GAP", "seq_gap"), ("BAD_FRAME", "protocol_error"), ("MODEL_ERROR", "protocol_error")]
)
def test_sim_failures_reuse_live_log_classification(code, event):
    assert sim_row(f"ERROR {code} verdict=INCONCLUSIVE")["event"] == event


def test_transport_or_runner_error_is_inconclusive():
    with pytest.raises(InfrastructureError):
        sim_row("ERROR LINK_DISCONNECTED verdict=INCONCLUSIVE")
    records = []
    result = run_with_verdict(lambda: sim_row(None), lambda _: None, records.append)
    assert result == 2 and "runner error" in records[0]


@pytest.mark.parametrize("kind", ["servo", "motor"])
def test_final_seq_gap_invalidates_an_otherwise_complete_sample(kind):
    rows = [*sample_rows(kind), sim_row("ERROR SEQ_GAP verdict=INCONCLUSIVE")]
    with pytest.raises(InfrastructureError):
        validate_sample(rows, kind, lambda _: None)


@pytest.mark.parametrize("kind", ["servo", "motor"])
def test_final_model_failure_invalidates_complete_sample(kind):
    rows = [*sample_rows(kind), sim_row("ERROR MODEL_ERROR verdict=INCONCLUSIVE")]
    with pytest.raises(ProductFailure):
        validate_sample(rows, kind, lambda _: None)


@pytest.mark.parametrize(
    "detail,error", [("MODEL_ERROR: device=servo", ProductFailure), ("SEQ_GAP", InfrastructureError)]
)
def test_dead_cli_drains_and_classifies_its_final_error(tmp_path, detail, error):
    path = tmp_path / "sim.log"
    log = SimLog(path)
    with path.open("ab", buffering=0) as sink:
        log.probe = SimpleNamespace(stdout=BytesIO(f"ERROR {detail} verdict=INCONCLUSIVE\n".encode()), poll=lambda: 2)
        log.sink = sink
        try:
            with pytest.raises(error):
                log.wait(lambda _: False, "PWM")
            assert "ERROR" in path.read_text()
        finally:
            log.close()


@pytest.mark.parametrize("command", [("rm", "-f", "pid"), ("cat", "pid"), ("sh", "-c", "supervisor")])
def test_hung_runner_service_is_inconclusive_without_product_health_probe(monkeypatch, command):
    run = Mock(side_effect=subprocess.TimeoutExpired(command, 30))
    monkeypatch.setattr(subprocess, "run", run)
    records = []
    result = run_with_verdict(lambda: runner_remote(*command, record=records.append), lambda _: None, records.append)
    assert result == 2
    assert "INCONCLUSIVE: infrastructure command timed out" in records
    assert not any(line.startswith("FAIL:") for line in records)
    assert run.call_count == 1


@pytest.mark.parametrize("timeout", [False, True])
def test_failed_launch_recovers_pids_for_cleanup_and_is_inconclusive(timeout):
    def remote(*command, **_):
        if command[0] == "sh" and timeout:
            raise InfrastructureError("infrastructure command timed out")
        stdout = "10" if "supervisor" in str(command) else "11"
        return subprocess.CompletedProcess(command, 0, stdout, "")

    pids, records = [], []
    ticks = iter((0, LAUNCH_MAX_SECONDS))
    result = run_with_verdict(
        lambda: start_sample(remote, "motor", "sample", pids, records.append, now=lambda: next(ticks)),
        lambda _: None,
        records.append,
    )
    assert result == 2 and pids == [10, 11]
    assert any(line.startswith("Launch sample: elapsed_s=") for line in records)


def test_detached_launch_returns_while_sample_is_gated_and_retains_its_exit_status(tmp_path):
    os.mkfifo(tmp_path / "gate")
    sample = tmp_path / "sample"
    sample.write_text("#!/bin/sh\nread token <gate\nexit 7\n")
    sample.chmod(0o700)

    def remote(*command, check=True):
        result = subprocess.run(
            command, cwd=tmp_path, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=3
        )
        if check:
            assert result.returncode == 0, result.stderr
        return result

    pids, records = [], []
    try:
        child, supervisor = start_sample(remote, "motor", "sample", pids, records.append)
        assert pids == [supervisor, child]
        os.kill(child, 0)
        assert not (tmp_path / "pwm-motor.status").exists()

        def release_sample():
            try:
                fd = os.open(tmp_path / "gate", os.O_WRONLY | os.O_NONBLOCK)
            except OSError as error:
                if error.errno == errno.ENXIO:
                    return False
                raise
            try:
                os.write(fd, b"release\n")
            finally:
                os.close(fd)
            return True

        wait_for_condition(release_sample, "sample FIFO reader", lambda: None, seconds=3, infrastructure=True)
        wait_for_condition(
            lambda: (tmp_path / "pwm-motor.status").exists() and (tmp_path / "pwm-motor.status").stat().st_size > 0,
            "sample status",
            lambda: None,
            seconds=3,
            infrastructure=True,
        )
        assert (tmp_path / "pwm-motor.status").read_text().strip() == "7"
        assert run_with_verdict(lambda: check_sample_exit(remote, "motor"), lambda _: None, records.append) == 1
        assert "FAIL: motor: sample did not exit successfully" in records
    finally:
        for pid in reversed(pids):
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                continue  # Normal completion already removed this PID.
