"""Read-only environment probes with bounded, redacted response previews."""

import asyncio
import json
import os
import re
import shlex
import signal
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import typer

from twinbench.signals import ShutdownSignals

ROOT = Path(__file__).resolve().parents[4]
INSTALL = "See guide/install-qnx-sdp-macos.md"
Status = Literal["OK", "MISSING", "PROBLEM", "UNKNOWN", "SKIPPED"]


def _preview(output: str) -> str:
    first = output.partition("\n")[0]
    for name, value in os.environ.items():
        if value and re.search(r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH", name, re.IGNORECASE):
            first = first.replace(value, "<redacted>")
    first = first.replace(str(Path.home()), "~")
    first = re.sub(
        r"""(?i)\b(password|passwd|token|secret|api[_-]?key|authorization)\s*[:=]\s*(?:"[^"]*"|'[^']*'|[^\s]+)""",
        r"\1=<redacted>",
        first,
    )
    escaped = json.dumps(first, ensure_ascii=True)[1:-1]
    return '"' + (escaped[:117] + "..." if len(escaped) > 120 else escaped) + '"'


@dataclass(frozen=True, slots=True)
class CommandResult:
    code: int | None = None
    output: str = ""
    first_line: str = ""
    issue: str = ""
    missing: bool = False
    launch_failed: bool = False


async def probe(argv: tuple[str, ...], timeout: float, root: Path) -> CommandResult:
    """Bound a service command and kill only its owned process group on cancellation."""
    process: asyncio.subprocess.Process | None = None
    try:
        async with asyncio.timeout(timeout):
            process = await asyncio.create_subprocess_exec(
                *argv,
                cwd=root,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
            output, _ = await process.communicate()
    except FileNotFoundError:
        return CommandResult(issue="command not found", missing=True)
    except (TimeoutError, asyncio.CancelledError) as error:
        if process is not None:
            async with asyncio.timeout(1):
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    # The process can exit between the timeout and the signal.
                    await process.wait()
                await process.communicate()
        if isinstance(error, asyncio.CancelledError):
            raise
        return CommandResult(issue=f"timed out after {timeout:g}s")
    except PermissionError:
        return CommandResult(issue="command cannot be launched (permission denied)", launch_failed=True)
    except OSError:
        return CommandResult(issue="command found but could not start", launch_failed=True)
    response = output.decode("utf-8", errors="replace")
    return CommandResult(code=process.returncode, output=response.strip(), first_line=response.partition("\n")[0])


def _setting(pattern: str, source: str) -> str:
    match = re.search(pattern, source, re.MULTILINE)
    if match is None:
        raise ValueError("unsupported script configuration")
    return match[1]


@dataclass(frozen=True, slots=True)
class Settings:
    image: str
    sdp: str
    license: str
    qemu: str

    @classmethod
    def read(cls, root: Path) -> Settings:
        # Parse only public script literals. Sourcing these scripts would run commands.
        container = (root / "tools/qnx-container.sh").read_text()
        vm = (root / "tools/qnx-vm.sh").read_text()
        return cls(
            _setting(r'^IMAGE="([A-Za-z0-9_.:/-]+)"$', container),
            _setting(r'\[\[ -f "\$HOME/([A-Za-z0-9_./-]+)/qnxsdp-env\.sh" \]\]', container),
            _setting(r'-v "\$HOME/([A-Za-z0-9_./-]+):/home/qnx/\.qnx"', container),
            _setting(r"^\s+(qemu-system-[a-z0-9_-]+) \\", vm),
        )


class Doctor:
    def __init__(self, timeout: float, root: Path) -> None:
        self.timeout, self.root = timeout, root
        self.lines: list[str] = []
        self.common_statuses: set[Status] = set()
        self.qnx_statuses: set[Status] = set()
        self.qnx_group = False

    def check(self, status: Status, name: str, value: str, hint: str = "") -> None:
        self.lines.append(f"{status} | {name} | {value}")
        statuses = self.qnx_statuses if self.qnx_group else self.common_statuses
        statuses.add(status)
        if status in ("MISSING", "PROBLEM"):
            self.lines.append(f"  Fix: {hint}")
        elif status == "UNKNOWN":
            self.lines.append(f"  Check manually: {hint}")

    @property
    def exit_code(self) -> int:
        statuses = self.common_statuses | self.qnx_statuses
        if statuses & {"MISSING", "PROBLEM"}:
            return 1
        return 2 if "UNKNOWN" in statuses else 0

    @staticmethod
    def readiness(statuses: set[Status], group: str) -> str:
        if statuses & {"MISSING", "PROBLEM"}:
            return f"not ready (fix the {group} checks)"
        return "readiness not established" if "UNKNOWN" in statuses else "ready"

    def failed(self, name: str, result: CommandResult, detail: str, hint: str) -> None:
        if result.launch_failed:
            hint = "Check executable format, execute permissions and PATH directory access; " + hint
        self.check("MISSING" if result.missing else "PROBLEM", name, result.issue or detail, hint)

    def unknown(self, name: str, detail: str, output: str, argv: tuple[str, ...]) -> None:
        command = shlex.join(argv).replace(str(self.root) + "/", "").replace(str(Path.home()), "~")
        self.check("UNKNOWN", name, f"unrecognized {detail}; first line={_preview(output)}", command)

    async def command(self, *argv: str) -> CommandResult:
        return await probe(argv, self.timeout, self.root)

    async def version(
        self, name: str, argv: tuple[str, ...], pattern: str, hint: str, minimum: tuple[int, ...] = ()
    ) -> bool:
        result = await self.command(*argv)
        match = re.search(pattern, result.output)
        if result.issue or result.code != 0:
            self.failed(name, result, "version command failed", hint)
            return False
        if match is None:
            self.unknown(name, "version response", result.first_line, argv)
            return False
        version = match[1]
        numbers = tuple(int(part) for part in version.split("."))
        ready = numbers >= minimum
        self.check("OK" if ready else "PROBLEM", name, version, hint)
        return ready

    async def run(self) -> None:
        self.lines.append("Needed for everything")
        await self.version(
            "uv",
            ("uv", "--version"),
            r"^uv (\d+\.\d+\.\d+)(?:\s|$)",
            "Install uv 0.13 or newer; see README.md#requirements.",
            (0, 13),
        )
        required = (self.root / ".python-version").read_text().strip()
        current = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
        ready = current == required or current.startswith(required + ".")
        self.check(
            "OK" if ready else "PROBLEM",
            "Project Python",
            current,
            "Run uv sync --locked with the Python version in .python-version (downloads are disabled).",
        )
        self.qnx_group = True
        self.lines.append("Needed only for runs on QNX")
        settings = Settings.read(self.root)
        docker = await self.version(
            "Docker",
            ("docker", "--version"),
            r"^Docker version (\d+\.\d+\.\d+)(?:,|\s|$)",
            "Install/start Docker Desktop; " + INSTALL + "#2-build-the-container-and-open-a-shell.",
        )
        daemon = False
        if docker:
            argv = ("docker", "info", "--format", "{{.ServerVersion}}")
            result = await self.command(*argv)
            daemon = (
                result.code == 0 and re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][A-Za-z0-9_.-]+)?", result.output) is not None
            )
            if result.issue or result.code != 0:
                self.failed("Docker daemon", result, "unavailable", "Start Docker Desktop and retry docker info.")
            elif not daemon:
                self.unknown("Docker daemon", "server version response", result.first_line, argv)
            else:
                self.check("OK", "Docker daemon", result.output.split("-")[0].split("+")[0])
        else:
            self.check("SKIPPED", "Docker daemon", "Docker command not confirmed ready")
        if daemon:
            argv = ("docker", "image", "inspect", "--format", "{{.Id}}", settings.image)
            result = await self.command(*argv)
            image = result.code == 0 and re.fullmatch(r"sha256:[0-9a-f]{64}", result.output) is not None
            if result.issue or result.code != 0:
                self.failed("Build container", result, "image unavailable", "Run tools/qnx-container.sh build.")
            elif not image:
                self.unknown("Build container", "image identity response", result.first_line, argv)
            else:
                self.check("OK", "Build container", settings.image)
        else:
            self.check("SKIPPED", "Build container", "Docker daemon not confirmed ready")
        home = Path.home()
        sdp_exists = (home / settings.sdp / "qnxsdp-env.sh").is_file()
        self.check(
            "OK" if sdp_exists else "MISSING",
            "QNX SDP",
            f"~/{settings.sdp}" + (" (present)" if sdp_exists else " (not installed)"),
            INSTALL + "#6-install-qnx-sdp-80.",
        )
        if sdp_exists:
            match = re.fullmatch(r"qnx(\d)(\d)(\d)", Path(settings.sdp).name)
            version = f"{match[1]}.{match[2]}" if match else None
            self.check(
                "OK" if version == "8.0" else "PROBLEM",
                "SDP version",
                version or "unknown installation name",
                INSTALL + "#6-install-qnx-sdp-80.",
            )
            if version:
                self.lines.append("  SDP version is the installation series; patch level is not checked.")
        else:
            self.check("SKIPPED", "SDP version", "SDP not installed")
        license_exists = (home / settings.license).exists()
        self.check(
            "OK" if license_exists else "MISSING",
            "QNX license",
            "present (existence only)" if license_exists else "not found",
            INSTALL + "#5-activate-the-license.",
        )
        await self.version(
            "QEMU",
            (settings.qemu, "--version"),
            r"^QEMU emulator version (\d+\.\d+\.\d+)(?:\s|$)",
            "Install QEMU 11.1 or newer; " + INSTALL + "#8-build-and-boot-the-qnx-target.",
            (11, 1),
        )
        vm = str(self.root / "tools/qnx-vm.sh")
        result = await self.command(vm, "status")
        running = result.code == 0 and re.fullmatch(r"running \(pid \d+, accel=(tcg|hvf)\)", result.output)
        if result.issue or result.code != 0:
            self.failed(
                "Guest",
                result,
                "stopped" if result.output == "stopped" else "status command failed",
                "Run tools/qnx-vm.sh start, then tools/qnx-vm.sh wait; "
                + INSTALL
                + "#8-build-and-boot-the-qnx-target.",
            )
        elif not running:
            self.unknown("Guest", "guest status response", result.first_line, (vm, "status"))
        else:
            self.check("OK", "Guest", "running")
        if running:
            self.check("OK", "Acceleration", running[1])
            result = await self.command(vm, "ssh", "true")
            ssh = result.code == 0
            self.check(
                "OK" if ssh else "PROBLEM",
                "Guest SSH",
                "responding (configured VM port)" if ssh else result.issue or "not responding on configured VM port",
                "Run tools/qnx-vm.sh wait; check QNX_VM_SSH_PORT and QNX_VM_SSH_KEY against the VM setup.",
            )
        else:
            self.check("SKIPPED", "Acceleration", "guest status did not identify a running accelerator")
            self.check("SKIPPED", "Guest SSH", "guest not confirmed running")
        self.lines.append(
            "  Project timing measurements use TCG. HVF does not boot this QNX configuration; its absence is expected."
        )
        twin = self.readiness(self.common_statuses, "common")
        if twin == "ready":
            twin += " (sim, up, run target=twin; no SDP, Docker or QEMU needed)"
        qnx = self.readiness(self.common_statuses | self.qnx_statuses, "common and QNX")
        self.lines.append(f"Summary: target twin: {twin}; QNX runs: {qnx}.")


async def diagnose(timeout: float, signals: ShutdownSignals, root: Path | None = None) -> tuple[list[str], int]:
    doctor = Doctor(timeout, root or ROOT)
    task = asyncio.current_task()
    assert task is not None
    loop = asyncio.get_running_loop()

    def stop() -> None:
        # Wake the selector as well as cancelling the task from a signal handler.
        loop.call_soon_threadsafe(task.cancel)

    signals.bind(stop)
    try:
        await doctor.run()
    except asyncio.CancelledError:
        doctor.check("UNKNOWN", "doctor", "INTERRUPTED", "Run twinbench doctor again when ready.")
        doctor.lines.append("Summary: checks interrupted; readiness not established.")
        return doctor.lines, doctor.exit_code
    except Exception:
        doctor.check(
            "UNKNOWN",
            "doctor",
            "DOCTOR_FAILED",
            "Check the repository scripts and .python-version; retry twinbench doctor.",
        )
        doctor.lines.append("Summary: doctor failed; readiness not established.")
        return doctor.lines, doctor.exit_code
    finally:
        signals.bind(None)
    return doctor.lines, doctor.exit_code


def run_doctor(timeout: float) -> None:
    """Own doctor's signal handlers, bounded output and command exit code."""
    from twinbench.output import write_final_lines

    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    signals = ShutdownSignals()
    signals.install()
    code = 2
    try:
        lines, code = asyncio.run(diagnose(timeout, signals))
        if not write_final_lines(lines):
            code = 1 if code == 1 else 2
    except Exception, KeyboardInterrupt:
        code = 1 if code == 1 else 2
        try:
            write_final_lines(
                [
                    "UNKNOWN | doctor | DOCTOR_FAILED",
                    "  Check manually: Check command output and retry twinbench doctor.",
                    "Summary: doctor failed; readiness not established.",
                ],
                fd=2,
            )
        except OSError:
            # Both output destinations can be closed; the exit code still reports failure.
            code = 1 if code == 1 else 2
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    raise typer.Exit(code)
