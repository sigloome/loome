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
        self.store.create_run("b1", kind="background", intake_ref="i-1", start_args={"a": [1]})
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


class ConfigTests(TmpCase):
    def test_ap1_ac4_defaults_merge_and_errors(self):
        """[AP1.AC4] missing file gives defaults; partial file deep-merges; bad JSON raises."""
        cfg = autopilot_config.load(self.root)
        self.assertFalse(cfg["enabled"])
        self.assertEqual(cfg["slots"], {"background": 1, "chat": 2})
        self.assertEqual(cfg["admission"]["disk_free_min_gib"], 30)
        self.assertEqual((cfg["ceiling"], cfg["outlets"], cfg["notify_policy"]), ("T1", ["local"], None))
        path = self.root / "config" / "autopilot.json"
        path.parent.mkdir()
        path.write_text(json.dumps({"enabled": True, "slots": {"background": 3}}))
        cfg = autopilot_config.load(self.root)
        self.assertEqual((cfg["enabled"], cfg["slots"]), (True, {"background": 3, "chat": 2}))
        path.write_text("{nope")
        with self.assertRaises(autopilot_config.AutopilotConfigError):
            autopilot_config.load(self.root)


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
        d = self.check(reading(compressed=7 * GIB))  # 40% of 16 = 6.4
        self.assertEqual(len(d.reasons), 1)
        self.assertIn("compressed memory 7.0 GiB", d.reasons[0])
        d = self.check(reading(pressure="critical"))
        self.assertEqual(len(d.reasons), 1)
        self.assertIn("critical", d.reasons[0])
        self.assertTrue(self.check(reading(pressure="warning")).admit)
        cfg = autopilot_config.load(self.root)
        cfg["admission"]["pause_on_pressure"] = "warning"
        self.assertFalse(self.check(reading(pressure="warning"), config=cfg).admit)

    def test_ap1_ac5_unknown_readings_do_not_fire(self):
        """[AP1.AC5] None readings fire nothing."""
        none = {k: None for k in reading()}
        self.assertTrue(self.check(none).admit)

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
        d = self.check(reading(swap_used=int(5 * GIB)), now=t0 + 600 + 1200)
        self.assertTrue(d.admit)
        lines = (self.root / "workflow" / "admission-samples.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 1)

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
        self.assertEqual(set(out), {"disk_free", "disk_total", "compressed", "ram", "swap_used", "pressure"})
        self.assertGreater(out["disk_total"], 0)


class CoreNeutralityTests(unittest.TestCase):
    def test_ap1_ac9_core_names_no_platform_or_tool(self):
        """[AP1.AC9] the new core files name no platform, channel or host tool."""
        for name in ("run_store", "slots", "admission", "autopilot_config"):
            text = (REPO / "core" / "workflow" / f"{name}.py").read_text(encoding="utf-8").lower()
            for word in ("macos", "darwin", "dingtalk", "claude"):
                with self.subTest(file=name, word=word):
                    self.assertNotIn(word, text)


if __name__ == "__main__":
    unittest.main()
