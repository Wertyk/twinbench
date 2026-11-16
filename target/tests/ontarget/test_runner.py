"""Host-only checks for live test verdicts and portable probe notifications."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from .link_probe import Probe
from .run_gpio_checks import (
    InfrastructureError,
    LiveLog,
    ProductFailure,
    deadline_failure,
    execute_remote,
    remote_status,
    require,
    run_with_verdict,
    tap_count,
    verdict_for,
    vm_accelerator,
    wait_for_condition,
)


class VerdictTests(unittest.TestCase):
    def test_cleanup_waits_for_asynchronous_device_removal(self):
        observations = iter([False, False, True])
        condition = mock.Mock(side_effect=lambda: next(observations))
        wait_for_condition(condition, "device removal", lambda: None)
        self.assertEqual(condition.call_count, 3)

    def test_unexpected_runner_errors_are_inconclusive_and_reported(self):
        errors = [
            ValueError("bad PID"),
            json.JSONDecodeError("invalid JSON", "x", 0),
            KeyError("field"),
            StopIteration(),
            AssertionError("runner invariant"),
        ]
        for error in errors:
            with self.subTest(error=type(error).__name__):
                lines = []

                def body(error=error):
                    raise error

                self.assertEqual(run_with_verdict(body, lambda _: None, lines.append), 2)
                self.assertIn("INCONCLUSIVE: runner error:", lines[0])
                self.assertEqual(lines[-1], "INCONCLUSIVE: live checks completed")

    def test_unexpected_cleanup_error_is_inconclusive_and_reported(self):
        lines = []

        def cleanup(_):
            raise KeyError("cleanup")

        self.assertEqual(run_with_verdict(lambda: None, cleanup, lines.append), 2)
        self.assertIn("INCONCLUSIVE: runner error:", lines[0])

    def test_require_failure_is_fail_and_reported(self):
        lines = []
        self.assertEqual(
            run_with_verdict(lambda: require(False, "LED did not change"), lambda _: None, lines.append), 1
        )
        self.assertEqual(lines[0], "FAIL: LED did not change")
        self.assertEqual(lines[-1], "FAIL: live checks completed")
        require(True, "valid observation")

    def test_require_still_fails_with_python_optimization(self):
        script = (
            "import sys; from target.tests.ontarget.run_gpio_checks import require, run_with_verdict; "
            "sys.exit(run_with_verdict(lambda: require(False, 'LED did not change'), lambda _: None, print))"
        )
        result = subprocess.run(
            [sys.executable, "-O", "-c", script],
            text=True,
            capture_output=True,
            cwd=Path(__file__).resolve().parents[3],
            timeout=5,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("FAIL: LED did not change", result.stdout)

    def test_infrastructure_command_timeout_is_inconclusive_without_guest_ping(self):
        with (
            mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired(["qnx-run"], 30)) as run,
            self.assertRaises(InfrastructureError),
        ):
            execute_remote(["qnx-run"], ["true"], lambda _: None, infrastructure=True)
        self.assertEqual(run.call_count, 1)

    def test_product_command_timeout_with_healthy_guest_is_fail(self):
        responses = [subprocess.TimeoutExpired(["qnx-run"], 30), subprocess.CompletedProcess([], 0, "", "")]
        with mock.patch("subprocess.run", side_effect=responses), self.assertRaises(ProductFailure):
            execute_remote(["qnx-run"], ["test_gpio_wire"], lambda _: None)

    def test_infrastructure_wait_deadlines_are_inconclusive(self):
        with tempfile.TemporaryDirectory() as directory:
            log = LiveLog(Path(directory) / "frames.jsonl")
            log.probe = SimpleNamespace(poll=lambda: None)
            try:
                for description in ("probe listening", "disconnection"):
                    with self.subTest(description=description), self.assertRaises(InfrastructureError):
                        log.wait(lambda _: False, description, seconds=0, infrastructure=True)
            finally:
                log.close()

    def test_accelerator_requires_a_running_vm_status(self):
        self.assertEqual(vm_accelerator("running (pid 7, accel=tcg)\n"), "tcg")
        self.assertEqual(vm_accelerator("running (pid 8, accel=hvf)"), "hvf")
        for status in ("stopped", "running (pid 7, accel=?)", ""):
            with self.subTest(status=status), self.assertRaises(InfrastructureError):
                vm_accelerator(status)

    def test_ssh_failure_is_inconclusive_even_for_optional_command(self):
        result = subprocess.CompletedProcess([], 255, "", "connection refused")
        with self.assertRaises(InfrastructureError):
            remote_status(result, check=False)

    def test_live_target_test_failure_is_fail(self):
        result = subprocess.CompletedProcess([], 1, "not ok 1 - LED", "")
        with self.assertRaises(ProductFailure):
            remote_status(result)

    def test_deployment_failure_is_inconclusive(self):
        result = subprocess.CompletedProcess([], 1, "", "copy failed")
        with self.assertRaises(InfrastructureError):
            remote_status(result, infrastructure=True)

    def test_deadline_with_healthy_infrastructure_is_fail(self):
        with self.assertRaises(ProductFailure):
            deadline_failure("LED transition", lambda: None)

    def test_deadline_with_unavailable_guest_is_inconclusive(self):
        def health():
            raise InfrastructureError("guest unavailable")

        with self.assertRaises(InfrastructureError):
            deadline_failure("LED transition", health)

    def test_tap_failure_or_incomplete_tap_is_fail(self):
        for output in ("not ok 1 - LED\n1..1\n", "ok 1 - LED\n1..2\n", ""):
            with self.subTest(output=output), self.assertRaises(ProductFailure):
                tap_count(output)
        self.assertEqual(tap_count("TAP version 13\nok 1 - LED\n1..1\n"), 1)

    def test_product_failure_survives_infrastructure_cleanup_error(self):
        self.assertEqual(verdict_for([]), "PASS")
        self.assertEqual(verdict_for([InfrastructureError()]), "INCONCLUSIVE")
        self.assertEqual(verdict_for([ProductFailure(), InfrastructureError()]), "FAIL")

    def test_selectors_waits_for_pipe_notification(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "frames.jsonl"
            log = LiveLog(path)
            read_fd, write_fd = os.pipe()
            ready = threading.Event()
            with os.fdopen(read_fd, "rb") as pipe:
                log.attach(SimpleNamespace(stdout=pipe, poll=lambda: None), io.BytesIO(), lambda: None)

                def emit():
                    if ready.wait(timeout=2):
                        path.write_text('{"event":"ready"}\n')
                        os.write(write_fd, b"notification\n")

                thread = threading.Thread(target=emit)
                thread.start()
                try:

                    def observed(rows):
                        ready.set()
                        return rows == [{"event": "ready"}]

                    self.assertEqual(log.wait(observed, "notification", seconds=2), [{"event": "ready"}])
                finally:
                    thread.join(timeout=2)
                    os.close(write_fd)
                    log.close()
                self.assertFalse(thread.is_alive())

    def test_dead_probe_is_inconclusive(self):
        with tempfile.TemporaryDirectory() as directory:
            log = LiveLog(Path(directory) / "frames.jsonl")
            log.probe = SimpleNamespace(poll=lambda: 1)
            try:
                with self.assertRaises(InfrastructureError):
                    log.wait(lambda _: False, "frame")
            finally:
                log.close()

    def test_protocol_violation_is_fail(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "frames.jsonl"
            log = LiveLog(path)
            log.probe = SimpleNamespace(poll=lambda: None)
            path.write_text('{"event":"protocol_error"}\n')
            try:
                with self.assertRaises(ProductFailure):
                    log.wait(lambda _: False, "frame")
            finally:
                log.close()

    def test_missing_link_observations_are_inconclusive(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "frames.jsonl"
            log = LiveLog(path)
            log.probe = SimpleNamespace(poll=lambda: None)
            path.write_text('{"event":"seq_gap"}\n')
            try:
                with self.assertRaises(InfrastructureError):
                    log.wait(lambda _: False, "frame")
            finally:
                log.close()

    def test_command_without_connection_has_clear_error(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
            path = Path(directory)
            probe = Probe(0, path / "frames.jsonl", path / "commands.jsonl")
            try:
                probe.command({"type": "GPIO_IN", "pin": 20, "level": 0})
                row = json.loads((path / "frames.jsonl").read_text())
                self.assertEqual(row["code"], "NO_CONNECTION")
                self.assertIn("Connect a target", row["detail"])
            finally:
                probe.selector.close()
                probe.commands.close()
                probe.output.close()


class InterruptionTests(unittest.TestCase):
    def test_keyboard_interrupt_still_runs_every_cleanup_action_and_verification(self):
        actions, records = [], []

        def body():
            raise KeyboardInterrupt

        def cleanup(attempt):
            attempt(lambda: actions.append("stop"))
            attempt(lambda: actions.append("verify"))

        self.assertEqual(run_with_verdict(body, cleanup, records.append), 2)
        self.assertEqual(actions, ["stop", "verify"])
        self.assertEqual(records[-1], "INCONCLUSIVE: live checks completed")
        self.assertTrue(any("INTERRUPTED" in line for line in records))

    def test_real_sigint_during_body_or_cleanup_has_no_traceback(self):
        script = """
import os, signal, sys
from target.tests.ontarget.run_gpio_checks import run_with_verdict

def body():
    if sys.argv[1] == 'body':
        os.kill(os.getpid(), signal.SIGINT)

def cleanup(attempt):
    attempt(lambda: print('CLEANUP_STOPPED', flush=True))
    os.kill(os.getpid(), signal.SIGINT)
    attempt(lambda: print('GUEST_VERIFIED', flush=True))

sys.exit(run_with_verdict(body, cleanup, print))
"""
        for phase in ("body", "cleanup"):
            with self.subTest(phase=phase):
                result = subprocess.run(
                    [sys.executable, "-c", script, phase], capture_output=True, text=True, timeout=5
                )
                self.assertEqual(result.returncode, 2)
                self.assertIn("CLEANUP_STOPPED", result.stdout)
                self.assertIn("GUEST_VERIFIED", result.stdout)
                self.assertIn("INCONCLUSIVE: live checks completed", result.stdout)
                self.assertNotIn("Traceback", result.stderr)

    def test_prior_product_failure_survives_sigint_during_cleanup(self):
        import signal

        previous = signal.getsignal(signal.SIGINT)

        def cleanup(_):
            os.kill(os.getpid(), signal.SIGINT)

        self.assertEqual(run_with_verdict(lambda: require(False, "proven failure"), cleanup, lambda _: None), 1)
        self.assertIs(signal.getsignal(signal.SIGINT), previous)


if __name__ == "__main__":
    unittest.main()
