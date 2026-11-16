"""Serialized real guest access and controlled infrastructure failures for evidence."""

import fcntl
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from .run_gpio_checks import ROOT


def metadata(argv):
    puts = []
    while argv[:1] == ["--put"]:
        puts.append(Path(argv[1]))
        argv = argv[2:]
    if not puts or argv[:2] != ["--", "sh"] or argv[2] != puts[-1].name:
        raise ValueError("expected a file-based guest operation")
    return json.loads(puts[-1].read_text().splitlines()[1].removeprefix("# TwinBench "))


def execute(config: Path, argv=None):
    argv = sys.argv[1:] if argv is None else argv
    with config.with_suffix(".lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("GUEST_ACCESS_OVERLAP: concurrent guest access rejected", flush=True)
            return 255
        state = json.loads(config.read_text())

        def save():
            temporary = config.with_suffix(".next")
            temporary.write_text(json.dumps(state))
            temporary.replace(config)

        try:
            meta = metadata(argv)
            prefix, operation, label = meta["prefix"], meta["operation"], meta["label"]
            if prefix not in state["runs"]:
                index = len(state["runs"])
                state["runs"][prefix] = dict(
                    mode=state["modes"][index], labels=[], pids={}, killed=False, program_ready=False, interrupted=False
                )
            run = state["runs"][prefix]
            if operation == "launch" and label not in run["labels"]:
                run["labels"].append(label)
            operation_record = dict(prefix=prefix, operation=operation, label=label, mode=run["mode"], returncode=None)
            state["operations"].append(operation_record)
            save()
            env = os.environ.copy()
            if run["mode"] == "unavailable":
                env["QNX_VM_SSH_PORT"] = str(state["bad_port"])
            access = str(ROOT / "tools/qnx-run.sh")
            if run["mode"] == "daemon-death" and operation == "health" and run["program_ready"] and not run["killed"]:
                pid = run["pids"]["twinbenchd"]["child"]
                killed = subprocess.run(
                    [access, "--", "kill", "-TERM", str(pid)], env=env, text=True, capture_output=True, timeout=30
                )
                if killed.returncode != 0:
                    print("GUEST_PROXY_KILL_FAILED", flush=True)
                    return 255
                run["killed"] = True
                save()
            if run["mode"] == "interrupt" and operation == "launch" and label == "program":
                process = subprocess.Popen(
                    [access, *argv], env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE
                )
                marker = config.parent / "launch-inflight"
                try:
                    if process.poll() is None:
                        run["interrupted"] = True
                        state["inflight_access_pid"] = process.pid
                        save()
                        marker.write_text(prefix)
                    stdout, stderr = process.communicate(timeout=90)
                    result = subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)
                finally:
                    marker.unlink(missing_ok=True)
                    if process.poll() is None:
                        process.kill()
                        process.communicate(timeout=5)
            else:
                result = subprocess.run([access, *argv], env=env, text=True, capture_output=True, timeout=90)
            operation_record["returncode"] = result.returncode
            if operation == "launch" and result.returncode == 0:
                match = re.search(
                    rf"^LAUNCHED {re.escape(label)} child=(\d+) supervisor=(\d+)$", result.stdout, re.MULTILINE
                )
                if match:
                    run["pids"][label] = dict(child=int(match[1]), supervisor=int(match[2]))
                run["program_ready"] |= label == "program"
            save()
            print(result.stdout, end="", flush=True)
            return result.returncode
        except (OSError, ValueError, KeyError, IndexError, subprocess.TimeoutExpired) as error:
            print(f"GUEST_PROXY_ERROR: {type(error).__name__}", flush=True)
            return 255


if __name__ == "__main__":
    sys.exit(execute(Path(sys.argv[1]), sys.argv[2:]))
