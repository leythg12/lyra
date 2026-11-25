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
