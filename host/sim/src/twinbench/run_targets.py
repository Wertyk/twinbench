"""Bounded target processes and file-based guest operations, without scenario logic."""

import asyncio
import json
import os
import re
import shlex
import shutil
import signal
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from twinbench_core.scenario import Program, ProgramOutputLine

ROOT = Path(__file__).resolve().parents[4]
TWIN_BINARY = Path("target/build/host/hostsim/twinbench-hostsim")
QNX_BUILD = Path("target/build/qnx-aarch64le/qnx")
SERVICE_TIMEOUT = 10.0
CLEANUP_TIMEOUT = 15.0
COMMAND_TIMEOUT = 3.0
HEALTH_INTERVAL = 1.0

PID_IDENTITY = """same_binary() {
  identity=$(pidin -p "$1" -F "%a %256n" 2>/dev/null) || return 1
  while read -r found path extra; do
    if test "$found" = "$1" && test "${path##*/}" = "$2"; then return 0; fi
  done <<EOF
$identity
EOF
  return 1
}
"""


class TargetError(ValueError):
    """An expected infrastructure failure, retained as Timeline.issue."""


async def stop_local(process: asyncio.subprocess.Process) -> None:
    """Terminate and reap only this owned child PID."""
    if process.returncode is None:
        try:
            process.terminate()
        except ProcessLookupError:
            await process.wait()
            return
        try:
            async with asyncio.timeout(2):
                await process.wait()
        except TimeoutError:
            process.kill()
    await process.wait()


async def _kill_command(process: asyncio.subprocess.Process) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        await process.wait()
    await process.communicate()


class TwinTarget:
    configuration = "POSIX target twin"
    program_status: int | None = None

    def __init__(self, log: Callable[[str], None], *, hcsr04: tuple[tuple[int, int], ...] = ()) -> None:
        self.log = log
        self.hcsr04 = hcsr04
        self.process: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task[None] | None = None
        self._stderr: asyncio.Task[bytes] | None = None
        self._results: asyncio.Queue[list[str] | None] = asyncio.Queue()
        self._line = 0

    async def start(self, port: int) -> None:
        if not (ROOT / TWIN_BINARY).is_file():
            raise TargetError("TWIN_BINARY_MISSING: build with tools/check.sh")
        self.process = await asyncio.create_subprocess_exec(
            str(ROOT / TWIN_BINARY),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            *(item for trigger, echo in self.hcsr04 for item in ("--hcsr04", f"{trigger}:{echo}")),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self.log(f"TARGET_STARTED target=twin pid={self.process.pid}")
        self.log("TARGET_CONFIGURATION target=twin platform=POSIX implementation=twin")
        self._reader = asyncio.create_task(self._read())
        self._stderr = asyncio.create_task(self._drain_stderr())

    async def _drain_stderr(self) -> bytes:
        assert self.process is not None and self.process.stderr is not None
        tail = b""
        while chunk := await self.process.stderr.read(4096):
            tail = (tail + chunk)[-4096:]
        return tail

    async def _read(self) -> None:
        assert self.process is not None and self.process.stdout is not None
        try:
            while line := await self.process.stdout.readline():
                fields = line.decode("ascii", errors="replace").split()
                if fields and fields[0] == "RESULT":
                    self._results.put_nowait(fields)
        finally:
            self._results.put_nowait(None)

    async def command(self, command: str) -> None:
        assert self.process is not None and self.process.stdin is not None
        await self.health()
        self._line += 1
        try:
            async with asyncio.timeout(COMMAND_TIMEOUT):
                self.process.stdin.write((command + "\n").encode("ascii"))
                await self.process.stdin.drain()
                fields = await self._results.get()
        except TimeoutError as error:
            raise TargetError("TWIN_COMMAND_TIMEOUT: waiting for RESULT") from error
        if fields is None:
            raise TargetError("TARGET_EXITED: twin stdout closed")
        if len(fields) != 4 or fields[:3] != ["RESULT", str(self._line), "0"]:
            raise TargetError(f"TWIN_COMMAND_FAILED: {' '.join(fields)}")

    async def program(self) -> None:
        """TwinStep lines describe the program side of the run."""

    async def health(self, *, force: bool = False) -> None:
        if self.process is not None and self.process.returncode is not None:
            raise TargetError(f"TARGET_EXITED: twin status={self.process.returncode}")

    async def close(self) -> None:
        if self.process is not None:
            await stop_local(self.process)
            if self._reader is not None:
                await self._reader
            if self._stderr is not None:
                diagnostics = await self._stderr
                if b"AddressSanitizer" in diagnostics or b"runtime error:" in diagnostics:
                    raise TargetError("TARGET_SANITIZER_ERROR: twin diagnostics")
            self.log(f"TARGET_STOPPED target=twin pid={self.process.pid}")


class QemuTarget:
    configuration = "QEMU (accelerator unavailable)"

    def __init__(
        self,
        program: Program,
        access: Path,
        log: Callable[[str], None],
        *,
        timeout: float = 10,
        hcsr04: tuple[tuple[int, int], ...] = (),
    ) -> None:
        self.spec, self.access, self.log = program, access, log
        self.output: list[ProgramOutputLine] = []
        self.output_complete = False
        self.hcsr04 = hcsr04
        self.prefix = "tb-run-" + uuid4().hex
        self.launches: list[str] = []
        self.pids: list[int] = []
        self.program_status: int | None = None
        self._binaries: dict[str, Path] = {}
        self._next_health = 0.0
        self._detached: set[int] = set()
        self._accelerator = "unavailable"
        self.service_timeout = min(SERVICE_TIMEOUT, timeout)

    async def _operation(
        self,
        operation: str,
        body: str,
        *,
        label: str = "",
        put: tuple[Path, ...] = (),
        timeout: float | None = None,
    ) -> str:
        """One qnx-run call: copy a script file and execute it with stdin closed."""
        metadata = json.dumps({"operation": operation, "label": label, "prefix": self.prefix})
        with TemporaryDirectory(prefix=self.prefix + "-") as directory:
            script = Path(directory) / f"{self.prefix}-{operation}.sh"
            script.write_text(f"#!/bin/sh\n# TwinBench {metadata}\nset -u\n{body}\n", encoding="utf-8")
            argv = [str(self.access)]
            transfers: list[Path] = []
            for path in put:
                transfer = Path(directory) / f"{self.prefix}-{label}.bin"
                shutil.copyfile(path, transfer)
                transfers.append(transfer)
            for path in (*transfers, script):
                argv.extend(("--put", str(path)))
            argv.extend(("--", "sh", script.name))
            process = await asyncio.create_subprocess_exec(
                *argv,
                cwd=ROOT,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
            try:
                async with asyncio.timeout(timeout if timeout is not None else self.service_timeout):
                    stdout, _ = await process.communicate()
            except (TimeoutError, asyncio.CancelledError) as error:
                await _kill_command(process)
                if isinstance(error, asyncio.CancelledError):
                    raise
                raise TargetError(f"GUEST_COMMAND_TIMEOUT: {operation}") from error
        output = stdout.decode("utf-8", errors="replace").strip()
        if process.returncode == 255:
            raise TargetError("GUEST_UNAVAILABLE: access command could not reach the guest")
        if process.returncode:
            errors = [line for line in output.split("\n") if line.startswith(("GUEST_", "TARGET_"))]
            detail = "; ".join(errors) or f"GUEST_OPERATION_FAILED: {operation} status={process.returncode}"
            raise TargetError(detail)
        return output

    def _resolve(self) -> None:
        issues: list[str] = []
        sample = self.spec.sample
        if sample is not None:
            directory = Path(f"third_party/qnx/rpi-hw-samples/{sample}/c/build/aarch64le-debug")
            if not (ROOT / directory).is_dir():
                nested = sorted((ROOT / "third_party/qnx/rpi-hw-samples").glob(f"*/{sample}/c/build/aarch64le-debug"))
                if len(nested) == 1:
                    directory = nested[0].relative_to(ROOT)
            candidates = sorted(
                path for path in (ROOT / directory).glob("*") if path.is_file() and os.access(path, os.X_OK)
            )
            if len(candidates) != 1:
                names = ", ".join(path.name for path in candidates) or "none"
                issues.append(
                    f"program.sample: expected one executable in {directory}, found [{names}]; "
                    "build with tools/qnx-container.sh exec make -C "
                    "third_party/qnx/rpi-hw-samples/common/rpi_gpio; "
                    f"tools/qnx-container.sh exec make -C third_party/qnx/rpi-hw-samples/{sample}/c all"
                )
                binary = directory / sample
            else:
                binary = candidates[0].relative_to(ROOT)
        else:
            binary = Path(self.spec.binary or "")
            if binary.is_absolute() or ".." in binary.parts:
                issues.append("program.binary: expected a path relative to the repository")
            elif not (ROOT / binary).is_file():
                issues.append(
                    f"program.binary: missing {binary}; build using tools/qnx-container.sh exec <build-command>"
                )
        self._binaries = {"twinbenchd": QNX_BUILD / "twinbenchd/twinbenchd", "program": binary}
        if self.spec.i2c:
            self._binaries["i2c-twinbench"] = QNX_BUILD / "i2c-twinbench/i2c-twinbench"
        for label, path in self._binaries.items():
            if label != "program" and not (ROOT / path).is_file():
                issues.append(f"missing {path}; build with tools/qnx-build.sh --target {label}")
        if issues:
            raise TargetError("BINARY_MISSING: " + "; ".join(issues))

    async def _describe(self) -> None:
        status = ROOT / "tools/qnx-vm.sh"
        try:
            process = await asyncio.create_subprocess_exec(
                str(status),
                "status",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
            try:
                async with asyncio.timeout(SERVICE_TIMEOUT):
                    output, _ = await process.communicate()
            except TimeoutError, asyncio.CancelledError:
                await _kill_command(process)
                raise
        except OSError:
            self.log("QEMU_CONFIGURATION_UNAVAILABLE: host status command is unavailable")
            return
        match = re.search(rb"accel=([A-Za-z0-9_-]+)", output)
        if process.returncode == 0 and match is not None:
            self._accelerator = match[1].decode("ascii")
            self.configuration = "QEMU accelerator=" + self._accelerator
        else:
            self.log("QEMU_CONFIGURATION_UNAVAILABLE: status did not identify the accelerator")

    async def _launch(self, label: str, args: tuple[str, ...] = ()) -> None:
        stem = f"{self.prefix}-{label}"
        path = self._binaries[label]
        executable = f"{stem}.bin"
        argv = shlex.join((f"./{executable}", *args))
        child = (
            f"{argv} < /dev/null >{stem}.log 2>&1 & child=$!; "
            f'echo "$child" >{stem}.pid; wait "$child"; echo $? >{stem}.status'
        )
        preflight = ""
        if label == "twinbenchd":
            preflight = (
                'for node in /dev/gpio /dev/i2c1; do if test -e "$node"; then '
                'echo "GUEST_DEVICE_BUSY: $node"; exit 20; fi; done\n'
                f": >{self.prefix}-owned\n"
            )
        node = {"twinbenchd": "/dev/gpio/msg", "i2c-twinbench": "/dev/i2c1"}.get(label)
        condition = f"test -s {stem}.pid" + (f" && test -e {node}" if node else "")
        service_died = ""
        if label != "program":
            service_died = (
                f'  if ! (test -s {stem}.pid && kill -0 "$(cat {stem}.pid)" 2>/dev/null) '
                f'&& (test -s {stem}.status || ! kill -0 "$supervisor" 2>/dev/null); then '
                f'echo "TARGET_EXITED: {label} during startup"; exit 22; fi\n'
            )
        body = (
            preflight + f"chmod +x {executable} || exit 21\n"
            f"sh -c {shlex.quote(child)} < /dev/null > /dev/null 2>&1 & supervisor=$!\n"
            f'echo "$supervisor" >{stem}.supervisor.pid\n'
            "deadline=$(( $(date +%s) + 5 ))\n"
            f"until {condition}; do\n"
            + service_died
            + '  if test "$(date +%s)" -ge "$deadline"; then echo "GUEST_START_TIMEOUT"; exit 23; fi\n'
            "  sleep 1\ndone\n"
            f'echo "LAUNCHED {label} child=$(cat {stem}.pid) supervisor=$supervisor"\n'
        )
        self.launches.append(label)
        started = asyncio.get_running_loop().time()
        try:
            output = await self._operation("launch", body, label=label, put=(ROOT / path,))
        finally:
            elapsed = asyncio.get_running_loop().time() - started
            self.log(f"GUEST_LAUNCH target={label} elapsed_s={elapsed:.6f} limit_s={self.service_timeout}")
        match = re.search(rf"^LAUNCHED {re.escape(label)} child=(\d+) supervisor=(\d+)$", output, re.MULTILINE)
        if match is None or any(int(value) <= 1 for value in match.groups()):
            raise TargetError(f"GUEST_LAUNCH_UNCONFIRMED: {label}")
        child_pid, supervisor_pid = (int(value) for value in match.groups())
        self.pids.extend((supervisor_pid, child_pid))

    async def start(self, port: int) -> None:
        self._resolve()
        await self._describe()
        self.log(f"TARGET_CONFIGURATION target=qemu platform=QEMU accelerator={self._accelerator}")
        sensors = tuple(item for trigger, echo in self.hcsr04 for item in ("--hcsr04", f"{trigger}:{echo}"))
        await self._launch("twinbenchd", ("10.0.2.2", str(port), *sensors))
        if self.spec.i2c:
            await self._launch("i2c-twinbench", ("--u1",))

    async def program(self) -> None:
        await self._launch("program", self.spec.args)
        self._next_health = asyncio.get_running_loop().time() + HEALTH_INTERVAL

    async def command(self, command: str) -> None:
        raise TargetError("TWIN_COMMAND_ON_QEMU")

    async def health(self, *, force: bool = False) -> None:
        if not force and asyncio.get_running_loop().time() < self._next_health:
            return
        services = [label for label in self.launches if label != "program"]
        body = PID_IDENTITY
        for label in services:
            stem = f"{self.prefix}-{label}"
            body += (
                # libi2c-master detaches from sh without changing its PID on QNX:
                # wait may report status 0 while that service is still alive.
                f"if ! test -s {stem}.pid || "
                f'! kill -0 "$(cat {stem}.pid)" 2>/dev/null; then '
                f'echo "TARGET_EXITED: {label}"; exit 24; fi\n'
            )
        if "program" in self.launches:
            stem = f"{self.prefix}-program"
            body += (
                f"if test -s {stem}.status; then\n"
                f"  pid=$(cat {stem}.pid)\n"
                '  if kill -0 "$pid" 2>/dev/null; then\n'
                f'    if same_binary "$pid" {stem}.bin; then echo "PROGRAM_DETACHED pid=$pid";\n'
                '    else echo "GUEST_PID_IDENTITY_UNCONFIRMED: program pid=$pid"; exit 27; fi\n'
                f'  else echo "PROGRAM_EXITED status=$(cat {stem}.status)"; fi\nfi\n'
            )
        body += f'echo "HEALTH_OK run={self.prefix}"\n'
        output = await self._operation("health", body)
        self._next_health = asyncio.get_running_loop().time() + HEALTH_INTERVAL
        if f"HEALTH_OK run={self.prefix}" not in output.splitlines():
            raise TargetError("GUEST_HEALTH_UNCONFIRMED")
        for line in output.splitlines():
            if line.startswith("PROGRAM_EXITED"):
                match = re.fullmatch(r"PROGRAM_EXITED status=(\d+)", line)
                if match is None:
                    raise TargetError("GUEST_PROGRAM_STATUS_INVALID")
                if self.program_status is None:
                    self.program_status = int(match[1])
                    self.log(line)
            if line.startswith("PROGRAM_DETACHED pid="):
                pid = int(line.removeprefix("PROGRAM_DETACHED pid="))
                if pid not in self._detached:
                    self._detached.add(pid)
                    self.log(line)

    async def close(self) -> None:
        if not self.launches:
            return
        body = (
            PID_IDENTITY
            + """bad=0
stop_pid() {
  pid="$1"
  case "$pid" in ''|*[!0-9]*|0|1) echo "GUEST_PID_INVALID"; bad=1; return;; esac
  if kill -0 "$pid" 2>/dev/null; then
    if test "${2:-TERM}" = INT; then kill -INT "$pid" 2>/dev/null || true
    else kill -TERM "$pid" 2>/dev/null || true; fi
    # date truncates seconds; reserve one extra tick for a full two-second grace.
    deadline=$(( $(date +%s) + 3 ))
    while kill -0 "$pid" 2>/dev/null && test "$(date +%s)" -lt "$deadline"; do sleep 1; done
    if kill -0 "$pid" 2>/dev/null; then kill -KILL "$pid" 2>/dev/null || true; fi
    deadline=$(( $(date +%s) + 2 ))
    while kill -0 "$pid" 2>/dev/null && test "$(date +%s)" -lt "$deadline"; do sleep 1; done
  fi
  if kill -0 "$pid" 2>/dev/null; then echo "GUEST_PID_CLEANUP_FAILED: pid=$pid"; bad=1
  else echo "STOPPED pid=$pid"; fi
}
"""
        )
        for label in reversed(self.launches):
            for suffix in ("pid", "supervisor.pid"):
                signal_arg = " INT" if label == "program" and suffix == "pid" and self.spec.stop_signal == "INT" else ""
                file = f"{self.prefix}-{label}.{suffix}"
                status = f"{self.prefix}-{label}.status"
                body += f"if test -s {file}; then\n  pid=$(cat {file})\n"
                if suffix == "supervisor.pid":
                    # Status retires the supervisor PID even if its number is reused.
                    body += f'  if test -s {status}; then echo "STOPPED pid=$pid";\n'
                    body += f'  else stop_pid "$pid"{signal_arg}; fi\n'
                else:
                    body += (
                        f'  if test -s {status} && kill -0 "$pid" 2>/dev/null; then\n'
                        f'    if same_binary "$pid" {self.prefix}-{label}.bin; then\n'
                        f'      stop_pid "$pid"{signal_arg}\n'
                    )
                    if label == "program":
                        body += (
                            '      if ! kill -0 "$pid" 2>/dev/null; then echo "PROGRAM_DETACHED_STOPPED pid=$pid"; fi\n'
                        )
                    body += (
                        f'    else echo "GUEST_PID_IDENTITY_UNCONFIRMED: {label} pid=$pid"; bad=1; fi\n'
                        f'  else stop_pid "$pid"{signal_arg}; fi\n'
                    )
                body += "fi\n"
        if "program" in self.launches:
            capture_limit = 65536 if self.spec.output_contains else 8192
            body += (
                f"if test -f {self.prefix}-program.log; then\n"
                f"  size=$(wc -c < {self.prefix}-program.log)\n"
                f'  if test "$size" -le {capture_limit}; then echo PROGRAM_OUTPUT_COMPLETE; fi\n'
                f"  {'head' if self.spec.output_contains else 'tail'} -c {capture_limit} {self.prefix}-program.log | "
                "while :; do\n"
                "  line=\n"
                '  if IFS= read -r line; then printf "PROGRAM_OUTPUT_LINE %s\\n" "$line";\n'
                '  else test -z "$line" || printf "PROGRAM_OUTPUT_TAIL %s\\n" "$line"; break; fi\n'
                "done\n"
                "fi\n"
            )
        body += f"if test -e {self.prefix}-owned; then\n"
        body += (
            "  for node in /dev/gpio /dev/i2c1; do\n"
            '    if test -e "$node"; then echo "GUEST_DEVICE_CLEANUP_FAILED: $node"; bad=1\n'
            '    else echo "DEVICE_REMOVED node=$node"; fi\n  done\nfi\n'
            'test "$bad" -eq 0 || exit 25\n'
            f"rm -f {self.prefix}-* || exit 26\n"
            f'echo "CLEANUP_OK run={self.prefix}"\n'
        )
        output = await self._operation("cleanup", body, timeout=CLEANUP_TIMEOUT)
        if f"CLEANUP_OK run={self.prefix}" not in output.split("\n"):
            raise TargetError("GUEST_CLEANUP_UNCONFIRMED")
        published_output: set[str] = set()
        for line in output.split("\n"):
            match = re.fullmatch(r"STOPPED pid=(\d+)", line)
            if match is not None:
                pid = int(match[1])
                if pid in self.pids:
                    self.pids.remove(pid)
                self.log(f"TARGET_STOPPED target=qemu pid={pid}")
            if line.startswith("DEVICE_REMOVED"):
                self.log("GUEST_" + line)
            if line == "PROGRAM_OUTPUT_COMPLETE":
                self.output_complete = True
            if line.startswith(("PROGRAM_OUTPUT_LINE ", "PROGRAM_OUTPUT_TAIL ")):
                marker, text = line.split(" ", 1)
                terminated = marker == "PROGRAM_OUTPUT_LINE"
                self.output.append(ProgramOutputLine(text, terminated))
                line = f"{'PROGRAM_OUTPUT' if terminated else 'PROGRAM_OUTPUT_UNTERMINATED'} {text}"
                # Print bounded evidence while retaining the entire bounded capture for checks.
                if not self.spec.output_contains or (
                    any(fragment.rstrip("\n") in line for fragment in self.spec.output_contains)
                    and line not in published_output
                ):
                    self.log("".join(char if char.isprintable() else json.dumps(char)[1:-1] for char in line))
                    published_output.add(line)
            if line.startswith("PROGRAM_DETACHED_STOPPED pid="):
                self.log(line)
        if self.pids:
            raise TargetError(f"GUEST_PID_CLEANUP_UNCONFIRMED: {self.pids}")
