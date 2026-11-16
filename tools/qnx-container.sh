#!/usr/bin/env bash
# Build and run the QNX build container.
#
#   tools/qnx-container.sh build           build the image from image/Dockerfile
#   tools/qnx-container.sh shell           interactive shell, SDP mounted read-write (installing QSC and the SDP)
#   tools/qnx-container.sh exec <cmd...>   run a command with qnxsdp-env.sh sourced, SDP mounted read-only
#
# Host layout (outside the repository, never committed):
#   ~/qnx/qnxsoftwarecenter   QNX Software Center (Linux x86_64)
#   ~/.qnx                    QNX Software Center configuration and license keys
#   ~/qnx800                  QNX SDP 8.0.5
#   ~/qnx-installers          downloaded QNX installers (read-only in the container)
# Each is mounted at the same place under /home/qnx; the repository is mounted at /work.
set -euo pipefail

IMAGE="twinbench-qnx-build:ubuntu24.04"
repo="$(cd "$(dirname "$0")/.." && pwd)"

usage() {
  sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//' >&2
  exit 2
}

# Sets the global array `args` (macOS ships bash 3.2: no mapfile, no namerefs).
mounts() {
  local sdp_mode="$1"
  mkdir -p "$HOME/qnx" "$HOME/.qnx" "$HOME/qnx800" "$HOME/qnx-installers"
  args=(
    -v "$HOME/qnx:/home/qnx/qnx"
    -v "$HOME/.qnx:/home/qnx/.qnx"
    -v "$HOME/qnx800:/home/qnx/qnx800${sdp_mode}"
    -v "$HOME/qnx-installers:/home/qnx/qnx-installers:ro"
    -v "$repo:/work"
    -w /work
  )
}

[[ $# -ge 1 ]] || usage
cmd="$1"
shift

case "$cmd" in
  build)
    docker build --platform linux/amd64 -t "$IMAGE" -f "$repo/image/Dockerfile" "$repo/image"
    ;;
  shell)
    mounts ""
    exec docker run --rm -it --platform linux/amd64 "${args[@]}" "$IMAGE" bash -l
    ;;
  exec)
    [[ $# -ge 1 ]] || usage
    [[ -f "$HOME/qnx800/qnxsdp-env.sh" ]] || { echo "qnx-container: $HOME/qnx800/qnxsdp-env.sh not found — install QNX SDP 8.0.5 first" >&2; exit 3; }
    mounts ":ro"
    exec docker run --rm -i --platform linux/amd64 "${args[@]}" "$IMAGE" \
      bash -c 'source "$HOME/qnx800/qnxsdp-env.sh" > /dev/null && exec "$@"' bash "$@" < /dev/null
    ;;
  *)
    usage
    ;;
esac
