# LYRA networking: Wi-Fi client, built-in hotspot, captive portal

LYRA works with **no router at all**: if no known Wi-Fi is available it broadcasts its own WPA2
network `LYRA-XXXX`. A phone joins it (scan the QR code on the touchscreen), the phone's
captive-portal sheet opens the LYRA UI, and everything that does not need the internet works:
playback, library, playlists, outputs, Bluetooth, settings. Cloud sync just waits.

## Ownership

```
 touchscreen (lyra-screen) ─┐                         ┌──── nmcli ──── NetworkManager
 lyra.local web UI ─────────┼─ HTTP /api/network/* ─ lyra-core ─ unix socket ─ lyra-net (only owner)
                            │   (X-Lyra-Local + PIN)    (group lyra-net)        polkit: 5 NM actions
```

* **lyra-net** (`pi/lyra/net`, `lyra-net.service`, user `lyra-net`) is the only process that
  changes networking: mode watchdog, hotspot profile, joins with automatic fallback. polkit
  (`50-lyra-network.rules`) grants exactly: `network-control`, `settings.modify.system`,
  `enable-disable-wifi`, `wifi.scan`, `wifi.share.protected` (the last one is what the hotspot
  needs). The touchscreen lost its direct nmcli access.
* lyra-core proxies `/api/network/*` (docs/LOCAL_API.md) to `/run/lyra-net/control.sock`
  (mode 0660, group `lyra-net`; only user `lyra` is a member). Changing endpoints are POSTs and
  therefore need `X-Lyra-Local: 1` and the optional PIN, like every other setting. The hotspot
  password is only returned by `POST /api/network/hotspot/reveal`, never by a GET.

## Modes (persisted in /var/lib/lyra-net/state.json)

| Mode | Behaviour |
|---|---|
| **Auto** (default) | Known Wi-Fi first. No connection 45 s after boot (or after stopping the hotspot), or connection lost for 2 min → hotspot. While the hotspot runs, known networks are retried only when **no client is associated** for 10 min (so nobody is dropped); if that retry does not connect within 45 s the hotspot comes back. |
| **Wi-Fi only** | Never starts the hotspot by itself ("Start hotspot" still works manually). |
| **Hotspot only** | Always runs the hotspot (car, travel, offline). Joining a network from here switches the mode to Auto. |

**Radio constraint.** The Pi 4's brcmfmac chip is used as client **or** access point, never both.
Concurrent AP+STA (a virtual `uap0` interface) exists on some firmware but is unreliable
(same-channel restriction, firmware crashes) — it is **not implemented and there is no setting
for it**. Consequences:

* **Joining a network from hotspot mode drops the phone** that is connected to the hotspot. Both
  UIs warn first. lyra-net then tries the network for up to 45 s; on failure (wrong password,
  not found, timeout) it deletes the half-created profile and **restores the hotspot**, so the
  owner is never locked out. The result (`last_join`) is shown when the phone rejoins.
* **Scanning in AP mode** is refused by the driver: the last scan result is shown with its
  timestamp, and a network name can be typed (*Other network…*).

## Hotspot

* NetworkManager profile `lyra-hotspot`: mode AP, 2.4 GHz channel 6 (legal in every regulatory
  domain, including the default "world" domain of an image without a WLAN country), WPA2-PSK
  (RSN/CCMP, PMF off for brcmfmac/phone compatibility), `ipv4.method shared` at **10.42.0.1/24**
  (NetworkManager's own dnsmasq does DHCP/DNS — no hostapd or dnsmasq services), `autoconnect no`
  (lyra-net decides), IPv6 off.
* **SSID** `LYRA-XXXX` from the last two octets of the Wi-Fi MAC (the BSSID is broadcast anyway;
  the device's identity is never derived from it). **Password**: 12 characters from a 31-letter
  alphabet without look-alikes (≈ 59 bits, `secrets`), generated on first boot into
  `/var/lib/lyra-net/hotspot.json` (dir 0700, file 0600, user lyra-net). Never in the repo or the
  image: `install.sh --image` and the pi-gen stage refuse to build if it exists. SSID and password
  can be changed from the touchscreen and the web UI (SSID 1–32 bytes, password 8–63 printable
  ASCII).
* **QR codes**: `WIFI:T:WPA;S:<ssid>;P:<pass>;;` (special characters escaped) and the URL
  `http://10.42.0.1/` — touchscreen *Settings → Wi-Fi → Hotspot → Show QR code*, web UI *Device →
  Show password & QR*.

## Captive portal

* `/etc/NetworkManager/dnsmasq-shared.d/lyra-captive.conf`: `address=/#/10.42.0.1`. NM only runs
  that dnsmasq for *shared* connections, i.e. the hotspot; the Pi's own DNS and a normal home
  network are untouched.
* lyra-core answers OS connectivity checks (`/hotspot-detect.html`, `/generate_204`,
  `/connecttest.txt`, `/ncsi.txt`, Firefox/Linux checks) **and any foreign Host name** with
  `302 → http://10.42.0.1/` — but **only** for connections whose local address is 10.42.0.1 while
  lyra-net reports the hotspot active. On the home network nothing changes (unknown Host headers
  are still rejected with 421, the DNS-rebinding guard).
* iOS keeps the portal sheet open (the check never "succeeds" — there is no internet). Use LYRA
  inside it, or tap *Done → Use other network / Keep connected* and open http://10.42.0.1 in Safari.
* mDNS: avahi listens on all interfaces, so `http://lyra.local` also works on the hotspot.

## Offline behaviour

lyra-sync logs one warning when the cloud becomes unreachable, then backs off exponentially (up
to 5 min) at debug level; the UIs show a *cloud-off* icon; sync resumes by itself when the
internet is back. Nothing in the touchscreen or the local web UI loads anything from the
internet (fonts, icons and scripts are local; artwork comes from the Pi).

## v0.4 field fixes and policies

**Radio and country (bug 1).** Raspberry Pi OS soft-blocks Wi-Fi until a WLAN country is set. The
image now ships with country **SA** (pi-gen `WPA_COUNTRY`, `/etc/lyra/lyra.conf [network]
wifi_country`). `lyra-apply@wifi-country.service` runs as root before lyra-net: it sets the
regulatory domain (`raspi-config nonint do_wifi_country`, or `iw reg set` +
`cfg80211.ieee80211_regdom=` on the kernel command line so it survives reboots), runs
`rfkill unblock wifi` and then reads `/sys/class/rfkill` to make sure the radio really is
unblocked. Any failure makes the unit fail (visible in `systemctl --failed`) instead of being
ignored. lyra-net checks wlan0 at start and every tick (exists, unblocked, managed by NM); a
problem is reported as state `radio_blocked` / `unavailable` with a readable `radio_problem`
(touchscreen, web UI, `lyra-wifi status`) and the fix is re-requested at most once a minute.
Change the country in Settings > Wi-Fi (touchscreen), Device > Wi-Fi country (web) or
`sudo lyra-wifi country FR`; the user's choice wins over Imager (`country.user-set` marker).

**Joining (bug 2).** LYRA never uses `nmcli dev wifi connect`. Every network gets an explicit
profile `lyra-wifi-<name>-<hash>` whose `key-mgmt` comes from the scanned security: open (no
security section), WPA/WPA2-PSK (`wpa-psk`), WPA2/WPA3 mixed (`wpa-psk`, works with both),
WPA3-only (`sae`, PMF required). 802.1X/WEP are refused with a clear message. An existing profile
for the SSID is modified in place (no duplicates); profiles are bound to the SSID, not a BSSID,
so one network on 2.4 and 5 GHz is one profile and NM picks the band.

**Raspberry Pi Imager / cloud-init (bug 3).** Policy: *adopt, then stop netplan.*
`lyra-netplan-import.service` (root, before NetworkManager) reads `/etc/netplan/*.yaml`
(except NM's own `90-NM-*`), writes each Wi-Fi as a native LYRA keyfile (0600), moves the YAML to
`/var/lib/lyra/netplan-imported/`, deletes runtime `netplan-*` Wi-Fi profiles, writes
`/etc/cloud/cloud.cfg.d/99-lyra-disable-network-config.cfg` (`network: {config: disabled}`) so
cloud-init never regenerates it, and takes Imager's regulatory domain unless the user set one.
Result: Wi-Fi entered in Imager connects on the first boot, exactly once, with a correct profile.

**Errors (bug 4).** `last_join` belongs to one attempt; any successful connection (LYRA's or
external) clears a failed one, and the UI hides it while connected.

**External tools (bug 5).** While NM activates a connection LYRA did not start (nmtui, nmcli),
lyra-net does nothing for 120 s; when it succeeds the connection is adopted (mode `hotspot`
becomes `auto`), when it fails LYRA resumes normal behaviour. `systemctl stop lyra-net` freezes
the current state: an active hotspot stays up (the device stays reachable at 10.42.0.1 /
over HDMI) and nothing is changed until lyra-net starts again.

**Headless (bug 6).** `lyra-wifi` on the console (HDMI keyboard or SSH; uses sudo when needed):
`status`, `scan`, `join <ssid>` (password prompted, never on the command line), `forget <ssid>`,
`mode auto|wifi|hotspot`, `hotspot show` (name, password, ASCII QR code), `hotspot on|off`,
`country <CC>`. lyra-net also writes `/run/lyra-net/issue` (linked as
`/etc/issue.d/lyra.issue`), so the HDMI login prompt shows the hotspot name/password or the IP
address, refreshed on every change.

**Scan list (bug 8).** Scan in Wi-Fi mode forces a rescan (`--rescan yes`) and lists signal,
security and band(s) (2.4/5 GHz); in hotspot mode the cached list plus "Other network…" stays.

## Test on the device (not yet performed — see PROJECT_STATUS.md)

1. Flash the v0.3.0 image, boot **without** configuring Wi-Fi. After ~45 s the status bar shows
   the hotspot icon; *Settings → Wi-Fi* shows `Hotspot LYRA-XXXX`.
2. *Hotspot → Show QR code*; scan the left code with a phone → it joins; the captive sheet opens
   LYRA (else scan the right code / open http://10.42.0.1). Play a song from the phone.
3. On the touchscreen: *Networks → +* (or pick from the last scan) → home SSID → password →
   connect. The phone drops; LYRA joins the home Wi-Fi (status bar: Wi-Fi bars).
4. Repeat with a **wrong password**: within about a minute the hotspot is back and *Settings →
   Wi-Fi* shows "Last attempt: … Wrong password".
5. Check: `systemctl status lyra-net`, `lyra logs net`, `nmcli connection show lyra-hotspot`,
   `iw dev wlan0 info` (type AP), `sudo journalctl -u NetworkManager | grep dnsmasq`.
