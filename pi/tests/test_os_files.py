"""Static checks of the LYRA OS files: systemd units, installer, image builder, shell syntax.

Runs anywhere (no systemd needed). `bash -n` uses Git Bash on Windows; WSL's System32 bash.exe is
deliberately never used (it would boot a WSL VM).
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PI = REPO / "pi"
UNITS = PI / "os" / "systemd"
INSTALL = REPO / "deployment" / "installation"
IMAGE = REPO / "deployment" / "image-builder"


def parse_unit(path: Path) -> dict[str, list[tuple[str, str]]]:
    """Minimal systemd unit parser (repeated keys allowed, as in systemd)."""
    sections: dict[str, list[tuple[str, str]]] = {}
    current = None
    for n, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line[0] in "#;":
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1]
            sections.setdefault(current, [])
            continue
        if current is None or "=" not in line:
            raise AssertionError(f"{path.name}:{n}: not a key=value line inside a section: {raw!r}")
        k, _, v = line.partition("=")
        if k != k.strip() or not re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", k):
            raise AssertionError(f"{path.name}:{n}: bad key {k!r}")
        sections[current].append((k, v.strip()))
    return sections


def values(sections: dict, section: str, key: str) -> list[str]:
    return [v for k, v in sections.get(section, []) if k == key]


def module_exists(mod: str) -> bool:
    p = PI.joinpath(*mod.split("."))
    return p.with_suffix(".py").is_file() or (p / "__main__.py").is_file()


def find_bash() -> str | None:
    if os.name == "nt":
        for c in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files\Git\usr\bin\bash.exe",
                  r"C:\Program Files (x86)\Git\bin\bash.exe"):
            if os.path.isfile(c):
                return c
        git = shutil.which("git")
        if git:
            c = Path(git).resolve().parents[1] / "bin" / "bash.exe"
            if c.is_file():
                return str(c)
        return None
    return shutil.which("bash")


def install_sources() -> set[str]:
    """Repository paths referenced by install_file/install_config/install_optional in install.sh."""
    text = (INSTALL / "install.sh").read_text(encoding="utf-8")
    refs = set(re.findall(r"^\s*install_(?:file|config|optional)\s+(\S+)", text, re.M))
    refs |= set(re.findall(r"\$SRC/((?:pi|deployment|docs)/[A-Za-z0-9_./-]+)", text))
    refs |= set(re.findall(r"\$\(resolve ((?:pi|deployment)/[A-Za-z0-9_./-]+)\)", text))   # v0.4 helper
    return {r for r in refs if "$" not in r and not r.startswith('"')}


UNIT_FILES = sorted(list(UNITS.glob("*.service")) + list(UNITS.glob("*.timer")))
DROPINS = sorted(UNITS.glob("*.d/*.conf")) + sorted((PI / "os" / "audio" / "systemd").glob("*.d/*.conf"))
SHELL_SCRIPTS = [INSTALL / "install.sh", INSTALL / "update.sh", INSTALL / "uninstall.sh",
                 IMAGE / "build.sh", IMAGE / "stage-lyra" / "prerun.sh",
                 IMAGE / "stage-lyra" / "01-lyra" / "00-run.sh",
                 PI / "scripts" / "lyra", PI / "scripts" / "lyra-wifi-import"]


class SystemdUnitsTest(unittest.TestCase):
    def test_expected_units_present(self) -> None:
        names = {p.name for p in UNIT_FILES}
        self.assertTrue({"lyra-firstboot.service", "lyra-core.service", "lyra-sync.service",
                         "lyra-backup.service", "lyra-backup.timer", "lyra-wifi-import.service"} <= names)

    def test_units_parse_with_required_keys(self) -> None:
        for path in UNIT_FILES:
            with self.subTest(unit=path.name):
                s = parse_unit(path)
                self.assertTrue(values(s, "Unit", "Description"), "Description missing")
                if path.suffix == ".service":
                    self.assertTrue(values(s, "Service", "ExecStart"), "ExecStart missing")
                    # started by a timer, udev, another unit, the updater or as a template instance
                    if path.name not in ("lyra-backup.service", "lyra-splash.service", "lyra-update-check.service",
                                         "lyra-update-rollback.service", "lyra-update-usb@.service"):
                        self.assertIn("multi-user.target", values(s, "Install", "WantedBy"))
                else:
                    self.assertTrue(values(s, "Timer", "OnCalendar"))
                    self.assertEqual(values(s, "Timer", "Persistent"), ["true"])
                    self.assertIn("timers.target", values(s, "Install", "WantedBy"))

    def test_dropins_parse(self) -> None:
        self.assertTrue(DROPINS)
        for path in DROPINS:
            with self.subTest(dropin=str(path.relative_to(REPO))):
                self.assertTrue(parse_unit(path))

    def test_python_modules_exist(self) -> None:
        for path in UNIT_FILES:
            for cmd in values(parse_unit(path), "Service", "ExecStart"):
                m = re.match(r"/usr/bin/python3 -m ([\w.]+)", cmd)
                if m:
                    with self.subTest(unit=path.name, module=m.group(1)):
                        self.assertTrue(module_exists(m.group(1)), f"{m.group(1)} not found under pi/")

    def test_required_modules(self) -> None:
        for mod in ("lyra.core", "lyra.sync", "lyra.device.firstboot", "lyra.tools.backup",
                    "lyra.tools.diagnostics"):
            self.assertTrue(module_exists(mod), mod)

    def test_script_execstarts_are_installed(self) -> None:
        text = (INSTALL / "install.sh").read_text(encoding="utf-8")
        for path in UNIT_FILES:
            for cmd in values(parse_unit(path), "Service", "ExecStart"):
                exe = cmd.split()[0].lstrip("-+!@:") if cmd else ""
                if exe.startswith("/usr/local/lib/lyra/"):
                    self.assertIn('"$LIBDIR/' + exe.rsplit("/", 1)[1] + '"', text, exe)

    def test_core_unit_contract(self) -> None:
        s = parse_unit(UNITS / "lyra-core.service")
        svc = dict(s["Service"])
        self.assertEqual(svc["Type"], "notify")
        self.assertEqual(svc["User"], "lyra")
        self.assertEqual(svc["Restart"], "always")
        self.assertEqual(svc["MemoryMax"], "96M")
        self.assertEqual(svc["AmbientCapabilities"], "CAP_NET_BIND_SERVICE")
        self.assertEqual(svc["ReadWritePaths"], "/var/lib/lyra")
        self.assertIn("AF_UNIX", svc["RestrictAddressFamilies"].split())
        self.assertIn("PYTHONPATH=/opt/lyra/current", values(s, "Service", "Environment"))   # OTA layout
        self.assertIn("-+/usr/sbin/rfkill unblock bluetooth", values(s, "Service", "ExecStartPre"))
        after = " ".join(values(s, "Unit", "After"))
        for dep in ("mpd.service", "bluetooth.service", "bluealsa.service"):
            self.assertIn(dep, after)
        # watchdog only because lyra.core pings WATCHDOG=1
        if "WatchdogSec" in svc:
            self.assertIn("WATCHDOG=1", (PI / "lyra" / "core.py").read_text(encoding="utf-8"))

    def test_sync_and_firstboot_contract(self) -> None:
        sync = dict(parse_unit(UNITS / "lyra-sync.service")["Service"])
        self.assertEqual((sync["Nice"], sync["IOSchedulingClass"], sync["MemoryMax"]), ("10", "idle", "96M"))
        fb = parse_unit(UNITS / "lyra-firstboot.service")
        self.assertEqual(dict(fb["Service"])["Type"], "oneshot")
        self.assertIn("!/var/lib/lyra/device/firstboot.done", values(fb, "Unit", "ConditionPathExists"))
        self.assertIn("lyra-core.service", " ".join(values(fb, "Unit", "Before")))

    def test_hardening_everywhere(self) -> None:
        for name in ("lyra-core.service", "lyra-sync.service", "lyra-firstboot.service", "lyra-backup.service"):
            svc = dict(parse_unit(UNITS / name)["Service"])
            with self.subTest(unit=name):
                for k, v in (("ProtectSystem", "strict"), ("ProtectHome", "yes"), ("PrivateTmp", "yes"),
                             ("NoNewPrivileges", "yes"), ("ReadWritePaths", "/var/lib/lyra")):
                    self.assertEqual(svc.get(k), v, k)


class InstallerTest(unittest.TestCase):
    def test_install_sh_references_existing_files(self) -> None:
        refs = install_sources()
        self.assertGreater(len(refs), 20)
        for ref in sorted(refs):
            with self.subTest(ref=ref):
                self.assertTrue((REPO / ref).exists(), f"install.sh references missing {ref}")

    def test_every_unit_and_config_is_installed(self) -> None:
        text = (INSTALL / "install.sh").read_text(encoding="utf-8")
        for p in UNIT_FILES:
            self.assertIn(p.name, text)
        refs = install_sources()
        for rel in ("pi/os/system/sysctl-lyra.conf", "pi/os/system/journald-lyra.conf",
                    "pi/os/avahi/lyra-http.service", "pi/os/network/NetworkManager-lyra.conf",
                    "pi/os/lyra/lyra.conf", "pi/os/system/tmpfiles-lyra.conf",
                    "pi/os/system/zram-generator.conf", "pi/os/system/rpi-swap-lyra.conf",
                    "pi/os/system/config-txt-lyra.snippet", "pi/os/system/cmdline-additions.txt",
                    "pi/os/system/services.txt", "pi/os/boot/lyra-wifi.txt.example",
                    # Agent 4's map (pi/os/audio/INSTALL.md)
                    "pi/os/mpd/mpd.conf", "pi/os/audio/asound.conf", "pi/os/audio/main.conf",
                    "pi/os/audio/bluealsa-lyra.sh", "pi/os/audio/systemd/bluealsa.service.d/lyra.conf",
                    "pi/os/audio/config-txt-audio.snippet"):
            self.assertIn(rel, refs, rel)

    def test_audio_install_map_matches_install_md(self) -> None:
        md = (PI / "os" / "audio" / "INSTALL.md").read_text(encoding="utf-8")
        text = (INSTALL / "install.sh").read_text(encoding="utf-8")
        rows = re.findall(r"^\| `(pi/os/[^`]+)` \| `(/[^`]+)` \|", md, re.M)
        self.assertGreaterEqual(len(rows), 5)
        for src, dest in rows:
            dest_sh = dest.replace("/usr/local/lib/lyra/", "$LIBDIR/")
            with self.subTest(src=src):
                self.assertRegex(text, re.escape(src) + r"\s+\"?" + re.escape(dest_sh))
        services = (PI / "os" / "system" / "services.txt").read_text(encoding="utf-8")
        self.assertRegex(services, r"(?m)^mask\s+mpd\.socket")
        self.assertRegex(services, r"(?m)^disable\s+bluealsa-aplay\.service")

    def test_package_lists_identical_and_complete(self) -> None:
        def pkgs(p: Path) -> list[str]:
            return [l.split("#")[0].strip() for l in p.read_text(encoding="utf-8").splitlines()
                    if l.split("#")[0].strip()]
        a = pkgs(INSTALL / "packages.txt")
        b = pkgs(IMAGE / "stage-lyra" / "00-packages" / "00-packages-nr")
        self.assertEqual(sorted(a), sorted(b))
        for p in ("mpd", "bluez", "bluez-alsa-utils", "alsa-utils", "avahi-daemon", "python3",
                  "python3-mutagen", "sqlite3", "network-manager", "rfkill", "pi-bluetooth"):
            self.assertIn(p, a)
        for bad in ("pulseaudio", "pipewire", "pipewire-pulse", "wireplumber"):
            self.assertNotIn(bad, a)
        self.assertIn("--no-install-recommends", (INSTALL / "install.sh").read_text(encoding="utf-8"))

    def test_services_list(self) -> None:
        keep = {"avahi-daemon.service", "bluetooth.service", "NetworkManager.service", "mpd.service",
                "bluealsa.service", "ssh.service", "systemd-timesyncd.service"}
        for line in (PI / "os" / "system" / "services.txt").read_text(encoding="utf-8").splitlines():
            line = line.split("#")[0].strip()
            if not line:
                continue
            action, unit = line.split()[:2]
            self.assertIn(action, ("mask", "disable"))
            self.assertNotIn(unit, keep)

    def test_lyra_conf_matches_config_py(self) -> None:
        import configparser
        from lyra.config import load_config
        cp = configparser.ConfigParser()
        cp.read(PI / "os" / "lyra" / "lyra.conf", encoding="utf-8")
        self.assertEqual(cp["lyra"]["cloud_url"], "https://music.leyth.dev")
        self.assertEqual(cp["lyra"]["local_api_port"], "80")
        cfg_src = (PI / "lyra" / "config.py").read_text(encoding="utf-8")
        for key in cp["lyra"]:
            self.assertIn(f'get("{key}"', cfg_src, key)
        env = {k: v for k, v in os.environ.items() if not k.startswith("LYRA_")}
        old = dict(os.environ)
        try:
            os.environ.clear(); os.environ.update(env)
            c = load_config(PI / "os" / "lyra" / "lyra.conf")
        finally:
            os.environ.clear(); os.environ.update(old)
        self.assertEqual((c.cloud_url, c.local_api_port, c.heartbeat_interval_s, c.sync_interval_s),
                         ("https://music.leyth.dev", 80, 15, 300))

    def test_avahi_service_xml(self) -> None:
        import xml.etree.ElementTree as ET
        root = ET.parse(PI / "os" / "avahi" / "lyra-http.service").getroot()
        self.assertEqual(root.findtext("name"), "LYRA")
        self.assertEqual(root.findtext("service/type"), "_http._tcp")
        self.assertEqual(root.findtext("service/port"), "80")

    def test_ram_tuning(self) -> None:
        cfg = (PI / "os" / "system" / "config-txt-lyra.snippet").read_text(encoding="utf-8")
        self.assertTrue(cfg.startswith("[all]"))
        self.assertRegex(cfg, r"(?m)^gpu_mem=16$")
        self.assertNotRegex(cfg, r"(?m)^dtoverlay=disable-(bt|wifi)")
        self.assertIn("SystemMaxUse=32M", (PI / "os" / "system" / "journald-lyra.conf").read_text())
        self.assertIn("zram-size = 256", (PI / "os" / "system" / "zram-generator.conf").read_text())
        self.assertIn("FixedSizeMiB=256", (PI / "os" / "system" / "rpi-swap-lyra.conf").read_text())

    def test_no_crlf_in_device_files(self) -> None:
        files = SHELL_SCRIPTS + UNIT_FILES + DROPINS + list((PI / "os" / "system").glob("*")) + \
            [IMAGE / "config", IMAGE / "stage-lyra" / "EXPORT_IMAGE"]
        for f in files:
            with self.subTest(file=f.name):
                self.assertNotIn(b"\r\n", f.read_bytes())

    def test_image_never_runs_firstboot(self) -> None:
        run = (IMAGE / "stage-lyra" / "01-lyra" / "00-run.sh").read_text(encoding="utf-8")
        self.assertIn("--image", run)
        self.assertNotIn("lyra.device.firstboot", run)
        self.assertIn("identity.json", run)  # safety check present
        inst = (INSTALL / "install.sh").read_text(encoding="utf-8")
        self.assertIn("image_safety_check", inst)

    def test_image_config(self) -> None:
        cfg = (IMAGE / "config").read_text(encoding="utf-8")
        for needle in ('IMG_NAME="lyra-os-v${LYRA_IMAGE_VERSION', 'STAGE_LIST="stage0 stage1 stage2 stage-lyra"',
                       'TARGET_HOSTNAME="lyra"', 'FIRST_USER_NAME="lyra-admin"', 'DEPLOY_COMPRESSION="xz"',
                       "LYRA_RELEASE:-trixie"):
            self.assertIn(needle, cfg)
        self.assertNotRegex(cfg, r"(?m)^FIRST_USER_PASS=")
        build = (IMAGE / "build.sh").read_text(encoding="utf-8")
        self.assertRegex(build, r'PIGEN_COMMIT_TRIXIE="[0-9a-f]{40}"')
        self.assertRegex(build, r'PIGEN_COMMIT_BOOKWORM="[0-9a-f]{40}"')


class ShellTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bash = find_bash()

    def setUp(self) -> None:
        if not self.bash:
            self.skipTest("bash not found (install Git for Windows) - shell syntax not checked")

    def test_bash_syntax(self) -> None:
        for script in SHELL_SCRIPTS:
            with self.subTest(script=script.name):
                self.assertTrue(script.read_text(encoding="utf-8").startswith("#!/bin/bash"))
                r = subprocess.run([self.bash, "-n", str(script)], capture_output=True, text=True, timeout=60)
                self.assertEqual(r.returncode, 0, r.stderr)

    def test_wifi_import_creates_keyfile_and_removes_source(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            dp = Path(d)
            src = dp / "lyra-wifi.txt"
            src.write_bytes(b"\xef\xbb\xbf# comment\r\nssid=My Net\r\npsk=\"pa ss word\"\r\ncountry=fr\r\n")
            cmdline = dp / "cmdline.txt"
            cmdline.write_text("console=tty1 root=PARTUUID=1-02 rootwait cfg80211.ieee80211_regdom=GB quiet\n")
            state = dp / "nm" / "NetworkManager.state"
            state.parent.mkdir()
            state.write_text("[main]\nWirelessEnabled=false\n")
            env = dict(os.environ, LYRA_WIFI_FILE=src.as_posix(), LYRA_NM_DIR=(dp / "conns").as_posix(),
                       LYRA_NM_STATE=state.as_posix(), LYRA_CMDLINE=cmdline.as_posix(),
                       LYRA_WIFI_NO_NMCLI="1", LYRA_WIFI_NO_RADIO="1")
            r = subprocess.run([self.bash, str(PI / "scripts" / "lyra-wifi-import")], env=env,
                               capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertNotIn("pa ss word", r.stdout + r.stderr)  # PSK never logged
            files = list((dp / "conns").glob("*.nmconnection"))
            self.assertEqual(len(files), 1)
            kf = files[0].read_text()
            self.assertIn("ssid=My Net", kf)
            self.assertIn("psk=pa ss word", kf)
            self.assertIn("autoconnect-retries=0", kf)
            self.assertIn("powersave=2", kf)
            self.assertFalse(src.exists(), "lyra-wifi.txt must be deleted")
            line = cmdline.read_text()
            self.assertIn("cfg80211.ieee80211_regdom=FR", line)
            self.assertNotIn("regdom=GB", line)
            self.assertEqual(line.count("\n"), 1)
            self.assertIn("WirelessEnabled=true", state.read_text())

    def test_wifi_import_rejects_short_psk_and_keeps_file(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            dp = Path(d)
            src = dp / "lyra-wifi.txt"
            src.write_text("ssid=x\npsk=short\n")
            env = dict(os.environ, LYRA_WIFI_FILE=src.as_posix(), LYRA_NM_DIR=(dp / "c").as_posix(),
                       LYRA_NM_STATE=(dp / "s").as_posix(), LYRA_CMDLINE=(dp / "none").as_posix(),
                       LYRA_WIFI_NO_NMCLI="1", LYRA_WIFI_NO_RADIO="1")
            r = subprocess.run([self.bash, str(PI / "scripts" / "lyra-wifi-import")], env=env,
                               capture_output=True, text=True, timeout=60)
            self.assertNotEqual(r.returncode, 0)
            self.assertTrue(src.exists())


if __name__ == "__main__":
    unittest.main()
