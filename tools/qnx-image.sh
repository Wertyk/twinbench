#!/usr/bin/env bash
# Build the QNX 8.0 aarch64le image for QEMU with mkqnximage inside the build container.
#
#   tools/qnx-image.sh [extra mkqnximage options]
#
# The options below ARE the image configuration. The image goes to image/output/vm/output (gitignored; the
# license forbids redistributing QNX images). Root logs in over ssh with the project key
# ~/.ssh/twinbench_qnx_ed25519 (created on first use); only its public half is put into the image.
# Required SDP packages besides the baseline: com.qnx.qnx800.target.qemuvirt (startup-qemu-virt) and
# com.qnx.qnx800.target.driver.virtio* (devb-virtio) — see guide/install-qnx-sdp-macos.md.
set -euo pipefail

repo="$(cd "$(dirname "$0")/.." && pwd)"
key="${QNX_VM_SSH_KEY:-$HOME/.ssh/twinbench_qnx_ed25519}"

[[ -f "$key.pub" ]] || ssh-keygen -q -t ed25519 -N '' -C twinbench-qnx -f "$key"
mkdir -p "$repo/image/output/vm/local/snippets"
cp "$key.pub" "$repo/image/output/ssh-ident.pub"
# Our additions to mkqnximage's templates (image/snippets/*.custom), e.g. the OpenSSH 10 sshd-auth fix
cp "$repo"/image/snippets/*.custom "$repo/image/output/vm/local/snippets/"

options=(
  --noprompt
  --type=qemu
  --arch=aarch64le
  --hostname=twinbench
  --ip=dhcp
  --ssh-ident=/work/image/output/ssh-ident.pub
)

# --build forces a rebuild so freshly built binaries are always picked up
"$repo/tools/qnx-container.sh" exec bash -c 'cd image/output/vm && mkqnximage "$@" --build' bash "${options[@]}" "$@"
