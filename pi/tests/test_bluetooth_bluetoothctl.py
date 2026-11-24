"""bluetoothctl backend: command construction (argument lists, no shell, validated addresses),
error mapping and post-action verification — subprocess fully mocked."""
import io
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from lyra.bluetooth.backend_bluetoothctl import (BluetoothctlBackend, CommandResult,
                                                 SubprocessRunner, check_args)
from lyra.bluetooth.errors import (AdapterUnavailable, BluetoothError, ConnectionFailed,
                                   DeviceNotFound, InvalidAddress, PairingFailed)

FIX = Path(__file__).parent / "fixtures" / "bluetooth"
SINK = "00:1B:66:A1:B2:C3"
SPEAKER = "4C:87:5D:12:34:56"
NEW = "2C:41:A1:55:66:77"


def fx(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


def info_text(base: str, **flags: bool) -> str:
    text = fx(base)
    for key, val in flags.items():
        k = key.capitalize()
        text = text.replace(f"\t{k}: yes", f"\t{k}: {'yes' if val else 'no'}") \
                   .replace(f"\t{k}: no", f"\t{k}: {'yes' if val else 'no'}")
    return text


class ScriptedRunner:
    """Maps argv[1:] tuples to a list of results (popped in order, last one repeats)."""

    def __init__(self):
        self.calls: list[list[str]] = []
        self.script: dict[tuple, list] = {}
        self.spawned: list[list[str]] = []
        self.scan_output = ""

    def on(self, *args, out="", rc=0, timed_out=False):
        self.script.setdefault(tuple(args), []).append(
            CommandResult(rc, out, "", timed_out=timed_out))
        return self

    def run(self, argv, timeout):
        assert isinstance(argv, list) and all(isinstance(a, str) for a in argv), argv
        assert timeout and timeout > 0
        self.calls.append(argv)
        key = tuple(argv[1:])
        seq = self.script.get(key)
        if not seq:
            return CommandResult(1, "", "unscripted")
        return seq.pop(0) if len(seq) > 1 else seq[0]

    def spawn(self, argv):
        self.spawned.append(argv)
        proc = mock.Mock()
        proc.stdout = io.StringIO(self.scan_output)
        proc.poll.return_value = 0
        return proc


def make(runner):
    return BluetoothctlBackend(runner, bluetoothctl="/usr/bin/bluetoothctl", rfkill="/usr/sbin/rfkill",
                               bluealsactl="/usr/bin/bluealsactl", sleep=lambda s: None,
                               resolve_paths=False)


class CommandConstructionTest(unittest.TestCase):
    def test_check_args_allowlist(self):
        self.assertEqual(check_args(["info", SINK]), ["info", SINK])
        for bad in (["info", "00:1b:66:a1:b2:c3"],            # must be pre-normalized
                    ["info", SINK + ";reboot"], ["info", "--help"], ["sh", "-c"],
                    ["connect", "$(id)"], ["info", "*"]):
            with self.subTest(bad=bad), self.assertRaises(BluetoothError):
                check_args(bad)

    def test_injection_rejected_before_any_spawn(self):
        r = ScriptedRunner()
        b = make(r)
        for bad in ("00:1B:66:A1:B2:C3; rm -rf /", "`reboot`", "-a", "AA:BB:CC:DD:EE:FF\n",
                    "AA:BB:CC:DD:EE"):
            for fn in (b.info, b.pair, b.connect, b.disconnect, b.remove, b.trust):
                with self.subTest(fn=fn.__name__, bad=bad):
                    if bad == "AA:BB:CC:DD:EE:FF\n":
                        continue  # trailing newline is stripped → valid; covered elsewhere
                    with self.assertRaises(InvalidAddress):
                        fn(bad)
        self.assertEqual(r.calls, [])

    def test_lowercase_address_is_normalized_on_command_line(self):
        r = ScriptedRunner().on("info", SINK, out=fx("info_connected_sink.txt"))
        d = make(r).info(SINK.lower())
        self.assertEqual(d["address"], SINK)
        self.assertEqual(r.calls, [["/usr/bin/bluetoothctl", "info", SINK]])

    def test_subprocess_runner_never_uses_shell(self):
        runner = SubprocessRunner()
        with mock.patch("subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess(["x"], 0, "ok", "")
            res = runner.run(["/usr/bin/bluetoothctl", "show"], 5)
        self.assertEqual(res.stdout, "ok")
        args, kwargs = run.call_args
        self.assertEqual(args[0], ["/usr/bin/bluetoothctl", "show"])
        self.assertIs(kwargs["shell"], False)
        self.assertEqual(kwargs["timeout"], 5)
        self.assertEqual(kwargs["env"]["LC_ALL"], "C")

    def test_subprocess_runner_timeout_and_missing_binary(self):
        runner = SubprocessRunner()
        with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired(["x"], 5)):
            self.assertTrue(runner.run(["x"], 5).timed_out)
        with mock.patch("subprocess.run", side_effect=FileNotFoundError()):
            self.assertEqual(runner.run(["x"], 5).returncode, 127)

    def test_missing_bluetoothctl_is_adapter_unavailable(self):
        r = ScriptedRunner()
        r.run = lambda argv, timeout: CommandResult(127, "", f"{argv[0]}: not found")
        b = make(r)
        self.assertFalse(b.adapter()["present"])
        with self.assertRaises(AdapterUnavailable):
            b.devices()


class AdapterTest(unittest.TestCase):
    def test_powered(self):
        r = ScriptedRunner().on("show", out=fx("show_powered.txt"))
        a = make(r).ensure_powered()
        self.assertTrue(a["powered"])
        self.assertNotIn(["/usr/sbin/rfkill", "unblock", "bluetooth"], r.calls)

    def test_rfkill_blocked_is_unblocked_then_powered(self):
        r = ScriptedRunner()
        r.on("show", out=fx("show_blocked.txt")).on("show", out=fx("show_powered.txt"))
        r.on("unblock", "bluetooth", out="")
        r.on("power", "on", out="Changing power on succeeded")
        # rfkill runs via the rfkill binary: argv[1:] = ("unblock","bluetooth")
        a = make(r).ensure_powered()
        self.assertTrue(a["powered"])
        self.assertIn(["/usr/sbin/rfkill", "unblock", "bluetooth"], r.calls)
        self.assertIn(["/usr/bin/bluetoothctl", "power", "on"], r.calls)

    def test_blocked_and_unblock_fails(self):
        r = ScriptedRunner().on("show", out=fx("show_blocked.txt"))
        r.on("unblock", "bluetooth", rc=1, out="Permission denied")
        r.on("power", "on", rc=1, out="Failed to set power on: org.bluez.Error.Blocked")
        with self.assertLogs("lyra.bluetooth.bluetoothctl", "WARNING"), \
                self.assertRaises(AdapterUnavailable) as cm:
            make(r).ensure_powered()
        self.assertIn("rfkill", str(cm.exception))

    def test_no_controller(self):
        r = ScriptedRunner().on("show", out=fx("show_no_controller.txt"))
        r.on("unblock", "bluetooth", out="")
        with self.assertRaises(AdapterUnavailable):
            make(r).ensure_powered()


class DeviceActionTest(unittest.TestCase):
    def test_devices_merges_info(self):
        r = ScriptedRunner().on("devices", out=fx("devices.txt"))
        r.on("info", SINK, out=fx("info_connected_sink.txt"))
        r.on("info", SPEAKER, out=fx("info_paired_disconnected.txt"))
        r.on("info", NEW, out=fx("info_discovered_unpaired.txt"))
        r.on("info", "F8:4E:17:AA:01:02", out=fx("info_phone.txt"))
        devs = {d["address"]: d for d in make(r).devices()}
        self.assertEqual(len(devs), 5)
        self.assertTrue(devs[SINK]["connected"])
        self.assertFalse(devs["F8:4E:17:AA:01:02"]["audio_sink"])
        self.assertFalse(devs["5A:3F:21:9C:0D:7E"]["paired"])   # info unscripted → minimal

    def test_connected_devices_with_filter(self):
        r = ScriptedRunner().on("devices", "Connected", out="Device %s MOMENTUM 4\n" % SINK)
        r.on("info", SINK, out=fx("info_connected_sink.txt"))
        devs = make(r).connected_devices()
        self.assertEqual([d["address"] for d in devs], [SINK])

    def test_connected_devices_fallback_for_old_bluez(self):
        r = ScriptedRunner().on("devices", "Connected", rc=1, out="Too many arguments: 1 > 0")
        r.on("devices", out=fx("devices.txt"))
        r.on("info", SINK, out=fx("info_connected_sink.txt"))
        r.on("info", SPEAKER, out=fx("info_paired_disconnected.txt"))
        b = make(r)
        self.assertEqual([d["address"] for d in b.connected_devices()], [SINK])
        self.assertFalse(b._filter_supported)

    def test_pair_success_verified_with_info(self):
        r = ScriptedRunner()
        r.on("info", NEW, out=fx("info_discovered_unpaired.txt"))
        r.on("info", NEW, out=info_text("info_discovered_unpaired.txt", paired=True))
        r.on("--agent", "NoInputNoOutput", "pair", NEW, out=fx("pair_ok.txt"))
        make(r).pair(NEW)
        self.assertIn(["/usr/bin/bluetoothctl", "--agent", "NoInputNoOutput", "pair", NEW], r.calls)

    def test_pair_refused(self):
        r = ScriptedRunner().on("info", NEW, out=fx("info_discovered_unpaired.txt"))
        r.on("--agent", "NoInputNoOutput", "pair", NEW, rc=1, out=fx("pair_failed.txt"))
        with self.assertRaises(PairingFailed) as cm:
            make(r).pair(NEW)
        self.assertIn("AuthenticationFailed", str(cm.exception))

    def test_pair_unknown_device(self):
        r = ScriptedRunner().on("info", NEW, rc=1, out=f"Device {NEW} not available")
        with self.assertRaises(DeviceNotFound):
            make(r).pair(NEW)

    def test_pair_already_paired_is_noop(self):
        r = ScriptedRunner().on("info", SPEAKER, out=fx("info_paired_disconnected.txt"))
        make(r).pair(SPEAKER)
        self.assertFalse(any("pair" in c for c in r.calls))

    def test_connect_ok(self):
        r = ScriptedRunner()
        r.on("info", SPEAKER, out=fx("info_paired_disconnected.txt"))
        r.on("info", SPEAKER, out=info_text("info_paired_disconnected.txt", connected=True))
        r.on("connect", SPEAKER, out=fx("connect_ok.txt"))
        make(r).connect(SPEAKER)

    def test_connect_out_of_range(self):
        r = ScriptedRunner().on("info", SPEAKER, out=fx("info_paired_disconnected.txt"))
        r.on("connect", SPEAKER, rc=1, out=fx("connect_out_of_range.txt"))
        with self.assertRaises(ConnectionFailed) as cm:
            make(r).connect(SPEAKER)
        self.assertIn("out of range", str(cm.exception))

    def test_connect_profile_unavailable_hints_bluealsa(self):
        r = ScriptedRunner().on("info", SPEAKER, out=fx("info_paired_disconnected.txt"))
        r.on("connect", SPEAKER, rc=1,
             out="Failed to connect: org.bluez.Error.Failed br-connection-profile-unavailable")
        with self.assertRaises(ConnectionFailed) as cm:
            make(r).connect(SPEAKER)
        self.assertIn("bluealsa", str(cm.exception))

    def test_connect_timeout_but_connected_counts_as_success(self):
        r = ScriptedRunner()
        r.on("info", SPEAKER, out=fx("info_paired_disconnected.txt"))
        r.on("info", SPEAKER, out=info_text("info_paired_disconnected.txt", connected=True))
        r.on("connect", SPEAKER, rc=-1, timed_out=True)
        make(r).connect(SPEAKER)

    def test_disconnect_remove_trust(self):
        r = ScriptedRunner()
        r.on("disconnect", SINK, out="Successful disconnected")
        r.on("info", SINK, out=info_text("info_connected_sink.txt", connected=False))
        r.on("trust", SINK, out="Changing ... trust succeeded")
        b = make(r)
        b.disconnect(SINK)
        b.trust(SINK)
        r2 = ScriptedRunner().on("remove", SINK, out="Device has been removed")
        r2.on("info", SINK, rc=1, out=f"Device {SINK} not available")
        make(r2).remove(SINK)
        self.assertIn(["/usr/bin/bluetoothctl", "remove", SINK], r2.calls)

    def test_scan_uses_timeout_and_reports_new_devices(self):
        r = ScriptedRunner()
        r.scan_output = fx("scan_on.txt")
        found = []
        make(r).scan(10, found.append)
        self.assertEqual(r.spawned, [["/usr/bin/bluetoothctl", "--timeout", "10", "scan", "on"]])
        self.assertEqual([f["address"] for f in found], [NEW, "5A:3F:21:9C:0D:7E", SPEAKER])
        self.assertEqual(found[1]["name"], "")

    def test_codec_report(self):
        r = ScriptedRunner().on("list-pcms", out=fx("bluealsactl_list.txt"))
        r.on("info", "/org/bluealsa/hci0/dev_00_1B_66_A1_B2_C3/a2dpsrc/sink",
             out=fx("bluealsactl_info.txt"))
        self.assertEqual(make(r).codec(SINK), "AAC")
        b = BluetoothctlBackend(ScriptedRunner(), bluetoothctl="x", resolve_paths=False)
        self.assertIsNone(b.codec(SINK))   # no bluealsactl → not reported


if __name__ == "__main__":
    unittest.main()
