# LYRA OS

LYRA OS is Raspberry Pi OS Lite 64-bit (Debian 13 "trixie"; bookworm also supported) for a
**Raspberry Pi 4 Model B with 1 GB RAM**, turned into a headless music appliance. It has no desktop.
Playback is fully offline. The cloud is optional and only `lyra-sync` talks to it.

There are two ways to get it:

* **Image**: `deployment/image-builder/` (pi-gen: stage0-2 + `stage-lyra`). See its README.
* **Installer**: on a stock Lite image, run `deployment/installation/install.sh`. See its README.

Both use the same installer. The image build runs `install.sh --image` inside the pi-gen chroot.

## 1. Boot sequence

| # | Unit | What happens |
|---|---|---|
| 1 | kernel, `systemd-tmpfiles-setup` | `/etc/tmpfiles.d/lyra.conf` makes sure the `/var/lib/lyra` tree exists with the right owners and modes |
| 2 | `lyra-wifi-import.service` (only if `lyra-wifi.txt` is on the boot partition) | Runs before NetworkManager. It writes an NM keyfile (`nmcli --offline`), sets the WLAN country (`cfg80211.ieee80211_regdom=` and `iw reg set`), sets `WirelessEnabled=true`, then shreds the file |
| 3 | `NetworkManager`, `avahi-daemon` | Wi-Fi autoconnect retries forever with power save off. `lyra.local` and the `_http._tcp` "LYRA" service are published |
| 4 | `lyra-firstboot.service` (first boot only: `ConditionPathExists=!…/firstboot.done`) | Creates the directories, the identity and secret, the identity backup, the DB, the default settings and `sync_state.claimed=false`, then writes `firstboot.done`. Idempotent |
| 5 | `bluetooth`, `bluealsa` (`bluealsa-lyra` wrapper, A2DP source), `mpd` | The audio stack. See `docs/AUDIO.md` |
| 6 | `lyra-core.service` (`Type=notify`, `WatchdogSec=30`) | First `rfkill unblock bluetooth` (privileged `ExecStartPre`). Then it opens and checks the DB and restores the player and output state. It sends `READY=1` and serves `http://lyra.local`. **Playback is ready at this point** |
| 7 | `lyra-sync.service` | Waits for `network-online.target` without blocking anything. Then heartbeat and sync |
| - | `lyra-backup.timer` | Runs daily at 04:20 with up to 30 min random delay. `Persistent=true`, so it catches up at boot if the Pi was off |

The hostname is set at image or install time (`lyra`). First boot never changes it, so a name
chosen in Raspberry Pi Imager wins.

## 2. Filesystem

| Path | Owner / mode | Content |
|---|---|---|
| `/opt/lyra/lyra/` | root 0755/0644, pre-compiled | Python package (`pi/lyra`). The services run with `PYTHONPATH=/opt/lyra` and cannot modify their own code |
| `/opt/lyra/VERSION`, `/opt/lyra/docs/` | root | Version (+ git rev) and these docs |
| `/opt/lyra.prev/` | root | Previous code, kept by `update.sh` for rollback |
| `/usr/local/bin/lyra` | root 0755 | CLI (`lyra status|logs|diag|backup|restore|update|wifi|id`) |
| `/usr/local/lib/lyra/` | root | `lyra-wifi-import`, `bluealsa-lyra`, `update.sh`, `uninstall.sh`, `services.txt` |
| `/etc/lyra/lyra.conf` | root 0644 | Non-secret INI config (`[lyra]` keys = `lyra.config.Config`). Never overwritten (new defaults go to `.dist`) |
| `/etc/lyra/installed-files` | root | Every file the installer placed (used by `uninstall.sh`) |
| `/var/lib/lyra/` | lyra:lyra 0750 | State root (ARCHITECTURE.md §4.1) |
| `…/device/`, `…/database/`, `…/backups/` | lyra 0700 (files 0600) | Identity and secret, SQLite (WAL), backups. MPD cannot read them |
| `…/music/{cloud,local}` | lyra:audio 2775 (setgid) | Library. The `mpd` user is in `audio` and `lyra`, so it can traverse and read it |
| `…/artwork`, `playlists`, `cache`, `logs` | lyra:lyra 0750 | |
| `/var/log/journal/` | | Persistent journal, 32 MB max |
| `/boot/firmware/lyra-wifi.txt.example` | FAT | Owner Wi-Fi template |

Replaced distro files are saved once as `<file>.lyra-orig`: `/etc/mpd.conf`,
`/etc/bluetooth/main.conf` and `/etc/asound.conf`. Boot files are edited in marked blocks:
`config.txt` gets `# >>> LYRA:system >>>` and `# >>> LYRA:audio >>>`, and `cmdline.txt` gets
appended tokens. `uninstall.sh` reverts all of this.

**Read-only root: out of scope.** SQLite in WAL mode, content-addressed downloads, the persistent
journal and `mpd`'s state file all need a writable root. An overlayfs root would lose them on
power-off or need a second writable partition and more RAM for the overlay upper dir. Instead,
writes are minimised:

* `noatime` (Pi OS default)
* journald flushes every 5 min, capped at 32 MB
* `vm.dirty_writeback_centisecs=1500`
* zram swap with no swap file and no zram writeback to the SD card
* `rsyslog`, `man-db.timer` and `apt-daily*` are off
* `/tmp` is tmpfs (128 MB cap)

## 3. Services

LYRA units are in `pi/os/systemd/`. Drop-ins: `mpd.service.d/lyra.conf`, `tmp.mount.d/lyra.conf`,
and Agent 4's `bluealsa.service.d/lyra.conf`.

| Unit | User | Key settings |
|---|---|---|
| `lyra-core` | lyra (+audio, bluetooth) | `Type=notify`, `WatchdogSec=30`, `Restart=always` / `RestartSec=2`, `MemoryMax=96M`, `OOMScoreAdjust=-100`, `AmbientCapabilities=CAP_NET_BIND_SERVICE` (port 80), `ExecStartPre=-+/usr/sbin/rfkill unblock bluetooth` |
| `lyra-sync` | lyra | `Nice=10`, `IOSchedulingClass=idle`, `CPUWeight=20`, `MemoryMax=96M`, `OOMScoreAdjust=500` (killed first) |
| `lyra-firstboot` | lyra (dir creation as root via `+`) | oneshot, `PrivateNetwork=yes` |
| `lyra-backup` (+`.timer`) | lyra | oneshot, idle I/O, `PrivateNetwork=yes` |
| `lyra-wifi-import` | root | oneshot, `Before=NetworkManager.service` |
| `mpd` (drop-in) | root → `mpd` | `Restart=always`, `Nice=-5`, best-effort I/O prio 0, `LimitRTPRIO=40`, `OOMScoreAdjust=-500` |

**Hardening** for all LYRA Python units: `ProtectSystem=strict`, `ReadWritePaths=/var/lib/lyra`,
`ProtectHome`, `PrivateTmp`, `NoNewPrivileges`, `ProtectKernel*`, `ProtectControlGroups`,
`RestrictNamespaces`, `RestrictRealtime`, `LockPersonality`,
`SystemCallFilter=@system-service`, an empty capability bounding set (core only keeps
`CAP_NET_BIND_SERVICE`), and `RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6`. AF_UNIX is
needed for D-Bus (bluetoothctl → BlueZ) and journald. `systemd-analyze security` on these units
scores 2.2 for core and 1.7 for sync ("OK").

**Why no `CPUSchedulingPolicy=` for MPD:** a realtime policy would apply to every MPD thread,
including decoders and the `update` DB scan. A long scan running at SCHED_FIFO can starve
bluealsa and the system. MPD raises only its output thread to SCHED_FIFO by itself when
`RLIMIT_RTPRIO` allows it (`LimitRTPRIO=40`, repeated in our drop-in).

**polkit** (`/etc/polkit-1/rules.d/50-lyra.rules`, only when polkit is installed): user `lyra` may
start, stop or restart `mpd`, `bluealsa`, `bluetooth`, `lyra-core` and `lyra-sync`, and may reboot
or power off. Nothing else.

**Disabled / masked** (`pi/os/system/services.txt`, only units that exist):

* Masked: `mpd.socket` (it would listen on 0.0.0.0:6600 and bypass `bind_to_address`),
  `triggerhappy`, `ModemManager`, `cups*` and `dphys-swapfile` (replaced by zram).
* Disabled: `bluealsa-aplay` (sink side), `apt-daily*.timer` (updates are explicit),
  `man-db.timer`, `e2scrub_*`, `keyboard-setup`, `rsyslog`, `udisks2` and
  `rpi-zram-writeback.timer`.
* **Kept:** `avahi-daemon` (lyra.local), `bluetooth`/`hciuart` (`pi-bluetooth`),
  `NetworkManager` and `wpa_supplicant`, `systemd-timesyncd` (TLS needs the clock), `ssh` (if
  enabled in Imager), `getty@tty1` (optional HDMI console), `alsa-state`, `fstrim.timer`, and
  cloud-init (trixie: it applies the Imager settings).

## 4. RAM and CPU tuning

* **`config.txt`** (`pi/os/system/config-txt-lyra.snippet`): `gpu_mem=16`, `camera_auto_detect=0`,
  `display_auto_detect=0` and `disable_splash=1`. `dtoverlay=vc4-kms-v3d` is commented out
  (`#lyra-disabled#`; use `--keep-kms` to keep it). HDMI stays optional: there is no forced
  hotplug, and the firmware framebuffer still gives a console. There are no `disable-bt` or
  `disable-wifi` overlays. Agent 4's audio block adds `dtparam=audio=on` and `audio_pwm_mode=2`.
* **`cmdline.txt`**: adds `cgroup_enable=memory cgroup_memory=1`. The Raspberry Pi kernel disables
  the memory cgroup controller by default. Without it, `MemoryMax=` is **not enforced** and
  `systemd-cgtop` shows no memory. `lyra diag` checks for this (`cgroup_memory`).
  `cfg80211.ieee80211_regdom=XX` is set by Wi-Fi import.
* **Swap**: 256 MiB zram, no SD swap file.
  * trixie: `rpi-swap` with `/etc/rpi/swap.conf.d/80-lyra.conf` (`Mechanism=zram`,
    `FixedSizeMiB=256`).
  * bookworm: `systemd-zram-generator` with `/etc/systemd/zram-generator.conf` (zstd), and
    `dphys-swapfile` is masked and its file removed.
* **sysctl** (`/etc/sysctl.d/90-lyra.conf`): `vm.swappiness=100` and `vm.page-cluster=0` (zram),
  dirty writeback 15 s / expire 30 s with dirty ratios 5/10 (fewer SD writes, no long stalls),
  `vm.min_free_kbytes=16384` (atomic allocations for brcmfmac and BT), and `kernel.panic=10`.
* **journald**: `Storage=persistent`, `SystemMaxUse=32M`, `RuntimeMaxUse=16M`,
  `SyncIntervalSec=5m`, `ForwardToSyslog=no`.
* **NetworkManager** (`conf.d/90-lyra.conf`): `autoconnect-retries-default=0` (retry forever) and
  `wifi.powersave=2` (off).
* **`/tmp`**: tmpfs capped at 128 MB (trixie default; `tmp.mount` is enabled on bookworm).

### RAM budget

> **ESTIMATES, NOT MEASURED.** No LYRA image has been booted on hardware yet. Replace this table
> with measured numbers (commands below) after the first hardware run.

| Component | Estimated RSS |
|---|---|
| Kernel + page tables + slab (excluding page cache) | 45-60 MB |
| systemd (PID 1) + journald + udevd + logind + dbus | 25-35 MB |
| NetworkManager + wpa_supplicant | 15-20 MB |
| avahi-daemon + timesyncd + agetty | 4-6 MB |
| bluetoothd + bluealsa | 6-10 MB |
| MPD (idle, library of a few thousand tracks) | 12-20 MB |
| lyra-core (Python, stdlib) | 20-30 MB |
| lyra-sync (Python, stdlib) | 18-28 MB |
| **Total idle (estimate)** | **≈ 145-210 MB** of ~900 MB usable (budget 250 MB) |

With `gpu_mem=16` and KMS off, about 925-940 MB of the 1 GB is visible to Linux. That leaves
about 700 MB of page cache for audio files and SQLite, plus 256 MiB of zram as a safety net.
`MemoryMax=96M` for each Python service caps a leak well before the OOM killer would reach MPD.

### How to measure on hardware

```sh
free -m                                   # used / available / swap (zram)
cat /proc/swaps; zramctl                  # zram size and compression ratio
systemd-cgtop -m -n 1 --depth=2           # memory per service (needs cgroup_enable=memory)
systemctl show -p MemoryCurrent,MemoryPeak lyra-core lyra-sync mpd bluealsa
ps -eo rss,pss,comm --sort=-rss | head -20    # RSS per process (KB); pss needs procps-ng >= 4
sudo apt install smem && sudo smem -tk -s pss # PSS (shared pages split fairly) - most accurate
vcgencmd get_mem arm; vcgencmd get_mem gpu   # ARM/GPU split
cat /sys/fs/cgroup/cgroup.controllers        # must contain "memory"
systemd-analyze; systemd-analyze blame | head -20; systemd-analyze critical-chain lyra-core.service
lyra diag                                     # throttling, temperature, memory, zram, cgroup checks
```

Measure three states: idle after boot, playing FLAC to the 3.5 mm jack, and playing over
Bluetooth while `lyra-sync` downloads.

## 5. Operations

```sh
lyra status | lyra logs [core|sync|mpd|bt|firstboot|backup|all] [-f] | lyra diag [--offline]
sudo lyra backup | lyra backups | sudo lyra restore /var/lib/lyra/backups/lyra-20261124.db
sudo lyra update /path/to/lyra-checkout | release.tar.gz | https://…/release.tar.gz [--sha256 HEX]
sudo lyra wifi "My SSID" | lyra wifi list | lyra wifi status | sudo lyra id | sudo lyra restart
```

* `lyra update` takes a DB backup and keeps `/opt/lyra.prev`. It re-runs `install.sh --update`
  (configs are kept and the hostname is untouched) and restarts the services. If `lyra-core` is
  not active within 60 s, it **rolls the code back**. Units and configs from the new version
  stay in place.
* `lyra restore` stops core and sync, verifies the file (`quick_check` plus LYRA tables), keeps
  the live DB as `lyra.db.pre-restore-<stamp>`, swaps it atomically and restarts. It never touches
  the identity or secret.
* `lyra diag` checks: identity, MPD banner, local API port, BT adapter and rfkill, bluealsa
  process, free disk, DB `quick_check`, memory/zram, the cgroup memory controller, temperature,
  throttling (sysfs `get_throttled`, or `vcgencmd`), default route, DNS and cloud HTTPS. It exits
  1 if any check fails.

## 6. Identity and security notes

* The identity is created on the device at first boot from `secrets` (CSPRNG) and is never
  derived from a MAC address. **An image never contains an identity.** `install.sh --image` and
  the pi-gen stage both refuse to continue if `device/identity.json`, `credentials.json`,
  `firstboot.done` or `lyra.db` exist in the rootfs. Cloning an SD card of a device that has
  already booted clones its identity, so flash the image instead.
* `backups/identity.json` holds only the device ID (no secret). It restores the ID if
  `identity.json` is lost **or corrupted**. A lost secret is regenerated under the same ID, and
  the cloud answers 409 until the owner removes the device in LYRA Web.
* `lyra-wifi.txt` is shredded after import. On FAT and flash media with wear levelling, shredding
  is best effort, so change the Wi-Fi password if the card could be lost.
