# LYRA audio / Bluetooth — installation map (for Agent 2: image builder + install.sh)

Owner of these files: Agent 4 (audio/BT). Agent 2 copies them onto the image; please do not
edit their content without telling Agent 4 (rationale lives in `docs/AUDIO.md`).

## apt packages

| Package | Why |
|---|---|
| `mpd` | playback engine |
| `bluez` | `bluetoothd`, `bluetoothctl` (lyra-core drives BlueZ through it) |
| `bluez-alsa-utils` | bluez-alsa daemon (`bluealsad` 4.x on trixie / `bluealsa` 3.x on bookworm), CLI (`bluealsactl` / `bluealsa-cli`), and the `libasound2-plugin-bluez` ALSA plugin it depends on (`bluealsa` PCM) |
| `alsa-utils` | `amixer` (boot mixer level), `aplay`/`speaker-test` (diagnostics) |
| `rfkill` | `rfkill unblock bluetooth` (binary package built from util-linux; usually preinstalled on Pi OS) |
| `pi-bluetooth` | Raspberry Pi OS package that attaches the CYW43455 controller over UART (`hciuart`) — already present on Pi OS Lite, keep it |

Do **not** install `pulseaudio`, `pipewire`, `pipewire-pulse`, `wireplumber` (see AUDIO.md:
they would grab the A2DP profile and cost 40–60 MB). `bluez-alsa-utils` conflicts with them for
the A2DP endpoint anyway.

## Files

| Source (repo) | Destination on the Pi | Mode / owner | Notes |
|---|---|---|---|
| `pi/os/mpd/mpd.conf` | `/etc/mpd.conf` | 0644 root | replaces Debian's |
| `pi/os/audio/asound.conf` | `/etc/asound.conf` | 0644 root | |
| `pi/os/audio/main.conf` | `/etc/bluetooth/main.conf` | 0644 root | replaces Debian's (all-comments) file |
| `pi/os/audio/bluealsa-lyra.sh` | `/usr/local/lib/lyra/bluealsa-lyra` | 0755 root | wrapper used by the drop-in |
| `pi/os/audio/systemd/bluealsa.service.d/lyra.conf` | `/etc/systemd/system/bluealsa.service.d/lyra.conf` | 0644 root | drop-in for the distro unit |
| `pi/os/audio/config-txt-audio.snippet` | merge into `/boot/firmware/config.txt` | — | 2 active lines + comments; bookworm/trixie path is `/boot/firmware/` |

## Service setup (systemd)

```sh
systemctl daemon-reload
systemctl enable bluetooth.service bluealsa.service mpd.service
# Debian ships mpd.socket which listens on 0.0.0.0:6600 and would bypass bind_to_address:
systemctl disable --now mpd.socket
systemctl mask mpd.socket
# We are an A2DP *source*; the sink-side player is not wanted:
systemctl disable --now bluealsa-aplay.service 2>/dev/null || true
# MPD state dirs (Debian creates /var/lib/mpd; playlists dir may be missing)
install -d -o mpd -g audio /var/lib/mpd /var/lib/mpd/playlists
# music dir must be readable by mpd (owned by lyra, group audio, setgid so new files inherit)
install -d -o lyra -g audio -m 2775 /var/lib/lyra/music /var/lib/lyra/music/cloud /var/lib/lyra/music/local
```

## Users / groups / permissions

* `lyra` user (runs lyra-core): groups **`audio`** (amixer, ALSA) and **`bluetooth`** (Debian's
  `/etc/dbus-1/system.d/bluetooth.conf` allows group `bluetooth` to talk to `org.bluez`, which is
  what `bluetoothctl` needs when not root).
* `mpd` user: group **`audio`** (Debian adds it; bluez-alsa's D-Bus policy lets group `audio`
  open the `bluealsa` PCM). Verify: `id mpd`.
* rfkill: `/dev/rfkill` is not writable by `lyra`, so lyra-core's own `rfkill unblock` attempt
  is best-effort only. Please add to `lyra-core.service`:
  `ExecStartPre=+/usr/sbin/rfkill unblock bluetooth` (the `+` runs that line privileged), or
  rely on `systemd-rfkill` restoring an unblocked state.

## Assumptions to verify on the first image build

1. Unit name is `bluealsa.service` on both trixie (bluez-alsa 4.x) and bookworm (3.x):
   `systemctl cat bluealsa.service`. If trixie names it differently (e.g. `bluealsad.service`),
   rename the drop-in directory accordingly — the wrapper script handles both binaries.
2. Debian's `mpd.service` starts as root and drops to `user "mpd"` from mpd.conf. If the unit
   has `User=mpd`, remove the `user` line from mpd.conf (MPD refuses to `setuid` when not root).
3. ALSA card id of the jack is `Headphones` (`cat /proc/asound/cards`). Kernel 5.4+ with
   `snd_bcm2835` names it so; with `vc4-kms-v3d` HDMI cards are `vc4hdmi0/1`.
4. `--keep-alive` and `-p a2dp-source` are accepted by the installed daemon (`bluealsad --help`).
5. bluetoothctl supports `devices Connected` (BlueZ ≥ 5.65); lyra falls back automatically if not.
