"""Autopilot phase 1, track A: run store v2, slots, config, admission, platform reader.

Ids [AP1.ACn] name the checks. No real system calls except one smoke test on macOS.
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from core.workflow import admission, autopilot_config, slots  # noqa: E402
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
        with mock.patch.object(self.mod, "_run", return_value=None):
            out = self.mod.read(tempfile.gettempdir())
        self.assertEqual(out["compressed"], None)
        self.assertEqual(out["swap_used"], None)
        self.assertEqual(out["pressure"], None)
        self.assertEqual(out["ram"], None)
        self.assertIsNotNone(out["disk_total"])

    @unittest.skipUnless(sys.platform == "darwin", "macOS only")
    def test_ap1_ac8_smoke(self):
        """[AP1.AC8] a real read on macOS returns the contract keys."""
        out = self.mod.read(tempfile.gettempdir())
        required = {
            "disk_free", "disk_total", "compressed", "ram", "swap_used", "pressure",
            "load_1m", "cpu_count", "uptime_s",
            "cpu_ticks", "cpu_pct", "p_core_count", "e_core_count", "thermal_level",
        }
        optional = {"p_core_pct", "e_core_pct", "soc_temp_c", "package_watts"}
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
        with mock.patch.object(self.mod, "_run", side_effect=lambda *argv: (
                "{ sec = 1000, usec = 0 }" if "kern.boottime" in argv else None)), \
                mock.patch.object(self.mod.os, "getloadavg", return_value=(3.25, 2.0, 1.5)), \
                mock.patch.object(self.mod.os, "cpu_count", return_value=18), \
                mock.patch.object(self.mod.time, "time", return_value=1300.0):
            out = self.mod.read(tempfile.gettempdir())
        self.assertAlmostEqual(out["load_1m"], 3.25)
        self.assertEqual(out["cpu_count"], 18)
        self.assertAlmostEqual(out["uptime_s"], 300.0)

        with mock.patch.object(self.mod, "_run", side_effect=lambda *argv: (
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
        for name in ("run_store", "slots", "admission", "autopilot_config", "slot_sizing"):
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
        self.assertAlmostEqual(cfg["admission"]["load_max_per_core"], 0.85)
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
        cfg = autopilot_config.load(self.root)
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
        for bad_read in (
            reading(load_1m=float("nan"), cpu_count=18),
            reading(load_1m=float("inf"), cpu_count=18),
            reading(load_1m=-1.0, cpu_count=18),
            reading(load_1m=1.0, cpu_count=0.5),
            reading(uptime_s=-5.0),
        ):
            with self.subTest(bad_read=bad_read):
                d = self.check(bad_read, record=False)
                self.assertFalse(d.admit)
                self.assertIn("admission check failed", d.reasons[0])

        for key in ("boot_cooldown_sec", "load_max_per_core", "swap_used_max_gib"):
            with self.subTest(bad_cfg=key):
                cfg = autopilot_config.load(self.root)
                cfg["admission"][key] = -1
                d = self.check(reading(load_1m=1.0, cpu_count=18, uptime_s=300.0), config=cfg, record=False)
                self.assertFalse(d.admit)
                self.assertIn("admission check failed", d.reasons[0])


if __name__ == "__main__":
    unittest.main()
