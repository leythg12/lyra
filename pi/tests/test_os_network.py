"""Static checks for the v0.3 OS wiring: lyra-net ownership, polkit scope, captive DNS, image
safety (no hotspot secrets), audio config regression guard."""
from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
OS = REPO / "pi" / "os"


def read(rel: str) -> str:
    return (REPO / rel).read_text(encoding="utf-8")


class NetworkOwnershipTests(unittest.TestCase):
    def test_only_lyra_net_gets_networkmanager_rights(self):
        rules = {p.name: p.read_text(encoding="utf-8") for p in (OS / "polkit").glob("*.rules")}
        nm_rules = {n: t for n, t in rules.items() if "org.freedesktop.NetworkManager" in t}
        self.assertEqual(list(nm_rules), ["50-lyra-network.rules"])
        net = nm_rules["50-lyra-network.rules"]
        self.assertIn('subject.user !== "lyra-net"', net)
        actions = set(re.findall(r'"(org\.freedesktop\.NetworkManager\.[a-z.\-]+)"', net))
        self.assertEqual(actions, {
            "org.freedesktop.NetworkManager.network-control",
            "org.freedesktop.NetworkManager.settings.modify.system",
            "org.freedesktop.NetworkManager.enable-disable-wifi",
            "org.freedesktop.NetworkManager.wifi.scan",
            "org.freedesktop.NetworkManager.wifi.share.protected",
        })
        self.assertNotIn("NetworkManager.*", net)

    def test_screen_no_longer_runs_nmcli(self):
        for f in (REPO / "pi/lyra/screen").glob("*.py"):
            self.assertNotIn("nmcli", f.read_text(encoding="utf-8").replace("no longer", ""), f.name) \
                if f.name != "wifi.py" else None
        wifi = read("pi/lyra/screen/wifi.py")
        self.assertNotIn("subprocess", wifi)

    def test_lyra_net_unit(self):
        u = read("pi/os/systemd/lyra-net.service")
        for needle in ("User=lyra-net", "ExecStart=/usr/bin/python3 -m lyra.net", "StateDirectory=lyra-net",
                       "StateDirectoryMode=0700", "RuntimeDirectory=lyra-net", "NoNewPrivileges=yes",
                       "ProtectSystem=strict"):
            self.assertIn(needle, u)
        core = read("pi/os/systemd/lyra-core.service")
        self.assertRegex(core, r"SupplementaryGroups=.*\blyra-net\b")
        self.assertTrue((REPO / "pi/lyra/net/__main__.py").is_file())

    def test_installer_wiring(self):
        inst = read("deployment/installation/install.sh")
        for needle in ("lyra-net.service", "usermod -a -G \"$NET_USER\" \"$LYRA_USER\"",
                       "pi/os/network/dnsmasq-shared-lyra.conf /etc/NetworkManager/dnsmasq-shared.d/lyra-captive.conf",
                       "pi/os/polkit/50-lyra-network.rules", "/var/lib/lyra-net/hotspot.json"):
            self.assertIn(needle, inst)
        for rel in ("deployment/installation/packages.txt", "deployment/image-builder/stage-lyra/00-packages/00-packages-nr"):
            pk = read(rel)
            self.assertIn("\ndnsmasq-base\n", pk)
            self.assertNotRegex(pk, r"(?m)^(hostapd|dnsmasq)$")      # no separate AP/DNS services
        stage = read("deployment/image-builder/stage-lyra/01-lyra/00-run.sh")
        self.assertIn("lyra-hotspot.nmconnection", stage)

    def test_captive_dns_only_for_shared_mode(self):
        conf = read("pi/os/network/dnsmasq-shared-lyra.conf")
        active = [l for l in conf.splitlines() if l.strip() and not l.startswith("#")]
        self.assertEqual(active, ["address=/#/10.42.0.1"])
        nm_main = read("pi/os/network/NetworkManager-lyra.conf")
        self.assertNotIn("dns=dnsmasq", nm_main)          # the Pi's own DNS is untouched


class AudioRegressionTests(unittest.TestCase):
    def test_asound_conf_never_overrides_integer_card_defaults(self):
        """Image v0.2 shipped `defaults.pcm.card Headphones`: alsa-lib 1.2.14 rejects the whole
        file ("card is not a string") and every ALSA open fails with -22 (no jack audio)."""
        lines = [l.split("#", 1)[0].strip() for l in read("pi/os/audio/asound.conf").splitlines()]
        for l in lines:
            self.assertNotRegex(l, r"^defaults\.(pcm|ctl)\.card\b", l)
        self.assertIn("pcm.!default {", lines)
        self.assertIn('slave.pcm "hw:CARD=Headphones,DEV=0"', lines)
        build = read("deployment/image-builder/build.sh")
        self.assertIn("check-os-config.sh", build)

    def test_mpd_conf_has_no_deprecated_options(self):
        mpd = [l.split("#", 1)[0].strip() for l in read("pi/os/mpd/mpd.conf").splitlines()]
        self.assertFalse(any(l.startswith("gapless_mp3_playback") for l in mpd))

    def test_touchscreen_overlay_keeps_audio_pins(self):
        snippet = "\n".join(l for l in read("pi/os/screen/config-txt-screen.snippet").splitlines()
                            if not l.startswith("#"))
        self.assertNotIn("audremap", snippet)
        self.assertNotRegex(snippet, r"\b(18|19)\b")


class SecretsTests(unittest.TestCase):
    def test_gitignore_keeps_owner_secrets_out(self):
        gi = read(".gitignore")
        for pat in ("cloud/worker/wrangler.toml", "cloud/worker/r2-cors.json", "r2-creds.png"):
            self.assertIn(pat, gi.splitlines())

    def test_image_version(self):
        self.assertRegex(read("deployment/image-builder/VERSION").strip(), r"^\d+\.\d+\.\d+$")
        self.assertIn('IMG_NAME="lyra-os-v${LYRA_IMAGE_VERSION', read("deployment/image-builder/config"))


if __name__ == "__main__":
    unittest.main()
