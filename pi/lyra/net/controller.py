"""lyra-net network controller: the ONE owner of Wi-Fi state (client vs hotspot).

Modes (persisted):
  auto     (default) - use known Wi-Fi; start the hotspot if no network connects within 45 s of
           boot (or of stopping the hotspot), or if the connection is lost for 2 min.
  client   - never start the hotspot automatically.
  hotspot  - always run the hotspot.

Radio constraint: the Pi 4's brcmfmac chip is EITHER client OR access point here (AP+STA
concurrency is not used - see docs/NETWORK.md). Consequences:
  * While the hotspot runs in auto mode, known networks are retried only when NO client is
    associated to the hotspot (idle for 10 min): retrying then cannot drop anybody. If the retry
    does not connect within 45 s the hotspot comes back.
  * Joining a network from hotspot mode drops the hotspot; if the join fails (wrong password,
    not found, timeout) the hotspot is restored automatically, so the owner is never locked out.
  * Scanning in AP mode is usually refused by the driver: the last scan result (with its
    timestamp) is returned instead, and an SSID can be typed in by hand.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .nm import (HOTSPOT_IP, NM, Network, NmError, Observation, validate_psk, validate_ssid,
                 validate_uuid)

log = logging.getLogger("lyra.net")

MODES = ("auto", "client", "hotspot")
BOOT_GRACE_S = 45.0          # wait for a known network after boot / after stopping the hotspot
LOST_GRACE_S = 120.0         # connection lost this long -> hotspot (auto)
IDLE_RETRY_S = 600.0         # hotspot without clients this long -> retry known networks (auto)
EXTERNAL_GRACE_S = 120.0     # after an activation started outside LYRA (nmtui/nmcli) failed
RADIO_FIX_INTERVAL_S = 60.0  # re-run the privileged radio/country fix at most this often
DEFAULT_COUNTRY = "SA"
PASSWORD_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"   # no 0/o/1/l/i: easy to type on a phone
PASSWORD_LENGTH = 12


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def generate_password(length: int = PASSWORD_LENGTH) -> str:
    return "".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(length))


def default_ssid(mac: str | None) -> str:
    """``LYRA-XXXX`` from the last two octets of the Wi-Fi MAC (the BSSID is broadcast anyway);
    random if the MAC is unknown, so two LYRAs never clash by construction."""
    hexdigits = "".join(c for c in (mac or "") if c in "0123456789abcdefABCDEF")
    suffix = hexdigits[-4:].upper() if len(hexdigits) >= 4 else secrets.token_hex(2).upper()
    return f"LYRA-{suffix}"


def read_mac(device: str = "wlan0") -> str | None:
    try:
        return Path(f"/sys/class/net/{device}/address").read_text(encoding="ascii").strip()
    except OSError:
        return None


def wifi_qr_payload(ssid: str, password: str) -> str:
    """``WIFI:T:WPA;S:<ssid>;P:<pass>;;`` with the special characters escaped."""
    def esc(s: str) -> str:
        return "".join("\\" + c if c in '\\;,:"' else c for c in s)
    return f"WIFI:T:WPA;S:{esc(ssid)};P:{esc(password)};;"


def valid_country(cc: str) -> bool:
    return isinstance(cc, str) and len(cc) == 2 and cc.isascii() and cc.isalpha() and cc.isupper() and cc != "00"


def radio_problem(obs: Observation) -> str | None:
    """Why Wi-Fi cannot work at all right now, or None."""
    rf = obs.extra.get("rfkill") or {}
    if rf.get("hard_blocked"):
        return "Wi-Fi radio switched off by hardware (rfkill hard block)"
    if rf.get("soft_blocked"):
        return "Wi-Fi radio blocked (rfkill) - usually no Wi-Fi country set"
    if not obs.device:
        return "No Wi-Fi interface (wlan0 missing)" if rf.get("present") is False and "rfkill" in obs.extra \
            else "Wi-Fi unavailable (wlan0 not found)"
    if obs.device_state == "unmanaged":
        return "wlan0 is not managed by NetworkManager"
    if obs.device_state == "unavailable" and obs.radio_on:
        return "Wi-Fi unavailable (driver/firmware not ready or radio blocked)"
    return None


def _no_system(argv: list[str]) -> None:
    raise RuntimeError("no system runner configured")


class NetError(Exception):
    def __init__(self, message: str, code: str = "network_error"):
        super().__init__(message)
        self.code = code


class Store:
    """Persistent lyra-net state: ``<dir>/state.json`` (mode, scan cache, last join) and
    ``<dir>/hotspot.json`` (SSID + password), both 0600 in a 0700 directory."""

    def __init__(self, directory: Path):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.dir, 0o700)
        except OSError:
            pass

    def _read(self, name: str) -> dict:
        try:
            data = json.loads((self.dir / name).read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write(self, name: str, data: dict) -> None:
        fd, tmp = tempfile.mkstemp(dir=str(self.dir), prefix=".tmp-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.dir / name)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    def state(self) -> dict:
        return self._read("state.json")

    def save_state(self, data: dict) -> None:
        self._write("state.json", data)

    def hotspot(self, mac: str | None) -> dict:
        """Hotspot credentials; generated on first use (first boot), never shipped in an image."""
        data = self._read("hotspot.json")
        try:
            validate_ssid(data.get("ssid"))
            validate_psk(data.get("password"))
            return data
        except NmError:
            data = {"ssid": default_ssid(mac), "password": generate_password(), "created_at": utc_now()}
            self._write("hotspot.json", data)
            log.info("generated hotspot credentials for %s", data["ssid"])
            return data

    def save_hotspot(self, data: dict) -> None:
        self._write("hotspot.json", data)


@dataclass
class _Join:
    ssid: str
    started: float
    had_hotspot: bool


class NetController:
    def __init__(self, nm: NM, store: Store, *, clock: Callable[[], float] = time.monotonic,
                 threaded: bool = True, mac: str | None = None, default_country: str = DEFAULT_COUNTRY,
                 system: Callable[[list[str]], None] | None = None, public_dir: Path | None = None):
        self.nm = nm
        self.store = store
        self.clock = clock
        self.threaded = threaded
        self.lock = threading.RLock()
        st = store.state()
        self.mode: str = st.get("mode") if st.get("mode") in MODES else "auto"
        self.last_scan: dict = st.get("last_scan") or {"at": None, "networks": []}
        self.last_join: dict | None = st.get("last_join")
        self.creds = store.hotspot(mac)
        self.started = clock()
        self.wait_since: float | None = self.started
        self.wait_limit = BOOT_GRACE_S
        self.manual_hotspot = False          # "Start hotspot now" (session override)
        self.was_connected = False
        self.idle_since: float | None = None
        self.joining: _Join | None = None
        self.last_obs: Observation | None = None
        self.last_error: str | None = None
        self._profile_ready = False
        # Field bug 5: activations started outside LYRA (nmtui, nmcli) are left alone.
        self.external_since: float | None = None
        self.external_name: str | None = None
        # Field bug 1: the radio can be rfkill-blocked (no WLAN country) or missing/unmanaged.
        self.radio_problem: str | None = None
        self._last_radio_fix = -1e9
        cc = st.get("country")
        if not (isinstance(cc, str) and valid_country(cc)):
            # first boot: the netplan importer may already have taken Imager's country
            try:
                cc = (store.dir / "country").read_text(encoding="ascii").strip().upper()
            except OSError:
                cc = ""
        self.country: str = cc if valid_country(cc) else default_country
        self.system = system or _no_system
        self.public_dir = public_dir
        self._public_cache: tuple | None = None
        self._write_country_file()

    # ---- persistence ------------------------------------------------------------------------
    def _persist(self) -> None:
        self.store.save_state({"mode": self.mode, "last_scan": self.last_scan, "last_join": self.last_join,
                               "country": self.country})

    # ---- hotspot primitives ----------------------------------------------------------------
    def _hotspot_up(self, obs: Observation) -> None:
        if not self._profile_ready:
            self.nm.ensure_hotspot(self.creds["ssid"], self.creds["password"], obs.device)
            self._profile_ready = True
        log.info("starting hotspot %s", self.creds["ssid"])
        self.nm.hotspot_up()
        self.idle_since = None

    def _hotspot_down(self, reason: str) -> None:
        log.info("stopping hotspot (%s)", reason)
        self.nm.hotspot_down()
        self.wait_since, self.wait_limit = self.clock(), BOOT_GRACE_S

    # ---- the state machine -----------------------------------------------------------------
    def want_hotspot(self, obs: Observation, now: float) -> bool:
        if self.manual_hotspot or self.mode == "hotspot":
            return True
        if self.mode == "client":
            return False
        # auto
        if obs.client_connected:
            return False
        if obs.hotspot_active:
            if self._idle_retry_due(obs, now):
                log.info("hotspot idle (no clients) - retrying known networks")
                self.idle_since = None
                return False
            return True
        if self.wait_since is None:
            self.wait_since, self.wait_limit = now, BOOT_GRACE_S
        return now - self.wait_since >= self.wait_limit

    def _idle_retry_due(self, obs: Observation, now: float) -> bool:
        clients = self.nm.station_count(obs.device) if obs.device else None
        if clients is None or clients > 0:          # unknown counts as "maybe clients": never drop them
            self.idle_since = None
            return False
        if self.idle_since is None:
            self.idle_since = now
            return False
        if now - self.idle_since < IDLE_RETRY_S:
            return False
        try:
            return bool(self.nm.saved_wifi())
        except NmError:
            return False

    def tick(self) -> None:
        """One watchdog iteration (every 5 s from the daemon; driven by a fake clock in tests)."""
        with self.lock:
            if self.joining:
                return
            now = self.clock()
            try:
                obs = self.nm.observe()
            except NmError as e:
                self.last_error = str(e)
                return
            self.last_obs = obs
            self.radio_problem = radio_problem(obs)
            if self.radio_problem:
                self._fix_radio(now)
                self._write_public(obs)
                return
            if not obs.radio_on:
                self._write_public(obs)
                return
            if self._external_activation(obs, now):
                self._write_public(obs)
                return
            if obs.client_connected:
                self.was_connected, self.wait_since = True, None
                self.manual_hotspot = False if self.external_name else self.manual_hotspot
                if self.last_join and not self.last_join.get("ok"):
                    # Field bug 4: a successful connection (by LYRA or anyone) clears old errors.
                    self.last_join = None
                    self._persist()
            elif self.was_connected and not obs.hotspot_active:
                self.was_connected = False
                self.wait_since, self.wait_limit = now, LOST_GRACE_S
                log.info("Wi-Fi connection lost - hotspot in %.0f s unless it comes back", LOST_GRACE_S)
            want = self.want_hotspot(obs, now)
            try:
                if want and not obs.hotspot_active:
                    self._hotspot_up(obs)
                elif not want and obs.hotspot_active:
                    self._hotspot_down("not needed")
                self.last_error = None
            except NmError as e:
                self.last_error = str(e)
                log.warning("hotspot change failed: %s", e)
            self._write_public(self.last_obs or obs)

    def _external_activation(self, obs: Observation, now: float) -> bool:
        """True while LYRA must keep its hands off wlan0 because someone else (nmtui, nmcli, a
        script) is activating a client connection. A successful external activation is adopted:
        the profile is simply a known network from then on, and hotspot-only mode switches to
        Auto so LYRA does not tear the new connection down again."""
        if self.joining:
            return False
        connecting = obs.device_state in ("connecting", "prepare", "config", "need-auth", "ip-config",
                                          "ip-check", "secondaries") and not obs.hotspot_active
        if connecting:
            if self.external_since is None:
                log.info("Wi-Fi activation of %r started outside LYRA - not interfering", obs.active_name)
            self.external_since, self.external_name = now, obs.active_name
            return True
        if self.external_since is None:
            return False
        if obs.client_connected:
            log.info("adopted externally activated network %r", obs.active_name)
            if self.mode == "hotspot":
                self.mode = "auto"
                self._persist()
            self.manual_hotspot = False
            self.external_since = self.external_name = None
            return False
        if now - self.external_since < EXTERNAL_GRACE_S:
            return True                       # it failed: give the user time to retry before fallback
        self.external_since = self.external_name = None
        self.wait_since, self.wait_limit = now, BOOT_GRACE_S
        return False

    # ---- radio / country (field bug 1) --------------------------------------------------------
    def _fix_radio(self, now: float) -> None:
        if now - self._last_radio_fix < RADIO_FIX_INTERVAL_S:
            return
        self._last_radio_fix = now
        log.warning("%s - requesting the privileged radio/country fix", self.radio_problem)
        try:
            self.system(["systemctl", "start", "--no-block", "lyra-apply@wifi-country.service"])
        except Exception as e:  # noqa: BLE001
            log.error("could not start lyra-apply@wifi-country: %s", e)

    def _write_country_file(self, user_set: bool = False) -> None:
        """``<state>/country`` is read by the root helper ``lyra-apply@wifi-country`` (atomic
        replace: the file may have been created by root during the first-boot import)."""
        try:
            tmp = self.store.dir / ".country.tmp"
            tmp.write_text(self.country + "\n", encoding="ascii")
            os.chmod(tmp, 0o644)
            os.replace(tmp, self.store.dir / "country")
            if user_set:
                (self.store.dir / "country.user-set").write_text("1\n", encoding="ascii")
        except OSError as e:
            log.warning("could not write the country file: %s", e)

    def set_country(self, country: str) -> dict:
        cc = (country or "").strip().upper()
        if not valid_country(cc):
            raise NetError("Country must be a two-letter ISO 3166 code, e.g. SA, FR, US", "validation_failed")
        with self.lock:
            self.country = cc
            self._persist()
            self._write_country_file(user_set=True)
            self._last_radio_fix = -1e9
        try:
            self.system(["systemctl", "start", "--no-block", "lyra-apply@wifi-country.service"])
        except Exception as e:  # noqa: BLE001
            raise NetError(f"could not apply the country: {e}", "unavailable") from None
        return self.status()

    # ---- console / splash information (field bug 6) ------------------------------------------
    def _write_public(self, obs: Observation | None) -> None:
        """``<public_dir>/issue`` (shown by the HDMI login prompt via /etc/issue.d) and
        ``status.json`` (boot splash / error screen). They contain the hotspot password: the
        device's own console and screen are trusted, like the password printed on a router."""
        if self.public_dir is None or obs is None:
            return
        hs_on = obs.hotspot_active
        ip = HOTSPOT_IP if hs_on else (self.nm.ip_address(obs.device) if obs.client_connected else None)
        key = (hs_on, obs.client_connected, obs.active_name, ip, self.radio_problem, self.creds["ssid"],
               self.creds["password"], self.mode)
        if key == self._public_cache:
            return
        self._public_cache = key
        lines = ["", "  LYRA music player"]
        if self.radio_problem:
            lines.append(f"  Wi-Fi: {self.radio_problem}")
        elif hs_on:
            lines += [f"  Hotspot: {self.creds['ssid']}   password: {self.creds['password']}",
                      f"  Open:    http://{HOTSPOT_IP}/  (or http://lyra.local/)"]
        elif obs.client_connected:
            lines += [f"  Wi-Fi: {obs.active_name}", f"  Open:  http://{ip or 'lyra.local'}/  (or http://lyra.local/)"]
        else:
            lines.append("  Wi-Fi: not connected")
        lines += ["  Console tool: lyra-wifi status | scan | join <ssid> | hotspot show", "", ""]
        data = {"state": "radio_blocked" if self.radio_problem else "hotspot" if hs_on else
                "client" if obs.client_connected else "disconnected",
                "radio_problem": self.radio_problem, "ssid": obs.active_name if obs.client_connected else None,
                "ip": ip, "mode": self.mode,
                "hotspot": {"active": hs_on, "ssid": self.creds["ssid"], "password": self.creds["password"],
                            "url": f"http://{HOTSPOT_IP}/"}}
        try:
            self.public_dir.mkdir(parents=True, exist_ok=True)
            for name, text in (("issue", "\n".join(lines)), ("status.json", json.dumps(data))):
                tmp = self.public_dir / f".{name}.tmp"
                tmp.write_text(text, encoding="utf-8")
                os.chmod(tmp, 0o644)
                os.replace(tmp, self.public_dir / name)
        except OSError as e:
            log.debug("could not write public status: %s", e)

    # ---- commands ---------------------------------------------------------------------------
    def set_mode(self, mode: str) -> dict:
        if mode not in MODES:
            raise NetError("mode must be auto, client or hotspot", "validation_failed")
        with self.lock:
            self.mode = mode
            if mode != "hotspot":
                self.manual_hotspot = False
            self.wait_since, self.wait_limit = self.clock(), BOOT_GRACE_S
            self._persist()
        self.tick()
        return self.status()

    def start_hotspot(self) -> dict:
        with self.lock:
            self.manual_hotspot = True
        self.tick()
        return self.status()

    def stop_hotspot(self) -> dict:
        with self.lock:
            if self.mode == "hotspot":
                raise NetError("Hotspot-only mode: switch the mode to Auto or Client to stop the hotspot",
                               "conflict")
            self.manual_hotspot = False
            obs = self.last_obs or self.nm.observe()
            if obs.hotspot_active:
                self._hotspot_down("stopped by user")
        self.tick()
        return self.status()

    def set_radio(self, on: bool) -> dict:
        self.nm.set_radio(bool(on))
        with self.lock:
            self.wait_since, self.wait_limit = self.clock(), BOOT_GRACE_S
        self.tick()
        return self.status()

    def configure_hotspot(self, ssid: str | None = None, password: str | None = None) -> dict:
        with self.lock:
            new = dict(self.creds)
            if ssid is not None:
                new["ssid"] = validate_ssid(ssid.strip())
            if password is not None:
                new["password"] = validate_psk(password)
            new["updated_at"] = utc_now()
            obs = self.nm.observe()
            self.nm.ensure_hotspot(new["ssid"], new["password"], obs.device)
            self.store.save_hotspot(new)
            self.creds, self._profile_ready = new, True
            if obs.hotspot_active:            # apply now (clients must reconnect with the new credentials)
                self.nm.hotspot_down()
                self.nm.hotspot_up()
        return self.status()

    def reveal(self) -> dict:
        c = self.creds
        return {"ssid": c["ssid"], "password": c["password"], "qr_payload": wifi_qr_payload(c["ssid"], c["password"]),
                "urls": [f"http://{HOTSPOT_IP}/", "http://lyra.local/"], "ip": HOTSPOT_IP}

    def scan(self) -> dict:
        with self.lock:
            obs = self.nm.observe()
            if obs.hotspot_active:
                # brcmfmac refuses to scan while it is an access point: never drop clients for a scan.
                return {**self.last_scan, "cached": True,
                        "reason": "Scanning is not possible while the hotspot is on - showing the last scan"}
            try:
                nets = self.nm.scan_results(rescan=True)        # waits for the scan to finish
            except NmError as e:
                log.info("rescan refused (%s) - using NetworkManager's current list", e)
                nets = self.nm.scan_results()
            saved = {s["ssid"]: s["uuid"] for s in self._saved()}
            for n in nets:
                if n.ssid in saved:
                    n.saved, n.uuid = True, saved[n.ssid]
            self.last_scan = {"at": utc_now(), "networks": [n.to_json() for n in nets]}
            self._persist()
            return {**self.last_scan, "cached": False}

    def _saved(self) -> list[dict]:
        try:
            return self.nm.saved_wifi()
        except NmError:
            return []

    def forget(self, uuid: str) -> dict:
        validate_uuid(uuid)
        self.nm.delete(uuid)
        return self.status()

    def join(self, ssid: str | None = None, password: str | None = None, uuid: str | None = None) -> dict:
        """Connect to a network. Returns immediately; the result appears in ``status()["last_join"]``.
        From hotspot mode this drops the hotspot - restored automatically on failure."""
        if uuid:
            validate_uuid(uuid)
            saved = {s["uuid"]: s["ssid"] for s in self._saved()}
            ssid = saved.get(uuid, ssid or "saved network")
        else:
            ssid = validate_ssid(ssid)
            if password:
                validate_psk(password)
        with self.lock:
            if self.joining:
                raise NetError(f"Already connecting to {self.joining.ssid}", "conflict")
            obs = self.nm.observe()
            self.joining = _Join(ssid, self.clock(), obs.hotspot_active)
            self.manual_hotspot = False
            self.last_join = None             # a new attempt replaces the previous result
        drops = self.joining.had_hotspot
        if self.threaded:
            threading.Thread(target=self._join_worker, args=(ssid, password, uuid, obs), name="lyra-net-join",
                             daemon=True).start()
        else:
            self._join_worker(ssid, password, uuid, obs)
        return {"status": "connecting", "ssid": ssid, "drops_connection": drops,
                "fallback": "hotspot" if drops else None}

    def _join_worker(self, ssid: str, password: str | None, uuid: str | None, obs: Observation) -> None:
        join = self.joining
        assert join is not None
        before = {s["uuid"] for s in self._saved()}
        ok, error = False, None
        try:
            if join.had_hotspot:
                self.nm.hotspot_down()
            if uuid:
                self.nm.connect_saved(uuid)
            else:
                scanned = next((n for n in self.last_scan.get("networks", []) if n.get("ssid") == ssid), None)
                security = scanned.get("security", "") if scanned else None
                self.nm.connect_new(ssid, password, obs.device, security=security, hidden=scanned is None)
            ok = True
        except NmError as e:
            error = str(e)
        finally:
            with self.lock:
                if ok:
                    log.info("joined %s", ssid)
                    if self.mode == "hotspot":         # the owner chose a network: leave hotspot-only mode
                        self.mode = "auto"
                    self.was_connected, self.wait_since = True, None
                else:
                    log.warning("joining %s failed: %s", ssid, error)
                    for s in self._saved():            # do not keep a profile with a wrong password
                        if s["uuid"] not in before:
                            try:
                                self.nm.delete(s["uuid"])
                            except NmError:
                                pass
                    if join.had_hotspot or self.mode == "hotspot":
                        try:
                            current = self.nm.observe()
                            self._hotspot_up(current)
                        except NmError as e:
                            log.error("could not restore the hotspot: %s", e)
                    else:
                        self.wait_since, self.wait_limit = self.clock(), BOOT_GRACE_S
                self.last_join = {"ssid": ssid, "ok": ok, "error": error, "at": utc_now(),
                                  "fell_back_to_hotspot": (not ok) and join.had_hotspot}
                self.joining = None
                self._persist()

    # ---- status -----------------------------------------------------------------------------
    def status(self) -> dict:
        with self.lock:
            try:
                obs = self.nm.observe()
                self.last_obs = obs
            except NmError as e:
                return {"available": False, "error": str(e), "mode": self.mode, "state": "unavailable",
                        "hotspot": {"active": False, "ssid": self.creds["ssid"], "ip": HOTSPOT_IP},
                        "joining": None, "last_join": self.last_join, "last_scan_at": self.last_scan.get("at")}
            ssid = signal = None
            if obs.client_connected:
                state = "client"
                try:
                    cur = next((n for n in self.nm.scan_results() if n.in_use), None)
                    ssid, signal = (cur.ssid, cur.signal) if cur else (obs.active_name, None)
                except NmError:
                    ssid = obs.active_name
            elif obs.hotspot_active:
                state = "hotspot"
            elif self.radio_problem or radio_problem(obs):
                state = "radio_blocked" if (obs.extra.get("rfkill") or {}).get("soft_blocked") or \
                    (obs.extra.get("rfkill") or {}).get("hard_blocked") else "unavailable"
            elif self.joining or obs.device_state == "connecting":
                state = "connecting"
            elif not obs.radio_on:
                state = "off"
            elif not obs.device:
                state = "unavailable"
            else:
                state = "disconnected"
            clients = self.nm.station_count(obs.device) if (obs.hotspot_active and obs.device) else None
            fallback_in = None
            if self.mode == "auto" and state == "disconnected" and self.wait_since is not None:
                fallback_in = max(0, int(self.wait_limit - (self.clock() - self.wait_since)))
            return {
                "available": True, "mode": self.mode, "state": state, "radio_on": obs.radio_on,
                "device": obs.device, "ssid": ssid, "signal": signal,
                "ip": HOTSPOT_IP if obs.hotspot_active else self.nm.ip_address(obs.device),
                "hotspot": {"active": obs.hotspot_active, "ssid": self.creds["ssid"], "ip": HOTSPOT_IP,
                            "clients": clients, "manual": self.manual_hotspot},
                "hotspot_fallback_in_s": fallback_in,
                "joining": ({"ssid": self.joining.ssid, "seconds": int(self.clock() - self.joining.started)}
                            if self.joining else None),
                "last_join": self._visible_last_join(obs),
                "last_scan_at": self.last_scan.get("at"),
                "saved": [{"ssid": s["ssid"], "uuid": s["uuid"], "origin": s.get("origin", "nm")}
                          for s in self._saved()],
                "error": self.last_error,
                "radio": obs.extra.get("rfkill"),
                "radio_problem": self.radio_problem,
                "country": {"configured": self.country, "kernel": self.nm.regdomain()},
                "external_activation": self.external_name if self.external_since is not None else None,
            }

    def _visible_last_join(self, obs: Observation) -> dict | None:
        """The last attempt as the UI should describe it now: errors vanish once connected, and
        "the hotspot is back" is only claimed while the hotspot really is on."""
        lj = self.last_join
        if not lj:
            return None
        if not lj.get("ok") and obs.client_connected:
            return None
        lj = dict(lj)
        lj["fell_back_to_hotspot"] = bool(lj.get("fell_back_to_hotspot")) and obs.hotspot_active
        return lj

    def handle(self, op: str, args: dict[str, Any]) -> Any:
        """Socket protocol entry point (lyra.net.server)."""
        ops: dict[str, Callable[..., Any]] = {
            "status": self.status, "scan": self.scan, "join": self.join, "forget": self.forget,
            "set_mode": self.set_mode, "hotspot_start": self.start_hotspot, "hotspot_stop": self.stop_hotspot,
            "hotspot_config": self.configure_hotspot, "hotspot_reveal": self.reveal, "radio": self.set_radio,
            "set_country": self.set_country,
        }
        fn = ops.get(op)
        if fn is None:
            raise NetError(f"unknown operation {op!r}", "bad_request")
        allowed = {"join": {"ssid", "password", "uuid"}, "forget": {"uuid"}, "set_mode": {"mode"},
                   "hotspot_config": {"ssid", "password"}, "radio": {"on"},
                   "set_country": {"country"}}.get(op, set())
        extra = set(args) - allowed
        if extra:
            raise NetError(f"unexpected arguments: {sorted(extra)}", "validation_failed")
        return fn(**args)
