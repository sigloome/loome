"""P2 admission tests: real Mach CPU%, optional macmon enrichment, hysteresis, stepped concurrency,
demoted load_1m fallback, and top-process throttle attribution.

Tagged with [WI-55bbcdff] (decision D-25562c02). Uses temp dirs and fake readers only.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from core.workflow import admission, autopilot_config  # noqa: E402

GIB = 1024 ** 3


def reading(**over):
    base = {
        "disk_free": 200 * GIB,
        "disk_total": 500 * GIB,
        "compressed": 1 * GIB,
        "ram": 64 * GIB,
        "swap_used": 0,
        "pressure": "normal",
    }
    base.update(over)
    return base


class FakeReader:
    def __init__(self, data, top=None):
        self.data = data
        self.top = top
        self.top_calls = 0

    def read(self):
        return dict(self.data)

    def top_processes(self, limit=5):
        self.top_calls += 1
        if isinstance(self.top, Exception):
            raise self.top
        return list(self.top or [])[:limit]


class FakeReaderNoTop:
    def __init__(self, data):
        self.data = data

    def read(self):
        return dict(self.data)


class TmpCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)


class MacosCpuAndMacmonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = REPO / "adapters" / "macos" / "admission" / "reader.py"
        spec = importlib.util.spec_from_file_location("macos_reader_p2_test", path)
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)

    def test_cpu_ticks_delta_calculation(self):
        """[WI-55bbcdff] Mach CPU tick deltas compute busy percentage accurately and reject wraps/zeros."""
        prev = (1000, 500, 8500, 0)
        curr = (1200, 700, 9100, 0)  # +200 user, +200 sys, +600 idle => 400/1000 = 40%
        self.assertAlmostEqual(self.mod.cpu_pct_from_ticks(prev, curr), 40.0)
        # Nice ticks count as busy.
        self.assertAlmostEqual(self.mod.cpu_pct_from_ticks((0, 0, 0, 0), (10, 10, 70, 10)), 30.0)
        # Zero delta / counter reset / missing sample return None.
        self.assertIsNone(self.mod.cpu_pct_from_ticks(prev, prev))
        self.assertIsNone(self.mod.cpu_pct_from_ticks(curr, prev))
        self.assertIsNone(self.mod.cpu_pct_from_ticks(None, curr))
        self.assertIsNone(self.mod.cpu_pct_from_ticks(prev, None))

    def test_macmon_json_parser(self):
        """[WI-55bbcdff] macmon pipe JSON parser extracts P/E-core %, SoC temp, and package watts."""
        sample = json.dumps({
            "cpu_usage_pct": 0.798288,
            "pcpu_usage": [2880, 0.625],
            "ecpu_usage": [3876, 0.884932],
            "temp": {"cpu_temp_avg": 84.112129, "gpu_temp_avg": 78.0},
            "chip_power": 45.37476,
            "cpu_power": 34.86,
        })
        parsed = self.mod.parse_macmon_json(sample)
        self.assertAlmostEqual(parsed["cpu_pct"], 79.83, places=2)
        self.assertAlmostEqual(parsed["p_core_pct"], 62.5, places=2)
        self.assertAlmostEqual(parsed["e_core_pct"], 88.49, places=2)
        self.assertAlmostEqual(parsed["soc_temp_c"], 84.11, places=2)
        self.assertAlmostEqual(parsed["package_watts"], 45.37, places=2)

        # Fallback keys when *_usage arrays omitted and chip_power missing.
        minimal = json.dumps({
            "pcpu_scaled_ratio": 0.4,
            "ecpu_scaled_ratio": 0.2,
            "all_power": 18.5,
        })
        parsed_min = self.mod.parse_macmon_json(minimal)
        self.assertAlmostEqual(parsed_min["p_core_pct"], 40.0)
        self.assertAlmostEqual(parsed_min["e_core_pct"], 20.0)
        self.assertAlmostEqual(parsed_min["package_watts"], 18.5)
        self.assertNotIn("soc_temp_c", parsed_min)

        # Corrupt / empty output returns {}.
        self.assertEqual(self.mod.parse_macmon_json("not json"), {})
        self.assertEqual(self.mod.parse_macmon_json(""), {})

    def test_macmon_fallback_when_missing_disabled_or_times_out(self):
        """[WI-55bbcdff] missing, opted-out, failing, or timed-out macmon never breaks read()."""
        with mock.patch.dict(os.environ, {"LOOME_NO_MACMON": "1"}):
            self.assertEqual(self.mod._read_macmon(), {})

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LOOME_NO_MACMON", None)
            os.environ.pop("LOOME_MACMON_BIN", None)
            with mock.patch.object(self.mod.shutil, "which", return_value=None):
                self.assertEqual(self.mod._read_macmon(), {})

        with mock.patch.dict(os.environ, {"LOOME_MACMON_BIN": "/nonexistent/macmon"}):
            os.environ.pop("LOOME_NO_MACMON", None)
            with mock.patch.object(
                self.mod.subprocess, "run", side_effect=subprocess.TimeoutExpired("macmon", 2),
            ):
                self.assertEqual(self.mod._read_macmon(), {})

        # read() still succeeds with Mach CPU% when macmon is disabled.
        with mock.patch.dict(os.environ, {"LOOME_NO_MACMON": "1"}), \
                mock.patch.object(self.mod, "read_mach_cpu_ticks", side_effect=[
                    (100, 50, 850, 0),
                    (150, 100, 950, 0),
                ]), \
                mock.patch.object(self.mod.time, "sleep", return_value=None), \
                mock.patch.object(self.mod, "_run", side_effect=lambda *argv, **kw: (
                    "6\n" if "hw.perflevel0.logicalcpu" in argv
                    else "12\n" if "hw.perflevel1.logicalcpu" in argv
                    else None
                )):
            self.mod._last_cpu_ticks = None
            out = self.mod.read(tempfile.gettempdir())
        self.assertAlmostEqual(out["cpu_pct"], 50.0)
        self.assertEqual(out["cpu_ticks"], [150, 100, 950, 0])
        self.assertEqual(out["p_core_count"], 6)
        self.assertEqual(out["e_core_count"], 12)
        self.assertIsNone(out["thermal_level"])
        self.assertNotIn("p_core_pct", out)

    def test_top_processes_parsing_classification_and_redaction(self):
        """[WI-55bbcdff] top_processes returns bounded top-5 with structural classification and safe names."""
        ps_out = "\n".join([
            "101   1  12.0   51200 WindowServer",
            "202 100 180.5 1048576 /usr/bin/python3",
            "303 200  95.0  262144 /opt/homebrew/bin/python3",
            "404 100  45.2  131072 /Users/me/.loome/bin/runner",
            "505   1   8.0   65536 node",
            "606   1   1.0    4096 launchd",
        ])
        argv_map = {
            202: "python3 /Users/me/code/loome/core/delivery-workflow/delivery.py self-apply feat/x",
            303: "python3 -B dev/run_tests.py --changed",
            404: "python3 /Users/me/code/loome-wt-p2/core/delivery-workflow/autopilot.py tick",
            101: "WindowServer -daemon",
            505: "node https://secret.example.com?token=abc",
            606: "launchd",
        }
        top = self.mod.parse_top_processes(ps_out, limit=5, argv_by_pid=argv_map)
        self.assertEqual(len(top), 5)
        self.assertEqual([p["pid"] for p in top], [202, 303, 404, 101, 505])
        self.assertEqual(top[0]["class"], "loome_self_apply")
        self.assertEqual(top[1]["class"], "loome_test")
        self.assertEqual(top[2]["class"], "loome_run")
        self.assertEqual(top[3]["class"], "external")
        self.assertEqual(top[4]["class"], "external")
        # Names are basenames only — no paths, secrets, or URLs.
        for entry in top:
            self.assertNotIn("/", entry["name"])
            self.assertNotIn("?", entry["name"])
            self.assertNotIn("token", entry["name"])
            self.assertNotIn("secret", entry["name"])


class AdmissionCpuHysteresisTests(TmpCase):
    def check(self, data, *, reader=None, **kw):
        r = reader if reader is not None else FakeReaderNoTop(data)
        return admission.check("background", state_root=self.root, reader=r, **kw)

    def test_defaults_include_p2_cpu_thresholds(self):
        """[WI-55bbcdff] autopilot_config exposes P2 CPU hysteresis, step-down, and extreme load defaults."""
        cfg = autopilot_config.load(self.root)
        adm = cfg["admission"]
        self.assertEqual(adm["cpu_pause_pct"], 85.0)
        self.assertEqual(adm["cpu_resume_pct"], 65.0)
        self.assertEqual(adm["cpu_consecutive_samples"], 2)
        self.assertEqual(adm["cpu_step_down_pct"], 60.0)
        self.assertEqual(adm["load_extreme_per_core"], 2.0)
        self.assertEqual(adm["starvation_threshold_min"], 30)

    def test_load_1m_demoted_when_cpu_pct_valid(self):
        """[WI-55bbcdff] load_1m spike admits when cpu_pct is low; extreme load >= 2.0 * cores still halts."""
        cfg = autopilot_config.load(self.root)
        # 18 cores: old 0.85 limit = 15.3, extreme 2.0 limit = 36.0.
        d_spike = self.check(
            reading(load_1m=25.0, cpu_count=18, cpu_pct=40.0),
            config=cfg, now=1000.0,
        )
        self.assertTrue(d_spike.admit)
        self.assertEqual(d_spike.reasons, [])
        self.assertIsNone(d_spike.max_background_slots)

        d_extreme = self.check(
            reading(load_1m=36.0, cpu_count=18, cpu_pct=40.0),
            config=cfg, now=1060.0,
        )
        self.assertFalse(d_extreme.admit)
        self.assertTrue(any("load average 36.00" in r for r in d_extreme.reasons))

    def test_cpu_hysteresis_consecutive_pause_and_resume(self):
        """[WI-55bbcdff] 2 consecutive ticks >= 85% pause; stays paused at 72%; resumes at <= 65%."""
        cfg = autopilot_config.load(self.root)
        # Tick 1 at 90%: 1/2 consecutive -> not yet paused, but stepped down to 1 slot.
        d1 = self.check(reading(cpu_pct=90.0), config=cfg, now=1000.0)
        self.assertTrue(d1.admit)
        self.assertEqual(d1.max_background_slots, 1)

        # Tick 2 at 90%: 2/2 consecutive -> PAUSED.
        d2 = self.check(reading(cpu_pct=90.0), config=cfg, now=1060.0)
        self.assertFalse(d2.admit)
        self.assertTrue(any("90.0%" in r for r in d2.reasons))

        # Tick 3 at 72%: above resume_pct (65%) -> STAYS PAUSED (hysteresis).
        d3 = self.check(reading(cpu_pct=72.0), config=cfg, now=1120.0)
        self.assertFalse(d3.admit)
        self.assertTrue(any("hysteresis" in r or "resume" in r for r in d3.reasons))

        # Tick 4 at 60%: <= 65% -> RESUMES (still >= 60% step_down_pct so capped at 1 slot).
        d4 = self.check(reading(cpu_pct=60.0), config=cfg, now=1180.0)
        self.assertTrue(d4.admit)
        self.assertEqual(d4.max_background_slots, 1)

        # State file is private (0600).
        st_path = self.root / "workflow" / admission.STATE_NAME
        self.assertTrue(st_path.is_file())
        self.assertEqual(st_path.stat().st_mode & 0o777, 0o600)

    def test_stepped_concurrency_slot_cap(self):
        """[WI-55bbcdff] unpaused cpu_pct 70% caps background slots to 1; 45% leaves uncapped."""
        cfg = autopilot_config.load(self.root)
        d_mid = self.check(reading(cpu_pct=70.0), config=cfg, now=1000.0)
        self.assertTrue(d_mid.admit)
        self.assertEqual(d_mid.max_background_slots, 1)

        d_low = self.check(reading(cpu_pct=45.0), config=cfg, now=1060.0)
        self.assertTrue(d_low.admit)
        self.assertIsNone(d_low.max_background_slots)

    def test_p_core_pct_used_as_primary_signal_when_present(self):
        """[WI-55bbcdff] p_core_pct overrides aggregate cpu_pct as primary CPU signal when available."""
        cfg = autopilot_config.load(self.root)
        d1 = self.check(reading(cpu_pct=40.0, p_core_pct=92.0), config=cfg, now=1000.0)
        self.assertTrue(d1.admit)
        self.assertEqual(d1.max_background_slots, 1)
        d2 = self.check(reading(cpu_pct=40.0, p_core_pct=92.0), config=cfg, now=1060.0)
        self.assertFalse(d2.admit)
        self.assertTrue(any("p_core_pct" in r or "P-core" in r for r in d2.reasons))

    def test_cpu_ticks_computed_across_consecutive_checks(self):
        """[WI-55bbcdff] admission persists cpu_ticks in admission-state.json for inter-tick CPU%."""
        cfg = autopilot_config.load(self.root)
        d1 = self.check(reading(cpu_ticks=[1000, 500, 8500, 0]), config=cfg, now=1000.0)
        self.assertTrue(d1.admit)
        # Next tick: +900 busy, +100 idle => 90% (1/2 consecutive)
        d2 = self.check(reading(cpu_ticks=[1600, 800, 8600, 0]), config=cfg, now=1060.0)
        self.assertTrue(d2.admit)
        self.assertAlmostEqual(d2.readings["cpu_pct"], 90.0)
        self.assertEqual(d2.max_background_slots, 1)
        # Next tick: +900 busy, +100 idle => 90% (2/2 consecutive -> PAUSED)
        d3 = self.check(reading(cpu_ticks=[2200, 1100, 8700, 0]), config=cfg, now=1120.0)
        self.assertFalse(d3.admit)
        self.assertAlmostEqual(d3.readings["cpu_pct"], 90.0)

    def test_legacy_reader_without_cpu_pct_preserves_load_max_per_core(self):
        """[WI-55bbcdff] legacy reader omitting cpu_pct keeps exact load_max_per_core=0.85 behavior."""
        cfg = autopilot_config.load(self.root)
        self.assertTrue(self.check(reading(load_1m=15.2, cpu_count=18), config=cfg, record=False).admit)
        d = self.check(reading(load_1m=15.3, cpu_count=18), config=cfg, record=False)
        self.assertFalse(d.admit)
        self.assertIn("1m load average 15.30", d.reasons[0])

    def test_throttle_attaches_bounded_sanitized_top_processes(self):
        """[WI-55bbcdff] paused decision attaches top <= 5 sanitized processes; admit does not query."""
        cfg = autopilot_config.load(self.root)
        fake_top = [
            {"pid": i, "ppid": 1, "cpu_pct": 100.0 - i, "rss_mib": 128.0,
             "name": f"/secret/path/proc{i}?token=xyz", "class": "loome_run" if i == 1 else "bogus"}
            for i in range(1, 8)
        ]
        reader = FakeReader(reading(load_1m=40.0, cpu_count=18, cpu_pct=50.0), top=fake_top)
        d_pause = self.check({}, reader=reader, config=cfg, now=1000.0)
        self.assertFalse(d_pause.admit)
        self.assertEqual(reader.top_calls, 1)
        procs = d_pause.readings["top_processes"]
        self.assertEqual(len(procs), 5)
        self.assertEqual(procs[0]["class"], "loome_run")
        self.assertEqual(procs[1]["class"], "external")
        for p in procs:
            self.assertNotIn("/", p["name"])
            self.assertNotIn("token", p["name"])
            self.assertNotIn("?", p["name"])

        # Healthy decision skips top_processes call.
        healthy_reader = FakeReader(reading(load_1m=1.0, cpu_count=18, cpu_pct=20.0), top=fake_top)
        d_ok = self.check({}, reader=healthy_reader, config=cfg, now=1060.0)
        self.assertTrue(d_ok.admit)
        self.assertEqual(healthy_reader.top_calls, 0)
        self.assertNotIn("top_processes", d_ok.readings)

        # Raising top_processes() never crashes check().
        bad_reader = FakeReader(reading(disk_free=1 * GIB), top=RuntimeError("ps failed"))
        d_err = self.check({}, reader=bad_reader, config=cfg, now=1120.0)
        self.assertFalse(d_err.admit)
        self.assertNotIn("top_processes", d_err.readings)

    def test_state_file_symlink_refused_and_record_false_writes_nothing(self):
        """[WI-55bbcdff] admission-state.json refuses symlinks and record=False leaves no files."""
        cfg = autopilot_config.load(self.root)
        target = self.root / "target.json"
        target.write_text(json.dumps({"cpu_paused": True, "cpu_consecutive": 5}))
        st_path = self.root / "workflow" / admission.STATE_NAME
        st_path.parent.mkdir(parents=True)
        st_path.symlink_to(target)

        # Symlinked state is ignored and not written through.
        d = self.check(reading(cpu_pct=50.0), config=cfg, now=1000.0)
        self.assertTrue(d.admit)
        self.assertTrue(any("symlink" in n for n in d.notes))
        self.assertEqual(json.loads(target.read_text())["cpu_paused"], True)

        fresh = Path(tempfile.mkdtemp(dir=self.root))
        d2 = admission.check("background", state_root=fresh,
                             reader=FakeReaderNoTop(reading(cpu_pct=90.0)),
                             config=cfg, record=False, now=1000.0)
        self.assertTrue(d2.admit)
        self.assertEqual(list(fresh.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
