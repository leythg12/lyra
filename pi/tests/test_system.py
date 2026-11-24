"""lyra.device.system: /proc and /sys parsing with fixture trees, storage metrics + cache."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lyra.config import Paths
from lyra.device import system

MEMINFO = """MemTotal:         948304 kB
MemFree:          512000 kB
MemAvailable:     700000 kB
Buffers:           20000 kB
Cached:           150000 kB
SwapCached:            0 kB
SwapTotal:        262140 kB
SwapFree:         262000 kB
HugePages_Total:       0
"""


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="ascii")


class FixtureTree(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.proc, self.sys = base / "proc", base / "sys"
        write(self.proc / "meminfo", MEMINFO)
        write(self.proc / "uptime", "12345.67 40000.00\n")
        write(self.proc / "loadavg", "0.42 0.30 0.20 1/123 4567\n")
        write(self.proc / "swaps", "Filename\tType\tSize\tUsed\tPriority\n/dev/zram0  partition\t262140\t140\t100\n")
        write(self.sys / "class/thermal/thermal_zone0/temp", "48686\n")
        # the real path contains "soc:firmware" - ':' is not allowed in Windows file names
        patcher = mock.patch.object(system, "THROTTLED_SYSFS", "devices/platform/soc/soc_firmware/get_throttled")
        patcher.start()
        self.addCleanup(patcher.stop)
        write(self.sys / system.THROTTLED_SYSFS, "50005\n")

    def tearDown(self) -> None:
        self._tmp.cleanup()


class SystemMetricsTest(FixtureTree):
    def test_contract_keys_exactly(self) -> None:
        m = system.system_metrics(self.proc, self.sys)
        self.assertEqual(set(m), {"cpu_temp_c", "mem_used_bytes", "mem_total_bytes", "uptime_s", "load_1m",
                                  "throttled"})

    def test_values(self) -> None:
        m = system.system_metrics(self.proc, self.sys)
        self.assertEqual(m["mem_total_bytes"], 948304 * 1024)
        self.assertEqual(m["mem_used_bytes"], (948304 - 700000) * 1024)
        self.assertEqual(m["uptime_s"], 12345.67)
        self.assertEqual(m["load_1m"], 0.42)
        self.assertEqual(m["cpu_temp_c"], 48.7)

    def test_meminfo_without_memavailable(self) -> None:
        write(self.proc / "meminfo", "MemTotal: 1000 kB\nMemFree: 100 kB\nBuffers: 50 kB\nCached: 250 kB\n")
        m = system.system_metrics(self.proc, self.sys)
        self.assertEqual(m["mem_used_bytes"], (1000 - 400) * 1024)

    def test_missing_files_do_not_raise(self) -> None:
        empty = Path(self._tmp.name) / "empty"
        empty.mkdir()
        m = system.system_metrics(empty, empty)
        self.assertIsNone(m["cpu_temp_c"])
        self.assertIsInstance(m["uptime_s"], float)
        self.assertIn("mem_total_bytes", m)

    def test_bad_temperature_falls_back_to_other_zone(self) -> None:
        write(self.sys / "class/thermal/thermal_zone0/temp", "garbage\n")
        write(self.sys / "class/thermal/thermal_zone1/temp", "51000\n")
        self.assertEqual(system.cpu_temp_c(self.sys), 51.0)

    def test_real_host_does_not_raise(self) -> None:
        m = system.system_metrics()
        self.assertEqual(len(m), 6)


class DetailsTest(FixtureTree):
    def test_details_and_throttling(self) -> None:
        d = system.system_details(self.proc, self.sys)
        self.assertEqual(d["swap_total_bytes"], 262140 * 1024)
        self.assertEqual(d["swap_used_bytes"], 140 * 1024)
        self.assertEqual(d["swaps"][0]["device"], "/dev/zram0")
        self.assertEqual(d["throttled"], "0x50005")
        self.assertEqual(d["throttled_flags"], ["under-voltage", "throttled",
                                                "under-voltage-occurred", "throttling-occurred"])

    def test_vcgencmd_parse(self) -> None:
        self.assertEqual(system.parse_vcgencmd_throttled("throttled=0x0\n"), 0)
        self.assertEqual(system.parse_vcgencmd_throttled("throttled=0x50000"), 0x50000)
        self.assertIsNone(system.parse_vcgencmd_throttled("error"))
        self.assertEqual(system.decode_throttled(0), [])

    def test_throttled_now_from_sysfs(self) -> None:
        # fixture mask 0x50005: under-voltage + throttled right now
        self.assertIs(system.throttled_now(self.sys), True)
        self.assertIs(system.system_metrics(self.proc, self.sys)["throttled"], True)
        write(self.sys / system.THROTTLED_SYSFS, "50000\n")  # only "occurred since boot" bits
        self.assertIs(system.throttled_now(self.sys), False)

    def test_throttled_now_vcgencmd_fallback_and_unknown(self) -> None:
        empty = Path(self._tmp.name) / "nosys"
        empty.mkdir()
        self.assertIs(system.throttled_now(empty, vcgencmd=lambda: 0x4), True)
        self.assertIs(system.throttled_now(empty, vcgencmd=lambda: 0x0), False)
        self.assertIsNone(system.throttled_now(empty, vcgencmd=lambda: None))


class StorageMetricsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.paths = Paths(Path(self._tmp.name) / "lyra")
        self.paths.ensure()
        system.clear_cache()

    def tearDown(self) -> None:
        system.clear_cache()
        self._tmp.cleanup()

    def test_sizes_and_keys(self) -> None:
        (self.paths.music_cloud / "ab").mkdir()
        (self.paths.music_cloud / "ab" / "ab12.flac").write_bytes(b"x" * 1000)
        (self.paths.music_local / "song.mp3").write_bytes(b"y" * 234)
        (self.paths.cache / "t.part").write_bytes(b"z" * 5000)  # not music
        m = system.storage_metrics(self.paths)
        self.assertEqual(set(m), {"total_bytes", "free_bytes", "music_bytes"})
        self.assertEqual(m["music_bytes"], 1234)
        self.assertGreater(m["total_bytes"], 0)
        self.assertLessEqual(m["free_bytes"], m["total_bytes"])

    def test_music_size_cached_for_60s(self) -> None:
        now = [1000.0]
        clock = lambda: now[0]  # noqa: E731
        f = self.paths.music_local / "a.flac"
        f.write_bytes(b"a" * 10)
        self.assertEqual(system.storage_metrics(self.paths, clock=clock)["music_bytes"], 10)
        f.write_bytes(b"a" * 99)
        now[0] += 59
        self.assertEqual(system.storage_metrics(self.paths, clock=clock)["music_bytes"], 10)
        now[0] += 2
        self.assertEqual(system.storage_metrics(self.paths, clock=clock)["music_bytes"], 99)

    def test_missing_root_uses_parent_filesystem(self) -> None:
        p = Paths(Path(self._tmp.name) / "does" / "not" / "exist")
        m = system.storage_metrics(p)
        self.assertEqual(m["music_bytes"], 0)
        self.assertGreater(m["total_bytes"], 0)


if __name__ == "__main__":
    unittest.main()
