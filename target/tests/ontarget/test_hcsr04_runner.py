"""HC-SR04 evidence controls without a guest or QNX SDK."""

import json
import subprocess
import sys
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from . import run_hcsr04_checks as runner
from .live_samples import sim_row
from .run_gpio_checks import InfrastructureError, ProductFailure, run_with_verdict


def live_sequence() -> list[dict[str, Any]]:
    # One complete 1000 mm measurement from the 5 ms TCG turnaround series.
    return [
        sim_row("t_ns=360114198444000 RX GPIO_OUT seq=263 GpioOut(pin=13, select=1, level=0, pull=0)"),
        sim_row("t_ns=360114205528000 RX NOTICE seq=264 Notice(kind=1, pin=25, level=1, related_seq=0)"),
        sim_row("t_ns=360114211363008 RX NOTICE seq=265 Notice(kind=1, pin=25, level=0, related_seq=0)"),
    ]


def test_echo_width_uses_only_notice_target_time():
    rows = live_sequence()
    for index, row in enumerate(rows):
        row["host_ns"] = 900_000_000_000 + index * 90_000_000
    pair = runner.echo_pairs(rows)[0]
    assert pair["echo_us"] == 5835.008
    assert pair["trigger_ns"] == 360114198444000
    changed = deepcopy(rows)
    changed[-1]["t_ns"] += 1_000_000
    assert runner.echo_pairs(changed)[0]["echo_us"] == 6835.008


def test_rise_median_limit_allows_an_individually_late_front():
    pair = runner.echo_pairs(live_sequence())[0]
    good = [pair] * 30
    runner.validate_series(1000, [1000.0] * 30, good, lambda _: None)
    late = [{**p, "rise_ns": p["rise_ns"] + 500_000, "fall_ns": p["fall_ns"] + 500_000} for p in good]
    runner.validate_series(1000, [1000.0] * 30, late, lambda _: None)
    late[-1] = {**pair, "rise_ns": pair["rise_ns"] + 100_000_000, "fall_ns": pair["fall_ns"] + 100_000_000}
    runner.validate_series(1000, [1000.0] * 30, late, lambda _: None)
    overdue = [{**p, "rise_ns": p["rise_ns"] + 5_000_000, "fall_ns": p["fall_ns"] + 5_000_000} for p in good]
    with pytest.raises(ProductFailure, match="coarse rising-edge"):
        runner.validate_series(1000, [1000.0] * 30, overdue, lambda _: None)


@pytest.mark.parametrize("mutation", ["missing", "distance", "width", "early"])
def test_incomplete_or_wrong_series_cannot_pass(mutation):
    pairs = [runner.echo_pairs(live_sequence())[0]] * 30
    samples = [1000.0] * 30
    if mutation == "missing":
        samples.pop()
    elif mutation == "distance":
        samples[:] = [2500.0] * 30
    elif mutation == "width":
        pairs[-3:] = [{**pairs[-1], "echo_us": 15000}] * 3
    else:
        pairs[-1] = {**pairs[-1], "rise_ns": pairs[-1]["trigger_ns"]}
    with pytest.raises(ProductFailure):
        runner.validate_series(1000, samples, pairs, lambda _: None)


def test_sample_outlier_is_published_with_central_interval():
    pair = runner.echo_pairs(live_sequence())[0]
    samples = [1000.0] * 29 + [100.0]
    records = []
    runner.validate_series(1000, samples, [pair] * 30, records.append)
    assert "sample_outliers=1" in records[-1]
    assert "100.00 / 1000.00" in runner.timing_table([(1000, samples, [pair] * 30)])


def test_short_echo_is_distinct_and_collapsed_width_is_rejected():
    pair = runner.echo_pairs(live_sequence())[0]
    short = {**pair, "fall_ns": pair["rise_ns"] + 117000, "echo_us": 117.0}
    runner.validate_series(20, [20.0] * 30, [short] * 30, lambda _: None)
    table = runner.timing_table([(20, [20.0] * 30, [short] * 30)])
    assert "| 20 (sample resolution limit) | 30 | 116.618 |" in table
    assert "117.00 / 117.00 / 117.00 / 117.00 / 117.00" in table
    with pytest.raises(ProductFailure, match="early falling"):
        runner.validate_series(20, [20.0] * 30, [{**short, "echo_us": 0}] * 30, lambda _: None)
    assert runner.summary([1, 2, 3, 4, 5]) == [1, 1, 3, 5, 5]


def test_20mm_sample_resolution_is_recorded_without_an_accuracy_assertion():
    pair = runner.echo_pairs(live_sequence())[0]
    pair = {**pair, "fall_ns": pair["rise_ns"] + 117000, "echo_us": 117.0}
    records = []
    runner.validate_series(20, [4000.0] * 30, [pair] * 30, records.append)
    runner.validate_pulse_reception(20, [4000.0] * 30, [pair] * 30, records.append)
    assert any("RESOLUTION_LIMIT distance_mm=20" in line for line in records)
    assert not any("PASS PRODUCT PULSE_RECEPTION_BIAS" in line for line in records)


@pytest.mark.parametrize("delay_us", [100, 1000])
def test_late_fall_fails_median(delay_us):
    pair = runner.echo_pairs(live_sequence())[0]
    late = {**pair, "fall_ns": pair["fall_ns"] + delay_us * 1000, "echo_us": pair["echo_us"] + delay_us}
    with pytest.raises(ProductFailure, match="systematic falling"):
        runner.validate_series(1000, [1000.0] * 30, [late] * 30, lambda _: None)


def test_actual_substitute_guest_command_unavailable_is_inconclusive(tmp_path):
    access = tmp_path / "access"
    access.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(255)\n")
    access.chmod(0o700)
    records = []
    run = runner.Hcsr04Checks(tmp_path, records.append, access=access)
    code = run_with_verdict(lambda: run.remote("true"), run.cleanup, records.append)
    assert code == 2
    assert any("SSH connection" in line for line in records)
    assert not run.pids


def test_source_hash_mutation_is_not_silently_accepted(tmp_path, monkeypatch):
    source = tmp_path / "c/src/Ultrasonic.c"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"changed sample")
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    monkeypatch.setattr(runner, "SAMPLES", tmp_path)
    monkeypatch.setattr(runner, "SAMPLE", tmp_path / "c")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=b"pinned source"))
    with pytest.raises(InfrastructureError, match="sha256"):
        runner.verify_source(lambda _: None)


def test_fault_scenario_must_fail_and_removed_fault_must_pass(tmp_path, monkeypatch):
    from . import run_scenario_checks
    from .run_scenario_checks import Result

    def process(*args, **kwargs):
        return SimpleNamespace(
            returncode=1, stdout="PROGRAM_OUTPUT Distance: 100.00 cm\nPROGRAM_OUTPUT Distance: 250.00 cm\n", stderr=""
        )

    monkeypatch.setattr(subprocess, "run", process)
    monkeypatch.setattr(
        run_scenario_checks,
        "junit_results",
        lambda _: [
            Result("good", "PASS", ""),
            Result("fault", "FAIL", "Far echo matches 2500 mm"),
            Result("control", "PASS", ""),
        ],
    )
    runner.check_scenarios(tmp_path, lambda _: None)
    control = (tmp_path / "hcsr04-without-fault.toml").read_text()
    assert 'kind = "target_fault"' not in control
    monkeypatch.setattr(
        run_scenario_checks,
        "junit_results",
        lambda _: [Result("good", "PASS", ""), Result("fault", "PASS", ""), Result("control", "PASS", "")],
    )
    with pytest.raises(ProductFailure):
        runner.check_scenarios(tmp_path, lambda _: None)


def test_recorded_late_pulse_sequence_fails_named_reception_check():
    fixture = json.loads((Path(__file__).parent / "fixtures/hcsr04-pulse-delay.json").read_text())
    pairs = runner.echo_pairs([sim_row(line) for line in fixture["frames"]])
    assert len(pairs) == len(fixture["sample_mm"]) == 30
    assert runner.summary([pair["echo_us"] for pair in pairs])[2] == 5834.496
    records = []
    with pytest.raises(ProductFailure, match="PULSE_RECEPTION_BIAS systematic"):
        runner.validate_pulse_reception(fixture["distance_mm"], fixture["sample_mm"], pairs, records.append)
    assert records[0].startswith("PRODUCT PULSE_RECEPTION_BIAS distance_mm=1000 ")
    # The same target sequence with timely pulse receipt passes this check.
    received = [pair["echo_us"] * 0.1715 for pair in pairs]
    runner.validate_pulse_reception(1000, received, pairs, records.append)
    assert records[-1] == "PASS PRODUCT PULSE_RECEPTION_BIAS distance_mm=1000"


def test_recorded_200us_turnaround_fails_reception_bias_independently_of_width():
    fixture = json.loads((Path(__file__).parent / "fixtures/hcsr04-turnaround-control.json").read_text())
    pairs = runner.echo_pairs([sim_row(line) for line in fixture["frames"]])
    assert len(pairs) == len(fixture["sample_mm"]) == 30
    assert 0 <= runner.summary([pair["echo_us"] - runner.expected_echo_us(1000) for pair in pairs])[2] < 25
    with pytest.raises(ProductFailure, match="PULSE_RECEPTION_BIAS systematic"):
        runner.validate_pulse_reception(1000, fixture["sample_mm"], pairs, lambda _: None)


def test_recorded_active_before_rise_sequence_fails_reception_bias():
    fixture = json.loads((Path(__file__).parent / "fixtures/hcsr04-active-before-rise.json").read_text())
    pairs = runner.echo_pairs([sim_row(line) for line in fixture["frames"]])
    assert len(pairs) == len(fixture["sample_mm"]) == 30
    with pytest.raises(ProductFailure, match="PULSE_RECEPTION_BIAS systematic"):
        runner.validate_pulse_reception(1000, fixture["sample_mm"], pairs, lambda _: None)


def test_recorded_native_regressions_fail_independently_of_distance_tolerances():
    fixture = json.loads((Path(__file__).parent / "fixtures/hcsr04-native-regressions.json").read_text())
    with pytest.raises(ProductFailure, match="REPLY_BEFORE_WAKE"):
        runner.validate_reply_order(fixture["reply_log"], lambda _: None)
    with pytest.raises(ProductFailure, match="WAIT_POLICY"):
        runner.validate_wait_policy(fixture["wait_exit"], fixture["wait_stdout"], lambda _: None)


def test_default_sample_launch_command_remains_unwrapped(tmp_path, monkeypatch):
    from .live_samples import sample_launch_command

    calls = []

    def launch(remote, kind, binary, pids, record, **kwargs):
        calls.append(sample_launch_command(kind, binary, **kwargs))
        return 123, 456

    monkeypatch.setattr(runner, "start_sample", launch)
    run = runner.Hcsr04Checks(tmp_path, lambda _: None)
    assert run.start_program() == (123, 456)
    assert "./Ultrasonic >hcsr04-sample.log" in calls[0]
    assert "on -C" not in calls[0]


def test_diagnostic_infrastructure_failure_survives_missing_measurements(tmp_path, monkeypatch, capsys):
    from . import run_hcsr04_candidates as diagnostic

    def unavailable(self):
        raise InfrastructureError("SSH connection unavailable")

    monkeypatch.setattr(diagnostic.DiagnosticChecks, "checks", unavailable)
    monkeypatch.setattr(sys, "argv", ["diagnostic", "--report-dir", str(tmp_path)])
    assert diagnostic.main() == 2
    assert json.loads(capsys.readouterr().out)["code"] == 2
    assert "INCONCLUSIVE" in (tmp_path / "report.txt").read_text()
    assert json.loads((tmp_path / "analysis.json").read_text())["distances"] == {}


def test_native_reply_order_control_rejects_early_notifications():
    records = []
    runner.validate_reply_order("TB_TEST_REPLY_ORDER_OK\n", records.append)
    assert records[-1].startswith("PASS REPLY_BEFORE_WAKE")
    for log in (
        "TB_TEST_WAKE_BEFORE_REPLY op=timing\nTB_TEST_REPLY_ORDER_OK\n",
        "TB_TEST_WAKE_BEFORE_REPLY op=TX\nTB_TEST_REPLY_ORDER_OK\n",
        "TB_TEST_WAKE_BEFORE_REPLY op=timing\n",
    ):
        with pytest.raises(ProductFailure):
            runner.validate_reply_order(log, records.append)


@pytest.mark.parametrize(
    ("code", "output", "expected"),
    [
        (2, "INCONCLUSIVE: scheduler unavailable\nsetup details\n", 2),
        (127, "native executable missing\n", 2),
        (1, "1..5\nnot ok 1 - rise spins\n", 1),
        (0, "1..5\nnot ok 1 - rise spins\n", 1),
        (0, "1..5\nok 1 - rise blocks\n", 2),
    ],
)
def test_native_control_exit_classification_precedes_tap_checks(code, output, expected):
    records = []
    actual = run_with_verdict(
        lambda: runner.validate_wait_policy(code, output, records.append), lambda _: None, records.append
    )
    assert actual == expected
    assert records[0].startswith("INCONCLUSIVE:" if expected == 2 else "FAIL:")
    if code == 2:
        assert records[0].splitlines()[0] == "INCONCLUSIVE: scheduler unavailable"
        assert "WAIT_POLICY" in records[0]


def test_unexercised_reply_control_is_inconclusive():
    records = []
    assert (
        run_with_verdict(lambda: runner.validate_reply_order("", records.append), lambda _: None, records.append) == 2
    )
    assert records[0].startswith("INCONCLUSIVE: REPLY_BEFORE_WAKE")


@pytest.mark.parametrize("code", [0, 1, 2])
@pytest.mark.parametrize("inconclusive_index", [0, 1, 2])
def test_nested_inconclusive_precedes_expected_pass_or_fail(tmp_path, monkeypatch, code, inconclusive_index):
    from . import run_scenario_checks
    from .run_scenario_checks import Result

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=code, stdout="", stderr=""))
    cases = [
        Result("good", "PASS", ""),
        Result("fault", "FAIL", "Far echo matches 2500 mm"),
        Result("control", "PASS", ""),
    ]
    cases[inconclusive_index] = Result("broken stand", "INCONCLUSIVE", "guest transport stopped\nextra detail")
    monkeypatch.setattr(run_scenario_checks, "junit_results", lambda _: cases)
    records = []
    assert (
        run_with_verdict(lambda: runner.check_scenarios(tmp_path, records.append), lambda _: None, records.append) == 2
    )
    reason = next(line for line in records if line.startswith("INCONCLUSIVE:"))
    assert reason.splitlines()[0] == "INCONCLUSIVE: guest transport stopped"
    assert "broken stand" in reason
    assert not any(line.startswith("FAIL:") for line in records)


def test_nested_infrastructure_exit_with_unusable_junit_remains_inconclusive(tmp_path, monkeypatch):
    from . import run_scenario_checks

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=2, stdout="", stderr="INCONCLUSIVE: CLI interrupted\n"),
    )

    def broken_junit(_):
        raise ProductFailure("JUnit testcase count mismatch")

    monkeypatch.setattr(run_scenario_checks, "junit_results", broken_junit)
    records = []
    assert (
        run_with_verdict(lambda: runner.check_scenarios(tmp_path, records.append), lambda _: None, records.append) == 2
    )
    reason = next(line for line in records if line.startswith("INCONCLUSIVE:"))
    assert reason.splitlines()[0] == "INCONCLUSIVE: CLI interrupted"


def test_unexpected_scenario_pass_remains_product_failure(tmp_path, monkeypatch):
    from . import run_scenario_checks
    from .run_scenario_checks import Result

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr=""))
    monkeypatch.setattr(
        run_scenario_checks,
        "junit_results",
        lambda _: [Result(name, "PASS", "") for name in ("good", "fault", "control")],
    )
    records = []
    assert (
        run_with_verdict(lambda: runner.check_scenarios(tmp_path, records.append), lambda _: None, records.append) == 1
    )
    assert any(line.startswith("FAIL: qemu scenarios must") for line in records)


def test_nested_command_timeout_is_inconclusive(tmp_path, monkeypatch):
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("scenario CLI", 120)

    monkeypatch.setattr(subprocess, "run", timeout)
    records = []
    assert (
        run_with_verdict(lambda: runner.check_scenarios(tmp_path, records.append), lambda _: None, records.append) == 2
    )


def test_notice_provenance_violation_remains_product_failure():
    rows = live_sequence()
    rows[1]["fields"]["related_seq"] = 42
    assert run_with_verdict(lambda: runner.echo_pairs(rows), lambda _: None, lambda _: None) == 1


def test_incomplete_diagnostic_observations_cannot_pass(tmp_path, monkeypatch, capsys):
    from . import run_hcsr04_candidates as diagnostic

    monkeypatch.setattr(diagnostic.DiagnosticChecks, "checks", lambda _: None)
    monkeypatch.setattr(sys, "argv", ["diagnostic", "--report-dir", str(tmp_path)])
    assert diagnostic.main() == 2
    assert json.loads(capsys.readouterr().out)["code"] == 2
    assert (tmp_path / "report.txt").read_text().splitlines()[-1] == "INCONCLUSIVE: diagnostic series completed"


def test_diagnostic_analysis_error_does_not_hide_a_product_failure(tmp_path, monkeypatch, capsys):
    from . import run_hcsr04_candidates as diagnostic

    def product_failure(_):
        raise ProductFailure("sample invariant violated")

    def analysis_error(*args, **kwargs):
        raise OSError("analysis file unavailable")

    monkeypatch.setattr(diagnostic.DiagnosticChecks, "checks", product_failure)
    monkeypatch.setattr(diagnostic, "analyse", analysis_error)
    monkeypatch.setattr(sys, "argv", ["diagnostic", "--report-dir", str(tmp_path)])
    assert diagnostic.main() == 1
    assert json.loads(capsys.readouterr().out)["code"] == 1
    text = (tmp_path / "report.txt").read_text()
    assert "FAIL: sample invariant violated" in text
    assert text.splitlines()[-1] == "FAIL: diagnostic series completed"


def test_diagnostic_setup_error_uses_inconclusive_exit_code(tmp_path):
    report = tmp_path / "not-a-directory"
    report.write_text("occupied")
    result = subprocess.run(
        [sys.executable, "-m", "target.tests.ontarget.run_hcsr04_candidates", "--report-dir", str(report)],
        cwd=runner.ROOT,
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 2
    assert result.stderr.startswith("INCONCLUSIVE: runner error: FileExistsError")


def test_service_exec_failure_is_not_an_expected_negative_exit(tmp_path):
    access = tmp_path / "access"
    access.write_text(f"#!{sys.executable}\nprint('guest executable missing')\nraise SystemExit(127)\n")
    access.chmod(0o700)
    records = []
    run = runner.Hcsr04Checks(tmp_path, records.append, access=access)
    assert run_with_verdict(lambda: run.remote("cat", "pid-file", check=False), run.cleanup, records.append) == 2
    assert any(line.startswith("INCONCLUSIVE: guest executable missing") for line in records)


def test_service_command_timeout_is_inconclusive(tmp_path, monkeypatch):
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("guest command", 30)

    monkeypatch.setattr(subprocess, "run", timeout)
    records = []
    run = runner.Hcsr04Checks(tmp_path, records.append)
    assert run_with_verdict(lambda: run.remote("true"), run.cleanup, records.append) == 2
    assert any(line.startswith("INCONCLUSIVE: infrastructure command timed out") for line in records)


@pytest.mark.parametrize("failed_phase", ["clean", "all"])
def test_stock_build_failure_is_inconclusive(tmp_path, monkeypatch, failed_phase):
    def build(command, **kwargs):
        return SimpleNamespace(
            returncode=2 if command[-1] == failed_phase else 0, stdout="", stderr="build unavailable"
        )

    monkeypatch.setattr(subprocess, "run", build)
    monkeypatch.setattr(runner, "verify_source", lambda _: None)
    records = []
    run = runner.Hcsr04Checks(tmp_path, records.append)
    monkeypatch.setattr(run, "remote", lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr=""))
    assert run_with_verdict(run.checks, run.cleanup, records.append) == 2
    assert any(line.startswith("INCONCLUSIVE: stock") for line in records)


def test_pinned_source_command_has_an_infrastructure_deadline(monkeypatch):
    def timeout(*args, **kwargs):
        assert kwargs["timeout"] == 10
        raise subprocess.TimeoutExpired("git show", 10)

    monkeypatch.setattr(subprocess, "run", timeout)
    assert run_with_verdict(lambda: runner.verify_source(lambda _: None), lambda _: None, lambda _: None) == 2


@pytest.mark.parametrize("failed_command", ["tools/qnx-vm.sh", "qemu-system-aarch64"])
def test_metadata_command_failure_is_inconclusive(tmp_path, monkeypatch, failed_command):
    def process(command, **kwargs):
        assert kwargs["timeout"] == 10 and kwargs["check"]
        if command[0] == failed_command:
            raise subprocess.TimeoutExpired(command[0], 10)
        return SimpleNamespace(stdout="running (pid 123, accel=tcg)\n")

    monkeypatch.setattr(subprocess, "run", process)
    monkeypatch.setattr(sys, "argv", ["runner", "--report-dir", str(tmp_path)])
    assert runner.main() == 2
    assert "INCONCLUSIVE" in (tmp_path / "report.txt").read_text()


@pytest.mark.parametrize(
    ("mutation", "expected"),
    [("none", 0), ("scatter", 2), ("median", 1), ("bias", 1), ("both", 1), ("stand", 2)],
)
def test_product_and_measurement_conditions_verdicts(mutation, expected):
    pair = runner.echo_pairs(live_sequence())[0]
    samples = [1000.0] * 30
    if mutation in ("scatter", "both"):
        samples[:3] = [500.0] * 3
        samples[-3:] = [1500.0] * 3
    if mutation in ("median", "both"):
        samples = [value + 100.0 for value in samples]
    if mutation == "bias":
        # Inside the Distance median limit, outside the strict negative bias limit.
        samples = [980.0] * 30
    records = []

    def checks():
        if mutation == "stand":
            raise InfrastructureError("SSH connection unavailable")
        runner.validate_measurements([(1000, samples, [pair] * 30)], records.append)

    assert run_with_verdict(checks, lambda _: None, records.append) == expected
    if mutation == "scatter":
        reason = next(line for line in records if line.startswith("INCONCLUSIVE:"))
        assert reason.startswith("INCONCLUSIVE: MEASUREMENT_CONDITIONS: sample pulse reception scatter")
        assert "host load; repeat on an idle host" in reason
    if mutation == "both":
        reason = next(line for line in records if line.startswith("FAIL:"))
        assert reason.startswith("FAIL: PRODUCT")
        assert "MEASUREMENT_CONDITIONS" in reason


def test_scatter_at_one_distance_cannot_hide_product_failure_at_another():
    pair = runner.echo_pairs(live_sequence())[0]
    scattered = [500.0] * 3 + [1000.0] * 24 + [1500.0] * 3
    far = {**pair, "echo_us": runner.expected_echo_us(2500) + 2}
    records = []
    series = [(1000, scattered, [pair] * 30), (2500, [2600.0] * 30, [far] * 30)]
    assert (
        run_with_verdict(lambda: runner.validate_measurements(series, records.append), lambda _: None, records.append)
        == 1
    )
    assert any(line.startswith("FAIL: PRODUCT sample median") for line in records)


def test_pending_measurement_conditions_do_not_skip_product_scenarios(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["runner", "--report-dir", str(tmp_path)])
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(stdout="running (pid 123, accel=tcg)\n"),
    )
    monkeypatch.setattr(runner.Hcsr04Checks, "wait_policy_control", lambda _: None)
    monkeypatch.setattr(runner.Hcsr04Checks, "cleanup", lambda *a: None)

    def collect(self):
        if not self.control_only:
            raise runner.MeasurementConditionsError("MEASUREMENT_CONDITIONS: scattered reception")

    def scenario(*args):
        raise ProductFailure("product scenario violated")

    monkeypatch.setattr(runner.Hcsr04Checks, "checks", collect)
    monkeypatch.setattr(runner, "check_scenarios", scenario)
    assert runner.main() == 1
    assert "FAIL: product scenario violated" in (tmp_path / "report.txt").read_text()


def test_frozen_limits_reserve_half_the_limit_for_all_recorded_series():
    data = json.loads((Path(__file__).parent / "fixtures/hcsr04-final-calibration.json").read_text())
    assert len(data["series"]) == 12
    assert len(data["verification_series"]) == 7
    for distance, (median, central) in runner.SAMPLE_LIMITS_MM.items():
        rows = [series["metrics"][str(distance)] for series in data["series"] + data["verification_series"]]
        maxima = [max(abs(row["median_error"]) for row in rows), max(row["central_error"] for row in rows)]
        observation = data["reviewer_observation"]
        if distance == observation["distance_mm"]:
            maxima[1] = max(maxima[1], observation["central_error_mm"])
        for limit, worst in zip((median, central), maxima, strict=True):
            assert limit - worst >= limit / 2 - 1e-9
            assert limit == pytest.approx(runner.math.ceil(round(2 * worst * 10, 8)) / 10)
        low, high = runner.PULSE_MEDIAN_BOUNDS_MM[distance]
        observed_low = min(row["bias"] for row in rows)
        observed_high = max(row["bias"] for row in rows)
        assert high - observed_high >= high / 2
        assert observed_low - low >= abs(low) / 2
        assert low < 0 < high


@pytest.mark.parametrize("index", range(3))
def test_recorded_wake_before_reply_and_best_correction2_repeats_remain_fail(index):
    fixtures = json.loads((Path(__file__).parent / "fixtures/hcsr04-reception-regressions.json").read_text())
    fixture = fixtures[index]
    samples, pairs = fixture["sample_mm"], fixture["pairs"]
    records = []
    assert (
        run_with_verdict(
            lambda: runner.validate_pulse_reception(1000, samples, pairs, records.append),
            lambda _: None,
            records.append,
        )
        == 1
    )
    assert any(line.startswith("FAIL: PRODUCT PULSE_RECEPTION_BIAS") for line in records)


@pytest.mark.parametrize("loaded", [False, True])
def test_host_context_is_one_advisory_line_at_each_boundary(monkeypatch, loaded):
    monkeypatch.setattr(runner.os, "getloadavg", lambda: (99.0, 98.0, 97.0) if loaded else (0.0, 0.0, 0.0))
    monkeypatch.setattr(runner.os, "cpu_count", lambda: 8)
    records = []
    runner.record_host_context("start", records.append)
    assert run_with_verdict(lambda: None, lambda _: None, records.append) == 0
    runner.record_host_context("end", records.append)
    context = [line for line in records if line.startswith("HOST_CONTEXT ")]
    assert len(context) == 2
    assert "phase=start" in context[0] and "phase=end" in context[1]
    assert all("cpu_count=8" in line and "\n" not in line for line in context)
    assert f"loadavg_1_5_15={'99.00/98.00/97.00' if loaded else '0.00/0.00/0.00'}" in context[0]
