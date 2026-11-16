#!/usr/bin/env bash
# Every TwinBench check that runs on the macOS host — no QNX, Docker or browser needed.
# Must be green before every commit.
#
#   tools/check.sh
#
# On-target checks (QNX build in the container, runs in the QEMU guest) and UI e2e are run by the
# reviewer: tools/qnx-build.sh, tools/qnx-run.sh, `uv run pytest host/sim/tests/e2e`.
set -euo pipefail

repo="$(cd "$(dirname "$0")/.." && pwd)"
cd "$repo"
export UV_PYTHON_DOWNLOADS=never

step() { printf '\n== %s\n' "$*"; }
fail() { echo "check: $*" >&2; exit 1; }

step "uv sync --locked"
uv sync --locked

step "uv.lock: every dependency installs from a wheel (no source builds)"
uv run python tools/check_wheels.py

step "ruff check"
uv run ruff check

step "ruff format --check"
uv run ruff format --check

step "basedpyright"
uv run basedpyright

step "import-linter (core is pure, shell -> core only)"
uv run lint-imports

step "C core and host twin: CMake preset host build (ASan/UBSan)"
# Built before pytest: host integration tests drive the twin target/build/host/hostsim/twinbench-hostsim.
(
  cd target
  uv run cmake --preset host > /dev/null
  uv run cmake --build --preset host
)

step "pytest"
uv run pytest -q
if [[ -d tools/dev-tests ]]; then uv run pytest -q tools/dev-tests; fi

step "license boundary: rpi_gpio.h is included only by rpi_gpio_wire.c and on-target test clients"
offenders="$(grep -rlE '#[[:space:]]*include[[:space:]]*[<"](sys/)?rpi_gpio\.h[>"]' \
  --include='*.c' --include='*.h' target host 2>/dev/null \
  | grep -vE '^target/qnx/twinbenchd/rpi_gpio_wire\.c$|^target/tests/ontarget/[^/]+\.c$' || true)"
[[ -z "$offenders" ]] || fail "rpi_gpio.h included outside rpi_gpio_wire.c and target/tests/ontarget/*.c: $offenders"
echo "ok"

step "license boundary: guide/ uses only the public client-library headers"
offenders="$(grep -rlE '#[[:space:]]*include[[:space:]]*[<"]sys/rpi_gpio\.h[>"]' \
  --include='*.c' --include='*.h' guide 2>/dev/null || true)"
[[ -z "$offenders" ]] || fail "sys/rpi_gpio.h included under guide/: $offenders"
offenders="$(grep -rlE 'common/system/gpio' \
  --include='Makefile' --include='*.mk' --include='CMakeLists.txt' guide 2>/dev/null || true)"
[[ -z "$offenders" ]] || fail "a guide/ build puts the proprietary header directory on its include path: $offenders"
echo "ok"

step "no proprietary QNX files or images tracked by git"
tracked="$(git ls-files | grep -E '(^|/)rpi_gpio\.h$|\.ifs$|\.img$|\.qcow2$|^third_party/qnx/' || true)"
[[ -z "$tracked" ]] || fail "tracked files that must never be committed: $tracked"
echo "ok"

step "C core and host twin: ctest preset host (ASan/UBSan)"
(
  cd target
  uv run ctest --preset host
)

printf '\ncheck.sh: all green\n'
