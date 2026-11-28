"""Privileged helper: ``python3 -m lyra.sys.apply <what>`` run as root by ``lyra-apply@<what>.service``.

Unprivileged LYRA services never get root. They write a small JSON request and start this unit
through polkit (users ``lyra`` and ``lyra-net``, verb ``start`` on ``lyra-apply@*.service`` only).
Everything read here is validated again - the request file is untrusted input.

what            request (default location)                               effect
wifi-country    /var/lib/lyra-net/country  (two letters, default SA)     regulatory domain (now + boot), rfkill unblock wifi
boot-verbose    /var/lib/lyra/system-requests/boot-verbose.json          quiet/splash vs. full boot log (next boot)
ssh             /var/lib/lyra/system-requests/ssh.json                   sshd on/off, key/password login, authorized_keys
timezone        /var/lib/lyra/system-requests/timezone.json              timedatectl set-timezone

Exit status is non-zero when the change could not be applied (the unit then shows as failed and
the UI reports it) - field bug 1: a silently ignored rfkill failure left the radio dead.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable, Sequence

Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]

REQ_DIR = Path("/var/lib/lyra/system-requests")
COUNTRY_FILE = Path("/var/lib/lyra-net/country")
RFKILL_SYSFS = Path("/sys/class/rfkill")
SSHD_DROPIN = Path("/etc/ssh/sshd_config.d/50-lyra.conf")
DEFAULT_COUNTRY = "SA"
QUIET_TOKENS = ("quiet", "loglevel=3", "splash", "logo.nologo", "vt.global_cursor_default=0",
                "plymouth.ignore-serial-consoles")
KEY_RE = re.compile(r"^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)|sk-ssh-ed25519@openssh\.com|"
                    r"sk-ecdsa-sha2-nistp256@openssh\.com) [A-Za-z0-9+/]{40,}={0,3}( [^\r\n]{0,200})?$")


class ApplyError(Exception):
    pass


def _run(argv: Sequence[str]) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(list(argv), capture_output=True, text=True, timeout=60,
                          env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"})


def boot_dir() -> Path:
    return Path("/boot/firmware") if Path("/boot/firmware/cmdline.txt").exists() else Path("/boot")


def read_request(name: str, req_dir: Path = REQ_DIR) -> dict:
    p = req_dir / f"{name}.json"
    try:
        if p.stat().st_size > 64 * 1024:
            raise ApplyError(f"{p} too large")
        data = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ApplyError(f"no request {p}") from None
    except ValueError as e:
        raise ApplyError(f"invalid request {p}: {e}") from None
    if not isinstance(data, dict):
        raise ApplyError(f"invalid request {p}")
    return data


# ---- cmdline.txt -------------------------------------------------------------------------------
def edit_cmdline(text: str, add: Sequence[str] = (), remove: Sequence[str] = (),
                 remove_prefixes: Sequence[str] = ()) -> str:
    tokens = text.strip().split()
    tokens = [t for t in tokens if t not in remove and not any(t.startswith(p) for p in remove_prefixes)]
    for a in add:
        if a not in tokens:
            tokens.append(a)
    return " ".join(tokens) + "\n"


def _write_cmdline(path: Path, new: str) -> bool:
    old = path.read_text(encoding="utf-8")
    if old == new:
        return False
    tmp = path.with_name(path.name + ".lyra-tmp")
    tmp.write_text(new, encoding="utf-8")
    os.replace(tmp, path)
    return True


# ---- wifi country ------------------------------------------------------------------------------
def wifi_country(run: Runner = _run, country_file: Path = COUNTRY_FILE, cmdline: Path | None = None,
                 rfkill_sysfs: Path = RFKILL_SYSFS) -> str:
    try:
        cc = country_file.read_text(encoding="ascii").strip().upper()
    except OSError:
        cc = DEFAULT_COUNTRY
    if not re.fullmatch(r"[A-Z]{2}", cc) or cc == "00":
        raise ApplyError(f"invalid country {cc!r}")
    if shutil.which("raspi-config") and cmdline is None:
        res = run(["raspi-config", "nonint", "do_wifi_country", cc])
        if res.returncode != 0:
            raise ApplyError(f"raspi-config do_wifi_country {cc} failed: {(res.stderr or res.stdout).strip()[:200]}")
    else:
        run(["iw", "reg", "set", cc])
        cmd = cmdline or boot_dir() / "cmdline.txt"
        if cmd.exists():
            _write_cmdline(cmd, edit_cmdline(cmd.read_text(encoding="utf-8"),
                                             add=[f"cfg80211.ieee80211_regdom={cc}"],
                                             remove_prefixes=["cfg80211.ieee80211_regdom="]))
    res = run(["rfkill", "unblock", "wifi"])
    if res.returncode != 0:
        raise ApplyError(f"rfkill unblock wifi failed: {(res.stderr or res.stdout).strip()[:200]}")
    for d in sorted(rfkill_sysfs.glob("*")) if rfkill_sysfs.is_dir() else []:
        try:
            if (d / "type").read_text().strip() == "wlan" and (d / "soft").read_text().strip() == "1":
                raise ApplyError("Wi-Fi radio is still soft-blocked after rfkill unblock")
            if (d / "type").read_text().strip() == "wlan" and (d / "hard").read_text().strip() == "1":
                raise ApplyError("Wi-Fi radio is hard-blocked (hardware switch)")
        except OSError:
            continue
    return f"Wi-Fi country {cc}, radio unblocked"


# ---- verbose boot ------------------------------------------------------------------------------
def boot_verbose(req: dict, cmdline: Path | None = None) -> str:
    verbose = req.get("verbose")
    if not isinstance(verbose, bool):
        raise ApplyError("verbose must be true or false")
    cmd = cmdline or boot_dir() / "cmdline.txt"
    text = cmd.read_text(encoding="utf-8")
    if verbose:
        new = edit_cmdline(text, remove=QUIET_TOKENS, remove_prefixes=["loglevel="])
    else:
        new = edit_cmdline(text, add=QUIET_TOKENS, remove_prefixes=["loglevel="])
    changed = _write_cmdline(cmd, new)
    return f"verbose boot {'on' if verbose else 'off'} ({'changed' if changed else 'unchanged'}; next boot)"


# ---- ssh ---------------------------------------------------------------------------------------
def admin_user():  # -> pwd.struct_passwd (pwd is POSIX-only; imported lazily)
    """The owner's login account: the first regular user (uid 1000..59999), i.e. the one Raspberry
    Pi Imager created/renamed (image default ``lyra-admin``)."""
    import pwd
    users = sorted((u for u in pwd.getpwall() if 1000 <= u.pw_uid < 60000 and u.pw_shell not in
                    ("/usr/sbin/nologin", "/bin/false", "/sbin/nologin")), key=lambda u: u.pw_uid)
    if not users:
        raise ApplyError("no admin user account found")
    return users[0]


def ssh(req: dict, run: Runner = _run, dropin: Path = SSHD_DROPIN, user=None) -> str:
    enabled = req.get("enabled")
    password_auth = req.get("password_auth", False)
    keys = req.get("authorized_keys", [])
    if not isinstance(enabled, bool) or not isinstance(password_auth, bool) or not isinstance(keys, list):
        raise ApplyError("invalid ssh request")
    clean = []
    for k in keys:
        if not isinstance(k, str) or not KEY_RE.match(k.strip()):
            raise ApplyError("invalid public key (expected one OpenSSH public key line)")
        clean.append(k.strip())
    dropin.parent.mkdir(parents=True, exist_ok=True)
    dropin.write_text("# Managed by LYRA (Settings > System > Remote access)\n"
                      f"PasswordAuthentication {'yes' if password_auth else 'no'}\n"
                      "KbdInteractiveAuthentication no\nPermitRootLogin no\n", encoding="utf-8")
    msg = []
    if clean:
        u = user or admin_user()
        ssh_dir = Path(u.pw_dir) / ".ssh"
        ssh_dir.mkdir(mode=0o700, exist_ok=True)
        ak = ssh_dir / "authorized_keys"
        existing = ak.read_text(encoding="utf-8").splitlines() if ak.exists() else []
        merged = existing + [k for k in clean if k not in existing]
        ak.write_text("\n".join(merged) + "\n", encoding="utf-8")
        os.chmod(ak, 0o600)
        if hasattr(os, "chown"):
            for p in (ssh_dir, ak):
                try:
                    os.chown(p, u.pw_uid, u.pw_gid)
                except PermissionError:
                    pass
        msg.append(f"{len(clean)} key(s) for {u.pw_name}")
    unit = "ssh.service"
    res = run(["systemctl", "enable" if enabled else "disable", "--now", unit])
    if res.returncode != 0:
        raise ApplyError(f"systemctl {'enable' if enabled else 'disable'} {unit} failed: {res.stderr.strip()[:200]}")
    if enabled:
        run(["systemctl", "reload-or-restart", unit])
    msg.insert(0, f"ssh {'on' if enabled else 'off'}, password login {'on' if password_auth else 'off'}")
    return "; ".join(msg)


# ---- timezone ----------------------------------------------------------------------------------
def timezone(req: dict, run: Runner = _run, zoneinfo: Path = Path("/usr/share/zoneinfo")) -> str:
    tz = req.get("timezone")
    if not isinstance(tz, str) or not re.fullmatch(r"[A-Za-z0-9_+\-]+(/[A-Za-z0-9_+\-]+){0,2}", tz) \
            or ".." in tz or not (zoneinfo / tz).is_file():
        raise ApplyError(f"unknown timezone {tz!r}")
    res = run(["timedatectl", "set-timezone", tz])
    if res.returncode != 0:
        raise ApplyError(f"timedatectl failed: {res.stderr.strip()[:200]}")
    return f"timezone {tz}"


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("usage: python3 -m lyra.sys.apply wifi-country|boot-verbose|ssh|timezone", file=sys.stderr)
        return 2
    what = argv[0]
    try:
        if what == "wifi-country":
            msg = wifi_country()
        elif what == "boot-verbose":
            msg = boot_verbose(read_request("boot-verbose"))
        elif what == "ssh":
            msg = ssh(read_request("ssh"))
        elif what == "timezone":
            msg = timezone(read_request("timezone"))
        else:
            raise ApplyError(f"unknown action {what!r}")
    except ApplyError as e:
        print(f"lyra-apply {what}: ERROR: {e}", file=sys.stderr)
        return 1
    print(f"lyra-apply {what}: {msg}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
