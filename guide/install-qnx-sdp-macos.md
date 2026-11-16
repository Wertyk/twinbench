# Installing QNX SDP 8.0 on an Apple Silicon Mac

QNX SDP 8.0 host tools (`qcc`, `mkifs`, `mkqnximage`, …) run on x86_64 Linux and Windows only. On an Apple
Silicon Mac, TwinBench runs them in a `linux/amd64` Docker container. The QNX target itself, an aarch64le
image, runs in `qemu-system-aarch64` directly on macOS.

This guide was tested on 2026-11-10 on an Apple M4 Pro, macOS 27.2, Docker Desktop 29.9.2. The full setup
took about 15 minutes; the SDP download and install itself took about 3 minutes.

## What ends up where

Nothing from QNX is stored in the repository or baked into the container image. Everything lives in your home
directory and is mounted into the container at the same path under `/home/qnx`:

| Host path | Contents |
|---|---|
| `~/qnx-installers/` | The QNX Software Center installer you download (read-only in the container) |
| `~/qnx/qnxsoftwarecenter/` | QNX Software Center 2.0.4 for Linux, about 210 MB |
| `~/.qnx/` | Software Center configuration, logs and **your license key** — private, never share or commit |
| `~/qnx800/` | QNX SDP 8.0, about 3.6 GB |

## 1. Get the free QNX Everywhere license

1. Create a **myQNX** account:
   <https://www.qnx.com/account/login.html?returnaddress=/products/everywhere/index.html&create#showcreate>.
   Do not use `community.qnx.com` (TeamForge). It is a legacy forum, and its self-registration is closed.
2. Request the license at <https://www.qnx.com/getqnx> and accept the non-commercial terms.
3. Open the myQNX License Manager (<https://www.qnx.com/account/dashboard/>) and confirm:
   - the product is *QNX Software Development Platform 8.0 — Non-Commercial*;
   - its status is **Deployed**;
   - it is deployed to your own user.

   The license can take up to an hour to appear.
4. Download **QNX Software Center for Linux hosts** (`qnx-setup-2.0.4-<build>-linux.run`) and save it to
   `~/qnx-installers/`, **outside** the repository. The repository ignores `*.run` files as a safety net.

If a `qnx.com` account page keeps redirecting you to the `qnx.software` homepage, contact `myqnx@blackberry.com`
instead of trying to work around it.

## 2. Build the container and open a shell

From the repository root on the Mac:

```sh
tools/qnx-container.sh build     # Ubuntu 24.04 (pinned by digest), linux/amd64
tools/qnx-container.sh shell     # interactive shell; ~/qnx800 is writable here
```

All remaining commands run **inside** the container.

## 3. Install QNX Software Center

```sh
cd /tmp
sh ~/qnx-installers/qnx-setup-2.0.4-*-linux.run -- disable-auto-start ~/qnx
```

Read the license and accept it yourself. If you see `Installation directory … already exists`, Software Center is
already installed; go on to the next step.

## 4. Sign in without leaving your password around

Never pass the password as a command-line argument (`-myqnx.password <password>`). Software Center writes its
command lines to `~/.qnx/swupdate/*.log`, and the password ends up there in plain text. Put the credentials in a
temporary options file that only you can read, and pass it with `@file`:

```sh
cd ~/qnx/qnxsoftwarecenter
read -r -p "myQNX email: " U
read -r -s -p "myQNX password: " P; echo
umask 077
AUTH=$(mktemp)
printf '%s\n' '-myqnx.user' "$U" '-myqnx.password' "$P" > "$AUTH"
unset P
```

## 5. Activate the license

```sh
./qnxsoftwarecenter_clt @"$AUTH" -syncLicenseKeys -activateAll
./qnxsoftwarecenter_clt -listLicenseKeys
```

If the list stays empty even though the License Manager shows the license as Deployed, add the key by hand:

1. In myQNX, open your profile → *Registered Products*.
2. Copy the **License Key**, not the Serial Number.
3. Run:

```sh
read -r -s -p "QNX License Key: " KEY; echo
KEYOPT=$(mktemp)
printf '%s\n' '-addLicenseKey' "$KEY" > "$KEYOPT"
unset KEY
./qnxsoftwarecenter_clt @"$AUTH" @"$KEYOPT"
rm -f "$KEYOPT"
./qnxsoftwarecenter_clt -listLicenseKeys
```

Success looks like `<key prefix> - Activated - QNX Software Development Platform 8.0 …`.

## 6. Install QNX SDP 8.0

```sh
./qnxsoftwarecenter_clt @"$AUTH" -mirrorBaseline qnx800
./qnxsoftwarecenter_clt -listAccessible | grep '^com.qnx.qnx800=' # the SDP 8.0 baseline must be listed
./qnxsoftwarecenter_clt @"$AUTH" -destination "$HOME/qnx800" -installBaseline com.qnx.qnx800
echo "exit code: $?"                                              # expect 0
```

The baseline id stays `com.qnx.qnx800/8.0.0…`, but Software Center installs the latest published updates of every
component. On 2026-11-10 the install had 219 packages, with component builds up to September 2026, and
`-listUpdates` reported no updates.

The aarch64le QEMU image also needs the QEMU `virt` board startup and virtio drivers. Install them in the same
container shell while the authorization file from step 4 still exists, then remove the file and leave the container:

```sh
./qnxsoftwarecenter_clt @"$AUTH" -destination "$HOME/qnx800" -installPackage \
  com.qnx.qnx800.target.qemuvirt,com.qnx.qnx800.target.driver.virtio,com.qnx.qnx800.target.driver.virtio.devb,com.qnx.qnx800.target.driver.virtio.devc,com.qnx.qnx800.target.driver.virtio.startup
rm -f "$AUTH"; unset AUTH U
exit
```

## 7. Verify from the Mac

```sh
tools/qnx-container.sh exec qcc -V
```

Expected output: GCC 12.2.0 targets, including `gcc_ntoaarch64le` (Raspberry Pi and the aarch64 QEMU target) and
`gcc_ntox86_64`.

`tools/qnx-container.sh exec` mounts `~/qnx800` read-only and sources `qnxsdp-env.sh`. `mkqnximage`, `mkifs` and
`mkqnx6fsimg` are on the `PATH` as well.

## 8. Build and boot the QNX target

On the Mac:

```sh
brew install qemu                      # tested with QEMU 11.1
tools/qnx-image.sh                     # mkqnximage --type=qemu --arch=aarch64le → image/output/vm (gitignored)
QNX_VM_ACCEL=tcg tools/qnx-vm.sh start # boots in the background; serial log in image/output/qemu-serial.log
tools/qnx-vm.sh wait                   # until ssh answers on 127.0.0.1:2222
tools/qnx-vm.sh ssh uname -a           # QNX twinbench 8.0.0 … QEMU_virt aarch64le
tools/qnx-vm.sh stop
```

Notes:
- **Use TCG, not HVF.** With Apple's Hypervisor framework, QEMU aborts at boot with
  `Assertion failed: (isv), function hvf_handle_exception`. QNX startup accesses device memory with instructions
  that HVF cannot emulate.
- `mkqnximage` presets `-machine virt-4.2`, which QEMU 11 no longer ships. `tools/qnx-vm.sh` uses `virt-8.2`, the
  machine of QNX's own ARMv9 preset, with `-cpu cortex-a57`.
- Networking is QEMU user mode. Guest port 22 is forwarded to `127.0.0.1` only, because the image has default
  passwords for its test users. Root logs in with the project key `~/.ssh/twinbench_qnx_ed25519`, which
  `tools/qnx-image.sh` creates on first use.
- OpenSSH 10 in the current SDP needs `sshd-auth`, which `mkqnximage`'s template leaves out. `image/snippets/`
  adds it; without it, sshd fails to start.

Run your own binaries with `tools/qnx-run.sh --put <file> -- ./<file>`. For example, the official `led-blink`
sample without TwinBench fails with `rpi_gpio_setup: No such file or directory`, because there is no `/dev/gpio`
on QEMU: see [evidence/led-blink-before.txt](evidence/led-blink-before.txt).

## Troubleshooting

| Symptom | Meaning and fix |
|---|---|
| `Error: Cannot read the array length because "allrepos" is null` | No repository metadata yet. Run `-mirrorBaseline qnx800` with your credentials. `-listQuery` expects a P2QL query; use `-listAccessible \| grep` to search |
| `-syncLicenseKeys` succeeds but `-listLicenseKeys` is empty | Add the License Key by hand (step 5) |
| `Installation directory … already exists` | Software Center is already installed; nothing to do |
| `tools/qnx-container.sh exec` exits with code 3 | `~/qnx800/qnxsdp-env.sh` is missing: the SDP is not installed yet |
| You passed `-myqnx.password` on the command line | Your password is now in `~/.qnx/swupdate/*.log`. Redact or delete those logs, and consider changing your myQNX password |
