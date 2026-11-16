#!/usr/bin/env bash
# Copy files into the running QNX guest and run a command there.
#
#   tools/qnx-run.sh [--put <local-file>]... -- <command> [args...]
#
# Files are copied to $QNX_RUN_DIR (default /data/home/root/twinbench) and the command runs in that directory.
# The command is written to a script file, copied, and executed with stdin from /dev/null, so nothing a remote
# program reads can swallow the rest of the session. The exit code is the command's.
# Start the guest first: tools/qnx-vm.sh start && tools/qnx-vm.sh wait
set -euo pipefail

port="${QNX_VM_SSH_PORT:-2222}"
key="${QNX_VM_SSH_KEY:-$HOME/.ssh/twinbench_qnx_ed25519}"
dir="${QNX_RUN_DIR:-/data/home/root/twinbench}"
opts=(
  -i "$key"
  -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR
  -o ConnectTimeout=5 -o BatchMode=yes
)

usage() {
  sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//' >&2
  exit 2
}

files=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --put) [[ -f "${2:-}" ]] || { echo "qnx-run: --put needs an existing file" >&2; exit 2; }; files+=("$2"); shift 2 ;;
    --) shift; break ;;
    *) usage ;;
  esac
done
[[ $# -ge 1 ]] || usage

work="$(mktemp -d "${TMPDIR:-/tmp}/qnx-run.XXXXXX")"
trap 'rm -rf "$work"' EXIT
{
  printf 'cd %q || exit 125\n' "$dir"
  printf 'exec'
  printf ' %q' "$@"
  printf '\n'
} > "$work/run.sh"

# Transport failures exit 255, like ssh itself, so callers can tell infrastructure from a failing command.
ssh "${opts[@]}" -p "$port" root@127.0.0.1 "mkdir -p '$dir'" < /dev/null \
  || { echo "qnx-run: cannot reach the guest over ssh (port $port)" >&2; exit 255; }
scp -q "${opts[@]}" -P "$port" "$work/run.sh" "${files[@]+"${files[@]}"}" "root@127.0.0.1:$dir/" \
  || { echo "qnx-run: copying files into the guest failed" >&2; exit 255; }
# The EXIT trap does not fire after exec: remove the work directory now. exec stays so that the caller's PID is
# the ssh process itself and a caller can stop a hung guest command by PID.
rm -rf "$work"
trap - EXIT
exec ssh "${opts[@]}" -p "$port" root@127.0.0.1 "sh '$dir/run.sh'" < /dev/null
