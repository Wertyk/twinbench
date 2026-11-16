"""Build-tool health and untracked build-input checks for the matrix runner."""

import re
import shlex
import subprocess
from pathlib import Path

from .live_samples import SAMPLES
from .run_gpio_checks import ROOT, InfrastructureError


class BuildInfrastructureError(InfrastructureError):
    """A compiler/container failure cannot establish program compatibility."""


def compiler_probe(command, record):
    # common/config.mk selects this qcc target; stock debug flags are shared
    # by led-blink/c/Makefile and the other GPIO/I2C sample Makefiles.
    body = """set -eu
probe_dir=$(mktemp -d /tmp/twinbench-compiler.XXXXXX)
trap 'rm -rf "$probe_dir"' EXIT
printf 'int main(void) { return 0; }\\n' > "$probe_dir/probe.c"
qcc -Vgcc_ntoaarch64le -Wall -fmessage-length=0 -fPIC -g -O0 -fno-builtin -c -o "$probe_dir/p.o" "$probe_dir/probe.c"
qcc -Vgcc_ntoaarch64le -o "$probe_dir/probe" "$probe_dir/p.o"
test -s "$probe_dir/probe"
echo COMPILER_PROBE_OK
"""
    result = command(["tools/qnx-container.sh", "exec", "sh", "-c", body], record, timeout=30)
    if result.returncode or "COMPILER_PROBE_OK" not in result.stdout.splitlines():
        detail = tool_failure(result.stdout, result.returncode) or "minimal C compile/link did not succeed"
        raise BuildInfrastructureError(f"COMPILER_PROBE_FAILED: {detail}")
    record("COMPILER_PROBE_OK target=gcc_ntoaarch64le profile=debug compile_and_link=yes")


def tool_failure(output, code):
    """Recognize recorded tool failures even when make wraps them as exit 2."""
    patterns = (
        (r"license check failed|You don't have a valid license", "QNX license check failed"),
        (r"(?:make[^\n]*:|sh:[^\n]*:) [^\n]*qcc[^\n]*(?:No such file or directory|not found)", "qcc is unavailable"),
        (r"make[^\n]*\*\*\*[^\n]*\b(?:Terminated|Killed)\b", "build tool was interrupted"),
        (r"failed to connect to the docker API|Cannot connect to the Docker daemon", "build container is unavailable"),
    )
    for pattern, reason in patterns:
        if re.search(pattern, output, re.IGNORECASE):
            return reason
    if code < 0 or code in (125, 126, 127, 137, 143):
        return f"build command interrupted/unavailable (status {code})"
    return ""


def source_failure(output):
    """Only a source-location compiler error or linker diagnostic proves source FAIL."""
    return next(
        (
            line.strip()
            for line in output.splitlines()
            if re.search(r"\.(?:c|cc|cpp|cxx|h|hpp):[0-9]+(?::[0-9]+)?: (?:fatal )?error:|undefined reference to", line)
        ),
        "",
    )


def prepare_build(program, command, record):
    preparation = program.get("build_preparation")
    if not preparation:
        return
    paths = [str(SAMPLES / program["directory"] / path) for path in preparation["directories"]]
    record(f"BUILD_PREPARATION {program['name']}: {preparation['reason']}; {preparation['reference']}")
    result = command(["tools/qnx-container.sh", "exec", "mkdir", "-p", *paths], record, timeout=30)
    if result.returncode:
        raise BuildInfrastructureError("BUILD_PREPARATION_FAILED: could not create object directories")


def build_input(path: Path):
    name = path.name.lower()
    return (
        name in ("makefile", "gnumakefile")
        or name.startswith(("makefile.", "gnumakefile."))
        or path.suffix.lower()
        in (
            ".c",
            ".cc",
            ".cpp",
            ".cxx",
            ".h",
            ".hh",
            ".hpp",
            ".hxx",
            ".inc",
            ".mk",
            ".s",
            ".asm",
        )
    )


def check_extra_inputs(registry, record):
    # -uall includes ignored files individually, rather than hiding their
    # contents behind an ignored directory entry. -z preserves filename bytes.
    argv = ["git", "-C", str(SAMPLES), "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored"]
    result = subprocess.run(argv, cwd=ROOT, text=True, capture_output=True, check=True)
    roots = {Path(p["directory"]).parts[0] for p in registry["programs"]} | {"common"}
    builds = [Path(p["directory"]) / "build/aarch64le-debug" for p in registry["programs"]]
    builds += [Path("common") / lib / "build/aarch64le-debug" for lib in ("rpi_gpio", "rpi_i2c")]
    for entry in result.stdout.split("\0"):
        if entry[:3] not in ("?? ", "!! "):
            continue
        path = Path(entry[3:])
        if not path.parts or path.parts[0] not in roots:
            continue
        artifact = (
            any(path.is_relative_to(directory) for directory in builds)
            and not build_input(path)
            and not (ROOT / SAMPLES / path).is_symlink()
            and not (ROOT / SAMPLES / path).is_dir()
        )
        if build_input(path) or not artifact:
            raise InfrastructureError(f"Official samples contain an extra file: {shlex.quote(str(path))}")
    record("Official samples: no extra untracked/ignored build inputs; known build outputs allowed")
