"""Negative controls for the stock I2C sample evidence, without a QNX guest."""

import subprocess
from copy import deepcopy
from dataclasses import replace
from functools import partial
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock

import pytest

from twinbench_core.link import Frame, I2cRequest
from twinbench_core.models import I2cReply, Lcd1602, Lcd1602Display, Lcd1602State

from . import run_gpio_checks, run_i2c_sample_checks
from .live_samples import runner_remote, sim_row
from .run_gpio_checks import InfrastructureError, ProductFailure, run_with_verdict, transcript_command
from .run_i2c_sample_checks import (
    VALUES,
    I2cLog,
    i2c_row,
    lcd_windows,
    lcd_writes,
    record_cli_summary,
    reference_data,
    sample_numbers,
    terminate_sample,
    validate_expected_error,
    validate_lcd,
    validate_missing_model,
    validate_sensor,
    write_record,
)


def frame_row(seq, payload, direction="RX"):
    return i2c_row(
        sim_row(
            f"t_ns={seq * 1000} {direction} {type(payload).__name__} seq={seq} {payload}".replace(
                "RX I2cRequest", "RX I2C_XFER_REQ"
            ).replace("TX I2cResponse", "TX I2C_XFER_RESP")
        )
    )


def sensor_fixture(kind, readings=3):
    from twinbench_core.link import I2cResponse

    rows, lines = [], []
    for seq, values in enumerate([VALUES[kind][0]] * readings + [VALUES[kind][1]] * readings, 1):
        data = reference_data(kind, values)
        rows += [
            frame_row(seq, I2cRequest(1, 0x44 if kind == "sht3x" else 0x23, 1, len(data), b"")),
            frame_row(seq, I2cResponse(0, data), "TX"),
        ]
        numbers = sample_numbers(kind, data)
        lines.append(
            f"Temp: {numbers[0]:.2f}°C, Humidity: {numbers[1]:.2f}%" if kind == "sht3x" else f"lux: {numbers[0]}"
        )
    return rows, "\n".join(lines) + "\n"


@pytest.mark.parametrize("kind", ["sht3x", "bh1750"])
def test_complete_a_then_b_matches_every_sample_line(kind):
    rows, text = sensor_fixture(kind)
    records = []
    validate_sensor(rows, kind, text, records.append)
    assert "6 sample lines equal 6 read transactions" in records[-1]


@pytest.mark.parametrize("kind", ["sht3x", "bh1750"])
@pytest.mark.parametrize(
    "mutation", ["foreign", "wrong_stdout", "missing_line", "missing_reply", "reversed", "no_change"]
)
def test_sensor_evidence_fails_for_wrong_value_or_incomplete_run(kind, mutation):
    rows, text = sensor_fixture(kind)
    if mutation == "foreign":
        foreign = reference_data(kind, (10.0, 25.0) if kind == "sht3x" else (999.0,))
        rows[1]["fields"]["data"] = foreign
        numbers = sample_numbers(kind, foreign)
        line = f"Temp: {numbers[0]:.2f}°C, Humidity: {numbers[1]:.2f}%" if kind == "sht3x" else f"lux: {numbers[0]}"
        text = "\n".join([line, *text.splitlines()[1:]])
        with pytest.raises(ProductFailure, match="model returned a value other than host A/B"):
            validate_sensor(rows, kind, text, lambda _: None)
        return
    elif mutation == "wrong_stdout":
        text = text.replace("Temp: ", "Temp: 9", 1) if kind == "sht3x" else text.replace("lux: ", "lux: 9", 1)
    elif mutation == "missing_line":
        text = "\n".join(text.splitlines()[:-1])
    elif mutation == "missing_reply":
        rows.pop()
    elif mutation == "reversed":
        rows = rows[6:] + rows[:6]
        lines = text.splitlines()
        text = "\n".join(lines[3:] + lines[:3])
    else:
        rows = rows[:6] * 2
        text = "\n".join(text.splitlines()[:3] * 2)
    records = []
    result = run_with_verdict(lambda: validate_sensor(rows, kind, text, records.append), lambda _: None, records.append)
    assert result == 1 and records[-1].startswith("FAIL:")


@pytest.mark.parametrize("kind", ["sht3x", "bh1750"])
def test_foreign_reference_cannot_hide_corrupted_model(monkeypatch, kind):
    from twinbench_core import models
    from twinbench_core.link import I2cResponse

    cls = models.Sht3x if kind == "sht3x" else models.Bh1750
    monkeypatch.setattr(cls, "step", lambda *args: (None, (I2cReply(1, 1, I2cResponse(0, b"\x00" * 6)),)))
    with pytest.raises(ProductFailure, match="quantization"):
        reference_data(kind, VALUES[kind][0])


def lcd_fixture(*, drop_nibble=False):
    rows, state = [], Lcd1602State()
    for seq, data in enumerate(lcd_writes(), 1):
        payload = I2cRequest(1, 0x27, 1, 0, data)
        row = frame_row(seq, payload)
        rows.append(row)
        # Simulate a model losing a high phase, with the wire stream intact.
        if drop_nibble and seq == 50:
            from twinbench_core.link import I2cResponse

            rows.append(frame_row(seq, I2cResponse(0, b""), "TX"))
            continue
        state, effects = Lcd1602().step(state, Frame(seq, seq * 1000, payload), seq * 1000)
        for effect in effects:
            if isinstance(effect, I2cReply):
                rows.append(frame_row(seq, effect.payload, "TX"))
            elif isinstance(effect, Lcd1602Display):
                rows.append(
                    i2c_row(
                        sim_row(
                            f"t_ns={effect.t_ns} DISPLAY lcd value={int(effect.value)} bus=1 "
                            f"address=39 lines={effect.lines!r} backlight={int(effect.backlight)}"
                        )
                    )
                )
    return rows


@pytest.fixture(scope="module")
def complete_lcd():
    return lcd_fixture()


def test_lcd_requires_all_75_text_windows_and_clear(complete_lcd):
    records = []
    validate_lcd(complete_lcd, records.append)
    assert len(lcd_windows()) == 75 and len(lcd_writes()) == 7794
    assert "all 75 marquee windows" in records[-1]


def test_lcd_lost_nibble_in_model_is_fail():
    records = []
    result = run_with_verdict(
        lambda: validate_lcd(lcd_fixture(drop_nibble=True), records.append), lambda _: None, records.append
    )
    assert result == 1 and any("Display differs" in line for line in records)


@pytest.mark.parametrize(
    "mutation", ["wire_nibble", "missing_window", "wrong_text", "clear", "future_display", "no_display"]
)
def test_lcd_incomplete_or_wrong_text_is_fail(complete_lcd, mutation):
    rows = deepcopy(complete_lcd)
    if mutation == "wire_nibble":
        requests = [row for row in rows if row.get("type") == "I2C_XFER_REQ"]
        requests[49]["fields"]["data"] = b"\x00\xff"
    elif mutation == "missing_window":
        rows = rows[:-300]
    elif mutation == "no_display":
        rows = [row for row in rows if row["event"] != "display"]
    else:
        display = [row for row in rows if row["event"] == "display"][-1 if mutation == "clear" else 100]
        if mutation == "future_display":
            display["t_ns"] += 1
        else:
            display["lines"] = ("Corrupted text!! ", " " * 16)
    with pytest.raises(ProductFailure):
        validate_lcd(rows, lambda _: None)


@pytest.mark.parametrize("corruption", ["window", "clear"])
def test_independent_lcd_checks_reject_corruption_shared_with_reference(monkeypatch, corruption):
    original = Lcd1602.step
    final_seq = len(lcd_writes())

    def corrupt_step(model, state, event, t_ns):
        updated, effects = original(model, state, event, t_ns)
        assert isinstance(event, Frame)
        corrupt = (event.seq != final_seq) if corruption == "window" else (event.seq == final_seq)
        effects = tuple(
            replace(effect, lines=("Corrupted text!! ", " " * 16))
            if corrupt and isinstance(effect, Lcd1602Display)
            else effect
            for effect in effects
        )
        return updated, effects

    # The observed log and the validator's replay share the same wrong Display.
    # Only the independent sample text/clear assertions can reject this log.
    monkeypatch.setattr(Lcd1602, "step", corrupt_step)
    rows = lcd_fixture()
    records = []
    message = "wrong complete marquee window 0" if corruption == "window" else "final clear missing"
    with pytest.raises(ProductFailure, match=message):
        validate_lcd(rows, records.append)
    assert sum(line.startswith("PASS LCD window=") for line in records) == (0 if corruption == "window" else 75)


@pytest.mark.parametrize("status", [1, 143])
def test_sigterm_requires_successful_sample_exit(status):
    def remote(*command, **_):
        text = str(status) if command == ("cat", "i2c-bh1750.status") else "lux: 123\n"
        return subprocess.CompletedProcess(command, 0, text, "")

    with pytest.raises(ProductFailure, match="sample did not exit successfully on SIGTERM"):
        terminate_sample(remote, "bh1750", 1234, lambda: None)


def test_sample_ignoring_sigterm_is_fail_and_only_own_pid_is_signalled(monkeypatch):
    ticks = iter((0, 9))
    monkeypatch.setattr(run_gpio_checks.time, "monotonic", lambda: next(ticks))
    remote = Mock(return_value=subprocess.CompletedProcess([], 1, "", ""))
    records = []
    result = run_with_verdict(
        lambda: terminate_sample(remote, "bh1750", 1234, lambda: None), lambda _: None, records.append
    )
    assert result == 1 and any("deadline waiting for bh1750 sample exit" in line for line in records)
    remote.assert_any_call("kill", "-TERM", "1234")
    assert not any("-KILL" in call.args for call in remote.call_args_list)


def test_hung_housekeeping_is_inconclusive(monkeypatch):
    monkeypatch.setattr(subprocess, "run", Mock(side_effect=subprocess.TimeoutExpired("cat", 30)))
    records = []
    result = run_with_verdict(
        lambda: runner_remote("cat", "i2c-bh1750.status", record=records.append), lambda _: None, records.append
    )
    assert result == 2 and not any(line.startswith("FAIL:") for line in records)


def test_ssh_loss_after_service_launch_is_inconclusive(tmp_path, monkeypatch):
    status_file = tmp_path / "vm-status.txt"
    status_file.write_text("running (pid 1, accel=tcg)\n")
    report = tmp_path / "report.txt"
    monkeypatch.setattr(
        run_i2c_sample_checks.sys,
        "argv",
        ["runner", "--vm-status-file", str(status_file), "--report", str(report), "--output", str(tmp_path / "logs")],
    )
    launched = []
    lost_ssh = []

    def run(argv, **_):
        if argv[0] == "tools/qnx-container.sh":
            return subprocess.CompletedProcess(argv, 0, "", "")
        assert argv[0] == str(run_gpio_checks.ROOT / "tools/qnx-run.sh")
        command = argv[argv.index("--") + 1 :]
        if len(launched) == 2:
            lost_ssh.append(command)
            return subprocess.CompletedProcess(argv, 255, "", "ssh connection lost")
        for binary, pid in (("twinbenchd", 111), ("i2c-twinbench", 222)):
            if command[:2] == ["sh", "-c"] and command[2].startswith(f"./{binary} "):
                launched.append(pid)
                return subprocess.CompletedProcess(argv, 0, f"{pid}\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def fake_log(path):
        path.touch()
        frames = Mock(path=path)
        rows = [{"line": "Listening on 127.0.0.1:18895"}, {"line": "BENCH_READY"}]

        def wait(predicate, *_, **__):
            assert predicate(rows)
            return rows

        frames.wait.side_effect = wait
        return frames

    sim = Mock(stdout=BytesIO(), stdin=BytesIO())
    sim.poll.return_value = 0
    sim.communicate.return_value = (b"", None)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "Popen", Mock(return_value=sim))
    monkeypatch.setattr(run_i2c_sample_checks, "I2cLog", fake_log)
    monkeypatch.setattr(run_i2c_sample_checks, "sample_provenance", lambda *args: None)
    assert run_i2c_sample_checks.main() == 2
    text = report.read_text()
    assert launched == [111, 222] and lost_ssh
    assert any(command[:2] == ["kill", "-0"] for command in lost_ssh)
    assert "INCONCLUSIVE: SSH connection to the QNX guest failed (exit 255)" in text
    assert text.endswith("INCONCLUSIVE: live checks completed\n")
    assert "FAIL:" not in text and "own PIDs remain" not in text
    assert "Cleanup: tracked guest PIDs remaining=" not in text


def test_sample_exit_flush_is_required():
    with pytest.raises(ProductFailure):
        validate_sensor(*[sensor_fixture("bh1750")[0], "bh1750", "", lambda _: None])


@pytest.mark.parametrize("kind", ["sht3x", "bh1750"])
def test_line_count_mismatch_above_reading_threshold_is_fail(kind):
    rows, text = sensor_fixture(kind, readings=4)
    text = "\n".join(text.splitlines()[:-1])
    assert len(text.splitlines()) == 7
    with pytest.raises(ProductFailure, match="sample lines 7 != completed reads 8"):
        validate_sensor(rows, kind, text, lambda _: None)


@pytest.mark.parametrize("message", ["Failed to write byte", "Failed to read lux"])
def test_expected_i2c_error_passes_but_unrelated_error_does_not(message):
    records = []
    expected_text = f"error with devctl: I/O error\n{message}\n"
    validate_expected_error(255, expected_text, message, records.append)
    assert records[-1].startswith("PASS:")
    for code, text in [(0, expected_text), (1, "open: No such file or directory"), (1, message)]:
        with pytest.raises(ProductFailure):
            validate_expected_error(code, text, message, lambda _: None)


def test_missing_model_records_nak_from_cli_reply():
    from twinbench_core.link import I2cResponse

    rows = [frame_row(29, I2cRequest(1, 0x23, 1, 0, b"\x10")), frame_row(29, I2cResponse(1, b""), "TX")]
    records = []
    validate_missing_model(rows, records.append)
    assert records == ["PASS: absent model host NAK seq=29 t_ns=29000 bus=1 address=0x23 status=1"]
    rows[1] = frame_row(29, I2cResponse(0, b""), "TX")
    with pytest.raises(ProductFailure, match="absent model did not NAK"):
        validate_missing_model(rows, lambda _: None)


def test_report_keeps_guest_paths_and_redacts_only_host_paths(tmp_path, monkeypatch):
    home = tmp_path / "host-home" / "person"
    root = home / "projects" / "twinbench"
    output = Path("/tmp/host-output")
    temporary = tmp_path / "host-temporary" / "machine" / "T"
    monkeypatch.setattr(run_i2c_sample_checks, "ROOT", root)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(run_i2c_sample_checks.tempfile, "gettempdir", lambda: str(temporary))
    command = transcript_command(
        "target.tests.ontarget.run_i2c_sample_checks",
        [
            "runner",
            "--report",
            str(root / "guide/evidence/report.txt"),
            "--output=" + str(output),
            "--vm-status-file",
            str(home / "vm-status.txt"),
        ],
        root=root,
    )
    guest_paths = (
        "/dev/gpio",
        "/dev/i2c1",
        "/dev/null",
        "/data/home/root/twinbench",
        "/tmp/guest.log",
        "/opt/qnx800/target/qnx/usr/lib",
        "/workspace/samples",
    )
    original = command + f"\n{root}/target/tests\n{home}/notes\n{temporary}/uv/log\n{output}/full.log\n"
    original += "\n".join(guest_paths)
    report_path = tmp_path / "report.txt"
    with report_path.open("w") as report:
        write_record(report, original, paths=(output, home / "vm-status.txt"))
    text = report_path.read_text()
    assert str(root) not in text and str(home) not in text and str(temporary) not in text
    assert str(output) not in text and "<local>" not in text and "<path>" not in text
    assert "--report guide/evidence/report.txt" in text and "--output=host-output" in text
    assert "--vm-status-file vm-status.txt" in text and "./target/tests" in text
    assert all(path in text for path in guest_paths)


def test_transcript_stays_below_150kb_with_complete_lcd_log(complete_lcd, tmp_path):
    frames = I2cLog(tmp_path / "lcd1602.log")
    full_log = "\n".join(row["line"] for row in complete_lcd) + "\n"
    frames.path.write_text(full_log)
    assert frames.path.stat().st_size > 150_000
    report_path = tmp_path / "report.txt"
    try:
        with report_path.open("w") as report:
            record = partial(write_record, report)
            for kind in ("sht3x", "bh1750"):
                rows, text = sensor_fixture(kind)
                validate_sensor(rows, kind, text, record)
            validate_lcd(frames.rows(), record)
            record_cli_summary(frames, record)
            record("Cleanup: /dev/gpio and /dev/i2c1 absent")
        text = report_path.read_text()
        assert report_path.stat().st_size < 150_000
        assert text.count("PASS LCD window=") == 75
        assert "7794 writes" in text and "Full CLI observations retained in --output: lcd1602.log" in text
        assert "I2C_XFER_REQ" not in text and "I2C_XFER_RESP" not in text
        assert frames.path.read_text() == full_log
    finally:
        frames.close()


def test_full_log_output_must_stay_outside_repository(monkeypatch):
    monkeypatch.setattr(run_i2c_sample_checks.sys, "argv", ["runner", "--output", str(run_gpio_checks.ROOT / "logs")])
    command = Mock()
    monkeypatch.setattr(subprocess, "run", command)
    with pytest.raises(SystemExit) as error:
        run_i2c_sample_checks.main()
    assert error.value.code == 2
    command.assert_not_called()


def test_sequence_gap_does_not_become_pass():
    rows, text = sensor_fixture("bh1750")
    rows.append(sim_row("ERROR SEQ_GAP verdict=INCONCLUSIVE"))
    with pytest.raises(InfrastructureError):
        validate_sensor(rows, "bh1750", text, lambda _: None)
