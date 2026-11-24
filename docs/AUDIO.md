# LYRA audio & Bluetooth

Owner: Agent 4 (Audio/Bluetooth). Code: `pi/lyra/audio/`, `pi/lyra/bluetooth/`.
Config: `pi/os/mpd/mpd.conf`, `pi/os/audio/*` (install map: `pi/os/audio/INSTALL.md`).

> **Status: nothing in this document has been verified on real hardware yet.** All behaviour
> is covered by unit tests against a fake Bluetooth backend, a mocked `bluetoothctl` and a stub
> MPD. RAM/CPU/latency figures are **estimates until measured** on a Pi 4B. The hardware test
> procedure at the end has **NOT been performed**.

## 1. Stack

```
             lyra-core (Python)
   ┌──────────────────────────────────────────────┐
   │ OutputManager (lyra.audio.outputs)            │  enableoutput / disableoutput / pause
   │   ▲ events: connected / disconnected          │──────────────┐
   │ BluetoothManager (lyra.bluetooth.manager)     │              │ MPD protocol, 127.0.0.1:6600
   │   └─ BluetoothctlBackend ── bluetoothctl ─────┼──┐           ▼
   └──────────────────────────────────────────────┘  │   ┌──────────────── mpd ────────────────┐
                                                     │   │ decoders → software mixer → outputs │
                                    D-Bus (org.bluez)│   │  "analog"           "bluetooth"     │
                                                     ▼   └────┬───────────────────┬────────────┘
                                             bluetoothd        │ ALSA plughw        │ ALSA "bluealsa" PCM
                                             (BlueZ 5)          ▼                    ▼ (libasound plugin, D-Bus org.bluealsa)
                                                ▲        snd_bcm2835           bluealsad / bluealsa
                                                │        "Headphones"          (-p a2dp-source)
                                                │        3.5 mm jack                 │ SBC/AAC/… encode
                                                └──────── HCI / UART ── CYW43455 ◄───┘
                                                                         │ A2DP
                                                                         ▼ headphones / speaker
```

* Exactly one MPD output is enabled at any time. Output names `analog` and `bluetooth` are a
  contract between `mpd.conf` and `lyra.audio.outputs`.
* The `bluetooth` output uses `bluealsa:DEV=00:00:00:00:00:00,PROFILE=a2dp` — bluez-alsa's
  "most recently connected device". To make that unambiguous LYRA keeps **one audio sink
  connected at a time** (connecting a device disconnects the other sinks; a second sink that
  connects by itself while the preferred one plays is disconnected again).

## 2. Decision: bluez-alsa (not PipeWire / PulseAudio)

| | bluez-alsa | PipeWire + WirePlumber + pipewire-pulse | PulseAudio + module-bluetooth |
|---|---|---|---|
| RSS (estimate, idle, A2DP connected) | **~3–6 MB** | ~40–60 MB (3 processes) | ~15–25 MB |
| Session/user bus needed | no (system daemon) | yes (user session or hacks for system mode) | system mode discouraged upstream |
| Interface for MPD | plain ALSA PCM | pulse/pipewire output plugin | pulse output plugin |
| Policy (auto-switching sinks) | none — LYRA owns policy | WirePlumber policy (can fight LYRA) | module-switch-on-connect |
| Codecs | SBC always; AAC/aptX/LDAC if built | SBC, AAC, aptX, LDAC (if built) | SBC (AAC/aptX need patches) |

On a 1 GB Pi with a ~250 MB idle budget, bluez-alsa wins: smallest footprint, no session
manager, and LYRA's own policy (never auto-play out of the wrong speaker) is not second-guessed.
The figures above are estimates from typical reports; measure with
`ps -o rss,cmd -C bluealsad,bluetoothd,mpd` (procedure step H10).

## 3. Codecs

* bluez-alsa negotiates the codec with each sink. LYRA **never forces** a codec (`asound.conf`
  and `mpd.conf` set no `CODEC=`), so a sink that only does SBC always works.
* SBC is the baseline (≈ 328 kbit/s "high quality" bitpool 53 at 44.1 kHz).
* AAC / aptX / aptX-HD / LDAC are used only if Debian's `bluez-alsa-utils` was built with them
  (AAC needs fdk-aac, which Debian does not ship in main — so expect **SBC, possibly aptX** on
  stock Debian; to be confirmed with `bluealsactl codec` / `bluealsa-cli list-pcms` on the image).
* The negotiated codec is reported (optional) through `BluetoothManager.diagnostics()["codec"]`
  using `bluealsactl` (4.x) or `bluealsa-cli` (3.x) when present.

## 4. Volume: MPD software mixer on both outputs

`ARCHITECTURE.md §4.6` originally said "hardware mixer" for analog and "mixer from bluealsa" for
bluetooth. We use `mixer_type "software"` on **both** outputs instead:

* One volume scale (player.volume 0–100) that means the same thing on the jack and on BT, and
  survives output switches without jumps.
* bluealsa's mixer maps to AVRCP absolute volume: behaviour is device-specific (some sinks ignore
  it, some apply it twice with their own buttons, some reset it on reconnect).
* The Pi's analog hardware control is fine, but mixing hardware and software scales across
  outputs makes "fallback to analog" unpredictable in loudness.
* Cost: MPD scales samples in software (negligible CPU on a Pi 4); at very low volume a few bits
  of resolution are lost, inaudible for this use.

Consequently the analog hardware mixer is set once at boot to unity gain:
`lyra.audio.alsa.init_analog_mixer()` → `amixer -c Headphones sset PCM 0dB unmute`
(called by `OutputManager.restore()`, tolerates a missing card / missing `amixer`). The
headphones' own volume buttons keep working (sink-side volume). **Architect: please update
§4.6 to "software mixer on both outputs".**

## 5. Latency and buffers

* `audio_buffer_size 4096` KiB: decoded PCM buffer (~23 s at 44.1/16/2) absorbs SD-card stalls
  and CPU spikes from lyra-sync (SHA-256 of downloads).
* Bluetooth output: `buffer_time 500000` µs, `period_time 100000` µs. The Pi 4's CYW43455
  shares the 2.4 GHz radio between Wi-Fi and BT; bursty Wi-Fi traffic (sync downloads) causes
  BT jitter, a 0.5 s ALSA buffer keeps bluealsa fed. Added latency only matters at start/seek.
  If underruns ("ALSA underrun" in `journalctl -u mpd`) appear during downloads, raise to
  `1000000`, or prefer Ethernet / 5 GHz Wi-Fi.
* bluealsa `--keep-alive=5`: keeps the A2DP transport open for 5 s after MPD closes the PCM
  (pause, seek, track change), so sinks do not drop/re-negotiate between tracks (pops, 1–2 s gap).
* Gapless: on (MPD default + `gapless_mp3_playback yes`). Over BT, gapless holds as long as the
  PCM stays open (same format between tracks); a sample-rate change between tracks re-opens the
  PCM, which keep-alive bridges.
* Expected end-to-end BT latency (estimate): 150–250 ms (bluealsa reports `Delay:`). Irrelevant
  for music; no A/V sync requirement.

## 6. Bluetooth control: why bluetoothctl one-shot commands + polling

* `bluetoothctl` is part of `bluez` (no extra package), stdlib-only Python can drive it, and
  each command is a separate short-lived process with argument lists (`shell=False`), a timeout,
  `LC_ALL=C`, and output stripped of ANSI/prompt noise before parsing.
* Exit codes are unreliable across BlueZ versions, so every action is **verified** with `info`.
* Change detection: the manager polls `bluetoothctl devices Connected` (+ `info` of each
  connected device) every 5 s — 1–2 processes, est. 20–40 ms CPU each on a Pi 4. Alternatives:
  * `dbus-monitor`/`btmon` stream parsing — rejected: long-lived extra process, another text
    format, must be supervised; also `btmon` needs root.
  * Native D-Bus from Python — needs `python3-dbus`/`gi` (not stdlib) → rejected for v1.
  * 5 s detection latency is acceptable: when the sink vanishes MPD's write to the bluealsa PCM
    fails immediately and playback stalls; within ≤5 s LYRA pauses formally and falls back.
* BlueZ ≥ 5.65 supports `devices Connected`; older versions fall back to `devices` + `info`.
* Pairing uses `bluetoothctl --agent NoInputNoOutput pair <addr>` (Just Works) followed by
  `trust` (so the sink may reconnect by itself) and `connect`. `JustWorksRepairing=always` in
  main.conf allows re-pairing a sink that lost its keys.
* All addresses are validated with `^[0-9A-F]{2}(:[0-9A-F]{2}){5}$` (after `strip().upper()`)
  in the manager **and** again in the backend; every other argument comes from an allow-list.

## 7. Policy

| Situation | Behaviour |
|---|---|
| Boot, preference analog | analog enabled. Preferred BT device (if any) still auto-connected in background. |
| Boot, preference bluetooth, device connected | bluetooth enabled. |
| Boot, preference bluetooth, device absent | analog enabled (paused, MPD `restore_paused`), reconnect at 0 s, 5 s, 15 s, 60 s, then every 5 min; when it connects → switch to bluetooth, paused. |
| User selects bluetooth (`set_output`) | connects preferred / given device; `409 ConflictError` if none can be connected; playback continues on the new output. |
| User selects analog | analog enabled; BT device stays connected. |
| BT link lost while output = bluetooth | `on_output_lost()` first (player pauses) → if `audio.fallback_to_analog` (default) analog enabled **paused**; else stays on bluetooth paused. Preference stays bluetooth. Reconnect 5/15/60 s then every 5 min while preference = bluetooth. |
| Preferred device reconnects (by LYRA or by itself) while preference = bluetooth | if something plays (user resumed on the jack) pause first; switch to bluetooth; **stay paused**. |
| Another paired device connects by itself | never takes the output; disconnected if the preferred sink is playing. |
| User disconnects | expected: no reconnect loop (until next boot or explicit connect). |
| Forget | BlueZ `remove`, row deleted from `bt_devices`, `audio.bt_address` cleared if it was preferred. |

Note vs ARCHITECTURE §4.6 ("pause, try reconnect 3× then fall back"): we fall back to analog
**immediately (paused)** and keep reconnecting in the background, switching back automatically.
Same safety (never plays on the wrong speaker), but the jack is usable at once.

## 8. Failure handling matrix

| Failure | Detection | Handling | User-visible |
|---|---|---|---|
| No controller (hciuart failed, `disable-bt`) | `show` → "No default controller" | `AdapterUnavailable`; monitor retries quietly (warning every 5 min) | `adapter.powered=false`, BT actions → error `adapter_unavailable` |
| rfkill soft block | `PowerState: off-blocked` / `org.bluez.Error.Blocked` | `rfkill unblock bluetooth` (best effort; root needed → systemd `ExecStartPre=+`) then `power on` | same as above if still blocked |
| bluetoothd not running | D-Bus `ServiceUnknown` / "Waiting to connect" timeout | `AdapterUnavailable` | same |
| bluealsa not running | connect → `br-connection-profile-unavailable` | `ConnectionFailed` with hint | error message |
| Device not discovered / expired | `info` → "not available" | pair(): one 10 s discovery, then `DeviceNotFound` + `pair_failed` event | "put it in pairing mode and scan again" |
| Pairing refused / wrong state | `AuthenticationFailed/Rejected/Canceled` | `PairingFailed` + `pair_failed` event, nothing persisted | error |
| Out of range / switched off | `page-timeout`, `HostDown`, timeout | `ConnectionFailed`; backoff reconnect | `bluetooth.connected=false` |
| Link drop during playback | poll diff (≤5 s) | pause → fallback (see §7) | paused on jack |
| Two connects racing (BlueZ policy + LYRA) | `InProgress` | wait up to 10 s and re-verify | none |
| MPD unreachable at boot | exception from mpd client | `restore()` logs, never raises | output shown from preference |
| Event listener bug | exception in callback | logged, monitor continues | none |
| Analog card missing | `amixer` non-zero | logged, continue | analog output errors in MPD log |

## 9. Interfaces (for lyra-core / Agent 3)

```python
from lyra.bluetooth import BluetoothManager, create_backend, BluetoothError
from lyra.audio.outputs import OutputManager, ConflictError

bt = BluetoothManager(db, create_backend(config))          # config.bluetooth_backend
outputs = OutputManager(db, mpd, bt, on_output_lost=player.pause_for_output_change)
bt.add_listener(outputs.on_bluetooth_event)                 # or on_event=… in the ctor
bt.add_listener(api.broadcast_bt_event)                     # optional, for the UI
outputs.restore()                                          # before player state restore
bt.start()                                                 # non-blocking
```

* Errors: `BluetoothError` subclasses carry `.code` (`invalid_address`, `adapter_unavailable`,
  `device_not_found`, `pairing_failed`, `connection_failed`). `InvalidAddress` is also a
  `ValueError` (→ 400). `ConflictError.code == "conflict"` (→ 409).
* `OutputManager.state()` returns the `AudioState` contract plus one additive key
  `preferred_output` (the saved preference, which differs from `output` while waiting for the BT
  device).
* `BluetoothManager.diagnostics()` → `{backend, adapter:{present,powered,discovering,address,blocked}, connected, codec, preferred, monitor_running}` for `/api/diagnostics`.
* `on_output_lost` runs with the output manager's lock held, from the BT monitor thread; it must
  pause the player and return (no blocking on other threads that call the output manager).
* Fake backend for PC runs: `bluetooth_backend = fake` gives two demo audio devices and a phone.

## 10. Hardware test procedure — **NOT YET PERFORMED**

Run on a Pi 4B with the LYRA image, one pair of BT headphones (H), one BT speaker (S), wired
headphones/speaker on the jack (J). Record pass/fail + notes in `docs/TEST_REPORT.md`.

| # | Step | Expected |
|---|---|---|
| H1 | `systemctl status bluetooth bluealsa mpd lyra-core`; `ss -ltnp \| grep 6600` | all active; MPD on 127.0.0.1:6600 only (mpd.socket masked) |
| H2 | `cat /proc/asound/cards`; `amixer -c Headphones sget PCM` | card `Headphones`; PCM at 0 dB, unmuted |
| H3 | `speaker-test -D lyra_analog -c 2 -t wav -l 1` (stop lyra-core first) | clean left/right voice on J |
| H4 | Play a FLAC + MP3 + AAC(.m4a) + OGG + WAV through the UI on analog | all decode; gapless album plays without gap |
| H5 | Put H in pairing mode; UI → Bluetooth → Scan 10 s | H listed within 10 s with headphones icon; phones/PCs not listed |
| H6 | Pair H | paired+trusted+connected, becomes preferred; `bluealsactl list-pcms` shows it; note codec |
| H7 | Select bluetooth, play | sound on H only; J silent; volume slider works; H buttons work |
| H8 | During playback walk out of range (or switch H off) | within ≤5 s: player paused, output → analog, still paused; J does **not** start playing |
| H9 | Come back / switch H on | H reconnects (by itself or LYRA retry ≤ 15 s… then ≤5 min); output → bluetooth, **paused**; press play → sound on H |
| H10 | `ps -o rss,cmd -C bluealsad,bluealsa,bluetoothd,mpd`; `free -m` | record RSS (compare §2 estimates) |
| H11 | Reboot with H on | after boot output = bluetooth, paused, H connected |
| H12 | Reboot with H off; switch H on 2 min later | analog meanwhile; switches to bluetooth (paused) once H connects |
| H13 | Pair S while H connected; connect S | H disconnected, S preferred, sound on S |
| H14 | Switch H on while S is playing | H gets disconnected again; audio stays on S |
| H15 | Switch to analog in UI while playing on S | playback continues on J; S stays connected |
| H16 | Forget S | removed from list and `bluetoothctl devices Paired` |
| H17 | Set `audio.fallback_to_analog=false`; repeat H8 | paused, output stays bluetooth; reconnect resumes on H (paused) |
| H18 | Start a large lyra-sync download over Wi-Fi while playing on H for 10 min | no audible dropouts; `journalctl -u mpd` no underruns (else raise buffer_time) |
| H19 | `sudo rfkill block bluetooth`; restart lyra-core | adapter shows unavailable; after `ExecStartPre=+rfkill unblock` the adapter comes back on restart |
| H20 | Factory-reset H, pair again | re-pairing works (JustWorksRepairing) |
