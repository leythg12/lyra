"""Adopt Wi-Fi networks configured through Raspberry Pi Imager / cloud-init / netplan.

Field bug 3 (v0.3): Imager writes the Wi-Fi into cloud-init ``network-config``; cloud-init renders
netplan YAML (``/etc/netplan/50-cloud-init.yaml``) and netplan generates a NetworkManager profile
``netplan-wlan0-<SSID>`` in ``/run`` on EVERY boot. That profile came up broken ("The base network
connection was interrupted", later "key-mgmt: property is missing"), and lyra-net's joins tripped
over it.

Policy (docs/NETWORK.md): LYRA owns Wi-Fi profiles. On every boot, before NetworkManager starts,
this importer (root, ``lyra-netplan-import.service``):

1. reads every Wi-Fi access point from netplan YAML (cloud-init v2 format: ``wifis: <iface>:
   access-points: <ssid>: {password | auth: {key-management, password}, hidden}``, and
   ``regulatory-domain``);
2. writes a native NetworkManager keyfile ``lyra-wifi-<slug>.nmconnection`` (0600, explicit
   key-mgmt) for each, unless LYRA already has a profile for that SSID;
3. moves the netplan files that define Wi-Fi to ``/var/lib/lyra/netplan-imported/`` and disables
   cloud-init network rendering, so the broken profile is never generated again;
4. removes the already generated ``/run/NetworkManager/system-connections/netplan-*`` Wi-Fi
   profiles of the current boot;
5. hands an Imager-provided regulatory domain to lyra-net (``/var/lib/lyra-net/country``) if no
   country was chosen yet.

Users who set Wi-Fi in Imager are therefore connected on the first boot through LYRA's own
profile. Ethernet keeps working through NetworkManager's default DHCP profile.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import sys
import uuid as uuidlib
from dataclasses import dataclass
from pathlib import Path

from .nm import PROFILE_PREFIX, profile_name

log = logging.getLogger("lyra.net.importer")

CLOUD_CFG_DISABLE = "# LYRA: Wi-Fi is owned by lyra-net (docs/NETWORK.md); do not render netplan.\nnetwork: {config: disabled}\n"


@dataclass
class WifiEntry:
    ssid: str
    password: str | None
    key_mgmt: str | None          # wpa-psk | sae | None (open)
    hidden: bool = False


# ---- YAML (python3-yaml when available; small fallback for the cloud-init subset) --------------
def _load_yaml(text: str) -> dict:
    try:
        import yaml  # type: ignore[import-not-found]
        data = yaml.safe_load(text)
        return data if isinstance(data, dict) else {}
    except ImportError:
        return _mini_yaml(text)


def _scalar(v: str):
    v = v.strip()
    if not v:
        return None
    if v[0] in "\"'" and v[-1] == v[0] and len(v) >= 2:
        s = v[1:-1]
        return s.replace('\\"', '"').replace("\\\\", "\\") if v[0] == '"' else s.replace("''", "'")
    low = v.lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    if re.fullmatch(r"-?\d+", v):
        return int(v)
    if v.startswith("{") and v.endswith("}"):
        out = {}
        for part in v[1:-1].split(","):
            if ":" in part:
                k, _, val = part.partition(":")
                out[str(_scalar(k))] = _scalar(val)
        return out
    return v.split(" #", 1)[0].strip()


def _split_key(line: str) -> tuple[str, str]:
    """Split ``key: value`` where key may be quoted and contain ':'."""
    s = line.strip()
    if s[:1] in "\"'":
        q = s[0]
        i = 1
        while i < len(s):
            if s[i] == q and (q == "'" or s[i - 1] != "\\"):
                break
            i += 1
        key = _scalar(s[:i + 1])
        rest = s[i + 1:].lstrip()
        return str(key), rest[1:] if rest.startswith(":") else rest
    k, _, v = s.partition(":")
    return k.strip(), v


def _mini_yaml(text: str) -> dict:
    """Block-mapping subset of YAML as produced by cloud-init/netplan (maps, scalars, flow maps)."""
    root: dict = {}
    stack: list[tuple[int, dict]] = [(-1, root)]
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        line = raw.strip()
        if line.startswith("- "):
            continue                                  # sequences are not needed here
        while stack and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        key, value = _split_key(line)
        if value.strip() == "":
            child: dict = {}
            parent[key] = child
            stack.append((indent, child))
        else:
            parent[key] = _scalar(value)
    return root


# ---- parsing netplan ---------------------------------------------------------------------------
def parse_netplan(text: str) -> tuple[list[WifiEntry], str | None]:
    data = _load_yaml(text)
    net = data.get("network", data) if isinstance(data, dict) else {}
    wifis = net.get("wifis") if isinstance(net, dict) else None
    entries: list[WifiEntry] = []
    country = None
    if not isinstance(wifis, dict):
        return entries, None
    for _iface, conf in wifis.items():
        if not isinstance(conf, dict):
            continue
        rd = conf.get("regulatory-domain")
        if isinstance(rd, str) and re.fullmatch(r"[A-Za-z]{2}", rd.strip()):
            country = rd.strip().upper()
        aps = conf.get("access-points") or {}
        if not isinstance(aps, dict):
            continue
        for ssid, ap in aps.items():
            ap = ap if isinstance(ap, dict) else {}
            auth = ap.get("auth") if isinstance(ap.get("auth"), dict) else {}
            password = ap.get("password", auth.get("password"))
            password = str(password) if password is not None else None
            km_raw = str(auth.get("key-management", "")).lower()
            if km_raw in ("none", "open"):
                km = None
            elif km_raw == "sae":
                km = "sae"
            elif km_raw in ("psk", "wpa-psk", "") and password:
                km = "wpa-psk"
            elif km_raw in ("eap", "802.1x"):
                log.warning("skipping enterprise network %r (not supported)", ssid)
                continue
            else:
                km = "wpa-psk" if password else None
            entries.append(WifiEntry(str(ssid), password, km, bool(ap.get("hidden", False))))
    return entries, country


# ---- NetworkManager keyfiles -------------------------------------------------------------------
def _kf_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r").replace(";", "\\;")


def keyfile_text(e: WifiEntry, iface: str = "wlan0") -> str:
    lines = ["[connection]", f"id={profile_name(e.ssid)}", f"uuid={uuidlib.uuid4()}", "type=wifi",
             f"interface-name={iface}", "autoconnect=true", "autoconnect-priority=10",
             "autoconnect-retries=0", "", "[wifi]", "mode=infrastructure", f"ssid={_kf_escape(e.ssid)}",
             f"hidden={'true' if e.hidden else 'false'}", ""]
    if e.key_mgmt:
        lines += ["[wifi-security]", f"key-mgmt={e.key_mgmt}", f"psk={_kf_escape(e.password or '')}"]
        if e.key_mgmt == "sae":
            lines.append("pmf=3")
        lines.append("")
    lines += ["[ipv4]", "method=auto", "", "[ipv6]", "addr-gen-mode=default", "method=auto", ""]
    return "\n".join(lines)


def existing_lyra_ssids(nm_dir: Path) -> set[str]:
    ssids = set()
    for f in nm_dir.glob(f"{PROFILE_PREFIX}*.nmconnection"):
        try:
            for line in f.read_text(encoding="utf-8").splitlines():
                if line.startswith("ssid="):
                    ssids.add(line[5:].replace("\\;", ";").replace("\\n", "\n").replace("\\\\", "\\"))
        except OSError:
            continue
    return ssids


def write_keyfile(nm_dir: Path, e: WifiEntry) -> Path:
    nm_dir.mkdir(parents=True, exist_ok=True)
    path = nm_dir / f"{profile_name(e.ssid)}.nmconnection"
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(keyfile_text(e))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return path


# ---- the import ------------------------------------------------------------------------------
def run_import(netplan_dir: Path, nm_dir: Path, run_nm_dir: Path, archive_dir: Path,
               cloud_cfg_dir: Path, country_file: Path | None) -> dict:
    summary = {"imported": [], "skipped": [], "archived": [], "removed_runtime": [], "country": None}
    have = existing_lyra_ssids(nm_dir)
    found_country = None
    for yml in sorted(netplan_dir.glob("*.yaml")) if netplan_dir.is_dir() else []:
        if yml.name.startswith("90-NM-"):
            continue        # NetworkManager's own netplan backend files: NM owns them, never touch
        try:
            entries, cc = parse_netplan(yml.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            log.warning("cannot read %s: %s", yml, e)
            continue
        if not entries and cc is None:
            continue
        found_country = found_country or cc
        for e in entries:
            if e.ssid in have:
                summary["skipped"].append(e.ssid)
                continue
            write_keyfile(nm_dir, e)
            have.add(e.ssid)
            summary["imported"].append(e.ssid)
            log.info("imported Wi-Fi %r from %s as a LYRA profile", e.ssid, yml.name)
        if entries:
            archive_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(archive_dir, 0o700)
            dest = archive_dir / yml.name
            shutil.move(str(yml), str(dest))
            os.chmod(dest, 0o600)
            summary["archived"].append(yml.name)
    if summary["archived"]:
        cloud_cfg_dir.mkdir(parents=True, exist_ok=True)
        (cloud_cfg_dir / "99-lyra-disable-network-config.cfg").write_text(CLOUD_CFG_DISABLE, encoding="utf-8")
    for f in sorted(run_nm_dir.glob("netplan-*.nmconnection")) if run_nm_dir.is_dir() else []:
        try:
            text = f.read_text(encoding="utf-8")
        except OSError:
            continue
        if "type=wifi" in text or "type=802-11-wireless" in text:
            f.unlink(missing_ok=True)
            summary["removed_runtime"].append(f.name)
    if found_country and country_file is not None:
        try:
            current = country_file.read_text(encoding="ascii").strip() if country_file.exists() else ""
        except OSError:
            current = ""
        marker = country_file.with_name("country.user-set")
        if not marker.exists():
            country_file.parent.mkdir(parents=True, exist_ok=True)
            country_file.write_text(found_country + "\n", encoding="ascii")
            summary["country"] = found_country
            if current != found_country:
                log.info("Wi-Fi country %s taken from Raspberry Pi Imager", found_country)
    return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="lyra.net.importer")
    ap.add_argument("--netplan-dir", default="/etc/netplan")
    ap.add_argument("--nm-dir", default="/etc/NetworkManager/system-connections")
    ap.add_argument("--run-nm-dir", default="/run/NetworkManager/system-connections")
    ap.add_argument("--archive-dir", default="/var/lib/lyra/netplan-imported")
    ap.add_argument("--cloud-cfg-dir", default="/etc/cloud/cloud.cfg.d")
    ap.add_argument("--country-file", default="/var/lib/lyra-net/country")
    args = ap.parse_args(argv)
    logging.basicConfig(level="INFO", format="%(levelname)s %(name)s: %(message)s", stream=sys.stderr)
    s = run_import(Path(args.netplan_dir), Path(args.nm_dir), Path(args.run_nm_dir), Path(args.archive_dir),
                   Path(args.cloud_cfg_dir), Path(args.country_file) if args.country_file else None)
    print(json.dumps({k: v for k, v in s.items()}))           # no passwords in the summary
    return 0


if __name__ == "__main__":
    sys.exit(main())
