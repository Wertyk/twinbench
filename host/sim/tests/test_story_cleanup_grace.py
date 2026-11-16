"""Execute QEMU cleanup with a controlled clock and process commands."""

import asyncio
import subprocess

import pytest

from twinbench.run_targets import QemuTarget
from twinbench_core.scenario import Program


@pytest.mark.parametrize("responsive", [True, False])
def test_cleanup_preserves_full_i2c_deadline_before_kill(tmp_path, monkeypatch, responsive):
    target = QemuTarget(Program(None, "program", (), True), tmp_path / "access", lambda _: None)
    target.prefix = "tb-run-clock"
    target.launches = ["program"]
    target.pids = [424242424]
    (tmp_path / "tb-run-clock-program.pid").write_text("424242424")
    (tmp_path / "clock").write_text("99")
    (tmp_path / "exit-at").write_text("299" if responsive else "999999")
    commands = """
date() {
  tick=$(cat clock)
  echo $((tick / 100))
  if ! test -e dated; then echo 100 >clock; touch dated; fi
}
sleep() { tick=$(cat clock); echo $((tick + 100)) >clock; }
kill() {
  case "$1" in
    -0) test ! -e killed && test "$(cat clock)" -lt "$(cat exit-at)";;
    -TERM) touch terminated;;
    -KILL) touch killed;;
    *) exit 91;;
  esac
}
"""

    async def operation(name, body, *, timeout):
        assert name == "cleanup" and timeout > 0
        result = subprocess.run(["sh", "-c", commands + body], cwd=tmp_path, capture_output=True, text=True, timeout=5)
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    monkeypatch.setattr(target, "_operation", operation)
    asyncio.run(target.close())
    assert (tmp_path / "terminated").is_file()
    assert (tmp_path / "killed").exists() is not responsive
    assert not target.pids
