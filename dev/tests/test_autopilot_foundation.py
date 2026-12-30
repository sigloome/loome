"""Autopilot phase 1, track A: run store v2, slots, config, admission, platform reader.

Ids [AP1.ACn] name the checks. No real system calls except one smoke test on macOS.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from core.workflow import admission, autopilot_config, slots, starvation  # noqa: E402
from core.workflow.run_store import RunStore, default_db_path  # noqa: E402

GIB = 1024 ** 3

class TmpCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.store = RunStore(default_db_path(self.root))


class RunStoreV2Tests(TmpCase):
    def test_ap1_ac1_fresh_db_is_v2_and_open_run_still_works(self):
        """[AP1.AC1] fresh DB is v2; open_run/finish_run keep their behaviour."""
        self.store.open_run("c1", "ch", "conv", "actor", mode="m", projects=["a"])
        self.assertEqual(self.store.get_run("c1")["kind"], "chat")
        self.store.finish_run("c1", "done")
        self.assertEqual(self.store.get_run("c1")["status"], "done")
        self.assertEqual(default_db_path("/x"), Path("/x/workflow/runs.db"))

    def test_ap1_ac2_transition_fields_and_whitelist(self):
        """[AP1.AC2] transition is conditional, writes fields; unknown fields rejected."""
        self.store.create_run("b1", kind="background", work_item_ref="i-1", start_args={"a": [1]})
        self.assertEqual(self.store.get_run("b1")["start_args"], {"a": [1]})
        self.assertFalse(self.store.transition("b1", ["waiting"], "running"))
        self.assertTrue(self.store.transition("b1", ["queued"], "running", pid=42, worktree="/w"))
        run = self.store.get_run("b1")
        self.assertEqual((run["status"], run["pid"], run["worktree"]), ("running", 42, "/w"))
        self.store.set_fields("b1", attempts=2)
        self.assertEqual(self.store.get_run("b1")["attempts"], 2)
        with self.assertRaises(ValueError):
            self.store.transition("b1", ["running"], "done", bogus=1)
        self.assertEqual(self.store.count("background"), 1)
        self.assertEqual([r["run_id"] for r in self.store.list_runs(kind="background", status="running")], ["b1"])

    def test_ap1_ac2_concurrent_claim_exactly_one(self):
        """[AP1.AC2] two concurrent claims of one queued row: exactly one True."""
        for round_no in range(5):
            rid = f"c{round_no}"
            self.store.create_run(rid, kind="background")
            results: list[bool] = []
            barrier = threading.Barrier(2)

            def claim():
                barrier.wait()
                results.append(self.store.transition(rid, ["queued"], "running"))

            threads = [threading.Thread(target=claim) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(sorted(results), [False, True])


class SlotsTests(TmpCase):
    def test_ap1_ac3_acquire_respects_limit_concurrently(self):
        """[AP1.AC3] with limit 2, 6 concurrent acquirers get exactly 2 slots."""
        for i in range(6):
            self.store.create_run(f"s{i}", kind="background")
        results: list[bool] = []
        barrier = threading.Barrier(6)

        def go(i):
            barrier.wait()
            results.append(slots.acquire(self.store, f"s{i}", "background", 2, pid=i))

        threads = [threading.Thread(target=go, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(results), 2)
        self.assertEqual(self.store.count("background"), 2)

    def test_ap1_ac3_release_by_leaving_running(self):
        """[AP1.AC3] a slot frees when the run leaves running; other kinds are independent."""
        for rid in ("a", "b"):
            self.store.create_run(rid, kind="background")
        self.assertTrue(slots.acquire(self.store, "a", "background", 1))
        self.assertFalse(slots.acquire(self.store, "b", "background", 1))
        self.store.transition("a", ["running"], "done")
        self.assertTrue(slots.acquire(self.store, "b", "background", 1))
        self.assertFalse(slots.acquire(self.store, "b", "background", 1))  # no longer queued
        self.assertFalse(slots.acquire(self.store, "zz", "background", 0))


def _mp_acquire(args):
    db, run_id = args
    from core.workflow import slots as s
    from core.workflow.run_store import RunStore as R
    return s.acquire(R(db), run_id, "background", 2)


class SlotsProcessTests(TmpCase):
    def test_ap1_ac3_two_process_acquire_respects_limit(self):
        """[AP1.AC3] separate processes cannot exceed the limit."""
        import multiprocessing
        for i in range(6):
            self.store.create_run(f"p{i}", kind="background")
        ctx = multiprocessing.get_context("spawn")
        with ctx.Pool(2) as pool:
            got = pool.map(_mp_acquire, [(str(self.store.db_path), f"p{i}") for i in range(6)])
        self.assertEqual(sum(got), 2)
        self.assertEqual(self.store.count("background"), 2)

    def test_ap1_ac3_claim_runs_fn_only_under_limit(self):
        """[AP1.AC3] claim calls fn only when a slot is free and returns its result."""
        self.store.create_run("q1", kind="background")
        calls = []
        self.assertEqual(slots.claim(self.store, "background", 1, lambda: calls.append(1) or "ok"), "ok")
        self.store.transition("q1", ["queued"], "running")
        self.assertIsNone(slots.claim(self.store, "background", 1, lambda: calls.append(2)))
        self.assertEqual(calls, [1])

    def test_ap1_ac3_acquire_checks_kind_and_quota_rows(self):
        """[AP1.AC3] acquire and transition leave other kinds and quota-waiting rows alone."""
        self.store.create_run("k1", kind="chat")
        self.assertFalse(slots.acquire(self.store, "k1", "background", 5))
        self.store.open_background("w1", "t", status="waiting", wait_reason="quota")
        self.assertFalse(self.store.transition("w1", ["waiting", "interrupted"], "running"))
        self.store.open_background("w2", "t", status="waiting", wait_reason=None)
        self.assertTrue(self.store.transition("w2", ["waiting"], "running"))
        with self.assertRaises(ValueError):
            self.store.create_run("bad", kind="other")


class ConfigTests(TmpCase):
    def test_ap1_ac4_defaults_merge_and_errors(self):
        """[AP1.AC4] [IT-5c37d79f] [IT-0390db24.AC1] missing file gives defaults (sandbox=False); partial file deep-merges; bad JSON raises."""
        cfg = autopilot_config.load(self.root)
        self.assertFalse(cfg["enabled"])
        self.assertFalse(cfg["sandbox"])
        self.assertEqual(cfg["slots"], {"background": 1, "chat": 2, "scheduled": 1})
        self.assertEqual(cfg["admission"]["disk_free_min_gib"], 30)
        self.assertIsNone(cfg["admission"]["compressed_max_pct_of_ram"])
        self.assertEqual((cfg["ceiling"], cfg["outlets"], cfg["notify_policy"]), ("T1", ["local"], None))
        path = self.root / "config" / "autopilot.json"
        path.parent.mkdir()
        path.write_text(json.dumps({"enabled": True, "sandbox": True, "slots": {"background": 3}}))
        cfg = autopilot_config.load(self.root)
        self.assertEqual((cfg["enabled"], cfg["sandbox"], cfg["slots"]),
                         (True, True, {"background": 3, "chat": 2, "scheduled": 1}))
        path.write_text("{nope")
        with self.assertRaises(autopilot_config.AutopilotConfigError):
            autopilot_config.load(self.root)
        for bad in ({"slots": 5}, {"admission": []}, {"enabled": "yes"}, {"sandbox": "yes"},
                    {"outlets": "local"}, [1]):
            with self.subTest(bad=bad):
                path.write_text(json.dumps(bad))
                with self.assertRaises(autopilot_config.AutopilotConfigError):
                    autopilot_config.load(self.root)

    def test_ap1_ac4_symlink_refused(self):
        """[AP1.AC4] a symlinked config file or directory is refused with the symlink error."""
        real = self.root / "real.json"
        real.write_text("{}")
        (self.root / "config").mkdir()
        (self.root / "config" / "autopilot.json").symlink_to(real)
        with self.assertRaises(autopilot_config.AutopilotConfigSymlinkError):
            autopilot_config.load(self.root)
        other = Path(tempfile.mkdtemp(dir=self.root))
        (other / "config").symlink_to(self.root / "config")
        with self.assertRaises(autopilot_config.AutopilotConfigSymlinkError):
            autopilot_config.load(other)
        self.assertTrue(issubclass(autopilot_config.AutopilotConfigSymlinkError, ValueError))


def reading(**over):
    base = {"disk_free": 200 * GIB, "disk_total": 500 * GIB, "compressed": 1 * GIB,
            "ram": 16 * GIB, "swap_used": 0, "pressure": "normal"}
    base.update(over)
    return base


class FakeReader:
    def __init__(self, data):
        self.data = data

    def read(self):
        if isinstance(self.data, Exception):
            raise self.data
        return self.data


class AdmissionTests(TmpCase):
    def check(self, data, **kw):
        return admission.check("background", state_root=self.root, reader=FakeReader(data), **kw)

    def test_ap1_ac5_healthy_admits(self):
        """[AP1.AC5] normal readings admit."""
        d = self.check(reading())
        self.assertTrue(d.admit)
        self.assertEqual(d.reasons, [])

    def test_ap1_ac5_each_signal_alone(self):
        """[AP1.AC5] each signal fires alone, with its numbers in the reason."""
        d = self.check(reading(disk_free=20 * GIB))
        self.assertFalse(d.admit)
        self.assertEqual(len(d.reasons), 1)
        self.assertIn("disk free 20.0 GiB", d.reasons[0])
        # percentage floor wins on a big volume: 10% of 1000 GiB = 100 GiB
        d = self.check(reading(disk_free=80 * GIB, disk_total=1000 * GIB))
        self.assertEqual(len(d.reasons), 1)
        self.assertIn("100.0 GiB", d.reasons[0])
        # Compressed memory is disabled by default; even 50% of RAM admits unless configured.
        d = self.check(reading(compressed=8 * GIB))  # 50% of 16 GiB
        self.assertTrue(d.admit)
        self.assertEqual(d.reasons, [])
        cfg = autopilot_config.load(self.root)
        cfg["admission"]["compressed_max_pct_of_ram"] = 40
        d = self.check(reading(compressed=7 * GIB), config=cfg)  # 40% of 16 = 6.4
        self.assertFalse(d.admit)
        self.assertEqual(len(d.reasons), 1)
        self.assertIn("compressed memory 7.0 GiB", d.reasons[0])
        d = self.check(reading(pressure="critical"))
        self.assertEqual(len(d.reasons), 1)
        self.assertIn("critical", d.reasons[0])
        self.assertTrue(self.check(reading(pressure="warning")).admit)
        cfg = autopilot_config.load(self.root)
        cfg["admission"]["pause_on_pressure"] = "warning"
        self.assertFalse(self.check(reading(pressure="warning"), config=cfg).admit)

    def test_ap1_ac5_unreadable_signals_fail_closed(self):
        """[AP1.AC5] a None reading for an enabled signal is a pause reason; disabled ones skip."""
        for key, text in (("disk_free", "disk free unreadable"), ("disk_total", "disk total unreadable"),
                          ("swap_used", "swap usage unreadable"), ("pressure", "memory pressure unreadable")):
            with self.subTest(key=key):
                d = self.check(reading(**{key: None}))
                self.assertFalse(d.admit)
                self.assertIn(text, d.reasons)
        for key in ("compressed", "ram"):
            with self.subTest(default_disabled=key):
                self.assertTrue(self.check(reading(**{key: None})).admit)
        comp_cfg = autopilot_config.load(self.root)
        comp_cfg["admission"]["compressed_max_pct_of_ram"] = 40
        for key, text in (("compressed", "compressed memory unreadable"), ("ram", "RAM size unreadable")):
            with self.subTest(compressed_enabled=key):
                d = self.check(reading(**{key: None}), config=comp_cfg)
                self.assertFalse(d.admit)
                self.assertIn(text, d.reasons)
        cfg = autopilot_config.load(self.root)
        cfg["admission"].update(disk_free_min_gib=None, disk_free_min_pct=None,
                                compressed_max_pct_of_ram=None, swap_growth_gib=None,
                                swap_used_max_gib=None, load_max_per_core=None,
                                boot_cooldown_sec=None, pause_on_pressure=None)
        self.assertTrue(self.check({k: None for k in reading()}, config=cfg).admit)

    def test_ap1_ac5_bad_types_and_config_fail_closed(self):
        """[AP1.AC5] bad reading types, bad thresholds and a bad pressure level pause with a reason."""
        d = self.check(reading(disk_free="lots"))
        self.assertFalse(d.admit)
        self.assertIn("admission check failed", d.reasons[0])
        cfg = autopilot_config.load(self.root)
        cfg["admission"]["compressed_max_pct_of_ram"] = "forty"
        self.assertIn("admission check failed", self.check(reading(), config=cfg).reasons[0])
        cfg = autopilot_config.load(self.root)
        cfg["admission"]["pause_on_pressure"] = "severe"
        d = self.check(reading(), config=cfg)
        self.assertFalse(d.admit)
        self.assertIn("invalid pause_on_pressure", d.reasons[0])
        (self.root / "config").mkdir()
        (self.root / "config" / "autopilot.json").write_text("{bad")
        d = self.check(reading())
        self.assertFalse(d.admit)
        self.assertIn("config unavailable", d.reasons[0])

    def test_ap1_ac5_swap_growth_over_window(self):
        """[AP1.AC5] swap growth >= 1 GiB within 15 min pauses; old samples are pruned."""
        t0 = 1_000_000.0
        self.assertTrue(self.check(reading(swap_used=1 * GIB), now=t0).admit)
        d = self.check(reading(swap_used=int(1.5 * GIB)), now=t0 + 300)
        self.assertTrue(d.admit)
        d = self.check(reading(swap_used=int(2.2 * GIB)), now=t0 + 600)
        self.assertFalse(d.admit)
        self.assertIn("swap grew", d.reasons[0])
        # 20 minutes later every earlier sample is outside the window
        # 20 minutes later; the newest older sample (2.2 GiB) stays as the baseline
        d = self.check(reading(swap_used=int(2.5 * GIB)), now=t0 + 600 + 1200)
        self.assertTrue(d.admit)
        lines = (self.root / "workflow" / "admission-samples.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 2)
        d = self.check(reading(swap_used=int(3.6 * GIB)), now=t0 + 600 + 1500)
        self.assertFalse(d.admit)

    def test_ap1_ac5_sparse_ticks_use_older_baseline(self):
        """[AP1.AC5] a single sample older than the window is still the baseline."""
        t0 = 1_000_000.0
        self.check(reading(swap_used=1 * GIB), now=t0)
        d = self.check(reading(swap_used=int(2.5 * GIB)), now=t0 + 3600)
        self.assertFalse(d.admit)
        self.assertIn("swap grew", d.reasons[0])

    def test_ap1_ac5_swap_shrink_and_reboot(self):
        """[AP1.AC5] swap shrinking (or resetting after reboot) never pauses; baseline is the window minimum."""
        t0 = 1_000_000.0
        self.check(reading(swap_used=6 * GIB), now=t0)
        self.assertTrue(self.check(reading(swap_used=0), now=t0 + 60).admit)  # reboot
        self.assertTrue(self.check(reading(swap_used=int(0.5 * GIB)), now=t0 + 120).admit)
        d = self.check(reading(swap_used=int(1.2 * GIB)), now=t0 + 180)  # +1.2 over the minimum (0)
        self.assertFalse(d.admit)

    def test_ap1_ac5_samples_file_private_symlink_and_write_failure(self):
        """[AP1.AC5] samples file is 0600; a symlink is ignored; a write failure keeps the decision."""
        t0 = 1_000_000.0
        self.check(reading(swap_used=GIB), now=t0)
        path = self.root / "workflow" / "admission-samples.jsonl"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with mock.patch.object(admission, "_write_samples", side_effect=OSError("disk full")):
            d = self.check(reading(swap_used=GIB), now=t0 + 60)
        self.assertTrue(d.admit)
        self.assertTrue(any("not saved" in n for n in d.notes))
        path.unlink()
        target = self.root / "elsewhere.jsonl"
        target.write_text(json.dumps({"t": t0, "swap_used": 0}) + "\n")
        path.symlink_to(target)
        d = self.check(reading(swap_used=5 * GIB), now=t0 + 60)
        self.assertTrue(d.admit)  # the symlinked history is not trusted
        self.assertTrue(any("symlink" in n for n in d.notes))
        self.assertEqual(len(target.read_text().splitlines()), 1)  # and never written through

    def test_ap1_ac5_record_false_writes_nothing(self):
        """[AP1.AC5] record=False leaves no sample file and no workflow dir."""
        fresh = Path(tempfile.mkdtemp(dir=self.root))
        d = admission.check("chat", state_root=fresh, reader=FakeReader(reading(swap_used=GIB)),
                            record=False, now=5.0)
        self.assertTrue(d.admit)
        self.assertEqual(list(fresh.iterdir()), [])

    def test_ap1_ac6_reader_error_fails_closed(self):
        """[AP1.AC6] a raising reader pauses with 'reader unavailable'."""
        d = self.check(RuntimeError("boom"))
        self.assertFalse(d.admit)
        self.assertTrue(d.reasons[0].startswith("reader unavailable:"))
        self.assertIn("boom", d.reasons[0])

    def test_ap1_ac6_missing_reader_fails_closed(self):
        """[AP1.AC6] no installed reader pauses rather than admitting."""
        empty = self.root / "empty-adapters"
        empty.mkdir()
        with mock.patch.dict("os.environ", {}, clear=False):
            import os
            os.environ.pop(admission.READER_ENV, None)
            with mock.patch.object(admission, "LOOME_ROOT", empty.parent / "nowhere"):
                d = admission.check("chat", state_root=self.root)
        self.assertFalse(d.admit)
        self.assertIn("reader unavailable", d.reasons[0])


STUB = "def read():\n    return {{'disk_free': {free}, 'disk_total': 100, 'compressed': 0, 'ram': 100, " \
       "'swap_used': 0, 'pressure': 'normal'}}\n"


class ReaderLoadingTests(TmpCase):
    def make_adapter(self, root: Path, name: str, free: int = 7) -> Path:
        d = root / name / "admission"
        d.mkdir(parents=True)
        (d / "reader.py").write_text(STUB.format(free=free))
        return d / "reader.py"

    def test_ap1_ac7_env_override(self):
        """[AP1.AC7] LOOME_ADMISSION_READER loads the named file by path."""
        path = self.make_adapter(self.root / "ad", "one", free=11)
        with mock.patch.dict("os.environ", {admission.READER_ENV: str(path)}):
            mod = admission.load_reader()
        self.assertEqual(mod.read()["disk_free"], 11)

    def test_ap1_ac7_exactly_one_installed(self):
        """[AP1.AC7] one installed reader is used; zero or several is an error."""
        ad = self.root / "ad"
        ad.mkdir()
        env = {k: v for k, v in __import__("os").environ.items() if k != admission.READER_ENV}
        with mock.patch.dict("os.environ", env, clear=True):
            with self.assertRaises(admission.AdmissionError):
                admission.load_reader(ad)
            self.make_adapter(ad, "alpha", free=3)
            self.assertEqual(admission.load_reader(ad).read()["disk_free"], 3)
            self.make_adapter(ad, "beta")
            with self.assertRaises(admission.AdmissionError) as ctx:
                admission.load_reader(ad)
            self.assertIn("exactly one", str(ctx.exception))


class MacosReaderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import importlib.util
        path = REPO / "adapters" / "macos" / "admission" / "reader.py"
        spec = importlib.util.spec_from_file_location("macos_reader_under_test", path)
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)

    def setUp(self):
        self._saved_ticks = self.mod._last_cpu_ticks
        self.mod._last_cpu_ticks = None

    def tearDown(self):
        self.mod._last_cpu_ticks = self._saved_ticks

    def test_ap1_ac8_parsers(self):
        """[AP1.AC8] vm_stat, swapusage and pressure parsers on sample text."""
        vm = ("Mach Virtual Memory Statistics: (page size of 16384 bytes)\n"
              "Pages free:                               4000.\n"
              "Pages occupied by compressor:           65536.\n")
        self.assertEqual(self.mod.parse_vm_stat_compressed(vm), 65536 * 16384)
        self.assertIsNone(self.mod.parse_vm_stat_compressed("garbage"))
        swap = "total = 4096.00M  used = 1024.50M  free = 3071.50M  (encrypted)"
        self.assertEqual(self.mod.parse_swap_used(swap), int(1024.5 * 1024 ** 2))
        self.assertEqual(self.mod.parse_swap_used("total = 2.00G  used = 1.50G  free = 0.5G"),
                         int(1.5 * 1024 ** 3))
        self.assertIsNone(self.mod.parse_swap_used("nothing"))
        self.assertEqual([self.mod.parse_pressure(x) for x in ("1\n", "2", "4", "3", "x")],
                         ["normal", "warning", "critical", None, None])
        self.assertEqual(self.mod.parse_int("17179869184\n"), 17179869184)

    def test_ap1_ac8_failed_subreads_give_none(self):
        """[AP1.AC8] failing commands yield None per key, never an exception."""
        with mock.patch.dict(os.environ, {"LOOME_NO_MACMON": "1"}), \
                mock.patch.object(self.mod, "read_mach_cpu_ticks", return_value=None), \
                mock.patch.object(self.mod.time, "sleep", return_value=None), \
                mock.patch.object(self.mod, "_run", return_value=None):
            out = self.mod.read(tempfile.gettempdir())
        self.assertEqual(out["compressed"], None)
        self.assertEqual(out["swap_used"], None)
        self.assertEqual(out["pressure"], None)
        self.assertEqual(out["ram"], None)
        self.assertIsNotNone(out["disk_total"])

    @unittest.skipUnless(sys.platform == "darwin", "macOS only")
    def test_ap1_ac8_smoke(self):
        """[AP1.AC8] a real read on macOS returns the contract keys."""
        with mock.patch.dict(os.environ, {"LOOME_NO_MACMON": "1"}):
            out = self.mod.read(tempfile.gettempdir())
        required = {
            "disk_free", "disk_total", "compressed", "ram", "swap_used", "pressure",
            "load_1m", "cpu_count", "uptime_s",
            "cpu_ticks", "cpu_pct", "p_core_count", "e_core_count", "thermal_level",
        }
        optional = {
            "top_tier_active_pct", "all_cpu_active_pct", "p_core_pct", "e_core_pct",
            "throttle_ratio", "soc_temp_c", "package_watts",
            "thermal_pressure", "thermal_pressure_label",
        }
        self.assertTrue(required.issubset(out))
        self.assertTrue(set(out).issubset(required | optional))
        self.assertGreater(out["disk_total"], 0)

    def test_crash_protection_reader_parsers(self):
        """[D-9d1085dc] kern.boottime, load_1m, cpu_count parsing and fallback."""
        self.assertAlmostEqual(
            self.mod.parse_boottime_sec("{ sec = 1797940499, usec = 500000 } Tue Dec 22 19:54:59 2026\n"),
            1797940499.5,
        )
        self.assertAlmostEqual(
            self.mod.parse_boottime_sec("{ sec = 1000 }"),
            1000.0,
        )
        self.assertIsNone(self.mod.parse_boottime_sec("garbage"))
        with mock.patch.dict(os.environ, {"LOOME_NO_MACMON": "1"}), \
                mock.patch.object(self.mod, "read_mach_cpu_ticks", return_value=None), \
                mock.patch.object(self.mod.time, "sleep", return_value=None), \
                mock.patch.object(self.mod, "_run", side_effect=lambda *argv: (
                "{ sec = 1000, usec = 0 }" if "kern.boottime" in argv else None)), \
                mock.patch.object(self.mod.os, "getloadavg", return_value=(3.25, 2.0, 1.5)), \
                mock.patch.object(self.mod.os, "cpu_count", return_value=18), \
                mock.patch.object(self.mod.time, "time", return_value=1300.0):
            out = self.mod.read(tempfile.gettempdir())
        self.assertAlmostEqual(out["load_1m"], 3.25)
        self.assertEqual(out["cpu_count"], 18)
        self.assertAlmostEqual(out["uptime_s"], 300.0)

        with mock.patch.dict(os.environ, {"LOOME_NO_MACMON": "1"}), \
                mock.patch.object(self.mod, "read_mach_cpu_ticks", return_value=None), \
                mock.patch.object(self.mod.time, "sleep", return_value=None), \
                mock.patch.object(self.mod, "_run", side_effect=lambda *argv: (
                "8\n" if "hw.ncpu" in argv else None)), \
                mock.patch.object(self.mod.os, "getloadavg", side_effect=OSError("unavailable")), \
                mock.patch.object(self.mod.os, "cpu_count", return_value=None):
            out2 = self.mod.read(tempfile.gettempdir())
        self.assertIsNone(out2["load_1m"])
        self.assertEqual(out2["cpu_count"], 8)
        self.assertIsNone(out2["uptime_s"])


class HitlMappingTests(TmpCase):
    def test_ap1_ac4_hitl_maps_symlink_to_security(self):
        """[AP1.AC4] hitl.load_config reports a symlinked config as code 'security'."""
        from core.handoff import hitl
        real = self.root / "real.json"
        real.write_text("{}")
        (self.root / "config").mkdir()
        (self.root / "config" / "autopilot.json").symlink_to(real)
        with self.assertRaises(hitl.HitlError) as ctx:
            hitl.load_config(self.root)
        self.assertEqual(ctx.exception.code, "security")


class CoreNeutralityTests(unittest.TestCase):
    def test_ap1_ac9_core_names_no_platform_or_tool(self):
        """[AP1.AC9] the new core files name no platform, channel or host tool."""
        for name in ("run_store", "slots", "admission", "autopilot_config", "slot_sizing", "starvation"):
            text = (REPO / "core" / "workflow" / f"{name}.py").read_text(encoding="utf-8").lower()
            for word in ("macos", "darwin", "dingtalk", "claude"):
                with self.subTest(file=name, word=word):
                    self.assertNotIn(word, text)


class CrashProtectionAdmissionTests(TmpCase):
    """[D-9d1085dc] swap_used_max_gib, load_max_per_core, boot_cooldown_sec."""

    def check(self, data, **kw):
        return admission.check("background", state_root=self.root, reader=FakeReader(data), **kw)

    def test_defaults_include_crash_protection_thresholds(self):
        cfg = autopilot_config.load(self.root)
        self.assertEqual(cfg["admission"]["swap_used_max_gib"], 12)
        self.assertIsNone(cfg["admission"]["load_max_per_core"])
        self.assertIsNone(cfg["admission"]["load_extreme_per_core"])
        self.assertEqual(cfg["admission"]["thermal_pause_level"], 3)
        self.assertEqual(cfg["admission"]["thermal_resume_level"], 1)
        self.assertEqual(cfg["admission"]["thermal_throttle_level"], 2)
        self.assertEqual(cfg["admission"]["cpu_stale_sec"], 120)
        self.assertEqual(cfg["admission"]["boot_cooldown_sec"], 240)
        self.assertIsNone(cfg["admission"]["compressed_max_pct_of_ram"])

    def test_swap_used_max_gib_hard_gate_and_disable(self):
        cfg = autopilot_config.load(self.root)
        self.assertTrue(self.check(reading(swap_used=11 * GIB), config=cfg, record=False).admit)
        d = self.check(reading(swap_used=12 * GIB), config=cfg, record=False)
        self.assertFalse(d.admit)
        self.assertIn("swap used 12.0 GiB", d.reasons[0])

        # swap_used=None fails closed even if swap_growth_gib is disabled
        cfg_only_cap = autopilot_config.load(self.root)
        cfg_only_cap["admission"]["swap_growth_gib"] = None
        d_none = self.check(reading(swap_used=None), config=cfg_only_cap, record=False)
        self.assertFalse(d_none.admit)
        self.assertEqual(d_none.reasons, ["swap usage unreadable"])
        d_cap = self.check(reading(swap_used=12 * GIB), config=cfg_only_cap, record=False)
        self.assertFalse(d_cap.admit)
        self.assertIn("swap used 12.0 GiB", d_cap.reasons[0])

        # null disables swap_used_max_gib
        cfg["admission"]["swap_used_max_gib"] = None
        self.assertTrue(self.check(reading(swap_used=20 * GIB), config=cfg, record=False).admit)

    def test_load_max_per_core_gate_unreadable_and_disable(self):
        # D-47d31506: off by default; even extreme load admits unless configured.
        default_cfg = autopilot_config.load(self.root)
        self.assertTrue(
            self.check(reading(load_1m=201.9, cpu_count=18), config=default_cfg, record=False).admit
        )

        cfg = autopilot_config.load(self.root)
        cfg["admission"]["load_max_per_core"] = 0.85
        # 18 cores * 0.85 = 15.3
        self.assertTrue(self.check(reading(load_1m=15.2, cpu_count=18), config=cfg, record=False).admit)
        d = self.check(reading(load_1m=15.3, cpu_count=18), config=cfg, record=False)
        self.assertFalse(d.admit)
        self.assertIn("1m load average 15.30", d.reasons[0])

        # When reader explicitly provides one or both keys with None/missing/<=0, fail closed
        for bad_read, expected in (
            (reading(load_1m=None, cpu_count=18), "load average unreadable"),
            (reading(load_1m=1.0, cpu_count=None), "CPU count unreadable"),
            (reading(load_1m=1.0), "CPU count unreadable"),
            (reading(cpu_count=18), "load average unreadable"),
            (reading(load_1m=1.0, cpu_count=0), "CPU count unreadable"),
        ):
            with self.subTest(bad_read=bad_read):
                d_bad = self.check(bad_read, config=cfg, record=False)
                self.assertFalse(d_bad.admit)
                self.assertIn(expected, d_bad.reasons)

        # Custom stub reader omitting load_1m/cpu_count remains backward-compatible
        self.assertTrue(self.check(reading(), config=cfg, record=False).admit)

        # null disables load_max_per_core
        cfg["admission"]["load_max_per_core"] = None
        self.assertTrue(self.check(reading(load_1m=50.0, cpu_count=18), config=cfg, record=False).admit)

    def test_boot_cooldown_sec_gate_unreadable_and_disable(self):
        cfg = autopilot_config.load(self.root)
        d = self.check(reading(uptime_s=120.0), config=cfg, record=False)
        self.assertFalse(d.admit)
        self.assertIn("system uptime 120s is below boot cooldown 240s", d.reasons[0])
        self.assertTrue(self.check(reading(uptime_s=240.0), config=cfg, record=False).admit)

        d_none = self.check(reading(uptime_s=None), config=cfg, record=False)
        self.assertFalse(d_none.admit)
        self.assertIn("uptime unreadable", d_none.reasons)

        # Custom stub reader omitting uptime_s remains backward-compatible
        self.assertTrue(self.check(reading(), config=cfg, record=False).admit)

        for off in (None, 0):
            with self.subTest(boot_cooldown_sec=off):
                cfg["admission"]["boot_cooldown_sec"] = off
                self.assertTrue(self.check(reading(uptime_s=5.0), config=cfg, record=False).admit)
                self.assertTrue(self.check(reading(uptime_s=None), config=cfg, record=False).admit)

    def test_crash_protection_invalid_boundaries_fail_closed(self):
        load_cfg = autopilot_config.load(self.root)
        load_cfg["admission"]["load_max_per_core"] = 0.85
        for bad_read in (
            reading(load_1m=float("nan"), cpu_count=18),
            reading(load_1m=float("inf"), cpu_count=18),
            reading(load_1m=-1.0, cpu_count=18),
            reading(load_1m=1.0, cpu_count=0.5),
            reading(uptime_s=-5.0),
        ):
            with self.subTest(bad_read=bad_read):
                d = self.check(bad_read, config=load_cfg, record=False)
                self.assertFalse(d.admit)
                self.assertIn("admission check failed", d.reasons[0])

        for key in ("boot_cooldown_sec", "load_max_per_core", "swap_used_max_gib"):
            with self.subTest(bad_cfg=key):
                cfg = autopilot_config.load(self.root)
                cfg["admission"][key] = -1
                d = self.check(reading(load_1m=1.0, cpu_count=18, uptime_s=300.0), config=cfg, record=False)
                self.assertFalse(d.admit)
                self.assertIn("admission check failed", d.reasons[0])


class FakeReaderWithTop:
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


class MacosCpuAndMacmonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import importlib.util
        path = REPO / "adapters" / "macos" / "admission" / "reader.py"
        spec = importlib.util.spec_from_file_location("macos_reader_p2_test", path)
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)

    def setUp(self):
        self._saved_ticks = self.mod._last_cpu_ticks
        self.mod._last_cpu_ticks = None

    def tearDown(self):
        self.mod._last_cpu_ticks = self._saved_ticks

    def test_cpu_ticks_delta_calculation(self):
        """[WI-55bbcdff] Mach CPU tick deltas compute busy percentage accurately and reject wraps/zeros."""
        prev = (1000, 500, 8500, 0)
        curr = (1200, 700, 9100, 0)  # +200 user, +200 sys, +600 idle => 400/1000 = 40%
        self.assertAlmostEqual(self.mod.cpu_pct_from_ticks(prev, curr), 40.0)
        self.assertAlmostEqual(self.mod.cpu_pct_from_ticks((0, 0, 0, 0), (10, 10, 70, 10)), 30.0)
        self.assertIsNone(self.mod.cpu_pct_from_ticks(prev, prev))
        self.assertIsNone(self.mod.cpu_pct_from_ticks(curr, prev))
        self.assertIsNone(self.mod.cpu_pct_from_ticks(None, curr))
        self.assertIsNone(self.mod.cpu_pct_from_ticks(prev, None))

    def test_macmon_json_parser_and_non_finite_rejected(self):
        """[WI-55bbcdff] macmon pipe JSON parser extracts metrics and rejects NaN/Infinity ratios."""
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

        # NaN / Infinity must be rejected instead of clamping to 100.0.
        non_finite = '{"cpu_usage_pct": NaN, "pcpu_usage": [2880, Infinity], "ecpu_scaled_ratio": -Infinity}'
        self.assertEqual(self.mod.parse_macmon_json(non_finite), {})
        self.assertIsNone(self.mod._ratio_to_pct(float("nan")))
        self.assertIsNone(self.mod._ratio_to_pct(float("inf")))
        self.assertIsNone(self.mod._ratio_to_pct(float("-inf")))
        # Unconditional ratio scaling clamps float rounding > 1.0 to 100.0 (not 1.0%).
        self.assertAlmostEqual(self.mod._ratio_to_pct(1.0001), 100.0)
        self.assertAlmostEqual(self.mod._ratio_to_pct(0.0), 0.0)

        self.assertEqual(self.mod.parse_macmon_json("not json"), {})
        self.assertEqual(self.mod.parse_macmon_json(""), {})

    def test_macmon_read_branches_and_warm_read_forwarding(self):
        """[WI-55bbcdff] _read_macmon handles non-zero/empty/valid JSON and read() forwards enrichment on warm call."""
        valid_json = json.dumps({
            "cpu_usage_pct": 0.55,
            "pcpu_usage": [3000, 0.72],
            "ecpu_usage": [2000, 0.25],
            "temp": {"cpu_temp_avg": 68.5},
            "chip_power": 24.3,
        })
        with mock.patch.dict(os.environ, {"LOOME_MACMON_BIN": "/fake/macmon"}):
            os.environ.pop("LOOME_NO_MACMON", None)
            with mock.patch.object(self.mod, "_run_bounded", return_value=None):
                self.assertEqual(self.mod._read_macmon(), {})
            with mock.patch.object(self.mod, "_run_bounded", return_value=""):
                self.assertEqual(self.mod._read_macmon(), {})
            with mock.patch.object(self.mod, "_run_bounded", return_value=valid_json):
                parsed = self.mod._read_macmon()
                self.assertAlmostEqual(parsed["p_core_pct"], 72.0)

            # Warm read() uses _last_cpu_ticks without sleeping and forwards macmon keys.
            self.mod._last_cpu_ticks = (1000, 500, 8500, 0)
            self.mod._last_cpu_ticks_t = 1000.0
            with mock.patch.object(self.mod, "read_mach_cpu_ticks", return_value=(1200, 700, 9100, 0)), \
                    mock.patch.object(self.mod.time, "time", return_value=1060.0), \
                    mock.patch.object(self.mod.time, "sleep") as sleep_mock, \
                    mock.patch.object(self.mod, "_run_bounded", side_effect=lambda argv, timeout: (
                        valid_json if argv[0] == "/fake/macmon" else None
                    )):
                out = self.mod.read(tempfile.gettempdir())
            sleep_mock.assert_not_called()
            self.assertAlmostEqual(out["cpu_pct"], 40.0)
            self.assertAlmostEqual(out["p_core_pct"], 72.0)
            self.assertAlmostEqual(out["e_core_pct"], 25.0)
            self.assertAlmostEqual(out["soc_temp_c"], 68.5)
            self.assertAlmostEqual(out["package_watts"], 24.3)

    def test_macmon_fallback_when_missing_disabled_or_times_out(self):
        """[WI-55bbcdff] missing, opted-out, failing, or timed-out macmon never breaks read()."""
        with mock.patch.dict(os.environ, {"LOOME_NO_MACMON": "1"}):
            self.assertEqual(self.mod._read_macmon(), {})

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LOOME_NO_MACMON", None)
            os.environ.pop("LOOME_MACMON_BIN", None)
            with mock.patch.object(self.mod.shutil, "which", return_value=None), \
                    mock.patch.object(self.mod.os.path, "isfile", return_value=False):
                self.assertEqual(self.mod._read_macmon(), {})
            # Falls back to Homebrew path under minimal launchd PATH.
            with mock.patch.object(self.mod.shutil, "which", return_value=None), \
                    mock.patch.object(self.mod.os.path, "isfile", side_effect=lambda p: p == "/opt/homebrew/bin/macmon"), \
                    mock.patch.object(self.mod.os, "access", return_value=True):
                self.assertEqual(self.mod._macmon_bin(), "/opt/homebrew/bin/macmon")

        with mock.patch.dict(os.environ, {"LOOME_MACMON_BIN": "/nonexistent/macmon"}):
            os.environ.pop("LOOME_NO_MACMON", None)
            with mock.patch.object(
                self.mod.subprocess, "run", side_effect=subprocess.TimeoutExpired("macmon", 2),
            ):
                self.assertEqual(self.mod._read_macmon(), {})

        with mock.patch.dict(os.environ, {"LOOME_NO_MACMON": "1"}), \
                mock.patch.object(self.mod, "read_mach_cpu_ticks", side_effect=[
                    (100, 50, 850, 0),
                    (150, 100, 950, 0),
                ]), \
                mock.patch.object(self.mod.time, "sleep", return_value=None), \
                mock.patch.object(self.mod, "_run", side_effect=lambda *argv: (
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
        self.assertEqual(out["thermal_level"], out["thermal_pressure"])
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
        for entry in top:
            self.assertNotIn("/", entry["name"])
            self.assertNotIn("?", entry["name"])
            self.assertNotIn("token", entry["name"])
            self.assertNotIn("secret", entry["name"])

        # unittest outside loome paths is external; inside loome paths is loome_test;
        # /autopilot/worktrees/ classifies as loome_run.
        self.assertEqual(self.mod.classify_process("python3", "python3 -m unittest tests/test_app.py"), "external")
        self.assertEqual(
            self.mod.classify_process("python3", "python3 -m unittest /Users/me/code/loome/dev/tests/test_x.py"),
            "loome_test",
        )
        self.assertEqual(
            self.mod.classify_process("python3", "python3 /Users/me/.loome/local/autopilot/worktrees/foo/run.py"),
            "loome_run",
        )
        # Non-finite cpu_pct rows are skipped cleanly.
        self.assertEqual(self.mod.parse_top_processes("999 1 nan 1024 python3\n888 1 inf 1024 node"), [])

    def test_top_processes_two_step_ps(self):
        """[WI-55bbcdff] top_processes() runs two-step ps and falls back cleanly when argv lookup fails."""
        ps_list = "10 1 55.0 2048 python3\n20 1 12.0 1024 WindowServer\n"
        ps_args = "10 python3 /Users/me/.loome/local/autopilot/worktrees/w1/dev/run_tests.py\n20 WindowServer\n"
        with mock.patch.object(self.mod, "_run", return_value=ps_list), \
                mock.patch.object(self.mod, "_run_bounded", return_value=ps_args):
            procs = self.mod.top_processes(limit=5)
        self.assertEqual(len(procs), 2)
        self.assertEqual(procs[0]["class"], "loome_test")
        self.assertEqual(procs[1]["class"], "external")

        with mock.patch.object(self.mod, "_run", return_value=ps_list), \
                mock.patch.object(self.mod, "_run_bounded", return_value=None):
            fallback = self.mod.top_processes(limit=5)
        self.assertEqual([p["pid"] for p in fallback], [10, 20])
        self.assertEqual(fallback[0]["class"], "external")


class AdmissionCpuHysteresisTests(TmpCase):
    def check(self, data, *, reader=None, **kw):
        r = reader if reader is not None else FakeReader(data)
        return admission.check("background", state_root=self.root, reader=r, **kw)

    def test_defaults_include_p2_cpu_thresholds(self):
        """[WI-55bbcdff][WI-02f44072][D-b316daef] autopilot_config exposes CPU hysteresis, two-tier step-down, compressed soft guard, thermal, and disabled load defaults."""
        cfg = autopilot_config.load(self.root)
        adm = cfg["admission"]
        self.assertEqual(adm["cpu_pause_pct"], 85.0)
        self.assertEqual(adm["cpu_resume_pct"], 65.0)
        self.assertEqual(adm["cpu_consecutive_samples"], 2)
        self.assertEqual(adm["cpu_step_down_pct"], 75.0)
        self.assertEqual(adm["cpu_step_down_slots"], 2)
        self.assertEqual(adm["compressed_throttle_pct_of_ram"], 55)
        self.assertIsNone(adm["load_extreme_per_core"])
        self.assertEqual(adm["starvation_threshold_min"], 30)

    def test_wi71bd4285_default_config_disables_load_gates(self):
        """[WI-71bd4285] default config ignores extreme load_1m when CPU% is readable, fails closed when CPU% is unreadable, and honors explicit opt-in."""
        cfg = autopilot_config.load(self.root)
        self.assertIsNone(cfg["admission"]["load_max_per_core"])
        self.assertIsNone(cfg["admission"]["load_extreme_per_core"])

        # (a) Extreme load_1m admits under default config when cpu_pct is below pause threshold.
        d_extreme = self.check(
            reading(load_1m=201.9, cpu_count=18, cpu_pct=35.0),
            config=cfg, now=1000.0,
        )
        self.assertTrue(d_extreme.admit)
        self.assertEqual(d_extreme.reasons, [])

        # Unreadable CPU% (non-warmup) still fails closed cleanly under default config.
        d_unreadable = self.check(
            reading(cpu_pct=None, cpu_ticks=None, load_1m=1.0, cpu_count=18),
            config=cfg, record=False, now=1060.0,
        )
        self.assertFalse(d_unreadable.admit)
        self.assertIn("CPU utilization unreadable", d_unreadable.reasons)

        # (b) Explicit numeric overrides still gate admission when opted in.
        opt_in = autopilot_config.load(self.root)
        opt_in["admission"]["load_max_per_core"] = 0.85
        opt_in["admission"]["load_extreme_per_core"] = 2.0
        d_opt_in_extreme = self.check(
            reading(load_1m=36.0, cpu_count=18, cpu_pct=35.0),
            config=opt_in, now=1120.0,
        )
        self.assertFalse(d_opt_in_extreme.admit)
        self.assertTrue(any("load average 36.00" in r for r in d_opt_in_extreme.reasons))

        opt_in_no_cpu = autopilot_config.load(self.root)
        opt_in_no_cpu["admission"]["load_max_per_core"] = 0.85
        opt_in_no_cpu["admission"]["cpu_pause_pct"] = None
        d_opt_in_base = self.check(
            reading(load_1m=15.3, cpu_count=18, cpu_pct=35.0),
            config=opt_in_no_cpu, record=False, now=1180.0,
        )
        self.assertFalse(d_opt_in_base.admit)
        self.assertTrue(any("load average 15.30" in r for r in d_opt_in_base.reasons))

    def test_load_1m_demoted_when_cpu_pct_valid(self):
        """[WI-55bbcdff] configured load_1m demotes to load_extreme_per_core when cpu_pct is valid."""
        cfg = autopilot_config.load(self.root)
        cfg["admission"]["load_max_per_core"] = 0.85
        cfg["admission"]["load_extreme_per_core"] = 2.0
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

    def test_unreadable_cpu_fails_closed_when_load_fallback_disabled(self):
        """[WI-55bbcdff] unreadable CPU% fails closed when load_max_per_core is disabled."""
        cfg = autopilot_config.load(self.root)
        cfg["admission"]["load_max_per_core"] = None
        d = self.check(
            reading(cpu_pct=None, cpu_ticks=None, load_1m=1.0, cpu_count=18),
            config=cfg, record=False, now=1000.0,
        )
        self.assertFalse(d.admit)
        self.assertIn("CPU utilization unreadable", d.reasons)

    def test_cpu_pause_null_does_not_demote_load_and_active_pause_fails_closed(self):
        """[D-e9f65958] cpu_pause_pct=None keeps opt-in load_max_per_core; active CPU throttle keeps cap=1 on None CPU."""
        cfg_off = autopilot_config.load(self.root)
        cfg_off["admission"]["cpu_pause_pct"] = None
        cfg_off["admission"]["load_max_per_core"] = 0.85
        # 18 cores * 0.85 = 15.3; load 20.0 MUST pause even with valid cpu_pct=30.0.
        d_off = self.check(
            reading(load_1m=20.0, cpu_count=18, cpu_pct=30.0),
            config=cfg_off, record=False, now=1000.0,
        )
        self.assertFalse(d_off.admit)
        self.assertIn("1m load average 20.00", d_off.reasons[0])

        # Trigger active CPU throttle hysteresis, then feed unreadable CPU with low load_1m.
        cfg = autopilot_config.load(self.root)
        self.assertTrue(self.check(reading(cpu_pct=90.0), config=cfg, now=1000.0).admit)
        d_thr = self.check(reading(cpu_pct=90.0), config=cfg, now=1060.0)
        self.assertTrue(d_thr.admit)
        self.assertEqual(d_thr.level, "throttled")
        self.assertEqual(d_thr.max_background_slots, 1)
        d_unreadable = self.check(
            reading(cpu_pct=None, cpu_ticks=None, load_1m=1.0, cpu_count=18),
            config=cfg, now=1120.0,
        )
        self.assertTrue(d_unreadable.admit)
        self.assertEqual(d_unreadable.level, "throttled")
        self.assertEqual(d_unreadable.max_background_slots, 1)
        self.assertTrue(any("throttle hysteresis is active" in r for r in d_unreadable.throttle_reasons))
        # Recovery below resume threshold clears the throttle (65.0 < step_down_pct 75.0 -> ok).
        d_rec = self.check(reading(cpu_pct=65.0), config=cfg, now=1180.0)
        self.assertTrue(d_rec.admit)
        self.assertEqual(d_rec.level, "ok")
        self.assertIsNone(d_rec.max_background_slots)
        self.assertIsNone(d_rec.throttle_severity)

    def test_cpu_non_consecutive_reset_and_exact_boundaries(self):
        """[D-e9f65958][WI-02f44072][D-b316daef] non-consecutive spikes reset counter; light vs heavy throttle boundaries."""
        cfg = autopilot_config.load(self.root)
        # Non-consecutive: 85.0 (1/2, light cap=2) -> 84.9 (reset to 0, light cap=2) -> 85.0 (1/2, light cap=2).
        d_first = self.check(reading(cpu_pct=85.0), config=cfg, now=1000.0)
        self.assertTrue(d_first.admit)
        self.assertEqual(d_first.max_background_slots, 2)
        self.assertEqual(d_first.throttle_severity, "light")
        d_drop = self.check(reading(cpu_pct=84.9), config=cfg, now=1060.0)
        self.assertTrue(d_drop.admit)
        self.assertEqual(d_drop.max_background_slots, 2)
        self.assertEqual(d_drop.throttle_severity, "light")
        d_again = self.check(reading(cpu_pct=85.0), config=cfg, now=1120.0)
        self.assertTrue(d_again.admit)
        self.assertEqual(d_again.throttle_severity, "light")
        # Consecutive 85.0 -> heavy throttle (2/2, cap=1), NOT hard-paused.
        d_thr = self.check(reading(cpu_pct=85.0), config=cfg, now=1180.0)
        self.assertTrue(d_thr.admit)
        self.assertEqual(d_thr.level, "throttled")
        self.assertEqual(d_thr.throttle_severity, "heavy")
        self.assertEqual(d_thr.max_background_slots, 1)
        self.assertEqual(d_thr.reasons, [])
        # Hysteresis exact resume boundary: 65.1 stays heavily throttled, 65.0 resumes to ok (< 75.0).
        d_hold = self.check(reading(cpu_pct=65.1), config=cfg, now=1240.0)
        self.assertTrue(d_hold.admit)
        self.assertEqual(d_hold.level, "throttled")
        self.assertEqual(d_hold.throttle_severity, "heavy")
        self.assertEqual(d_hold.max_background_slots, 1)
        d_resume = self.check(reading(cpu_pct=65.0), config=cfg, now=1300.0)
        self.assertTrue(d_resume.admit)
        self.assertEqual(d_resume.level, "ok")
        self.assertIsNone(d_resume.max_background_slots)
        # Stepped concurrency exact boundary: 75.0 light-caps at 2, 74.9 uncapped (level=ok).
        d_step = self.check(reading(cpu_pct=75.0), config=cfg, now=1360.0)
        self.assertEqual(d_step.max_background_slots, 2)
        self.assertEqual(d_step.throttle_severity, "light")
        d_ok = self.check(reading(cpu_pct=74.9), config=cfg, now=1420.0)
        self.assertIsNone(d_ok.max_background_slots)
        self.assertIsNone(d_ok.throttle_severity)
        self.assertEqual(d_ok.level, "ok")

    def test_cpu_invalid_config_and_readings_fail_closed(self):
        """[WI-55bbcdff] invalid CPU config and reading values fail closed."""
        for bad_cfg in (
            {"cpu_pause_pct": -1},
            {"cpu_pause_pct": False},
            {"cpu_pause_pct": 60.0, "cpu_resume_pct": 65.0},
            {"cpu_consecutive_samples": 0},
            {"cpu_consecutive_samples": -1},
            {"cpu_consecutive_samples": True},
            {"cpu_step_down_pct": 120.0},
        ):
            for sample_read in (
                reading(cpu_pct=50.0),
                reading(load_1m=0.5, cpu_count=8),
                reading(cpu_ticks=[1000, 500, 8500, 0]),
                reading(cpu_pct=None, load_1m=0.5, cpu_count=8),
            ):
                with self.subTest(bad_cfg=bad_cfg, sample_read=sample_read):
                    cfg = autopilot_config.load(self.root)
                    cfg["admission"].update(bad_cfg)
                    d = self.check(sample_read, config=cfg, record=False, now=1000.0)
                    self.assertFalse(d.admit)
                    self.assertIn("admission check failed", d.reasons[0])

        # When cpu_pause_pct is None, bad CPU readings are ignored and admission-state.json is not created.
        disabled_sr = Path(tempfile.mkdtemp(dir=self.root))
        disabled_cfg = autopilot_config.load(disabled_sr)
        disabled_cfg["admission"]["cpu_pause_pct"] = None
        for bad_disabled in (reading(cpu_pct="bad"), reading(cpu_ticks="bad")):
            with self.subTest(disabled_bad=bad_disabled):
                d_dis = admission.check(
                    "background", state_root=disabled_sr, config=disabled_cfg,
                    reader=FakeReader(bad_disabled), record=True, now=1000.0,
                )
                self.assertTrue(d_dis.admit)
        self.assertFalse((disabled_sr / "workflow" / admission.STATE_NAME).exists())

        cfg = autopilot_config.load(self.root)
        for bad_read in (
            reading(cpu_pct=-0.1),
            reading(cpu_pct=100.1),
            reading(cpu_pct=float("nan")),
            reading(cpu_pct=True),
            reading(cpu_ticks=[1, 2, 3]),
            reading(cpu_ticks=[1, -2, 3, 4]),
            reading(cpu_ticks=[True, 0, 0, 0]),
        ):
            with self.subTest(bad_read=bad_read):
                d = self.check(bad_read, config=cfg, record=False, now=1000.0)
                self.assertFalse(d.admit)
                self.assertIn("admission check failed", d.reasons[0])

    def test_cpu_clock_skew_and_tick_wraparound(self):
        """[D-e9f65958] backward clock skew and counter wraparound do not cause false pauses or clear active throttle."""
        cfg = autopilot_config.load(self.root)
        cfg["admission"]["load_max_per_core"] = 0.85
        self.assertTrue(self.check(reading(cpu_ticks=[1000, 500, 8500, 0]), config=cfg, now=1000.0).admit)
        # Backward clock skew (t_now=900 < prev_t=1000) -> skips delta cleanly.
        d_skew = self.check(reading(cpu_ticks=[2000, 1000, 8500, 0], load_1m=1.0, cpu_count=18), config=cfg, now=900.0)
        self.assertTrue(d_skew.admit)
        # Tick wraparound (curr < prev) -> skips delta cleanly.
        d_wrap = self.check(reading(cpu_ticks=[10, 5, 50, 0], load_1m=1.0, cpu_count=18), config=cfg, now=1060.0)
        self.assertTrue(d_wrap.admit)

        # While throttled, wraparound keeps the throttle active (still admits).
        self.assertTrue(self.check(reading(cpu_pct=90.0), config=cfg, now=1120.0).admit)
        self.assertEqual(self.check(reading(cpu_pct=90.0), config=cfg, now=1180.0).level, "throttled")
        d_wrap_paused = self.check(reading(cpu_ticks=[1, 1, 10, 0], load_1m=1.0, cpu_count=18), config=cfg, now=1240.0)
        self.assertTrue(d_wrap_paused.admit)
        self.assertEqual(d_wrap_paused.level, "throttled")
        self.assertTrue(any("throttle hysteresis is active" in r for r in d_wrap_paused.throttle_reasons))

    def test_sociable_macos_reader_to_admission_chain(self):
        """[WI-55bbcdff] sociable chain: macOS reader -> core admission hysteresis + top_processes attribution."""
        import importlib.util
        path = REPO / "adapters" / "macos" / "admission" / "reader.py"
        spec = importlib.util.spec_from_file_location("macos_reader_chain_test", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod._last_cpu_ticks = (1000, 500, 8500, 0)

        macmon_hot = json.dumps({
            "cpu_usage_pct": 0.90,
            "pcpu_usage": [3000, 0.92],
            "ecpu_usage": [2000, 0.40],
            "temp": {"cpu_temp_avg": 81.0},
            "chip_power": 42.0,
        })
        ps_list = "42 1 95.0 262144 python3\n"
        ps_args = "42 python3 /Users/me/code/loome/core/delivery-workflow/delivery.py self-apply feat/x\n"

        def fake_run(*argv):
            if "hw.memsize" in argv:
                return str(64 * GIB)
            if "vm.swapusage" in argv:
                return "total = 4096.00M  used = 0.00M  free = 4096.00M"
            if "kern.memorystatus_vm_pressure_level" in argv:
                return "1"
            if "kern.boottime" in argv:
                return "{ sec = 1000, usec = 0 }"
            if "/bin/ps" in argv:
                return ps_list
            return None

        def fake_run_bounded(argv, timeout):
            if argv[0] == "/fake/macmon":
                return macmon_hot
            if "-p" in argv:
                return ps_args
            return None

        cfg = autopilot_config.load(self.root)
        with mock.patch.dict(os.environ, {"LOOME_MACMON_BIN": "/fake/macmon"}), \
                mock.patch.object(mod, "_run", side_effect=fake_run), \
                mock.patch.object(mod, "_run_bounded", side_effect=fake_run_bounded), \
                mock.patch.object(mod, "_disk", return_value=(200 * GIB, 500 * GIB)), \
                mock.patch.object(mod, "read_mach_cpu_ticks", return_value=(1900, 500, 8600, 0)), \
                mock.patch.object(mod, "read_thermal_pressure", return_value=0), \
                mock.patch.object(mod.os, "getloadavg", return_value=(25.0, 10.0, 5.0)), \
                mock.patch.object(mod.os, "cpu_count", return_value=18), \
                mock.patch.object(mod.time, "time", return_value=2000.0):
            os.environ.pop("LOOME_NO_MACMON", None)
            d1 = admission.check("background", state_root=self.root, config=cfg, reader=mod, now=2000.0)
            self.assertTrue(d1.admit)
            self.assertEqual(d1.max_background_slots, 2)
            self.assertEqual(d1.throttle_severity, "light")
            self.assertAlmostEqual(d1.readings["p_core_pct"], 92.0)

            d2 = admission.check("background", state_root=self.root, config=cfg, reader=mod, now=2060.0)
            self.assertTrue(d2.admit)
            self.assertEqual(d2.level, "throttled")
            self.assertEqual(d2.throttle_severity, "heavy")
            self.assertEqual(d2.max_background_slots, 1)
            self.assertTrue(any("CPU" in r for r in d2.throttle_reasons))
            self.assertEqual(d2.readings["top_processes"][0]["class"], "loome_self_apply")
            self.assertEqual(d2.readings["top_processes"][0]["name"], "python3")

    def test_cpu_hysteresis_consecutive_pause_and_resume(self):
        """[D-e9f65958][WI-02f44072][D-b316daef] tick 1 >= 85% light-caps at 2; tick 2 heavy-caps at 1; stays heavy at 72%; resumes at <= 65%."""
        cfg = autopilot_config.load(self.root)
        d1 = self.check(reading(cpu_pct=90.0), config=cfg, now=1000.0)
        self.assertTrue(d1.admit)
        self.assertEqual(d1.max_background_slots, 2)
        self.assertEqual(d1.throttle_severity, "light")

        d2 = self.check(reading(cpu_pct=90.0), config=cfg, now=1060.0)
        self.assertTrue(d2.admit)
        self.assertEqual(d2.level, "throttled")
        self.assertEqual(d2.throttle_severity, "heavy")
        self.assertEqual(d2.max_background_slots, 1)
        self.assertTrue(any("90.0%" in r for r in d2.throttle_reasons))

        d3 = self.check(reading(cpu_pct=72.0), config=cfg, now=1120.0)
        self.assertTrue(d3.admit)
        self.assertEqual(d3.level, "throttled")
        self.assertEqual(d3.throttle_severity, "heavy")
        self.assertEqual(d3.max_background_slots, 1)
        self.assertTrue(any("hysteresis" in r or "resume" in r for r in d3.throttle_reasons))

        d4 = self.check(reading(cpu_pct=60.0), config=cfg, now=1180.0)
        self.assertTrue(d4.admit)
        self.assertEqual(d4.level, "ok")
        self.assertIsNone(d4.max_background_slots)

        st_path = self.root / "workflow" / admission.STATE_NAME
        self.assertTrue(st_path.is_file())
        self.assertEqual(st_path.stat().st_mode & 0o777, 0o600)

    def test_stepped_concurrency_slot_cap(self):
        """[WI-55bbcdff][WI-02f44072][D-b316daef] unpaused cpu_pct 78% light-caps to 2; 65% and 45% leave uncapped."""
        cfg = autopilot_config.load(self.root)
        d_mid = self.check(reading(cpu_pct=78.0), config=cfg, now=1000.0)
        self.assertTrue(d_mid.admit)
        self.assertEqual(d_mid.level, "throttled")
        self.assertEqual(d_mid.throttle_severity, "light")
        self.assertEqual(d_mid.max_background_slots, 2)

        d_low = self.check(reading(cpu_pct=65.0), config=cfg, now=1060.0)
        self.assertTrue(d_low.admit)
        self.assertEqual(d_low.level, "ok")
        self.assertIsNone(d_low.max_background_slots)

    def test_early_pressure_reacts_to_elevated_cpu(self):
        """[WI-55bbcdff][WI-02f44072][D-b316daef] early_pressure ignores single-tick light step-down and reacts only to latched cpu_paused hysteresis."""
        adm = autopilot_config.load(self.root)["admission"]
        # Single-tick light step-down (even above 75% or 100% top-tier) must NOT trigger early_pressure.
        self.assertEqual(admission.early_pressure(adm, reading(cpu_pct=78.0), self.root, 1000.0), [])
        self.assertEqual(
            admission.early_pressure(adm, reading(cpu_pct=60.0, all_cpu_active_pct=60.0, top_tier_active_pct=100.0), self.root, 1000.0),
            [],
        )
        self.assertEqual(
            admission.early_pressure({**adm, "cpu_pause_pct": None}, reading(cpu_pct=90.0), self.root, 1000.0),
            [],
        )
        self.assertEqual(admission.early_pressure(adm, reading(cpu_pct="hot"), self.root, 1000.0), [])
        # Active CPU hysteresis pause triggers early_pressure even when cpu_pct is low,
        # but is ignored when admission is disabled.
        self.check(reading(cpu_pct=90.0), now=1000.0)
        self.check(reading(cpu_pct=90.0), now=1060.0)
        paused_signs = admission.early_pressure(adm, reading(cpu_pct=20.0), self.root, 1120.0)
        self.assertTrue(any("throttle hysteresis is active" in s for s in paused_signs))
        self.assertEqual(
            admission.early_pressure({**adm, "enabled": False}, reading(cpu_pct=20.0), self.root, 1120.0),
            [],
        )

    def test_p_core_pct_used_as_primary_signal_when_present(self):
        """[WI-02f44072][D-b316daef] all_cpu_active_pct/cpu_pct take precedence over p_core_pct/top_tier_active_pct; p_core_pct is fallback only."""
        cfg = autopilot_config.load(self.root)
        # M5 Pro scenario: top-tier S-cores saturated (100%) while all-core is 60% and thermal=0 -> ok!
        d_m5 = self.check(
            reading(cpu_pct=60.0, all_cpu_active_pct=60.0, top_tier_active_pct=100.0, p_core_pct=100.0, thermal_pressure=0),
            config=cfg, now=1000.0,
        )
        self.assertTrue(d_m5.admit)
        self.assertEqual(d_m5.level, "ok")
        self.assertIsNone(d_m5.max_background_slots)
        self.assertIsNone(d_m5.throttle_severity)
        # Observability keys remain intact in readings.
        self.assertEqual(d_m5.readings["top_tier_active_pct"], 100.0)
        self.assertEqual(d_m5.readings["p_core_pct"], 100.0)

        # When neither all_cpu_active_pct nor cpu_pct is provided, fall back to top_tier_active_pct / p_core_pct.
        d1 = self.check(reading(p_core_pct=92.0), config=cfg, now=1060.0)
        self.assertTrue(d1.admit)
        self.assertEqual(d1.max_background_slots, 2)
        self.assertEqual(d1.throttle_severity, "light")
        d2 = self.check(reading(p_core_pct=92.0), config=cfg, now=1120.0)
        self.assertTrue(d2.admit)
        self.assertEqual(d2.level, "throttled")
        self.assertEqual(d2.throttle_severity, "heavy")
        self.assertEqual(d2.max_background_slots, 1)
        self.assertTrue(any("P-core" in r for r in d2.throttle_reasons))

    def test_compressed_warning_soft_guard_and_step_down_slots_validation(self):
        """[WI-02f44072][D-b316daef] compressed >= 55% RAM + pressure=warning applies light throttle; config validation fails closed."""
        cfg = autopilot_config.load(self.root)
        # High compressed with normal pressure -> ok.
        d_norm = self.check(
            reading(cpu_pct=30.0, compressed=int(0.60 * 64 * GIB), ram=64 * GIB, pressure="normal"),
            config=cfg, now=1000.0,
        )
        self.assertEqual(d_norm.level, "ok")
        self.assertIsNone(d_norm.max_background_slots)

        # Warning pressure with compressed < 55% -> ok.
        d_below = self.check(
            reading(cpu_pct=30.0, compressed=int(0.54 * 64 * GIB), ram=64 * GIB, pressure="warning"),
            config=cfg, now=1060.0,
        )
        self.assertEqual(d_below.level, "ok")
        self.assertIsNone(d_below.max_background_slots)

        # Warning pressure with compressed >= 55% -> light throttle (cap=2), no early_pressure halving.
        r_warn = reading(cpu_pct=30.0, compressed=int(0.56 * 64 * GIB), ram=64 * GIB, pressure="warning")
        d_warn = self.check(r_warn, config=cfg, now=1120.0)
        self.assertTrue(d_warn.admit)
        self.assertEqual(d_warn.level, "throttled")
        self.assertEqual(d_warn.throttle_severity, "light")
        self.assertEqual(d_warn.max_background_slots, 2)
        self.assertTrue(any("warning memory pressure" in r for r in d_warn.throttle_reasons))
        self.assertEqual(admission.early_pressure(cfg["admission"], r_warn, self.root, 1120.0), [])

        # Disabled via null -> ok.
        cfg_off = autopilot_config.load(self.root)
        cfg_off["admission"]["compressed_throttle_pct_of_ram"] = None
        d_off = self.check(r_warn, config=cfg_off, now=1180.0)
        self.assertEqual(d_off.level, "ok")

        # Invalid cpu_step_down_slots / compressed_throttle_pct_of_ram fail closed.
        for bad in (
            {"cpu_step_down_slots": 0},
            {"cpu_step_down_slots": True},
            {"compressed_throttle_pct_of_ram": 120},
            {"compressed_throttle_pct_of_ram": -5},
        ):
            with self.subTest(bad=bad):
                c_bad = autopilot_config.load(self.root)
                c_bad["admission"].update(bad)
                d_bad = self.check(reading(cpu_pct=30.0), config=c_bad, record=False, now=1240.0)
                self.assertFalse(d_bad.admit)
                self.assertIn("admission check failed", d_bad.reasons[0])

    def test_wi02f44072_heavy_and_light_throttle_co_occurrence_precedence(self):
        """[WI-02f44072][D-b316daef] heavy throttle (thermal or latched CPU hysteresis) always overrides co-occurring light triggers."""
        cfg = autopilot_config.load(self.root)
        # Case 1: thermal_pressure=2 (heavy) + cpu_pct=78% (light) + compressed=60% with warning (light) on same tick.
        d_combo = self.check(
            reading(
                all_cpu_active_pct=78.0, cpu_pct=78.0, thermal_pressure=2,
                compressed=int(0.60 * 64 * GIB), ram=64 * GIB, pressure="warning",
            ),
            config=cfg, now=1000.0,
        )
        self.assertTrue(d_combo.admit)
        self.assertEqual(d_combo.level, "throttled")
        self.assertEqual(d_combo.throttle_severity, "heavy")
        self.assertEqual(d_combo.max_background_slots, 1)
        self.assertTrue(any("thermal pressure" in r for r in d_combo.throttle_reasons))
        self.assertTrue(any("step-down" in r for r in d_combo.throttle_reasons))
        self.assertTrue(any("warning memory pressure" in r for r in d_combo.throttle_reasons))

        # Case 2: latched CPU hysteresis (heavy) + compressed=60% with warning (light) on same tick.
        self.check(reading(cpu_pct=88.0, thermal_pressure=0), config=cfg, now=1060.0)
        self.check(reading(cpu_pct=88.0, thermal_pressure=0), config=cfg, now=1120.0)
        d_hyst_combo = self.check(
            reading(
                cpu_pct=78.0, thermal_pressure=0,
                compressed=int(0.60 * 64 * GIB), ram=64 * GIB, pressure="warning",
            ),
            config=cfg, now=1180.0,
        )
        self.assertTrue(d_hyst_combo.admit)
        self.assertEqual(d_hyst_combo.level, "throttled")
        self.assertEqual(d_hyst_combo.throttle_severity, "heavy")
        self.assertEqual(d_hyst_combo.max_background_slots, 1)
        self.assertTrue(any("hysteresis" in r for r in d_hyst_combo.throttle_reasons))
        self.assertTrue(any("warning memory pressure" in r for r in d_hyst_combo.throttle_reasons))

    def test_cpu_ticks_computed_across_consecutive_checks(self):
        """[D-e9f65958][WI-02f44072][D-b316daef] admission persists cpu_ticks in admission-state.json for inter-tick CPU%."""
        cfg = autopilot_config.load(self.root)
        d1 = self.check(reading(cpu_ticks=[1000, 500, 8500, 0]), config=cfg, now=1000.0)
        self.assertTrue(d1.admit)
        d2 = self.check(reading(cpu_ticks=[1600, 800, 8600, 0]), config=cfg, now=1060.0)
        self.assertTrue(d2.admit)
        self.assertAlmostEqual(d2.readings["cpu_pct"], 90.0)
        self.assertEqual(d2.max_background_slots, 2)
        self.assertEqual(d2.throttle_severity, "light")
        d3 = self.check(reading(cpu_ticks=[2200, 1100, 8700, 0]), config=cfg, now=1120.0)
        self.assertTrue(d3.admit)
        self.assertEqual(d3.level, "throttled")
        self.assertEqual(d3.throttle_severity, "heavy")
        self.assertEqual(d3.max_background_slots, 1)
        self.assertAlmostEqual(d3.readings["cpu_pct"], 90.0)

    def test_legacy_reader_without_cpu_pct_preserves_load_max_per_core(self):
        """[WI-55bbcdff] legacy reader omitting cpu_pct keeps configured load_max_per_core=0.85 behavior."""
        cfg = autopilot_config.load(self.root)
        cfg["admission"]["load_max_per_core"] = 0.85
        self.assertTrue(self.check(reading(load_1m=15.2, cpu_count=18), config=cfg, record=False).admit)
        d = self.check(reading(load_1m=15.3, cpu_count=18), config=cfg, record=False)
        self.assertFalse(d.admit)
        self.assertIn("1m load average 15.30", d.reasons[0])

    def test_throttle_attaches_bounded_sanitized_top_processes(self):
        """[WI-55bbcdff] paused decision attaches top <= 5 sanitized processes; admit does not query."""
        cfg = autopilot_config.load(self.root)
        cfg["admission"]["load_extreme_per_core"] = 2.0
        fake_top = [
            {"pid": i, "ppid": 1, "cpu_pct": 100.0 - i, "rss_mib": 128.0,
             "name": f"/secret/path/proc{i}?token=xyz", "class": "loome_run" if i == 1 else "bogus"}
            for i in range(1, 8)
        ] + [
            {"pid": True, "ppid": 1, "cpu_pct": 50.0, "rss_mib": 10.0, "name": "boolpid"},
            {"pid": 99, "ppid": 1, "cpu_pct": float("inf"), "rss_mib": 10.0, "name": "infcpu"},
            {"pid": 100, "ppid": 1, "cpu_pct": 10.0, "rss_mib": float("nan"), "name": "nanrss"},
        ]
        self.assertEqual(
            admission._sanitize_top_processes(fake_top[-3:], limit=5),
            [],
        )
        reader = FakeReaderWithTop(reading(load_1m=40.0, cpu_count=18, cpu_pct=50.0), top=fake_top)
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

        healthy_reader = FakeReaderWithTop(reading(load_1m=1.0, cpu_count=18, cpu_pct=20.0), top=fake_top)
        d_ok = self.check({}, reader=healthy_reader, config=cfg, now=1060.0)
        self.assertTrue(d_ok.admit)
        self.assertEqual(healthy_reader.top_calls, 0)
        self.assertNotIn("top_processes", d_ok.readings)

        bad_reader = FakeReaderWithTop(reading(disk_free=1 * GIB), top=RuntimeError("ps failed"))
        d_err = self.check({}, reader=bad_reader, config=cfg, now=1120.0)
        self.assertFalse(d_err.admit)
        self.assertNotIn("top_processes", d_err.readings)

    def test_state_file_symlink_refused_and_record_false_writes_nothing(self):
        """[WI-55bbcdff] admission-state.json refuses symlinks and record=False leaves no files."""
        cfg = autopilot_config.load(self.root)
        target = self.root / "target.json"
        target.write_text(json.dumps({"cpu_paused": True, "cpu_consecutive": 5}))
        st_path = self.root / "workflow" / admission.STATE_NAME
        st_path.parent.mkdir(parents=True, exist_ok=True)
        st_path.symlink_to(target)

        d = self.check(reading(cpu_pct=50.0), config=cfg, now=1000.0)
        self.assertTrue(d.admit)
        self.assertTrue(any("symlink" in n for n in d.notes))
        self.assertEqual(json.loads(target.read_text())["cpu_paused"], True)

        fresh = Path(tempfile.mkdtemp(dir=self.root))
        d2 = admission.check("background", state_root=fresh,
                             reader=FakeReader(reading(cpu_pct=90.0)),
                             config=cfg, record=False, now=1000.0)
        self.assertTrue(d2.admit)
        self.assertEqual(list(fresh.iterdir()), [])

    def test_macmon_m5_pro_cpu_tiers_prefers_active_ratio_over_scaled_ratio(self):
        """[WI-71bd4285][D-e9f65958] regression: M5 Pro thermal throttling must not invert CPU% to 62.5%."""
        import importlib.util
        path = REPO / "adapters" / "macos" / "admission" / "reader.py"
        spec = importlib.util.spec_from_file_location("macos_reader_m5_test", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        m5_payload = json.dumps({
            "cpu_active_ratio": 0.99995,
            "cpu_scaled_ratio": 0.798,
            "cpu_usage_pct": 0.798,
            "pcpu_usage": [2880, 0.625],
            "pcpu_active_ratio": 1.0,
            "pcpu_scaled_ratio": 0.625,
            "ecpu_usage": [3876, 0.885],
            "ecpu_active_ratio": 0.9999,
            "ecpu_scaled_ratio": 0.885,
            "cpu_tiers": [
                {
                    "label": "P",
                    "freq_mhz": 3876,
                    "active_ratio": 0.9999,
                    "scaled_ratio": 0.885,
                    "cores": [{"core_id": i} for i in range(12)],
                },
                {
                    "label": "S",
                    "freq_mhz": 2880,
                    "active_ratio": 1.0,
                    "scaled_ratio": 0.625,
                    "cores": [{"core_id": i} for i in range(6)],
                },
            ],
            "temp": {"cpu_temp_avg": 83.4},
            "chip_power": 47.2,
        })
        parsed = mod.parse_macmon_json(m5_payload)
        self.assertEqual(parsed["top_tier_active_pct"], 100.0)
        self.assertEqual(parsed["p_core_pct"], 100.0)
        self.assertEqual(parsed["e_core_pct"], 99.99)
        self.assertGreaterEqual(parsed["all_cpu_active_pct"], 99.99)
        self.assertEqual(parsed["cpu_pct"], parsed["all_cpu_active_pct"])
        self.assertAlmostEqual(parsed["throttle_ratio"], 0.625, places=3)
        self.assertAlmostEqual(parsed["soc_temp_c"], 83.4)
        self.assertAlmostEqual(parsed["package_watts"], 47.2)

        # Legacy M1-M4 payload with pcpu_active_ratio/ecpu_active_ratio (no cpu_tiers).
        legacy_active = json.dumps({
            "cpu_active_ratio": 0.72,
            "pcpu_active_ratio": 0.90,
            "pcpu_scaled_ratio": 0.60,
            "ecpu_active_ratio": 0.45,
        })
        parsed_legacy = mod.parse_macmon_json(legacy_active)
        self.assertEqual(parsed_legacy["p_core_pct"], 90.0)
        self.assertEqual(parsed_legacy["e_core_pct"], 45.0)
        self.assertEqual(parsed_legacy["cpu_pct"], 72.0)
        self.assertAlmostEqual(parsed_legacy["throttle_ratio"], 0.667, places=3)

        # Oldest macmon payload with only pcpu_usage[1] fallback.
        oldest = json.dumps({
            "cpu_usage_pct": 0.55,
            "pcpu_usage": [3000, 0.75],
            "ecpu_usage": [1500, 0.25],
        })
        parsed_old = mod.parse_macmon_json(oldest)
        self.assertEqual(parsed_old["p_core_pct"], 75.0)
        self.assertEqual(parsed_old["e_core_pct"], 25.0)
        self.assertEqual(parsed_old["cpu_pct"], 55.0)

    def test_thermal_pressure_gating_and_hysteresis(self):
        """[WI-71bd4285][D-e9f65958] thermal 0/1 ok, 2 throttled (admit=True, cap=1), 3/4 paused with resume<=1."""
        cfg = autopilot_config.load(self.root)
        # 0 (nominal) and 1 (moderate) -> ok
        for lvl in (0, 1):
            d = self.check(reading(cpu_pct=30.0, thermal_pressure=lvl), config=cfg, now=1000.0 + lvl)
            self.assertTrue(d.admit)
            self.assertEqual(d.level, "ok")
            self.assertIsNone(d.max_background_slots)

        # 2 (heavy) -> throttled, admit=True, max_background_slots=1
        d_heavy = self.check(reading(cpu_pct=30.0, thermal_pressure=2), config=cfg, now=1010.0)
        self.assertTrue(d_heavy.admit)
        self.assertEqual(d_heavy.level, "throttled")
        self.assertEqual(d_heavy.max_background_slots, 1)
        self.assertEqual(d_heavy.reasons, [])
        self.assertTrue(any("heavy" in r for r in d_heavy.throttle_reasons))

        # 3 (trapping) -> paused, admit=False
        d_trap = self.check(reading(cpu_pct=30.0, thermal_pressure=3), config=cfg, now=1020.0)
        self.assertFalse(d_trap.admit)
        self.assertEqual(d_trap.level, "paused")
        self.assertTrue(any("trapping" in r for r in d_trap.safety_reasons))

        # Drops to 2 -> still paused (hysteresis resumes at <= 1)
        d_hold = self.check(reading(cpu_pct=30.0, thermal_pressure=2), config=cfg, now=1030.0)
        self.assertFalse(d_hold.admit)
        self.assertEqual(d_hold.level, "paused")

        # Drops to 1 (moderate) -> resumes to ok
        d_resume = self.check(reading(cpu_pct=30.0, thermal_pressure=1), config=cfg, now=1040.0)
        self.assertTrue(d_resume.admit)
        self.assertEqual(d_resume.level, "ok")

        # None (non-Darwin / unavailable) -> gracefully skipped
        d_none = self.check(reading(cpu_pct=30.0, thermal_pressure=None), config=cfg, now=1050.0)
        self.assertTrue(d_none.admit)
        self.assertEqual(d_none.level, "ok")

    def test_stale_cpu_ticks_uses_fresh_short_sample(self):
        """[WI-71bd4285][D-e9f65958] baseline older than cpu_stale_sec (120s) avoids 30m averaged tick delta."""
        class _ShortSampleReader:
            def __init__(self, data, short_pct):
                self.data = data
                self.short_pct = short_pct
                self.short_calls = 0

            def read(self):
                return dict(self.data)

            def sample_short_cpu_pct(self):
                self.short_calls += 1
                return self.short_pct

        cfg = autopilot_config.load(self.root)
        # Seed baseline at t=1000.
        self.check(reading(cpu_ticks=[1000, 0, 9000, 0]), config=cfg, now=1000.0)
        # 30 minutes later (t=2800), cumulative ticks average to 10%, stale readings['cpu_pct'] is 10%,
        # but sample_short_cpu_pct() must take precedence and return 95%.
        r = _ShortSampleReader(reading(cpu_ticks=[2000, 0, 18000, 0], cpu_pct=10.0), short_pct=95.0)
        d = admission.check("background", state_root=self.root, config=cfg, reader=r, now=2800.0)
        self.assertEqual(r.short_calls, 1)
        self.assertTrue(d.admit)
        self.assertEqual(d.readings["cpu_pct"], 95.0)
        self.assertEqual(d.max_background_slots, 2)
        self.assertEqual(d.throttle_severity, "light")
        self.assertTrue(any("stale" in n for n in d.notes))

        # Exact boundary (120s age) is NOT stale; cpu_stale_sec=None disables stale check.
        d_boundary = admission.check(
            "background", state_root=self.root, config=cfg,
            reader=_ShortSampleReader(reading(cpu_ticks=[2100, 0, 18900, 0]), short_pct=99.0),
            now=2920.0,
        )
        self.assertTrue(d_boundary.admit)
        self.assertFalse(any("stale" in n for n in d_boundary.notes))

        cfg_no_stale = autopilot_config.load(self.root)
        cfg_no_stale["admission"]["cpu_stale_sec"] = None
        r_no_stale = _ShortSampleReader(reading(cpu_ticks=[3000, 0, 27000, 0]), short_pct=99.0)
        admission.check("background", state_root=self.root, config=cfg_no_stale, reader=r_no_stale, now=5000.0)
        self.assertEqual(r_no_stale.short_calls, 0)

    def test_thermal_hysteresis_fail_closed_disable_and_validation(self):
        """[WI-71bd4285][D-e9f65958] thermal_paused latches on None, clears when disabled, and validates inputs."""
        cfg = autopilot_config.load(self.root)
        # Level 4 (sleeping) latches thermal_paused=True.
        d_sleep = self.check(reading(cpu_pct=30.0, thermal_pressure=4), config=cfg, now=1000.0)
        self.assertFalse(d_sleep.admit)
        self.assertEqual(d_sleep.level, "paused")
        self.assertTrue(any("sleeping" in r for r in d_sleep.safety_reasons))

        # Transient None reading MUST keep thermal pause latched (fail closed).
        d_none = self.check(reading(cpu_pct=30.0, thermal_pressure=None), config=cfg, now=1060.0)
        self.assertFalse(d_none.admit)
        self.assertEqual(d_none.level, "paused")
        self.assertTrue(any("thermal pressure unreadable" in r for r in d_none.safety_reasons))

        # Setting thermal_pause_level=None disables thermal pausing and clears the latch.
        cfg_off = autopilot_config.load(self.root)
        cfg_off["admission"]["thermal_pause_level"] = None
        d_off = self.check(reading(cpu_pct=30.0, thermal_pressure=4), config=cfg_off, now=1120.0)
        self.assertTrue(d_off.admit)
        self.assertEqual(d_off.level, "throttled")  # still >= thermal_throttle_level=2

        # No-flap boundary: consecutive ticks at thermal_pressure == thermal_pause_level MUST stay
        # paused when thermal_resume_level is None or equals thermal_pause_level.
        for res_lvl in (None, 3):
            with self.subTest(thermal_resume_level=res_lvl):
                sub_root = Path(tempfile.mkdtemp(dir=self.root))
                c_nf = autopilot_config.load(sub_root)
                c_nf["admission"]["thermal_pause_level"] = 3
                c_nf["admission"]["thermal_resume_level"] = res_lvl
                for tick_t in (2000.0, 2060.0, 2120.0):
                    d_nf = admission.check(
                        "background", state_root=sub_root, config=c_nf,
                        reader=FakeReader(reading(cpu_pct=30.0, thermal_pressure=3)), now=tick_t,
                    )
                    self.assertFalse(d_nf.admit)
                    self.assertEqual(d_nf.level, "paused")
                d_clr = admission.check(
                    "background", state_root=sub_root, config=c_nf,
                    reader=FakeReader(reading(cpu_pct=30.0, thermal_pressure=2)), now=2180.0,
                )
                self.assertTrue(d_clr.admit)
                self.assertEqual(d_clr.level, "throttled")

        # Invalid thermal/stale config and reading types fail closed.
        for bad_cfg in (
            {"thermal_pause_level": -1},
            {"thermal_pause_level": False},
            {"thermal_resume_level": -1},
            {"thermal_resume_level": True},
            {"thermal_pause_level": 2, "thermal_resume_level": 3},
            {"thermal_throttle_level": -1},
            {"thermal_throttle_level": False},
            {"cpu_stale_sec": -1},
        ):
            with self.subTest(bad_cfg=bad_cfg):
                c = autopilot_config.load(self.root)
                c["admission"].update(bad_cfg)
                d = self.check(reading(cpu_pct=30.0, thermal_pressure=0), config=c, record=False, now=1200.0)
                self.assertFalse(d.admit)
                self.assertIn("admission check failed", d.reasons[0])

        for bad_tp in (-1, True, "heavy"):
            with self.subTest(bad_tp=bad_tp):
                d = self.check(reading(cpu_pct=30.0, thermal_pressure=bad_tp), config=cfg, record=False, now=1200.0)
                self.assertFalse(d.admit)
                self.assertIn("admission check failed", d.reasons[0])

    def test_early_pressure_thermal_and_active_tiers_validation(self):
        """[WI-71bd4285][WI-02f44072][D-e9f65958][D-b316daef] early_pressure validates bool/negative thermal values and ignores single-tick light CPU readings."""
        adm = autopilot_config.load(self.root)["admission"]
        # Valid heavy thermal triggers early_pressure.
        signs_tp = admission.early_pressure(adm, reading(cpu_pct=20.0, thermal_pressure=2), self.root, 1000.0)
        self.assertTrue(any("thermal pressure is heavy" in s for s in signs_tp))
        # bool / negative thermal_throttle_level or thermal_pressure emit NO sign.
        self.assertEqual(
            admission.early_pressure({**adm, "thermal_throttle_level": False}, reading(cpu_pct=20.0, thermal_pressure=0), self.root, 1000.0),
            [],
        )
        self.assertEqual(
            admission.early_pressure({**adm, "thermal_throttle_level": -1}, reading(cpu_pct=20.0, thermal_pressure=0), self.root, 1000.0),
            [],
        )
        self.assertEqual(
            admission.early_pressure(adm, reading(cpu_pct=20.0, thermal_pressure=-1), self.root, 1000.0),
            [],
        )
        self.assertEqual(
            admission.early_pressure(adm, reading(cpu_pct=20.0, thermal_pressure=True), self.root, 1000.0),
            [],
        )
        # Single-tick light CPU readings do NOT trigger early_pressure (only latched cpu_paused does).
        self.assertEqual(
            admission.early_pressure(adm, reading(cpu_pct=20.0, top_tier_active_pct=100.0), self.root, 1000.0),
            [],
        )
        self.assertEqual(
            admission.early_pressure(adm, reading(cpu_pct=78.0, all_cpu_active_pct=78.0), self.root, 1000.0),
            [],
        )

    def test_macos_reader_thermal_short_sample_and_m5_chain(self):
        """[WI-71bd4285][D-e9f65958] unit tests for reader thermal/short-sample helpers and M5 Pro -> admission chain."""
        import importlib.util

        path = REPO / "adapters" / "macos" / "admission" / "reader.py"
        spec = importlib.util.spec_from_file_location("macos_reader_tp_test", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        # thermal_pressure_label mapping & invalid inputs
        self.assertEqual(mod.thermal_pressure_label(0), "nominal")
        self.assertEqual(mod.thermal_pressure_label(2), "heavy")
        self.assertEqual(mod.thermal_pressure_label(4), "sleeping")
        self.assertIsNone(mod.thermal_pressure_label(True))
        self.assertIsNone(mod.thermal_pressure_label(99))

        # read_thermal_pressure success + notify_cancel called
        cancelled = []

        class _FakeLib:
            def __init__(self, reg_rc=0, get_rc=0, state=2):
                self._reg_rc = reg_rc
                self._get_rc = get_rc
                self._state = state

            def notify_register_check(self, name, token_ptr):
                token_ptr._obj.value = 7
                return self._reg_rc

            def notify_get_state(self, token, state_ptr):
                state_ptr._obj.value = self._state
                return self._get_rc

            def notify_cancel(self, token):
                cancelled.append(token.value if hasattr(token, "value") else token)
                return 0

        with mock.patch.object(mod, "_load_libc", return_value=_FakeLib(0, 0, 2)):
            self.assertEqual(mod.read_thermal_pressure(), 2)
        self.assertEqual(cancelled, [7])
        with mock.patch.object(mod, "_load_libc", return_value=_FakeLib(reg_rc=1)):
            self.assertIsNone(mod.read_thermal_pressure())
        with mock.patch.object(mod, "_load_libc", return_value=_FakeLib(0, get_rc=1)):
            self.assertIsNone(mod.read_thermal_pressure())
        self.assertEqual(cancelled, [7, 7])
        with mock.patch.object(mod, "_load_libc", return_value=None):
            self.assertIsNone(mod.read_thermal_pressure())

        # sample_short_cpu_pct delta calculation
        with mock.patch.object(mod, "read_mach_cpu_ticks", side_effect=[(100, 0, 900, 0), (190, 0, 910, 0)]), \
                mock.patch.object(mod.time, "sleep", return_value=None):
            self.assertAlmostEqual(mod.sample_short_cpu_pct(0.05), 90.0)

        # read() stale _last_cpu_ticks_t triggers short sample instead of stale delta
        mod._last_cpu_ticks = (100, 0, 900, 0)
        mod._last_cpu_ticks_t = 1000.0
        with mock.patch.dict(os.environ, {"LOOME_NO_MACMON": "1"}), \
                mock.patch.object(mod.time, "time", return_value=2800.0), \
                mock.patch.object(mod.time, "sleep", return_value=None), \
                mock.patch.object(mod, "read_mach_cpu_ticks", side_effect=[(200, 0, 1800, 0), (295, 0, 1805, 0)]), \
                mock.patch.object(mod, "_run", return_value=None), \
                mock.patch.object(mod, "read_thermal_pressure", return_value=2):
            stale_out = mod.read(tempfile.gettempdir())
        self.assertAlmostEqual(stale_out["cpu_pct"], 95.0)
        self.assertEqual(stale_out["thermal_pressure"], 2)
        self.assertEqual(stale_out["thermal_pressure_label"], "heavy")

        # Sociable chain: M5 Pro cpu_tiers (scaled_ratio=0.625, active_ratio=1.0) + thermal=2 -> throttled
        m5_hot = json.dumps({
            "cpu_active_ratio": 1.0,
            "cpu_tiers": [
                {"label": "P", "freq_mhz": 3876, "active_ratio": 1.0, "scaled_ratio": 0.88, "cores": [{}] * 12},
                {"label": "S", "freq_mhz": 2880, "active_ratio": 1.0, "scaled_ratio": 0.625, "cores": [{}] * 6},
            ],
            "temp": {"cpu_temp_avg": 83.0},
            "chip_power": 47.0,
        })
        def _fake_run(*argv):
            if "hw.memsize" in argv:
                return str(64 * GIB)
            if "vm.swapusage" in argv:
                return "total = 4096.00M  used = 0.00M  free = 4096.00M"
            if "kern.memorystatus_vm_pressure_level" in argv:
                return "1"
            if "kern.boottime" in argv:
                return "{ sec = 1000, usec = 0 }"
            return None
        cfg = autopilot_config.load(self.root)
        with mock.patch.dict(os.environ, {"LOOME_MACMON_BIN": "/fake/macmon"}), \
                mock.patch.object(mod, "_run", side_effect=_fake_run), \
                mock.patch.object(mod, "_run_bounded", return_value=m5_hot), \
                mock.patch.object(mod, "_disk", return_value=(200 * GIB, 500 * GIB)), \
                mock.patch.object(mod, "read_mach_cpu_ticks", return_value=(2000, 0, 2000, 0)), \
                mock.patch.object(mod, "read_thermal_pressure", return_value=2), \
                mock.patch.object(mod.os, "getloadavg", return_value=(120.0, 50.0, 20.0)), \
                mock.patch.object(mod.os, "cpu_count", return_value=18), \
                mock.patch.object(mod.time, "time", return_value=3000.0):
            os.environ.pop("LOOME_NO_MACMON", None)
            d = admission.check("background", state_root=self.root, config=cfg, reader=mod, now=3000.0)
        self.assertTrue(d.admit)
        self.assertEqual(d.level, "throttled")
        self.assertEqual(d.max_background_slots, 1)
        self.assertEqual(d.readings["top_tier_active_pct"], 100.0)
        self.assertAlmostEqual(d.readings["throttle_ratio"], 0.625, places=3)
        self.assertEqual(d.readings["thermal_pressure"], 2)


class StarvationMonitorTests(TmpCase):
    def test_fires_after_threshold_and_respects_cooldown(self):
        """[WI-55bbcdff] emits once after >= 30 min starved, deduplicates within cooldown, re-emits after."""
        t0 = 1_000_000.0
        self.assertIsNone(starvation.check(
            self.root, ready_auto_start=2, admit=True, running=0,
            active_maintenance=0, blocked_by_manual=1,
            skipped_reasons={"slot_busy": 1}, now=t0,
        ))
        self.assertIsNone(starvation.check(
            self.root, ready_auto_start=2, admit=True, running=0,
            active_maintenance=0, blocked_by_manual=1,
            skipped_reasons={"slot_busy": 1}, now=t0 + 29 * 60,
        ))
        evt = starvation.check(
            self.root, ready_auto_start=2, admit=True, running=0,
            active_maintenance=0, blocked_by_manual=1,
            skipped_reasons={"slot_busy": 1}, now=t0 + 30 * 60,
        )
        self.assertIsNotNone(evt)
        self.assertEqual(evt["event"], "queue_starvation")
        self.assertEqual(evt["ready_count"], 2)
        self.assertEqual(evt["blocked_by_manual"], 1)
        self.assertEqual(evt["skipped_reasons"], {"slot_busy": 1})
        self.assertAlmostEqual(evt["duration_min"], 30.0)

        st = starvation.state_path(self.root)
        self.assertEqual(st.stat().st_mode & 0o777, 0o600)

        self.assertIsNone(starvation.check(
            self.root, ready_auto_start=2, admit=True, running=0,
            active_maintenance=0, now=t0 + 45 * 60,
        ))
        evt2 = starvation.check(
            self.root, ready_auto_start=2, admit=True, running=0,
            active_maintenance=0, now=t0 + 90 * 60,
        )
        self.assertIsNotNone(evt2)
        self.assertAlmostEqual(evt2["duration_min"], 90.0)

    def test_resets_when_run_starts_or_queue_empty_or_blocked(self):
        """[WI-55bbcdff] timer resets immediately on running>0, ready==0, admit=False, or maintenance>0."""
        for label, reset_kw in (
            ("running", {"ready_auto_start": 2, "admit": True, "running": 1, "active_maintenance": 0}),
            ("empty", {"ready_auto_start": 0, "admit": True, "running": 0, "active_maintenance": 0}),
            ("paused", {"ready_auto_start": 2, "admit": False, "running": 0, "active_maintenance": 0}),
            ("maint", {"ready_auto_start": 2, "admit": True, "running": 0, "active_maintenance": 1}),
        ):
            with self.subTest(case=label):
                sr = Path(tempfile.mkdtemp(dir=self.root))
                t0 = 1_000_000.0
                self.assertIsNone(starvation.check(
                    sr, ready_auto_start=2, admit=True, running=0, active_maintenance=0, now=t0,
                ))
                self.assertIsNone(starvation.check(sr, now=t0 + 25 * 60, **reset_kw))
                self.assertIsNone(starvation.check(
                    sr, ready_auto_start=2, admit=True, running=0, active_maintenance=0, now=t0 + 26 * 60,
                ))
                self.assertIsNone(starvation.check(
                    sr, ready_auto_start=2, admit=True, running=0, active_maintenance=0, now=t0 + 30 * 60,
                ))
                evt = starvation.check(
                    sr, ready_auto_start=2, admit=True, running=0, active_maintenance=0, now=t0 + 56 * 60,
                )
                self.assertIsNotNone(evt)
                self.assertAlmostEqual(evt["duration_min"], 30.0)

    def test_symlink_refused_disabled_invalid_and_edge_cases(self):
        """[WI-55bbcdff] handles symlinks, disabled/invalid thresholds, record=False, corrupt JSON, clock skew."""
        target = self.root / "elsewhere.json"
        target.write_text(json.dumps({"since_t": 1.0, "last_emitted_t": None}))
        st = starvation.state_path(self.root)
        st.parent.mkdir(parents=True, exist_ok=True)
        st.symlink_to(target)

        self.assertIsNone(starvation.check(
            self.root, ready_auto_start=1, admit=True, running=0, now=1_000_000.0,
        ))
        self.assertEqual(json.loads(target.read_text())["since_t"], 1.0)

        fresh = Path(tempfile.mkdtemp(dir=self.root))
        for off in (None, 0):
            self.assertIsNone(starvation.check(
                fresh, ready_auto_start=1, admit=True, running=0, threshold_min=off, now=1_000_000.0,
            ))
        self.assertEqual(list(fresh.iterdir()), [])

        for bad in (True, False, "30"):
            with self.assertRaises(TypeError):
                starvation.check(fresh, ready_auto_start=1, admit=True, running=0, threshold_min=bad, now=1.0)
            with self.assertRaises(TypeError):
                starvation.check(fresh, ready_auto_start=1, admit=True, running=0, cooldown_min=bad, now=1.0)
        for bad_f in (float("nan"), float("inf"), -1.0):
            with self.assertRaises(ValueError):
                starvation.check(fresh, ready_auto_start=1, admit=True, running=0, threshold_min=bad_f, now=1.0)
            with self.assertRaises(ValueError):
                starvation.check(fresh, ready_auto_start=1, admit=True, running=0, cooldown_min=bad_f, now=1.0)

        # admit=False resets since_t while preserving last_emitted_t (cooldown stays active).
        cd_sr = Path(tempfile.mkdtemp(dir=self.root))
        self.assertIsNone(starvation.check(cd_sr, ready_auto_start=1, admit=True, running=0, now=1000.0))
        self.assertIsNotNone(starvation.check(cd_sr, ready_auto_start=1, admit=True, running=0, now=1000.0 + 30 * 60))
        self.assertIsNone(starvation.check(cd_sr, ready_auto_start=1, admit=False, running=0, now=1000.0 + 31 * 60))
        # Restart timer at T=32m; at T=62m (30m starved, only 32m after emission < 60m cooldown) suppressed.
        self.assertIsNone(starvation.check(cd_sr, ready_auto_start=1, admit=True, running=0, now=1000.0 + 32 * 60))
        self.assertIsNone(starvation.check(cd_sr, ready_auto_start=1, admit=True, running=0, now=1000.0 + 62 * 60))
        # At T=90m (60m after emission) fires again.
        self.assertIsNotNone(starvation.check(cd_sr, ready_auto_start=1, admit=True, running=0, now=1000.0 + 90 * 60))

        # reset() clears state and refuses symlinks.
        self.assertTrue(starvation.state_path(cd_sr).is_file())
        starvation.reset(cd_sr)
        self.assertFalse(starvation.state_path(cd_sr).exists())
        starvation.reset(self.root)  # symlinked path must remain untouched
        self.assertTrue(target.is_file())

        # _write_state OSError logs a warning instead of failing silently.
        with mock.patch.object(starvation, "_write_state", side_effect=OSError("disk full")), \
                self.assertLogs(starvation._LOG.name, level="WARNING") as logs:
            self.assertIsNone(starvation.check(cd_sr, ready_auto_start=1, admit=True, running=0, now=2000.0))
        self.assertTrue(any("disk full" in msg for msg in logs.output))

        # record=False leaves no files.
        self.assertIsNone(starvation.check(
            fresh, ready_auto_start=1, admit=True, running=0, now=1000.0, record=False,
        ))
        self.assertEqual(list(fresh.iterdir()), [])

        # Corrupt JSON recovers cleanly.
        corrupt_sr = Path(tempfile.mkdtemp(dir=self.root))
        cst = starvation.state_path(corrupt_sr)
        cst.parent.mkdir(parents=True)
        cst.write_text("{not valid json")
        self.assertIsNone(starvation.check(
            corrupt_sr, ready_auto_start=1, admit=True, running=0, now=1000.0,
        ))
        # Backwards clock skew resets baseline instead of firing or going negative.
        self.assertIsNone(starvation.check(
            corrupt_sr, ready_auto_start=1, admit=True, running=0, now=500.0,
        ))
        self.assertIsNone(starvation.check(
            corrupt_sr, ready_auto_start=1, admit=True, running=0, now=500.0 + 29 * 60,
        ))
        evt = starvation.check(
            corrupt_sr, ready_auto_start=1, admit=True, running=0, now=500.0 + 30 * 60,
        )
        self.assertIsNotNone(evt)
        self.assertAlmostEqual(evt["duration_min"], 30.0)

    def test_blocked_by_manual_and_unstartable_prevent_false_starvation(self):
        """[WI-9a2e0099] starvation subtracts blocked_by_manual and unstartable from ready_auto_start."""
        sr = Path(tempfile.mkdtemp(dir=self.root))
        t0 = 1_000_000.0
        # All ready items blocked by manual -> never starved
        self.assertIsNone(starvation.check(
            sr, ready_auto_start=2, admit=True, running=0, blocked_by_manual=2, now=t0,
        ))
        self.assertIsNone(starvation.check(
            sr, ready_auto_start=2, admit=True, running=0, blocked_by_manual=2, now=t0 + 40 * 60,
        ))
        # Combined blocked_by_manual + unstartable == ready_auto_start -> never starved
        self.assertIsNone(starvation.check(
            sr, ready_auto_start=3, admit=True, running=0, blocked_by_manual=1, unstartable=2, now=t0 + 50 * 60,
        ))
        # When 1 item remains startable, timer starts and fires after threshold with startable_count
        self.assertIsNone(starvation.check(
            sr, ready_auto_start=3, admit=True, running=0, blocked_by_manual=1, unstartable=1, now=t0 + 60 * 60,
        ))
        evt = starvation.check(
            sr, ready_auto_start=3, admit=True, running=0, blocked_by_manual=1, unstartable=1, now=t0 + 90 * 60,
        )
        self.assertIsNotNone(evt)
        self.assertEqual(evt["ready_count"], 3)
        self.assertEqual(evt["startable_count"], 1)
        self.assertEqual(evt["blocked_by_manual"], 1)


if __name__ == "__main__":
    unittest.main()
