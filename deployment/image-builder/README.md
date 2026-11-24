# LYRA OS image builder (pi-gen)

This builds `lyra-os.img.xz`: Raspberry Pi OS Lite 64-bit (pi-gen stages 0-2) plus `stage-lyra`.
`stage-lyra` installs the LYRA packages (`00-packages/00-packages-nr`) and then runs
`deployment/installation/install.sh --image` in the chroot (`01-lyra/00-run.sh`).

## Pinned pi-gen

64-bit images come from pi-gen's arm64 line: the branch is **`arm64`** for trixie and
`bookworm-arm64` for bookworm. `build.sh` checks out a release **tag** and verifies its commit:

| Release | Tag | Commit |
|---|---|---|
| trixie (default) | `2026-10-06-raspios-trixie-arm64` | `b2cd98a9ee08a31ef7d0110ed09f2492bbd972ec` |
| bookworm (`LYRA_RELEASE=bookworm`) | `2026-10-06-raspios-bookworm-arm64` | `47e27df5bd5d12d824764e6e6da2b619ba8e2501` |

**Update the pins deliberately** when Raspberry Pi publishes a new release:
`git ls-remote https://github.com/RPi-Distro/pi-gen 'refs/tags/*arm64'`. Then edit
`PIGEN_TAG_*` and `PIGEN_COMMIT_*` in `build.sh`. The build stops if a tag no longer points to
the pinned commit.

Reproducibility: the pi-gen code and the LYRA sources are pinned. Debian and Raspberry Pi
packages come from the live archives at build time, so two builds can differ in package versions.
pi-gen writes the exact package list next to the image (`*.info`).

## Requirements

* Linux x86_64 with **Docker** (recommended). The pi-gen container brings its own
  `qemu-aarch64` and registers binfmt if the host has none.
* Or a **native** build on Debian/Ubuntu with pi-gen's dependencies. Install them with:
  `apt install coreutils quilt parted qemu-user-binfmt debootstrap zerofree zip dosfstools e2fsprogs libarchive-tools libcap2-bin grep rsync xz-utils file git curl bc gpg pigz xxd arch-test bmap-tools kmod`.
  On arm64 hosts (such as a Pi 5) qemu is not needed.
* About 15 GB of free disk space and 4 GB or more of RAM.
* The work directory **must not contain spaces** (a debootstrap limitation).

### Windows (WSL2)

1. Install WSL2 Ubuntu and Docker Desktop with the WSL2 backend and *WSL integration* enabled
   for Ubuntu. Alternatively, install Docker Engine inside WSL.
2. Build on the **Linux filesystem**, not `/mnt/c` or `/mnt/e`. Those are slow, and exFAT/NTFS
   loses permissions and symlinks. `build.sh` refuses `/mnt/<drive>/…`.
   ```sh
   cd ~ && git clone <LYRA repo> lyra && cd lyra   # or copy the repo into ~/lyra
   ./deployment/image-builder/build.sh             # Docker build
   ```
3. If chroot steps fail with `Exec format error`: `sudo update-binfmts --enable` (native), or
   restart Docker Desktop.

## Build

```sh
./deployment/image-builder/build.sh                    # trixie, Docker
LYRA_RELEASE=bookworm ./deployment/image-builder/build.sh
sudo ./deployment/image-builder/build.sh --native
./deployment/image-builder/build.sh --continue         # resume a failed Docker build
./deployment/image-builder/build.sh --prepare-only     # only clone pi-gen and stage the files
```

Optional environment variables:

* `LYRA_BUILD_DIR` (default `~/lyra-build`)
* `LYRA_ENABLE_SSH=1`
* `LYRA_SSH_PUBKEY="ssh-ed25519 …"` (enables key-only SSH for `lyra-admin`)
* `LYRA_LOCALE`, `LYRA_KEYMAP`, `LYRA_TIMEZONE` and `LYRA_WPA_COUNTRY`

`build.sh` does the following:

* clones or verifies pi-gen
* copies `stage-lyra` and the LYRA sources (`pi/lyra`, `pi/os`, `pi/scripts`,
  `deployment/installation` and the docs) into `stage-lyra/01-lyra/files/lyra-src`
* strips CRLF and **sets the executable bit** on the stage scripts (pi-gen silently skips
  non-executable `NN-run.sh`, and Git on Windows/exFAT may drop the bit)
* puts `SKIP_IMAGES` in stage2, so only the LYRA image is exported
* writes a **resolved** `config`, because the Docker build sources the config inside the
  container without your environment
* runs `build-docker.sh` or `build.sh`
* writes `.sha256` next to the image

**Expected duration** (estimate, not yet timed): 45-90 min for a Docker build on a modern x86_64
host (most of it is emulated apt in stage 0-2), about 30 min natively on arm64, and much less with
`--continue` after the first build.

**Output:** `~/lyra-build/pi-gen/deploy/<YYYY-MM-DD>-lyra-os.img.xz`, plus `.sha256`, `.info`
(packages) and `build.log`.

## What is in the image

* Hostname `lyra`.
* First user `lyra-admin` with **no password (locked)**. Raspberry Pi Imager customisation
  (cloud-init on trixie) replaces it with your own user, password, SSH key and Wi-Fi. Without
  customisation the appliance works, but nobody can log in.
* SSH is off unless it is enabled in Imager or with `LYRA_ENABLE_SSH`.
* `lyra-wifi.txt.example` is on the boot partition.
* LYRA services are enabled and the RAM tuning is applied (`docs/OS.md`).
* **No device identity, secret or database.** Each card creates its own at first boot. The stage
  and `install.sh --image` abort the build if any of them exists in the rootfs.

## Flash

* **Raspberry Pi Imager:** choose *Use custom*, select `…-lyra-os.img.xz`, set the OS
  customisation, then write. See `docs/FIRST_BOOT.md`.
* **Command line** (Linux; check the device name first with `lsblk`, because this erases it):
  ```sh
  sha256sum -c 2026-11-24-lyra-os.img.xz.sha256
  xz -dc 2026-11-24-lyra-os.img.xz | sudo dd of=/dev/sdX bs=4M conv=fsync status=progress
  ```
