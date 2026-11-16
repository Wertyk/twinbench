"""The core package stays pure: no I/O, wall clock, global randomness or console output.

import-linter forbids the obvious modules; this AST check also catches calls that slip through
allowed imports (``datetime.now()``, builtin ``open``/``print``/``input``, ``eval``/``exec``).
"""

import ast
from pathlib import Path

CORE_SRC = Path(__file__).resolve().parents[1] / "src" / "twinbench_core"

FORBIDDEN_BUILTINS = {"open", "print", "input", "eval", "exec", "breakpoint"}
FORBIDDEN_ATTRIBUTES = {"now", "today", "utcnow", "time", "monotonic", "perf_counter", "sleep"}
FORBIDDEN_IMPORT_ROOTS = {
    "asyncio",
    "http",
    "os",
    "pathlib",
    "random",
    "shutil",
    "socket",
    "subprocess",
    "threading",
    "time",
    "twinbench",
    "urllib",
}


def _violations(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend(
                f"{path.name}:{node.lineno} import {alias.name}"
                for alias in node.names
                if alias.name.split(".")[0] in FORBIDDEN_IMPORT_ROOTS
            )
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            if node.module.split(".")[0] in FORBIDDEN_IMPORT_ROOTS:
                found.append(f"{path.name}:{node.lineno} from {node.module} import ...")
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id in FORBIDDEN_BUILTINS:
                found.append(f"{path.name}:{node.lineno} call {func.id}()")
            elif isinstance(func, ast.Attribute) and func.attr in FORBIDDEN_ATTRIBUTES:
                found.append(f"{path.name}:{node.lineno} call .{func.attr}()")
    return found


def test_core_sources_exist() -> None:
    assert list(CORE_SRC.rglob("*.py")), f"no Python sources under {CORE_SRC}"


def test_core_is_pure() -> None:
    violations = [v for path in sorted(CORE_SRC.rglob("*.py")) for v in _violations(path)]
    assert not violations, "impure code in twinbench_core:\n" + "\n".join(violations)
