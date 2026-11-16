# QNX build container for TwinBench.
#
# QNX SDP 8.0.5 host tools run on x86_64 Linux only, so on an Apple Silicon Mac they run here,
# under amd64 emulation. Nothing from QNX is baked into the image: QNX Software Center, the SDP
# and the license configuration are mounted from the host by tools/qnx-container.sh.
# Always built and run with --platform linux/amd64 (tools/qnx-container.sh).
FROM ubuntu:24.04@sha256:fe81560990fae86dc4743202b2cb4d3df98d0bcf949173cecef15ce1127ef852

ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      bash ca-certificates cmake cpio file git less make ninja-build openssh-client perl procps \
      python3 unzip xz-utils \
 && rm -rf /var/lib/apt/lists/*

# Unprivileged user; QNX Software Center refuses to configure itself correctly under sudo.
RUN useradd --create-home --shell /bin/bash --uid 1001 qnx
USER qnx
WORKDIR /home/qnx
