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
6. **Reboot** (`sudo reboot`) so that `gpu_mem`, the memory cgroup, zram and the touchscreen
   overlay take effect.
7. Open **http://lyra.local** (or use the touchscreen) and claim the device at music.leyth.dev
   (see `docs/FIRST_BOOT.md`).

Options: `--hostname NAME`, `--keep-hostname`, `--keep-kms` (keeps the KMS GPU driver if you use
an HDMI screen), `--no-screen` (no touchscreen, see below), `--no-apt`, `--no-start`, `--force`
(untested OS), and `--image` (used by the image builder only).

## Touchscreen (GeeekPi 3.5" SPI display)

Installed by default, by both the image and `install.sh` (details: `docs/SCREEN.md`):

1. With the Pi **powered off**, plug the display onto the GPIO header (pin 1 to pin 1). It uses
   SPI0 (GPIO 8/9/10/11), GPIO 7, 17, 24 and 25. It does **not** use GPIO 18/19 and does not
   affect the 3.5 mm jack.
2. Run `install.sh` (or flash the image). The installer:
   * installs `python3-pygame python3-evdev fbset fonts-dejavu-core polkitd`
   * adds `dtoverlay=piscreen,speed=16000000,rotate=90` to `config.txt` (block `LYRA:screen`)
   * creates the `lyra-screen` system user (groups `video` and `input`)
   * installs `/etc/systemd/system/lyra-screen.service`,
     `/etc/polkit-1/rules.d/50-lyra-network.rules` (Wi-Fi without sudo) and
     `/etc/dbus-1/system.d/lyra-bluetooth.conf`, then enables `lyra-screen`
3. **Reboot.** The overlay loads and LYRA's UI appears on the panel.
4. On first start, tap the four crosses to calibrate touch. To recalibrate later, use
   *Settings → System → Calibrate touch*, or `sudo lyra calibrate`.
5. Wi-Fi and Bluetooth can now be managed entirely from *Settings* on the screen.

Without the panel attached, `lyra-screen` just logs "no SPI framebuffer found" and exits; nothing
else changes. To remove the overlay and the service on a device without a panel, use
`sudo bash deployment/installation/install.sh --no-screen`. Updates remember that choice.

Check: `lyra status` (shows `lyra-screen`), `lyra logs screen`, `ls /sys/class/graphics/*/name`. The installer is idempotent, so you can run it again at any time. It never
touches your music, database or identity in `/var/lib/lyra`.

## Wi-Fi hotspot (no router needed)

`install.sh` also installs `lyra-net` (the single owner of Wi-Fi state: `lyra-net.service`, user
`lyra-net`, polkit rule `50-lyra-network.rules`), `dnsmasq-base` (NetworkManager's shared mode)
and `/etc/NetworkManager/dnsmasq-shared.d/lyra-captive.conf` (captive portal, hotspot only).
In **Auto** mode LYRA starts its own WPA2 network `LYRA-XXXX` when no known Wi-Fi is available;
the password is generated on first start (`/var/lib/lyra-net/hotspot.json`). Show it on the
touchscreen (*Settings → Wi-Fi → Hotspot*) or at http://lyra.local (*Device*). See
`docs/NETWORK.md`. Check with `lyra status` and `lyra logs net`.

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
