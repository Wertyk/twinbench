"""Environment checks use executable fakes, never Docker or the shared QNX guest."""

import asyncio
import builtins
import json
import os
import signal
import socket
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from twinbench import doctor
from twinbench.cli import app
from twinbench.signals import ShutdownSignals

ROOT = Path(__file__).resolve().parents[3]
COMMAND = r"""
import json, os, signal, socket, sys
from pathlib import Path
config = json.loads(Path(CONFIG).read_text())
name = Path(sys.argv[0]).name
key = " ".join([name, *sys.argv[1:]])
with Path(CALLS).open("a") as stream:
    stream.write(json.dumps({"command": key, "pid": os.getpid(),
        "port": os.environ.get("QNX_VM_SSH_PORT"),
        "key": os.environ.get("QNX_VM_SSH_KEY")}) + "\n")
action = config[key]
if action.get("hang"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if action.get("ready"):
        with socket.socket() as ready:
            ready.connect(tuple(action["ready"]))
            ready.sendall(str(os.getpid()).encode())
    signal.pause()
print(action.get("output", ""))
print(action.get("error", ""), file=sys.stderr)
raise SystemExit(action.get("code", 0))
"""


@pytest.fixture
def environment(tmp_path, monkeypatch):
    root = tmp_path / "repository"
    home = tmp_path / "private-home"
    bin_dir = tmp_path / "bin"
    for directory in (root / "tools", home / "qnx800", bin_dir):
        directory.mkdir(parents=True)
    (root / ".python-version").write_text("3.15\n")
    (home / "qnx800/qnxsdp-env.sh").touch()
    (home / ".qnx").touch()
    (root / "tools/qnx-container.sh").write_text((ROOT / "tools/qnx-container.sh").read_text())
    config_path, calls = tmp_path / "commands.json", tmp_path / "calls.jsonl"
    responses = {
        "uv --version": {"output": "uv 0.13.2 (fixture)"},
        "docker --version": {"output": "Docker version 29.9.2, build fixture"},
        "docker info --format {{.ServerVersion}}": {"output": "29.9.2"},
        "docker image inspect --format {{.Id}} twinbench-qnx-build:ubuntu24.04": {"output": "sha256:" + "a" * 64},
        "qemu-system-aarch64 --version": {"output": "QEMU emulator version 11.1.0\nCopyright fixture"},
        "qnx-vm.sh status": {"output": "running (pid 42, accel=tcg)"},
        "qnx-vm.sh ssh true": {},
    }

    def configure(command=None, **action):
        if command:
            responses[command] = action
        config_path.write_text(json.dumps(responses))

    configure()
    source = f"#!{sys.executable}\n" + COMMAND.replace("CONFIG", repr(str(config_path))).replace(
        "CALLS", repr(str(calls))
    )
    for path in (bin_dir / "uv", bin_dir / "docker", bin_dir / "qemu-system-aarch64", root / "tools/qnx-vm.sh"):
        # The public VM script's QEMU command is configuration, not executed here.
        path.write_text(source + '\n"""\n    qemu-system-aarch64 \\\n"""\n')
        path.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setattr(doctor, "ROOT", root)

    spawned = []
    create_subprocess_exec = asyncio.create_subprocess_exec

    async def record_spawn(*argv, **kwargs):
        process = await create_subprocess_exec(*argv, **kwargs)
        spawned.append(SimpleNamespace(argv=argv, pid=process.pid))
        return process

    monkeypatch.setattr(doctor.asyncio, "create_subprocess_exec", record_spawn)

    def history():
        return [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []

    async def run(timeout=1):
        async with asyncio.timeout(6):
            lines, code = await doctor.diagnose(timeout, ShutdownSignals())
        text = "\n".join(lines)
        assert str(home) not in text
        assert "Traceback" not in text
        assert sum(line.startswith("Summary:") for line in lines) == 1
        for index, line in enumerate(lines):
            if line.startswith(("MISSING |", "PROBLEM |")):
                assert lines[index + 1].startswith("  Fix: ") and len(lines[index + 1]) > 9
            elif line.startswith("UNKNOWN |"):
                assert lines[index + 1].startswith("  Check manually: ") and len(lines[index + 1]) > 18
        return text, code

    yield SimpleNamespace(
        root=root, home=home, bin=bin_dir, configure=configure, run=run, history=history, spawned=spawned
    )
    # Also recover a hung child if a timeout mutation prevents normal cleanup.
    pids = {entry.pid for entry in spawned}
    # Signal tests launch CLI grandchildren and wait for their readiness handshake.
    pids.update(entry["pid"] for entry in history())
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            continue


def run(coro):
    return asyncio.run(coro)


def test_ready_groups_versions_and_tcg_without_hvf(environment):
    text, code = run(environment.run())
    assert code == 0, text
    assert "Needed for everything\nOK | uv | 0.13.2\nOK | Project Python | 3.15." in text
    assert "Needed only for runs on QNX" in text
    for name, value in (
        ("Docker", "29.9.2"),
        ("Docker daemon", "29.9.2"),
        ("Build container", "twinbench-qnx-build:ubuntu24.04"),
        ("QNX SDP", "~/qnx800 (present)"),
        ("SDP version", "8.0"),
        ("QNX license", "present (existence only)"),
        ("QEMU", "11.1.0"),
        ("Guest", "running"),
        ("Acceleration", "tcg"),
    ):
        assert f"OK | {name} | {value}" in text
    assert "patch level is not checked" in text
    assert "Project timing measurements use TCG" in text
    assert "HVF does not boot this QNX configuration; its absence is expected" in text
    assert "PROBLEM" not in text and "MISSING" not in text
    assert "target twin: ready" in text and "QNX runs: ready" in text
    commands = [entry["command"] for entry in environment.history()]
    assert commands[-2:] == ["qnx-vm.sh status", "qnx-vm.sh ssh true"]
    assert not any("accel help" in item for item in commands)


@pytest.mark.parametrize("component", ["uv", "docker", "qemu-system-aarch64", "sdp", "license"])
def test_missing_components_have_hints_and_nonzero_exit(environment, component):
    if component == "sdp":
        (environment.home / "qnx800/qnxsdp-env.sh").unlink()
    elif component == "license":
        (environment.home / ".qnx").unlink()
    else:
        (environment.bin / component).unlink()
    text, code = run(environment.run())
    assert code == 1, text
    assert "MISSING |" in text
    assert f"target twin: {'not ready' if component == 'uv' else 'ready'}" in text
    assert "QNX runs: not ready" in text
    if component == "docker":
        assert "SKIPPED | Build container" in text
        assert not any(entry["command"].startswith("docker ") for entry in environment.history())


@pytest.mark.parametrize(
    ("command", "output"),
    [
        ("uv --version", "uv 0.12.0"),
        ("qemu-system-aarch64 --version", "QEMU emulator version 10.0.0"),
    ],
)
def test_old_versions(environment, command, output):
    environment.configure(command, output=output)
    text, code = run(environment.run())
    assert code == 1 and "PROBLEM |" in text


def test_settings_follow_public_script_literals(environment):
    container = environment.root / "tools/qnx-container.sh"
    container.write_text(
        container.read_text()
        .replace("twinbench-qnx-build:ubuntu24.04", "fixture-build:tag")
        .replace("qnx800", "sdk/qnx800")
        .replace("$HOME/.qnx", "$HOME/private-license")
    )
    (environment.home / "sdk").mkdir()
    (environment.home / "qnx800").rename(environment.home / "sdk/qnx800")
    (environment.home / ".qnx").rename(environment.home / "private-license")
    environment.configure("docker image inspect --format {{.Id}} fixture-build:tag", output="sha256:" + "b" * 64)
    text, code = run(environment.run())
    assert code == 0, text
    assert "OK | QNX SDP | ~/sdk/qnx800" in text
    assert "OK | Build container | fixture-build:tag" in text
    assert "private-license" not in text


def test_external_command_not_executable_is_environment_problem(environment):
    (environment.bin / "docker").chmod(0o600)
    text, code = run(environment.run())
    assert code == 1 and "PROBLEM | Docker | command cannot be launched (permission denied)" in text
    assert "execute permissions and PATH directory access" in text


def test_missing_command_has_install_hint_instead_of_permission_hint(environment):
    (environment.bin / "docker").unlink()
    text, code = run(environment.run())
    assert code == 1 and "MISSING | Docker | command not found" in text
    assert "Install/start Docker Desktop" in text
    assert "execute permissions" not in text


def test_wrong_project_python_and_old_sdp(environment):
    (environment.root / ".python-version").write_text("3.99\n")
    container = environment.root / "tools/qnx-container.sh"
    container.write_text(container.read_text().replace("qnx800", "qnx710"))
    (environment.home / "qnx800").rename(environment.home / "qnx710")
    text, code = run(environment.run())
    assert code == 1
    assert "PROBLEM | Project Python" in text
    assert "PROBLEM | SDP version | 7.1" in text


@pytest.mark.parametrize(
    ("command", "name", "detail"),
    [
        ("uv --version", "uv", "version"),
        ("docker --version", "Docker", "version"),
        ("docker info --format {{.ServerVersion}}", "Docker daemon", "server version"),
        ("docker image inspect --format {{.Id}} twinbench-qnx-build:ubuntu24.04", "Build container", "image identity"),
        ("qemu-system-aarch64 --version", "QEMU", "version"),
        ("qnx-vm.sh status", "Guest", "guest status"),
    ],
)
def test_unrecognized_response_is_unknown_without_leaking(environment, command, name, detail):
    secret = f"{environment.home}/private token=fixture-secret\x1b[31m"
    environment.configure(command, output=secret, error=secret)
    text, code = run(environment.run())
    assert code == 2
    assert f'UNKNOWN | {name} | unrecognized {detail} response; first line="~/private' in text
    assert "PROBLEM |" not in text and "MISSING |" not in text
    assert "fixture-secret" not in text and "\x1b" not in text
    manual = next(line for line in text.splitlines() if line.startswith("  Check manually: "))
    assert ("tools/qnx-vm.sh status" if name == "Guest" else command.split(" --")[0]) in manual
    assert "QNX runs: readiness not established" in text
    assert f"target twin: {'readiness not established' if name == 'uv' else 'ready'}" in text
    commands = [entry["command"] for entry in environment.history()]
    if name == "Docker":
        assert "docker info --format {{.ServerVersion}}" not in commands
        assert "SKIPPED | Docker daemon | Docker command not confirmed ready" in text
    if name in ("Docker", "Docker daemon"):
        assert not any(command.startswith("docker image") for command in commands)
        assert "SKIPPED | Build container | Docker daemon not confirmed ready" in text
    if name == "Guest":
        assert "qnx-vm.sh ssh true" not in commands
        assert "SKIPPED | Guest SSH | guest not confirmed running" in text


@pytest.mark.parametrize("command", ["uv --version", "qnx-vm.sh status"])
def test_unknown_preview_is_bounded_to_first_line_and_redacts_home_and_secrets(environment, monkeypatch, command):
    monkeypatch.setenv("GITHUB_TOKEN", "fixture-private-token")
    key = str(environment.home / "private-identity")
    monkeypatch.setenv("QNX_VM_SSH_KEY", key)
    first = f"{environment.home}/folder {key} fixture-private-token " + "x" * 1000
    environment.configure(command, output=first + "\nSECOND_LINE_MUST_NOT_APPEAR")
    text, code = run(environment.run())
    assert code == 2
    line = next(line for line in text.splitlines() if line.startswith("UNKNOWN |"))
    assert 'first line="~/folder <redacted> <redacted> ' in line
    assert line.endswith('..."') and len(line) < 220
    assert "SECOND_LINE_MUST_NOT_APPEAR" not in text
    assert "private-identity" not in text and "fixture-private-token" not in text


@pytest.mark.parametrize("output", ["", "unexpected\r\x1b[31m\toutput", "first\nsecond", "\nsecond"])
def test_unknown_preview_handles_empty_output_and_control_characters(environment, output):
    environment.configure("uv --version", output=output)
    text, code = run(environment.run())
    assert code == 2 and "UNKNOWN | uv | unrecognized version response; first line=" in text
    assert "\x1b" not in text and "\r" not in text and "\t" not in text
    assert "second" not in text
    if output.startswith("\n"):
        assert 'first line=""' in text


@pytest.mark.parametrize(
    ("command", "missing"),
    [("uv --version", "qemu-system-aarch64"), ("qnx-vm.sh status", "uv"), ("docker --version", "license")],
)
def test_missing_takes_priority_over_unknown(environment, command, missing):
    environment.configure(command, output="unrecognized reply")
    if missing == "license":
        (environment.home / ".qnx").unlink()
    else:
        (environment.bin / missing).unlink()
    text, code = run(environment.run())
    assert code == 1 and "UNKNOWN |" in text and "MISSING |" in text
    assert "QNX runs: not ready" in text
    if command == "uv --version":
        assert "target twin: readiness not established" in text


def test_problem_takes_priority_over_unknown_in_same_group(environment):
    environment.configure("uv --version", output="unrecognized reply")
    (environment.root / ".python-version").write_text("3.99\n")
    text, code = run(environment.run())
    assert code == 1 and "UNKNOWN | uv" in text and "PROBLEM | Project Python" in text
    assert "target twin: not ready" in text and "QNX runs: not ready" in text


@pytest.mark.parametrize(
    "command",
    [
        "docker info --format {{.ServerVersion}}",
        "docker image inspect --format {{.Id}} twinbench-qnx-build:ubuntu24.04",
        "qnx-vm.sh ssh true",
    ],
)
def test_command_failures_have_hints(environment, command):
    environment.configure(command, code=1, error="private diagnostic")
    text, code = run(environment.run())
    assert code == 1 and "PROBLEM |" in text
    assert "private diagnostic" not in text


def test_stopped_guest_skips_ssh(environment):
    environment.configure("qnx-vm.sh status", output="stopped", code=1)
    text, code = run(environment.run())
    assert code == 1
    assert "PROBLEM | Guest | stopped" in text
    assert "SKIPPED | Guest SSH" in text
    assert not any(entry["command"] == "qnx-vm.sh ssh true" for entry in environment.history())


def test_running_hvf_is_reported_as_information(environment):
    environment.configure("qnx-vm.sh status", output="running (pid 42, accel=hvf)")
    text, code = run(environment.run())
    assert code == 0
    assert "OK | Acceleration | hvf" in text
    assert "measurements use TCG" in text


def test_license_and_key_are_never_opened(environment, monkeypatch):
    license_path = environment.home / ".qnx"
    license_path.chmod(0)
    key_path = environment.home / "never-open-this-key"
    key_path.touch()
    key_path.chmod(0)
    monkeypatch.setenv("QNX_VM_SSH_KEY", str(key_path))
    monkeypatch.setenv("QNX_VM_SSH_PORT", "23456")
    original_path_open, original_open, original_os_open = Path.open, builtins.open, os.open
    attempts = []

    def guard(file):
        if isinstance(file, (str, os.PathLike)) and Path(file) in (license_path, key_path):
            attempts.append(str(file))
            raise AssertionError("private file must not be opened")

    def path_open(path, *args, **kwargs):
        guard(path)
        return original_path_open(path, *args, **kwargs)

    def file_open(file, *args, **kwargs):
        guard(file)
        return original_open(file, *args, **kwargs)

    def os_open(file, *args, **kwargs):
        guard(file)
        return original_os_open(file, *args, **kwargs)

    monkeypatch.setattr(Path, "open", path_open)
    monkeypatch.setattr(builtins, "open", file_open)
    monkeypatch.setattr(os, "open", os_open)
    text, code = run(environment.run())
    assert attempts == [] and code == 0, text
    assert key_path.name not in text
    entry = environment.history()[-1]
    assert entry["port"] == "23456" and entry["key"] == str(key_path)


def test_license_directory_also_counts_without_listing(environment, monkeypatch):
    (environment.home / ".qnx").unlink()
    (environment.home / ".qnx").mkdir()

    def forbidden(*args, **kwargs):
        raise AssertionError("no directory listing needed")

    monkeypatch.setattr(Path, "iterdir", forbidden)
    text, code = run(environment.run())
    assert code == 0 and "OK | QNX license | present" in text


@pytest.mark.parametrize(
    "command",
    [
        "uv --version",
        "docker --version",
        "docker info --format {{.ServerVersion}}",
        "docker image inspect --format {{.Id}} twinbench-qnx-build:ubuntu24.04",
        "qemu-system-aarch64 --version",
        "qnx-vm.sh status",
        "qnx-vm.sh ssh true",
    ],
)
def test_every_external_probe_times_out_and_reaps_its_pid(environment, command):
    environment.configure(command, hang=True)
    text, code = run(environment.run(timeout=0.3))
    assert code == 1 and "timed out after 0.3s" in text
    pid = next(
        entry.pid for entry in environment.spawned if " ".join((Path(entry.argv[0]).name, *entry.argv[1:])) == command
    )
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_unexpected_doctor_failure_has_code_two_without_exception_details(environment, monkeypatch):
    def broken(*args):
        raise RuntimeError("secret failure")

    monkeypatch.setattr(doctor.Settings, "read", broken)
    text, code = run(environment.run())
    assert code == 2 and "UNKNOWN | doctor | DOCTOR_FAILED" in text
    assert "secret failure" not in text


def test_public_script_format_change_fails_explicitly(environment):
    (environment.root / "tools/qnx-container.sh").write_text("# unsupported configuration\n")
    text, code = run(environment.run())
    assert code == 2 and "DOCTOR_FAILED" in text


def test_cli_help_exit_codes_and_timeout_validation(environment):
    runner = CliRunner()
    result = runner.invoke(app, ["doctor", "--help"])
    assert result.exit_code == 0
    help_text = " ".join(result.stdout.split())
    assert "0 all ready" in help_text
    assert "1 if any MISSING/PROBLEM" in help_text
    assert "2 if UNKNOWN" in help_text
    assert "UNKNOWN (unrecognized reply)" in help_text
    assert "--timeout" in result.stdout
    for timeout in ("0", "-1", "nan", "inf"):
        assert runner.invoke(app, ["doctor", "--timeout", timeout]).exit_code == 2
    result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 0, result.output
    environment.configure("uv --version", output="unrecognized reply")
    assert runner.invoke(app, ["doctor"]).exit_code == 2
    (environment.home / ".qnx").unlink()
    assert runner.invoke(app, ["doctor"]).exit_code == 1


def test_cli_output_failure_has_code_two(environment, monkeypatch):
    from twinbench import output

    calls = []

    def broken(lines, *, fd=1):
        calls.append(fd)
        if fd == 1:
            raise OSError("private failure")
        assert "private failure" not in "\n".join(lines)
        return True

    monkeypatch.setattr(output, "write_final_lines", broken)
    assert CliRunner().invoke(app, ["doctor"]).exit_code == 2
    assert calls == [1, 2]


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("command", ["docker info --format {{.ServerVersion}}", "qnx-vm.sh ssh true"])
def test_signals_interrupt_hanging_cli_and_reap_probe(environment, sig, command):
    async def case():
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            server.setblocking(False)
            environment.configure(command, hang=True, ready=server.getsockname())
            script = (
                "from pathlib import Path; from twinbench import doctor; "
                f"doctor.ROOT=Path({str(environment.root)!r}); "
                "from twinbench.cli import main; main()"
            )
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                script,
                "doctor",
                "--timeout",
                "30",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                loop = asyncio.get_running_loop()
                async with asyncio.timeout(5):
                    connection, _ = await loop.sock_accept(server)
                    with connection:
                        child_pid = int(await loop.sock_recv(connection, 100))
                process.send_signal(sig)
                async with asyncio.timeout(3):
                    stdout, stderr = await process.communicate()
                assert process.returncode == 2, (stdout, stderr)
                assert b"INTERRUPTED" in stdout and b"Traceback" not in stderr
                with pytest.raises(ProcessLookupError):
                    os.kill(child_pid, 0)
            finally:
                if process.returncode is None:
                    process.kill()
                async with asyncio.timeout(2):
                    await process.communicate()

    run(case())
