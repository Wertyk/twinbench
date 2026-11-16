"""Fail if uv.lock contains a registry package that this host would have to build from source.

TwinBench pins CPython 3.15 on macOS arm64 and forbids source builds of dependencies: a
package without a usable wheel would compile third-party code during `uv sync` on every clean machine.

    uv run python tools/check_wheels.py [path/to/uv.lock]
"""

import re
import sys
import tomllib
from pathlib import Path

PURE = re.compile(r"-py[0-9.]*(?:\.py[0-9]+)*-none-any\.whl$")
PLATFORM = re.compile(r"(?:macosx_[0-9_]+_(?:arm64|universal2))\.whl$")
CPYTHON = re.compile(r"-cp315-cp315t?-|-cp3[0-9]+-abi3-|-py[0-9.]*(?:\.py[0-9]+)*-none-")


def usable(filename: str) -> bool:
    return bool(PURE.search(filename)) or (bool(CPYTHON.search(filename)) and bool(PLATFORM.search(filename)))


def main() -> int:
    lock = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent / "uv.lock"
    data = tomllib.loads(lock.read_text())
    offenders: list[str] = []
    for package in data.get("package", []):
        if "registry" not in package.get("source", {}):
            continue  # workspace members and local paths are ours
        wheels = [Path(wheel.get("url", "")).name for wheel in package.get("wheels", [])]
        if not any(usable(name) for name in wheels):
            kind = "sdist only" if not wheels else "no cp315/macOS arm64 or pure wheel"
            offenders.append(f"{package['name']} {package.get('version', '?')} ({kind})")
    if offenders:
        print("check_wheels: packages would be built from source:", *offenders, sep="\n  ", file=sys.stderr)
        return 1
    print("ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
