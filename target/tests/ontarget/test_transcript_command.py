"""Recorded runner commands must not disclose absolute personal paths."""

import shlex
from pathlib import Path

import pytest

from .run_gpio_checks import transcript_command


@pytest.mark.parametrize("runner", ["run_gpio_checks", "run_i2c_checks", "run_i2c_sample_checks"])
@pytest.mark.parametrize("absolute_script", [False, True])
@pytest.mark.parametrize("equals", [False, True])
def test_recorded_command_has_no_absolute_paths(tmp_path, runner, absolute_script, equals):
    root = tmp_path / "repo"
    script = Path("target/tests/ontarget") / f"{runner}.py"
    argv = [str(root / script) if absolute_script else str(script), "--port", "18772"]
    paths = {
        "--report": (str(root / "reports" / "run report.txt"), "reports/run report.txt"),
        "--output": (str(tmp_path / "personal-user" / "private evidence"), "private evidence"),
        "--vm-status-file": (str(tmp_path / "personal-user" / "vm-status.txt"), "vm-status.txt"),
    }
    expected = ["$", "uv", "run", "python", "-m", f"target.tests.ontarget.{runner}", "--port", "18772"]
    for option, (original, display) in paths.items():
        argv.extend([f"{option}={original}"] if equals else [option, original])
        expected.extend([f"{option}={display}"] if equals else [option, display])
    command = transcript_command(f"target.tests.ontarget.{runner}", argv, root)
    fields = shlex.split(command)
    assert fields == expected
    assert "personal-user" not in command
    assert all(not Path(field.split("=", 1)[-1]).is_absolute() for field in fields)


def test_relative_paths_stay_inside_repo_or_become_a_basename(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.chdir(root)
    command = transcript_command(
        "target.tests.ontarget.run_i2c_checks",
        ["run_i2c_checks.py", "--output", "reports/evidence", "--report", "../personal-user/report.txt"],
        root,
    )
    assert shlex.split(command)[-4:] == ["--output", "reports/evidence", "--report", "report.txt"]
