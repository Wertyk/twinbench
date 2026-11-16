#!/usr/bin/env bash
# Build the QNX side of TwinBench (CMake preset qnx-aarch64le, qcc -Vgcc_ntoaarch64le) in the build container.
#
#   tools/qnx-build.sh [extra `cmake --build` arguments, e.g. --target tb_core]
#
# Binaries land in target/build/qnx-aarch64le (gitignored). Runs from any worktree: the container mounts the
# repository this script belongs to.
set -euo pipefail

repo="$(cd "$(dirname "$0")/.." && pwd)"
exec "$repo/tools/qnx-container.sh" exec bash -c \
  'cd target && cmake --preset qnx-aarch64le > /dev/null && cmake --build --preset qnx-aarch64le "$@"' bash "$@"
