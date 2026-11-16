#!/usr/bin/env bash
# Fetch the official QNX Raspberry Pi hardware samples at a pinned commit into third_party/qnx/ (gitignored).
#
#   scripts/fetch-qnx-deps.sh
#
# The samples (Apache-2.0) are built unmodified by their own Makefiles and run against TwinBench.
# common/system/gpio/sys/rpi_gpio.h inside them carries a proprietary QNX notice: TwinBench uses it at
# build time only, includes it from one product file (target/qnx/twinbenchd/rpi_gpio_wire.c) and from the
# on-target test clients (target/tests/ontarget/*.c), and never commits or copies it. Its sha256 is pinned so a silent upstream change is noticed.
set -euo pipefail

SAMPLES_URL="https://github.com/qnx/Raspberry-Pi-Hardware-Component-Samples.git"
SAMPLES_SHA="fb1f9dfeeee15b5e1fbc0b986a141633ebe44775" # main as of 2026-10-07
RPI_GPIO_H="common/system/gpio/sys/rpi_gpio.h"
RPI_GPIO_H_SHA256="42b7e7f2aae5cc63cd07378f5f253166b1a8d0e98e192a6ed8202a6da064bd58"

root="$(cd "$(dirname "$0")/.." && pwd)"
dest="$root/third_party/qnx/rpi-hw-samples"

fail() { echo "fetch-qnx-deps: $*" >&2; exit 1; }
sha256() {
  if command -v sha256sum > /dev/null; then sha256sum "$1" | cut -d' ' -f1; else shasum -a 256 "$1" | cut -d' ' -f1; fi
}

if [[ ! -d "$dest/.git" ]]; then
  mkdir -p "$dest"
  git -C "$dest" init --quiet
  git -C "$dest" remote add origin "$SAMPLES_URL"
fi
git -C "$dest" fetch --quiet --depth 1 origin "$SAMPLES_SHA"
git -C "$dest" -c advice.detachedHead=false checkout --quiet --force FETCH_HEAD

[[ "$(git -C "$dest" rev-parse HEAD)" == "$SAMPLES_SHA" ]] || fail "checked out commit is not $SAMPLES_SHA"
[[ -f "$dest/$RPI_GPIO_H" ]] || fail "$RPI_GPIO_H is missing at $SAMPLES_SHA"
actual="$(sha256 "$dest/$RPI_GPIO_H")"
[[ "$actual" == "$RPI_GPIO_H_SHA256" ]] || fail "$RPI_GPIO_H sha256 is $actual, expected $RPI_GPIO_H_SHA256"

echo "QNX samples ${SAMPLES_SHA:0:12} in third_party/qnx/rpi-hw-samples; rpi_gpio.h sha256 verified"
