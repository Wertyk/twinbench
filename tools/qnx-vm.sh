#!/usr/bin/env bash
# Run the QNX 8.0 aarch64le image (built by tools/qnx-image.sh) in qemu-system-aarch64 directly on macOS.
#
#   tools/qnx-vm.sh start      boot in the background (QNX_VM_ACCEL=tcg|hvf, default tcg — see below)
#   tools/qnx-vm.sh wait [s]   wait until ssh answers (default 180 s); exit 1 on timeout
#   tools/qnx-vm.sh ssh [cmd]  ssh into the guest as root (key ~/.ssh/twinbench_qnx_ed25519)
#   tools/qnx-vm.sh status     running or not, accelerator, pid
#   tools/qnx-vm.sh log        serial console output so far
#   tools/qnx-vm.sh stop       stop the guest by its own pid
#
# Networking is QEMU user mode: guest port 22 is forwarded to 127.0.0.1:${QNX_VM_SSH_PORT:-2222} only, never to
# other interfaces, because the image has default passwords for its test users. mkqnximage's own runimage uses a
# bridge, which needs root on macOS; this script replaces it.
set -euo pipefail

repo="$(cd "$(dirname "$0")/.." && pwd)"
# The guest image and its state live in the main worktree; other git worktrees share them.
common_git="$(git -C "$repo" rev-parse --path-format=absolute --git-common-dir 2> /dev/null || true)"
if [[ -n "$common_git" && -d "$(dirname "$common_git")/image/output" ]]; then
  repo="$(dirname "$common_git")"
fi
vm="$repo/image/output/vm/output"
state="$repo/image/output"
pidfile="$state/qemu.pid"
serial="$state/qemu-serial.log"
accel_file="$state/qemu.accel"
port="${QNX_VM_SSH_PORT:-2222}"
key="${QNX_VM_SSH_KEY:-$HOME/.ssh/twinbench_qnx_ed25519}"

ssh_opts=(
  -i "$key" -p "$port"
  # the guest's host key is regenerated with every image build; the port is bound to 127.0.0.1 only
  -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR
  -o ConnectTimeout=5 -o BatchMode=yes
)

usage() {
  sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//' >&2
  exit 2
}

running() {
  [[ -s "$pidfile" ]] || return 1
  local err
  err="$(kill -0 "$(cat "$pidfile")" 2>&1)" && return 0
  # A sandbox may forbid signalling the QEMU process: EPERM still proves that it exists.
  [[ "$err" == *"not permitted"* ]]
}

opt() { # read a value from mkqnximage's options file
  sed -n "s/^OPT_$1='\(.*\)'$/\1/p" "$vm/options"
}

[[ $# -ge 1 ]] || usage
cmd="$1"
shift

case "$cmd" in
  start)
    running && { echo "qnx-vm: already running (pid $(cat "$pidfile"))" >&2; exit 0; }
    [[ -f "$vm/ifs.bin" && -f "$vm/disk-qemu" ]] || { echo "qnx-vm: no image in $vm — run tools/qnx-image.sh first" >&2; exit 3; }
    # TCG by default: under HVF, QEMU 11.1 aborts at boot with "Assertion failed: (isv), function
    # hvf_handle_exception" — QNX startup touches MMIO with instructions HVF cannot emulate.
    accel="${QNX_VM_ACCEL:-tcg}"
    case "$accel" in
      hvf) cpu_args=(-accel hvf -cpu host) ;;
      tcg) cpu_args=(-accel tcg,thread=multi -cpu cortex-a57) ;;
      *) echo "qnx-vm: QNX_VM_ACCEL must be hvf or tcg" >&2; exit 2 ;;
    esac
    : > "$serial"
    # mkqnximage's ARMv8 preset uses virt-4.2, which QEMU 11 no longer ships; virt-8.2 is QNX's own ARMv9 preset machine
    qemu-system-aarch64 \
      -machine "${QNX_VM_MACHINE:-virt-8.2}" "${cpu_args[@]}" -smp "$(opt CPU)" -m "$(opt RAM)" \
      -drive "file=$vm/disk-qemu,if=none,format=raw,id=drv0" -device virtio-blk-device,drive=drv0 \
      -netdev "user,id=net0,hostfwd=tcp:127.0.0.1:$port-:22" -device "virtio-net-device,netdev=net0,mac=$(opt MACADDR)" \
      -object rng-random,filename=/dev/urandom,id=rng0 -device virtio-rng-device,rng=rng0 \
      -kernel "$vm/ifs.bin" \
      -display none -monitor none -serial "file:$serial" \
      -pidfile "$pidfile" -daemonize
    echo "$accel" > "$accel_file"
    echo "qnx-vm: started (accel=$accel, pid $(cat "$pidfile"), ssh 127.0.0.1:$port, serial $serial)"
    ;;
  wait)
    deadline=$(( $(date +%s) + ${1:-180} ))
    until ssh "${ssh_opts[@]}" root@127.0.0.1 true < /dev/null 2> /dev/null; do
      running || { echo "qnx-vm: guest is not running; serial log: $serial" >&2; exit 1; }
      (( $(date +%s) < deadline )) || { echo "qnx-vm: ssh not ready before timeout; serial log: $serial" >&2; exit 1; }
      sleep 2
    done
    echo "qnx-vm: ssh ready on 127.0.0.1:$port"
    ;;
  ssh)
    exec ssh "${ssh_opts[@]}" root@127.0.0.1 "$@"
    ;;
  status)
    if running; then echo "running (pid $(cat "$pidfile"), accel=$(cat "$accel_file" 2> /dev/null || echo '?'))"; else echo "stopped"; exit 1; fi
    ;;
  log)
    cat "$serial"
    ;;
  stop)
    if running; then
      pid="$(cat "$pidfile")" # read first: QEMU deletes its pidfile as it exits
      kill "$pid"
      echo "qnx-vm: stopped pid $pid"
    else
      echo "qnx-vm: not running"
    fi
    rm -f "$pidfile"
    ;;
  *)
    usage
    ;;
esac
