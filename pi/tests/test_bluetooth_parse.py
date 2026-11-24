"""Parsing of captured-style bluetoothctl / bluealsactl output (fixtures/bluetooth/*.txt)."""
import unittest
from pathlib import Path

from lyra.bluetooth import parse
from lyra.bluetooth.errors import InvalidAddress, is_valid_address, normalize_address

FIX = Path(__file__).parent / "fixtures" / "bluetooth"


def fx(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


class AddressValidationTest(unittest.TestCase):
    def test_normalizes_case_and_whitespace(self):
        self.assertEqual(normalize_address(" 00:1b:66:a1:b2:c3 "), "00:1B:66:A1:B2:C3")

    def test_rejects_injection_and_malformed(self):
        bad = ["", "00:1B:66:A1:B2", "00:1B:66:A1:B2:C3:D4", "00-1B-66-A1-B2-C3",
               "00:1B:66:A1:B2:C3; reboot", "00:1B:66:A1:B2:C3\nremove", "--help",
               "$(reboot)", "00:1B:66:A1:B2:G3", "0:1B:66:A1:B2:C3", "00:1B:66:A1:B2:C3 x",
               "００:1B:66:A1:B2:C3", "00:1B:66:A1:B2:C3\x00", None, 123, b"00:1B:66:A1:B2:C3"]
        for b in bad:
            with self.subTest(b=b):
                self.assertFalse(is_valid_address(b))
                with self.assertRaises(InvalidAddress):
                    normalize_address(b)

    def test_invalid_address_is_value_error(self):
        with self.assertRaises(ValueError):
            normalize_address("nope")


class ParseTest(unittest.TestCase):
    def test_devices(self):
        devs = parse.parse_devices(fx("devices.txt"))
        self.assertEqual([d["address"] for d in devs], [
            "00:1B:66:A1:B2:C3", "4C:87:5D:12:34:56", "5A:3F:21:9C:0D:7E",
            "F8:4E:17:AA:01:02", "2C:41:A1:55:66:77"])
        self.assertEqual(devs[0]["name"], "MOMENTUM 4")
        self.assertEqual(devs[2]["name"], "")          # dashed-address placeholder name
        self.assertEqual(devs[4]["name"], "LE-Bose QC45")

    def test_devices_with_ansi_prompt_noise(self):
        devs = parse.parse_devices(fx("devices_ansi.txt"))
        self.assertEqual([d["address"] for d in devs], ["00:1B:66:A1:B2:C3", "4C:87:5D:12:34:56"])

    def test_info_connected_a2dp_sink(self):
        d = parse.parse_info(fx("info_connected_sink.txt"))
        self.assertEqual(d["address"], "00:1B:66:A1:B2:C3")
        self.assertEqual(d["name"], "MOMENTUM 4")
        self.assertTrue(d["paired"] and d["trusted"] and d["connected"])
        self.assertTrue(d["audio_sink"])
        self.assertEqual(d["icon"], "audio-headset")
        self.assertEqual(d["rssi"], -56)
        self.assertIn("0000110b-0000-1000-8000-00805f9b34fb", d["uuids"])
        # nested MediaTransport1 block must not duplicate UUIDs / override fields
        self.assertEqual(d["uuids"].count("0000110b-0000-1000-8000-00805f9b34fb"), 1)

    def test_info_paired_disconnected(self):
        d = parse.parse_info(fx("info_paired_disconnected.txt"))
        self.assertTrue(d["paired"])
        self.assertFalse(d["trusted"])
        self.assertFalse(d["connected"])
        self.assertTrue(d["audio_sink"])
        self.assertIsNone(d["rssi"])

    def test_info_discovered_by_icon_only(self):
        d = parse.parse_info(fx("info_discovered_unpaired.txt"))
        self.assertFalse(d["paired"])
        self.assertTrue(d["audio_sink"])      # no UUIDs yet, but audio-headphones icon/class
        self.assertEqual(d["rssi"], -71)

    def test_info_phone_not_audio(self):
        d = parse.parse_info(fx("info_phone.txt"))
        self.assertFalse(d["audio_sink"])

    def test_info_not_available(self):
        self.assertIsNone(parse.parse_info(fx("info_not_available.txt")))
        self.assertIsNone(parse.parse_info(""))

    def test_show(self):
        a = parse.parse_show(fx("show_powered.txt"))
        self.assertEqual(a, {"present": True, "powered": True, "discovering": False,
                             "address": "DC:A6:32:01:02:03", "blocked": False})
        b = parse.parse_show(fx("show_blocked.txt"))
        self.assertTrue(b["present"])
        self.assertFalse(b["powered"])
        self.assertTrue(b["blocked"])
        n = parse.parse_show(fx("show_no_controller.txt"))
        self.assertFalse(n["present"])

    def test_scan_lines(self):
        events = [parse.parse_scan_line(l) for l in fx("scan_on.txt").splitlines()]
        new = [e for e in events if e and e[0] == "NEW"]
        self.assertEqual([e[1] for e in new],
                         ["2C:41:A1:55:66:77", "5A:3F:21:9C:0D:7E", "4C:87:5D:12:34:56"])
        self.assertIsNone(parse.parse_scan_line("Discovery started"))

    def test_bluez_errors(self):
        self.assertEqual(parse.bluez_error(fx("pair_failed.txt")),
                         "org.bluez.Error.AuthenticationFailed")
        self.assertEqual(parse.bluez_error(fx("connect_out_of_range.txt")),
                         "org.bluez.Error.Failed br-connection-page-timeout")
        self.assertIsNone(parse.bluez_error(fx("connect_ok.txt")))

    def test_bluealsa(self):
        pcms = parse.parse_bluealsa_pcms(fx("bluealsactl_list.txt"), "00:1B:66:A1:B2:C3")
        self.assertEqual(pcms, ["/org/bluealsa/hci0/dev_00_1B_66_A1_B2_C3/a2dpsrc/sink"])
        self.assertEqual(parse.parse_bluealsa_codec(fx("bluealsactl_info.txt")), "AAC")
        self.assertEqual(parse.parse_bluealsa_codec("Codec: SBC\n"), "SBC")
        self.assertIsNone(parse.parse_bluealsa_codec("Running: true\n"))


if __name__ == "__main__":
    unittest.main()
