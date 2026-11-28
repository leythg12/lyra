# LYRA touchscreen (lyra-screen)

Full offline control of LYRA from a **GeeekPi 3.5" SPI touchscreen** (480×320, ILI9486 panel,
XPT2046/ADS7846 resistive touch) mounted on the GPIO header — no laptop, no X11/Wayland.

```
 Settings  ◀ swipe ▶  Now Playing  ◀ swipe ▶  Library        (also: bottom bar)
```

| Screen | What you can do |
|---|---|
| **Now Playing** | artwork, title / artist / album, progress (tap or drag to seek), shuffle, previous, play/pause, next, repeat (off → all → one), volume −/+ (long-press = ±20), **Jack ⇄ Bluetooth** output toggle |
| **Library** | Artists · Albums · Playlists → drill down → tap a track to play (the album/artist/playlist becomes the queue); *Play all* / *Shuffle*; **A–Z** jump; **search** with the on-screen keyboard. Lists are fetched 40 rows at a time while you scroll. |
| **Settings → Wi-Fi** | status (Wi-Fi network + signal + IP, or hotspot + connected devices, or the time left before the hotspot starts), Wi-Fi on/off, mode **Auto / Wi-Fi only / Hotspot**; *Networks*: scan (or the last scan while the hotspot is on), *Other network…* to type an SSID, password keyboard, warning before leaving hotspot mode, live result incl. "wrong password - hotspot is back"; long-press a saved network → *Forget*; *Hotspot*: on/off, name and password (view / edit with the keyboard), **QR codes** to join + open LYRA. All through lyra-core → lyra-net (docs/NETWORK.md). |
| **Settings → Bluetooth** | connected device + battery % (when the headset reports it); Bluetooth on/off; *Scan for devices*; tap a new device → **Pair → Trust → Connect** with a per-step result; tap a paired one to connect; long-press → Disconnect / Remove |
| **Settings → System** | device name + version, LYRA ID, IP address, temperature, free storage; **Restart LYRA**, **Reboot**, **Shut down**, **Calibrate touch** |

Rendered by the real UI code (headless, against lyra-core with the fake MPD/Bluetooth backends):

| Now Playing | Wi-Fi (hotspot on) | Networks (AP mode: last scan) | Hotspot |
|---|---|---|---|
| ![](screen/now-playing.png) | ![](screen/settings-wifi.png) | ![](screen/networks.png) | ![](screen/hotspot.png) |

| Join QR codes | Bluetooth | Keyboard |
|---|---|---|
| ![](screen/hotspot-qr.png) | ![](screen/settings-bluetooth.png) | ![](screen/keyboard.png) |

First start: a 4-point **touch calibration** (tap four crosses) runs once and is saved in
`/var/lib/lyra-screen/touch-calibration.json`. Recalibrate any time from *System* or with
`sudo lyra calibrate`.

## v0.4: boot, idle clock, night mode, settings

**Boot.** The kernel console never appears on the panel: `hdmi_force_hotplug=1` keeps the HDMI
framebuffer as fb0 and `fbcon=map:0` maps every console to it; the cmdline gets `quiet
loglevel=3 splash logo.nologo vt.global_cursor_default=0` (no penguins, no cursor;
`disable_splash=1` was already set). udev (`90-lyra-panel.rules`) names the panel framebuffer
`/dev/lyra-panel` and starts `lyra-splash.service`, which copies the pre-rendered RGB565 logo
(`/usr/share/lyra/splash-panel.rgb565`, made at install time by `python3 -m lyra.screen
--render-splash`) to the panel, then lyra-screen. lyra-screen shows the same logo with a loading
animation and a status line ("Starting…", "Connecting to Wi-Fi…", "Hotspot ready · name /
password", read from `/run/lyra-net/status.json`) until lyra-core answers, then cross-fades to
Now Playing (~0.4 s). If lyra-core is not healthy within 2 minutes the splash becomes an error
screen with the reason and how to reach the device (IP or hotspot name/password, console
commands); it keeps retrying. HDMI shows the Plymouth theme `lyra` and then the normal login
prompt with the Wi-Fi/hotspot info. "Verbose boot" (Settings > System) removes the quiet
tokens on the next boot.

**Shutdown / update.** When lyra-screen is stopped it draws "Shutting down…" / "Restarting…"
(from systemd's queued jobs) or, during an OTA install, "Updating…" with progress and "Do not
unplug LYRA" (from `/run/lyra-update/status.json`; touch input is ignored during the install).

**No panel.** lyra-screen has `ConditionPathExists=/dev/lyra-panel`: without the panel the unit
is skipped (no crash loop, no log spam). Connecting the panel and rebooting starts it
automatically (udev also pulls it in).

**Idle clock.** After `idle_timeout_s` (Settings > Display: 30 s - 30 min, default 2 min, or
Never) the clock screen appears: time, date, a now-playing line and a play/pause button. The
first tap anywhere else only wakes the UI. Without NTP sync the time is shown dimmed with "Time
not set". Timezone default Asia/Riyadh, changeable in Settings > Display (and the web UI).

**Night mode.** Schedule (default 22:00-07:00) and "Night mode now" (until the end of the
window). The whole UI gets a warm, dim, low-contrast filter; the clock screen turns black after
`night_off_delay_s` (30 s) without touch. Never during a video, an update, the hotspot QR code or
any open dialog.

**Backlight.** On the GeeekPi 3.5" (piscreen) board the backlight is normally hard-wired on and
the overlay exposes no `/sys/class/backlight` device (not yet checked on your unit: run
`ls /sys/class/backlight`). LYRA detects this at runtime; without a device brightness is **emulated** (dark/dim
colours; black frames still emit backlight light). If a controllable backlight is present,
Settings > Display shows a Brightness row. LYRA never uses the touch/panel pins or GPIO 18/19
(audio) for a PWM backlight hack.

**Settings tabs.** Wi-Fi (now with Country) · Bluetooth · Display · System (Software update,
Remote access (SSH), Verbose boot, Restart LYRA, Calibrate touch, Reboot, Shut down).

**Hidden section.** Five taps on the Settings tab within 3 s open the video section (the first
tap still opens Settings immediately). See docs/VIDEO.md. This is an easter egg, not access
control.

## Hardware and pins

`config.txt` gets (block `LYRA:screen`, from `pi/os/screen/config-txt-screen.snippet`):

```
dtoverlay=piscreen,speed=16000000,rotate=90
```

| Signal | GPIO |
|---|---|
| SPI0 MOSI / MISO / SCLK | 10 / 9 / 11 |
| LCD chip select (CE0) | 8 |
| Touch chip select (CE1) | 7 |
| Touch pen IRQ | 17 |
| LCD data/command | 24 |
| LCD reset | 25 |

**GPIO 18/19 are not used.** On the Pi 4 the 3.5 mm jack is driven internally (not via header
pins) unless `dtoverlay=audremap` is set — LYRA never sets it — so analog audio is unaffected.

### Deliberate differences from the original request

| Request | Implemented | Why |
|---|---|---|
| `dtoverlay=piscreen,…` **plus** `dtoverlay=ads7846,cs=1,penirq=25,…` | only `piscreen` | The piscreen overlay already registers the XPT2046 touch controller on CE1 (IRQ GPIO17). A second ads7846 overlay would claim the same chip select, and `penirq=25` collides with piscreen's LCD **reset** line (GPIO25). Orientation/scale (`swapxy`, `xmin/xmax`…) is handled by the software calibration instead. |
| `SDL_VIDEODRIVER=fbcon`, `SDL_FBDEV=/dev/fb1` | off-screen rendering, framebuffer written directly | Debian's pygame 2 is built on SDL2, which has **no fbcon driver**. lyra-screen renders into a surface in the framebuffer's pixel format (RGB565) and writes changed row bands to the device. The panel's framebuffer is auto-detected by driver name (`fb_ili9486`) because it is `/dev/fb1` with HDMI and `/dev/fb0` without. `SDL_FBDEV`/`LYRA_SCREEN_FBDEV` still override it. |
| `User=leyth` | dedicated system user `lyra-screen` (groups `video`, `input`) | A `leyth` account does not exist on the LYRA image, so the service could not start "out of the box". A dedicated user also keeps Wi-Fi rights away from the network-facing lyra-core. |
| `Requires=lyra-core.service` | `Wants=` + `After=` | With `Requires=`, a lyra-core restart would also stop the screen; with `Wants=` the screen stays up and shows *Connecting…* (retry every 5 s) as requested. |
| `sudo shutdown -h now` | `systemctl poweroff` / `reboot` / `restart` via polkit | The service runs without root and without sudo; polkit (`50-lyra.rules`) allows exactly these actions for `lyra-screen`. |
| `bluetooth.py` via bluetoothctl/D-Bus | via lyra-core's local API | lyra-core already owns BlueZ (preferred device, auto-reconnect, one sink at a time, output switching). Two owners would fight. The same endpoints serve http://lyra.local, so pairing/connecting works identically from both. |
| polkit: all `org.freedesktop.NetworkManager.*` for the screen | v0.3: the screen has **no** NetworkManager rights; only `lyra-net` gets 5 actions | One owner of network state (docs/NETWORK.md). |

## Architecture

```
 /dev/input/eventN (ADS7846) ──► touch.TouchReader ──► Calibration ──► GestureRecognizer
                                                                           │ tap / long-press / swipe / drag
 lyra-core local API (127.0.0.1:80) ◄── api_client ◄── ui.App (pygame surfaces) ──► display ──► /dev/fbN
                                         │                     │
 lyra-net (via lyra-core) ◄── wifi.py ◄──┘                     └── poller thread: /api/player every 1 s,
                                                                   /api/audio 5 s, /api/status 30 s;
                                                                   progress interpolated every 250 ms
```

* `pi/lyra/screen/__main__.py` — service entry, framebuffer/touch discovery, `--headless`, `--screenshots DIR`.
* `ui.py` — screens, overlays (keyboard, dialogs, progress, A–Z picker, calibration), event loop.
* `touch.py` — device discovery by name, evdev reader (falls back to raw `struct input_event`
  decoding if python3-evdev is missing), 4-point calibration (detects swapped/inverted axes), gestures.
* `display.py` — framebuffer discovery and dirty-band writes.
* `api_client.py`, `wifi.py`, `bluetooth.py` — lyra-core API; Wi-Fi/hotspot and Bluetooth both go through lyra-core (no nmcli/bluetoothctl in the screen process).
* `icons.py` + `assets/lucide.ttf` — **Lucide** icon font (ISC, `assets/LICENSE.lucide.txt`), subset to the glyphs used and rendered with pygame.font (tinted, scaled, cached per name/size/colour). No emoji or Unicode symbol glyphs anywhere (`tools/lint_no_emoji.py` enforces it). Regenerate with `tools/icons/build_icons.py`.

New lyra-core endpoints used by the screen (also available to http://lyra.local):
`GET /api/artists|albums?limit=&offset=&prefix=` (paging + A–Z), `POST /api/bluetooth/power`
`{on}`, and `battery` on Bluetooth devices. See docs/LOCAL_API.md.

## Resources and power

* `MemoryMax=80M` on the unit. Expected RSS ≈ 35–50 MB (Python + pygame/SDL2 + DejaVu fonts);
  **not yet measured on a Pi** — measure with `systemctl status lyra-screen` / `ps -o rss -C python3`.
* Only changed 8-row bands are written to the framebuffer, so fbtft transfers just those pages over
  SPI; during playback that is mostly the progress bar (4×/s).
* Optional idle blanking (`[screen] idle_timeout_s` in /etc/lyra/lyra.conf): stops redraws and
  slows polling to 5 s. The piscreen backlight is normally hard-wired, so blanking saves CPU, not
  backlight power.
* pygame never opens an audio device (`SDL_AUDIODRIVER=dummy`): ALSA stays with MPD.

## Installation

Included in the LYRA OS image and in `deployment/installation/install.sh` (packages
`python3-pygame python3-evdev fbset fonts-dejavu-core polkitd`). Use `install.sh --no-screen` on a
device without the panel; the choice is remembered by updates. A **reboot** is needed after the
first install so the overlay loads. Without a panel lyra-screen logs
`no SPI framebuffer found` and exits cleanly (no restart loop).

## Development

```
pip install pygame                                   # PC only
python -m lyra.screen --headless --screenshots shots --api http://127.0.0.1:8080
python -m unittest tests.test_screen                 # from pi/; UI tests need pygame
```

## Troubleshooting

| Symptom | Check |
|---|---|
| Panel stays white | overlay not loaded: `grep piscreen /boot/firmware/config.txt`, reboot; `ls /sys/class/graphics/` must show an fb whose `name` is `fb_ili9486` |
| UI shows but touch does nothing | `grep -A4 ADS7846 /proc/bus/input/devices`; `lyra logs screen` ("touch controller not found") |
| Touch lands in the wrong place | *Settings → System → Calibrate touch* or `sudo lyra calibrate` |
| "Connecting…" forever | lyra-core down: `lyra status`, `lyra logs core` |
| Wi-Fi: "Not allowed to change Wi-Fi" / "Network service is starting" | `systemctl status lyra-net`, `lyra logs net`; polkit rule for lyra-net: `ls /etc/polkit-1/rules.d/50-lyra-network.rules`, `systemctl status polkit` |
| Reboot/Shut down fails | same polkit check (`50-lyra.rules`) |
| Console text flickers on the panel | happens only without HDMI (panel = console); the UI repaints fully every 60 s. Add `quiet` to cmdline.txt to reduce kernel messages. |

**Hardware status:** none of this has been run on a physical GeeekPi panel yet. Verified in
simulation: rendering of every screen (screenshots reviewed), gestures, calibration math, nmcli
command construction/parsing, Bluetooth flows against lyra-core with the fake backend, systemd
unit syntax. Pending on hardware: overlay + touch detection, calibration, colours/orientation,
RAM, SPI refresh rate, polkit grants with the real NetworkManager.
