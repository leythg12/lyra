# Installing LYRA OS

There are two ways to install LYRA:

* **A. Flash the LYRA image.** This is the easiest. Build it with `deployment/image-builder/`,
  then follow `docs/FIRST_BOOT.md`.
* **B. Install on stock Raspberry Pi OS Lite 64-bit.** Follow the steps below.

## B. Step by step

1. **Flash Raspberry Pi OS Lite (64-bit).** In Raspberry Pi Imager, choose *Raspberry Pi 4*, then
   *Raspberry Pi OS (other)*, then **Raspberry Pi OS Lite (64-bit)**. Trixie is recommended;
   bookworm also works.
2. **OS customisation** (*Edit settings*):
   * Hostname: `lyra`
   * Username and password (or an SSH key) for yourself
   * Wi-Fi network, password and **country**
   * *Services*: enable **SSH**
3. Boot the Pi and wait about 2 minutes. Then: `ssh <user>@lyra.local`
4. **Copy LYRA onto the Pi.** From your computer, in the repository root:
   ```sh
   # either
   scp -r pi deployment docs <user>@lyra.local:~/lyra/
   # or, on the Pi
   sudo apt install -y git && git clone <your LYRA repo URL> ~/lyra
   ```
5. **Install:**
   ```sh
   cd ~/lyra
   sudo bash deployment/installation/install.sh
   ```
   The installer:
   * checks for arm64 and trixie/bookworm
   * installs `packages.txt` with `--no-install-recommends`, plus zram support
   * creates the `lyra` system user (no login, groups `audio` and `bluetooth`)
   * installs the code to `/opt/lyra`, the units, the configs and the audio files listed in
     `pi/os/audio/INSTALL.md`
   * tunes `config.txt`, `cmdline.txt`, swap, journald and sysctl
   * disables unneeded services and enables the LYRA units
   * runs first boot and prints your **LYRA ID**
6. **Reboot** (`sudo reboot`) so that `gpu_mem`, the memory cgroup and zram take effect.
7. Open **http://lyra.local** and claim the device at music.leyth.dev (see `docs/FIRST_BOOT.md`).

Options: `--hostname NAME`, `--keep-hostname`, `--keep-kms` (keeps the KMS GPU driver if you use
an HDMI screen), `--no-apt`, `--no-start`, `--force` (untested OS), and `--image` (used by the
image builder only). The installer is idempotent, so you can run it again at any time. It never
touches your music, database or identity in `/var/lib/lyra`.

## Updating

```sh
sudo lyra update ~/lyra                      # from a checkout (git pull first)
sudo lyra update lyra-1.1.0.tar.gz --sha256 <hex>
sudo lyra update https://example.com/lyra-1.1.0.tar.gz --sha256 <hex>
```

`update.sh` backs up the DB and keeps the old code in `/opt/lyra.prev`. It keeps `/var/lib/lyra`
and `/etc/lyra/lyra.conf`, restarts the services, and rolls the code back if `lyra-core` does not
start within 60 s.

## Uninstalling

```sh
sudo /usr/local/lib/lyra/uninstall.sh                       # keeps /var/lib/lyra
sudo /usr/local/lib/lyra/uninstall.sh --restore-services    # also re-enables disabled services
sudo /usr/local/lib/lyra/uninstall.sh --purge               # also deletes music, DB, IDENTITY, user
```

Distro files that LYRA replaced (`*.lyra-orig`) are restored, and the `config.txt` and
`cmdline.txt` changes are reverted. Reboot afterwards.
