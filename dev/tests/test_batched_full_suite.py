"""Tests for adaptive batched full-suite policy and non-escalating diff selection [WI-7c878b9a]."""

from __future__ import annotations

import datetime as dt
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO / "dev"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import config as cfg  # noqa: E402
import data as data_mod  # noqa: E402
import full_suite_batch  # noqa: E402
import run_tests  # noqa: E402
import testing  # noqa: E402
from test_testing import TestsTestCase, write_json  # noqa: E402


class BatchedConfigAndTimingsTests(unittest.TestCase):
    """[WI-7c878b9a.AC1] Config validation, adaptive timings, and trigger evaluation."""

    def test_validate_batched_config_accepts_valid_and_rejects_invalid(self):
        defaulted = full_suite_batch.validate_batched_config(None)
        self.assertEqual(defaulted["quiet_window_s"], "auto")
        self.assertEqual(defaulted["max_wait_s"], "auto")
        self.assertEqual(defaulted["jobs"], "auto")
        self.assertFalse(defaulted["escalate_on_merge"])

        custom = full_suite_batch.validate_batched_config({
            "quiet_window_s": 120,
            "max_wait_s": 3600,
            "jobs": 4,
            "adaptive": False,
            "escalate_on_merge": True,
            "schedule": "hourly",
        })
        self.assertEqual(custom["quiet_window_s"], 120.0)
        self.assertEqual(custom["max_wait_s"], 3600.0)
        self.assertEqual(custom["jobs"], 4)
        self.assertFalse(custom["adaptive"])
        self.assertTrue(custom["escalate_on_merge"])

        bad_cases = [
            "not-a-dict",
            {"unknown_key": 1},
            {"quiet_window_s": "manual"},
            {"quiet_window_s": 0},
            {"quiet_window_s": -5},
            {"quiet_window_s": True},
            {"jobs": "manual"},
            {"jobs": 0},
            {"jobs": -2},
            {"jobs": True},
            {"jobs": 1.5},
            {"max_wait_s": float("nan")},
            {"min_quiet_window_s": 500, "max_quiet_window_s": 100},
            {"min_max_wait_s": 5000, "max_max_wait_s": 1000},
            {"adaptive": "yes"},
            {"escalate_on_merge": 1},
            {"schedule": "   "},
        ]
        for raw in bad_cases:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    full_suite_batch.validate_batched_config(raw)

    def test_effective_timings_unmeasured_adaptive_pinned_and_disabled(self):
        # Unmeasured defaults
        t0 = full_suite_batch.effective_timings(None, {})
        self.assertFalse(t0["is_small_suite"])
        self.assertEqual(t0["quiet_window_s"], 300.0)
        self.assertEqual(t0["max_wait_s"], 18000.0)
        self.assertEqual(t0["full_timeout_s"], 1800.0)
        self.assertIsNone(t0["effective_duration_s"])
        self.assertEqual(t0["source"], {"quiet_window_s": "default", "max_wait_s": "default"})

        # Small suite (< 60s)
        t_small = full_suite_batch.effective_timings(None, {"duration_samples": [20.0]})
        self.assertTrue(t_small["is_small_suite"])
        self.assertEqual(t_small["quiet_window_s"], 60.0)
        self.assertEqual(t_small["max_wait_s"], 1800.0)

        # Medium suite (120s)
        t_med = full_suite_batch.effective_timings(None, {"duration_samples": [120.0]})
        self.assertFalse(t_med["is_small_suite"])
        self.assertEqual(t_med["quiet_window_s"], 60.0)
        self.assertEqual(t_med["max_wait_s"], 2400.0)
        self.assertEqual(t_med["source"], {"quiet_window_s": "adaptive", "max_wait_s": "adaptive"})

        # Large suite (900s)
        t_large = full_suite_batch.effective_timings(None, {"duration_samples": [900.0]})
        self.assertFalse(t_large["is_small_suite"])
        self.assertEqual(t_large["quiet_window_s"], 450.0)
        self.assertEqual(t_large["max_wait_s"], 18000.0)
        self.assertEqual(t_large["full_timeout_s"], 2250.0)

        # Explicit pinned values override adaptive values
        t_pinned = full_suite_batch.effective_timings(
            {"quiet_window_s": 90, "max_wait_s": 7200},
            {"duration_samples": [900.0]},
        )
        self.assertEqual(t_pinned["quiet_window_s"], 90.0)
        self.assertEqual(t_pinned["max_wait_s"], 7200.0)
        self.assertEqual(t_pinned["source"], {"quiet_window_s": "pinned", "max_wait_s": "pinned"})

        # adaptive=False disables auto-tuning
        t_no_adapt = full_suite_batch.effective_timings(
            {"adaptive": False},
            {"duration_samples": [20.0]},
        )
        self.assertFalse(t_no_adapt["is_small_suite"])
        self.assertEqual(t_no_adapt["quiet_window_s"], 300.0)
        self.assertEqual(t_no_adapt["max_wait_s"], 18000.0)

        # Cold-start error/timeout escalates full_timeout_s above base_full_timeout_s (capped at 7200)
        t_err_cold = full_suite_batch.effective_timings(
            None,
            {"last_full_outcome": "error", "duration_samples": [], "last_full_duration_s": 1800.0},
        )
        self.assertEqual(t_err_cold["full_timeout_s"], 2700.0)

        t_err_cap = full_suite_batch.effective_timings(
            {"base_full_timeout_s": 3600},
            {"last_full_outcome": "error", "duration_samples": [], "last_full_duration_s": 6000.0},
        )
        self.assertEqual(t_err_cap["full_timeout_s"], 7200.0)

        # adaptive=False does not escalate on cold-start error
        t_err_noadapt = full_suite_batch.effective_timings(
            {"adaptive": False, "base_full_timeout_s": 1800},
            {"last_full_outcome": "error", "duration_samples": [], "last_full_duration_s": 1800.0},
        )
        self.assertEqual(t_err_noadapt["full_timeout_s"], 1800.0)

    def test_should_run_full_suite_triggers_and_waiting(self):
        base_time = dt.datetime(2026, 12, 25, 10, 0, 0, tzinfo=dt.timezone.utc)
        rc = {"full_suite": "batched", "batched": {"quiet_window_s": 120, "max_wait_s": 1800, "schedule": "daily"}}

        # Up to date when head == last_full_sha
        res_up = full_suite_batch.should_run_full_suite(
            rc, {"last_full_sha": "abc123"}, current_head="abc123", now=base_time
        )
        self.assertFalse(res_up["run"])
        self.assertEqual(res_up["reason"], "up_to_date")

        # Drain when 0 active runs and quiet window elapsed
        state_drain = {
            "last_full_sha": "old",
            "pending_since": "2026-12-25T09:55:00Z",
            "last_change_at": "2026-12-25T09:57:00Z",
            "pending_commits": ["new1"],
            "pending_items": ["WI-1"],
        }
        res_drain = full_suite_batch.should_run_full_suite(
            rc, state_drain, current_head="new1", active_runs_for_repo=0, now=base_time
        )
        self.assertTrue(res_drain["run"])
        self.assertEqual(res_drain["reason"], "drain")

        # Waiting when active runs > 0 and below max_wait
        res_wait = full_suite_batch.should_run_full_suite(
            rc, state_drain, current_head="new1", active_runs_for_repo=1, now=base_time
        )
        self.assertFalse(res_wait["run"])
        self.assertEqual(res_wait["reason"], "waiting")

        # Max wait triggers even while active runs > 0
        state_max = {
            "last_full_sha": "old",
            "pending_since": "2026-12-25T09:20:00Z",
            "last_change_at": "2026-12-25T09:59:30Z",
            "pending_commits": ["new1"],
        }
        res_max = full_suite_batch.should_run_full_suite(
            rc, state_max, current_head="new1", active_runs_for_repo=2, now=base_time
        )
        self.assertTrue(res_max["run"])
        self.assertEqual(res_max["reason"], "max_wait")

        # Schedule triggers when last_full_at is older than schedule interval
        state_sched = {
            "last_full_sha": "old",
            "last_full_at": "2026-12-24T09:00:00Z",
            "pending_since": "2026-12-25T09:59:30Z",
            "last_change_at": "2026-12-25T09:59:30Z",
        }
        res_sched = full_suite_batch.should_run_full_suite(
            rc, state_sched, current_head="new1", active_runs_for_repo=1, now=base_time
        )
        self.assertTrue(res_sched["run"])
        self.assertEqual(res_sched["reason"], "schedule")


class BatchedStatePersistenceTests(unittest.TestCase):
    """[WI-7c878b9a.AC1] State persistence, symlink rejection, perms, and rolling median."""

    def test_record_change_and_full_result_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp) / "state"
            sr.mkdir()
            t0 = dt.datetime(2026, 12, 25, 10, 0, 0, tzinfo=dt.timezone.utc)
            st1 = full_suite_batch.record_change(sr, "app/web", "sha1", work_item_ref="WI-1", now=t0)
            self.assertEqual(st1["pending_since"], "2026-12-25T10:00:00Z")
            self.assertEqual(st1["pending_commits"], ["sha1"])
            self.assertEqual(st1["pending_items"], ["WI-1"])

            # Check private 0o600 permissions
            spath = full_suite_batch.state_path(sr, "app/web")
            self.assertEqual(stat.S_IMODE(spath.stat().st_mode), 0o600)

            # Failing full run keeps pending state, records duration sample
            st_fail = full_suite_batch.record_full_result(
                sr, "app/web", "sha1", duration_s=100.0, outcome="failed", now=t0 + dt.timedelta(minutes=2)
            )
            self.assertEqual(st_fail["pending_commits"], ["sha1"])
            self.assertIsNone(st_fail["last_full_sha"])
            self.assertEqual(st_fail["duration_samples"], [100.0])

            # Passing full run clears pending state and advances last_full_sha
            st_pass = full_suite_batch.record_full_result(
                sr, "app/web", "sha1", duration_s=200.0, outcome="passed", now=t0 + dt.timedelta(minutes=5)
            )
            self.assertEqual(st_pass["last_full_sha"], "sha1")
            self.assertIsNone(st_pass["pending_since"])
            self.assertEqual(st_pass["pending_commits"], [])
            self.assertEqual(st_pass["pending_items"], [])
            self.assertEqual(st_pass["effective_duration_s"], 150.0)

            # Rolling cap of last 10 duration samples
            for i in range(12):
                st_pass = full_suite_batch.record_full_result(
                    sr, "app/web", f"sha{i}", duration_s=float(10 + i), outcome="passed"
                )
            self.assertEqual(len(st_pass["duration_samples"]), 10)
            self.assertEqual(st_pass["duration_samples"][0], 12.0)
            self.assertEqual(st_pass["duration_samples"][-1], 21.0)
            self.assertEqual(st_pass["effective_duration_s"], 16.5)

    def test_record_full_result_preserves_mid_run_commits_and_skips_error_samples(self):
        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp) / "state"
            sr.mkdir()
            t0 = dt.datetime(2026, 12, 25, 10, 0, 0, tzinfo=dt.timezone.utc)
            full_suite_batch.record_change(sr, "app", "sha1", now=t0)
            # Mid-run commit lands while full suite for sha1 is running
            full_suite_batch.record_change(sr, "app", "sha2", now=t0 + dt.timedelta(seconds=30))

            # "error" and "no_tests" must NOT pollute duration_samples, but persist last_full_duration_s
            st_err = full_suite_batch.record_full_result(
                sr, "app", "sha1", duration_s=999.0, outcome="error", now=t0 + dt.timedelta(seconds=40)
            )
            self.assertEqual(st_err["duration_samples"], [])
            self.assertEqual(st_err["last_full_duration_s"], 999.0)
            st_none = full_suite_batch.record_full_result(
                sr, "app", "sha1", duration_s=888.0, outcome="no_tests", now=t0 + dt.timedelta(seconds=45)
            )
            self.assertEqual(st_none["duration_samples"], [])

            # Passing sha1 preserves sha2 in pending_commits instead of wiping it
            st_pass = full_suite_batch.record_full_result(
                sr,
                "app",
                "sha1",
                duration_s=25.0,
                outcome="passed",
                started_at=t0 + dt.timedelta(seconds=5),
                now=t0 + dt.timedelta(seconds=50),
            )
            self.assertEqual(st_pass["last_full_sha"], "sha1")
            self.assertEqual(st_pass["pending_commits"], ["sha2"])
            self.assertIsNotNone(st_pass["pending_since"])
            self.assertEqual(st_pass["duration_samples"], [25.0])

    def test_failed_sha_cooldown_prevents_hot_loop_until_schedule(self):
        rc = {"full_suite": "batched", "batched": {"quiet_window_s": 60, "max_wait_s": 300, "schedule": "daily"}}
        t0 = dt.datetime(2026, 12, 25, 10, 0, 0, tzinfo=dt.timezone.utc)
        state = {
            "last_full_sha": "good0",
            "last_failed_sha": "bad1",
            "last_failed_at": "2026-12-25T10:00:00Z",
            "pending_since": "2026-12-25T09:00:00Z",
            "last_change_at": "2026-12-25T09:50:00Z",
            "pending_commits": ["bad1"],
        }
        # Same broken SHA within schedule -> failed_cooldown (no drain or max_wait hot-loop)
        d_cool = full_suite_batch.should_run_full_suite(
            rc, state, current_head="bad1", active_runs_for_repo=0, now=t0 + dt.timedelta(minutes=30)
        )
        self.assertFalse(d_cool["run"])
        self.assertEqual(d_cool["reason"], "failed_cooldown")

        # Once schedule interval elapses, allow re-run
        d_sched = full_suite_batch.should_run_full_suite(
            rc, state, current_head="bad1", active_runs_for_repo=0, now=t0 + dt.timedelta(hours=25)
        )
        self.assertTrue(d_sched["run"])
        self.assertEqual(d_sched["reason"], "schedule")

    def test_record_full_result_no_tests_enters_failed_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp) / "state"
            sr.mkdir()
            rc = {"full_suite": "batched", "batched": {"quiet_window_s": 60, "max_wait_s": 300, "schedule": "daily"}}
            t0 = dt.datetime(2026, 12, 25, 10, 0, 0, tzinfo=dt.timezone.utc)
            full_suite_batch.record_change(sr, "app", "sha_nt", now=t0)
            st = full_suite_batch.record_full_result(
                sr, "app", "sha_nt", duration_s=1.0, outcome="no_tests", now=t0 + dt.timedelta(minutes=1)
            )
            self.assertEqual(st["last_failed_sha"], "sha_nt")
            self.assertEqual(st["last_failed_at"], "2026-12-25T10:01:00Z")

            d_cool = full_suite_batch.should_run_full_suite(
                rc, st, current_head="sha_nt", active_runs_for_repo=0, now=t0 + dt.timedelta(minutes=30)
            )
            self.assertFalse(d_cool["run"])
            self.assertEqual(d_cool["reason"], "failed_cooldown")

            d_sched = full_suite_batch.should_run_full_suite(
                rc, st, current_head="sha_nt", active_runs_for_repo=0, now=t0 + dt.timedelta(hours=25)
            )
            self.assertTrue(d_sched["run"])
            self.assertEqual(d_sched["reason"], "schedule")

    def test_symlink_rejected_on_state_file_and_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sr = base / "state"
            sr.mkdir()
            target = base / "outside.json"
            target.write_text("{}", encoding="utf-8")

            state_dir = sr / "test-suite-state"
            state_dir.mkdir()
            (state_dir / "app.json").symlink_to(target)
            with self.assertRaises(ValueError):
                full_suite_batch.load_state(sr, "app")
            with self.assertRaises(ValueError):
                full_suite_batch.save_state(sr, "app", {"repo": "app"})

            sr2 = base / "state2"
            sr2.mkdir()
            real_dir = base / "real_dir"
            real_dir.mkdir()
            (sr2 / "test-suite-state").symlink_to(real_dir)
            with self.assertRaises(ValueError):
                full_suite_batch.load_state(sr2, "app")


class TestingModuleBatchedTests(TestsTestCase):
    """[WI-7c878b9a.AC1] [WI-7c878b9a.AC2] Integration with testing.py."""

    def test_policy_and_select_and_run_with_batched(self):
        self.write("src/a.py", "def f(): return 1\n")
        self.write_test("tests/test_a.py", name="a", value="True")
        self.write("requirements.txt", "pytest==8.0\n")
        self.git("checkout", "-q", "-B", "main")
        self.commit("base")
        self.git("checkout", "-q", "-b", "feat")

        self.write_config(
            full_suite="batched",
            batched={"escalate_on_merge": False, "small_suite_threshold_s": 60.0},
            map=[
                {"from": r"src/(.*)\.py", "to": r"tests/test_\1.py"},
                {"from": r"requirements\.txt", "to": r"tests/test_a.py"},
            ],
        )

        conf = cfg.load(str(self.repo / ".loome" / "config" / "project.json"))
        db = data_mod.Data(self.env["LOOME_DATA_DB"], no_sync=True)
        sr = Path(self.env["LOOME_STATE_ROOT"]) if "LOOME_STATE_ROOT" in self.env else (self.tmp / "sr")
        sr.mkdir(parents=True, exist_ok=True)

        # Unmeasured -> full_required False on merge
        pol0 = testing.policy(conf, "app", "merge", state_root=sr)
        self.assertEqual(pol0["full_suite"], "batched")
        self.assertFalse(pol0["full_required"])
        self.assertIn("batched", pol0)

        # Measured small suite (< 60s) -> full_required True on merge
        full_suite_batch.record_full_result(sr, "app", "sha0", duration_s=15.0, outcome="passed")
        pol_small = testing.policy(conf, "app", "merge", state_root=sr)
        self.assertTrue(pol_small["full_required"])

        # Measured large suite (>= 60s) -> full_required False on merge
        for _ in range(3):
            full_suite_batch.record_full_result(sr, "app", "sha0", duration_s=300.0, outcome="passed")
        pol_large = testing.policy(conf, "app", "merge", state_root=sr)
        self.assertFalse(pol_large["full_required"])

        # Touching a full_trigger under batched + escalate_on_merge=False does NOT escalate to full
        self.write("requirements.txt", "pytest==8.1\n")
        sel = testing.select(conf, db, "app", self.repo, base="main")
        self.assertEqual(sel["mode"], "diff")
        self.assertEqual(sel["deferred_full_triggers"], ["requirements.txt"])
        self.assertEqual(sel["files"], ["tests/test_a.py"])

        # Running full suite records duration_s to state_root
        it = self.item()
        sel_full = testing.select(conf, db, "app", self.repo, full=True)
        testing.run(
            conf, db, sel_full, verifies=[it["alias"]], expect="pass",
            by="test", transcript=None, trigger="manual", timeout=60,
            log_dir=self.tmp / "logs", state_root=sr,
        )
        st_after = full_suite_batch.load_state(sr, "app")
        self.assertEqual(st_after["last_full_outcome"], "passed")
        self.assertGreater(len(st_after["duration_samples"]), 4)


class RunTestsRunnerBatchedTests(unittest.TestCase):
    """[WI-7c878b9a.AC2] dev/run_tests.py non-escalating diff selection and default_jobs()."""

    def _init_mini_repo(self, root: Path, *, batched: bool = True, escalate_on_merge: bool = False):
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        subprocess.run(["git", "-C", str(root), "checkout", "-q", "-B", "main"], check=True)
        (root / "dev" / "tests").mkdir(parents=True)
        (root / "core" / "delivery-workflow").mkdir(parents=True)

        conf = {
            "delivery": {
                "tests": {
                    "loome": {
                        "files": ["dev/tests/test_*.py"],
                        "full_triggers": ["dev/loome-project.json", "dev/run_tests.py", "dev/check.sh"],
                        "map": [{"from": r"core/delivery-workflow/testing\.py", "to": "dev/tests/test_testing.py"}],
                        "ignore": ["**/*.md"],
                        "full_suite": "batched" if batched else "on_merge",
                        "batched": {"escalate_on_merge": escalate_on_merge},
                    }
                }
            }
        }
        write_json(root / "dev" / "loome-project.json", conf)
        for tf in (
            "dev/tests/test_testing.py",
            "dev/tests/test_merge_check.py",
            "dev/tests/test_batched_full_suite.py",
            "dev/tests/test_skills.py",
            "dev/tests/test_doc_budget.py",
            "dev/tests/test_always_on_rules.py",
        ):
            (root / tf).write_text("import unittest\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
        subprocess.run(
            ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@e.invalid", "commit", "-q", "-m", "init"],
            check=True,
        )
        subprocess.run(["git", "-C", str(root), "checkout", "-q", "-b", "feat/x"], check=True)

    def test_non_escalating_full_trigger_and_heuristic_and_escalate_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            self._init_mini_repo(root, batched=True, escalate_on_merge=False)

            # Edit dev/loome-project.json (a full_trigger) -> stays in mode="changed"
            proj_path = root / "dev" / "loome-project.json"
            conf = json.loads(proj_path.read_text(encoding="utf-8"))
            conf["delivery"]["tests"]["loome"]["map"].append(
                {"from": r"core/delivery-workflow/foo\.py", "to": "dev/tests/test_batched_full_suite.py"}
            )
            write_json(proj_path, conf)

            sel = run_tests.select_changed(root, root / "dev" / "tests", "main")
            self.assertEqual(sel["mode"], "changed")
            self.assertIsNone(sel["escalation"])
            self.assertIn("dev/tests/test_testing.py", sel["files"])
            self.assertIn("dev/tests/test_merge_check.py", sel["files"])
            self.assertIn("dev/tests/test_batched_full_suite.py", sel["files"])

            # --escalate forces full suite
            sel_esc = run_tests.select_changed(root, root / "dev" / "tests", "main", escalate=True)
            self.assertEqual(sel_esc["mode"], "full")
            self.assertIn("full_trigger matched", sel_esc["escalation"])

            # Unmapped .py file with matching test_<stem>.py uses heuristic and stays in changed mode
            subprocess.run(["git", "-C", str(root), "checkout", "--", "dev/loome-project.json"], check=True)
            (root / "core" / "delivery-workflow" / "alpha_mod.py").write_text("x = 1\n", encoding="utf-8")
            (root / "dev" / "tests" / "test_alpha_mod.py").write_text("import unittest\n", encoding="utf-8")
            sel_heur = run_tests.select_changed(root, root / "dev" / "tests", "main")
            self.assertEqual(sel_heur["mode"], "changed")
            self.assertIn("dev/tests/test_alpha_mod.py", sel_heur["files"])
            self.assertEqual(sel_heur["deferred_unmapped"], [])

            # Unmapped .py file with NO matching test records deferred_unmapped and stays in changed mode
            (root / "core" / "delivery-workflow" / "totally_new.py").write_text("y = 2\n", encoding="utf-8")
            sel_def = run_tests.select_changed(root, root / "dev" / "tests", "main")
            self.assertEqual(sel_def["mode"], "changed")
            self.assertEqual(sel_def["deferred_unmapped"], ["core/delivery-workflow/totally_new.py"])

    def test_default_jobs_scales_with_cpus_and_honors_env(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with mock.patch("os.cpu_count", return_value=16):
                self.assertEqual(run_tests.default_jobs(), 8)
            with mock.patch("os.cpu_count", return_value=12):
                self.assertEqual(run_tests.default_jobs(), 6)
            with mock.patch("os.cpu_count", return_value=4):
                self.assertEqual(run_tests.default_jobs(), 4)
            with mock.patch("os.cpu_count", return_value=2):
                self.assertEqual(run_tests.default_jobs(), 2)
            with mock.patch("os.cpu_count", return_value=1):
                self.assertEqual(run_tests.default_jobs(), 1)
        with mock.patch.dict(os.environ, {"LOOME_TEST_JOBS": "3"}, clear=True):
            with mock.patch("os.cpu_count", return_value=16):
                self.assertEqual(run_tests.default_jobs(), 3)

    def test_short_stem_does_not_trigger_partial_heuristic_match(self):
        test_set = {
            "dev/tests/test_alpha_mod.py",
            "dev/tests/test_batched_full_suite.py",
            "dev/tests/test_io_helper.py",
        }
        self.assertEqual(run_tests._heuristic_test_matches("core/a.py", test_set), [])
        self.assertEqual(run_tests._heuristic_test_matches("core/io.py", test_set), [])
        self.assertEqual(
            run_tests._heuristic_test_matches("core/a.py", test_set | {"dev/tests/test_a.py"}),
            ["dev/tests/test_a.py"],
        )


class BatchedFullSuiteIntegrationTests(unittest.TestCase):
    """[WI-7c878b9a.AC1][WI-7c878b9a.AC4] Sociable integration with self_apply and autopilot."""

    def _init_loome_repo(self, root: Path, bare_origin: Path) -> None:
        for rel, text in (
            ("install/loome.py", "# stub\n"),
            ("core/router.md", "# router\n"),
            ("core/skills/reviewing-changes/SKILL.md", "MAIN RULES\n"),
            (
                "dev/check.sh",
                "#!/bin/sh\necho 'dev/check.sh: PASS (changed suite, 1 tests, 0 skipped)'\n",
            ),
            ("dev/tests/test_sample.py", "import unittest\n"),
        ):
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(text, encoding="utf-8")
        write_json(
            root / "dev" / "loome-project.json",
            {
                "delivery": {
                    "project": "loome",
                    "tests": {
                        "loome": {
                            "files": ["dev/tests/test_*.py"],
                            "commands": {
                                "files": "python3 -B dev/run_tests.py --files {files}",
                                "full": "sh dev/check.sh --full",
                            },
                            "full_suite": "batched",
                            "schedule": "daily",
                            "batched": {
                                "small_suite_threshold_s": 60,
                                "quiet_window_s": 60,
                                "max_wait_s": 1800,
                                "schedule": "daily",
                                "adaptive": True,
                                "escalate_on_merge": False,
                            },
                        }
                    },
                }
            },
        )
        subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
        subprocess.run(["git", "-C", str(root), "add", "."], check=True)
        subprocess.run(
            ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@e.invalid", "commit", "-q", "-m", "init"],
            check=True,
        )
        subprocess.run(["git", "init", "-q", "--bare", str(bare_origin)], check=True)
        subprocess.run(["git", "-C", str(root), "remote", "add", "origin", str(bare_origin)], check=True)
        subprocess.run(["git", "-C", str(root), "push", "-q", "origin", "main"], check=True)

    def test_self_apply_records_change_and_autopilot_runs_batched_full_suite(self):
        import autopilot
        import self_apply
        import work_items as work_items_mod

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sr = base / "state"
            sr.mkdir()
            home = base / "home"
            (home / ".loome" / "install").mkdir(parents=True)
            (home / ".loome" / "install" / "loome.py").write_text("# stub\n", encoding="utf-8")
            repo = base / "loome"
            origin = base / "origin.git"
            self._init_loome_repo(repo, origin)

            # Create a feature branch and merge it via self_apply.apply with state_root
            subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "feat/wi-1"], check=True)
            (repo / "feature.txt").write_text("ok\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "feature.txt"], check=True)
            subprocess.run(
                ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@e.invalid", "commit", "-q", "-m", "feat"],
                check=True,
            )
            subprocess.run(["git", "-C", str(repo), "checkout", "-q", "main"], check=True)

            def fake_run(argv, timeout):
                if argv[0] == sys.executable:
                    return subprocess.CompletedProcess(argv, 0, "", "")
                return self_apply._run(argv, timeout)

            with mock.patch.object(self_apply, "review_gate", return_value={"ok": True, "review": "clean"}):
                res = self_apply.apply(
                    repo,
                    "feat/wi-1",
                    run=fake_run,
                    home=home,
                    state_root=sr,
                    repo_name="loome",
                    work_item_ref="WI-11111111",
                )
            self.assertTrue(res["ok"], res)
            merged_sha = res["sha"]

            state_after_merge = full_suite_batch.load_state(sr, "loome")
            self.assertIn(merged_sha, state_after_merge["pending_commits"])
            self.assertIn("WI-11111111", state_after_merge["pending_items"])
            self.assertIsNotNone(state_after_merge["last_change_at"])

            # Run autopilot._batched_full_suite_phase after quiet_window_s elapsed
            db_path = base / "store.db"
            db = data_mod.Data(str(db_path), no_sync=True)
            db.ensure()

            t_change = dt.datetime.fromisoformat(state_after_merge["last_change_at"].replace("Z", "+00:00"))
            t_drain = t_change + dt.timedelta(seconds=90)

            ap_cfg = {"batched_full_suite": {"enabled": True, "interval_s": 0}}
            store = autopilot.RunStore(autopilot.default_db_path(sr))

            # 1) Failing run opens a single deduped regression work item
            out1: dict = {"warnings": [], "errors": []}
            calls: list[dict] = []

            def failing_runner(**kwargs):
                calls.append(kwargs)
                return {"outcome": "failed", "duration_s": 42.5, "tail": "AssertionError: boom"}

            autopilot._batched_full_suite_phase(
                sr, ap_cfg, store, t_drain, out1,
                admit=True,
                resolve_repo=lambda name: repo if name == "loome" else None,
                project_root=repo,
                ready_reconcile_db=db,
                runner=failing_runner,
            )
            self.assertEqual(len(calls), 1)
            self.assertEqual(len(out1["batched_full_suite"]["failed"]), 1)
            wi_id_1 = out1["batched_full_suite"]["failed"][0]["work_item"]

            q = work_items_mod.WorkItems(db, "loome", None)
            all_items = q.all()
            self.assertEqual(len(all_items), 1)
            self.assertEqual(all_items[0]["_id"], wi_id_1)
            self.assertEqual(all_items[0]["priority"], "P1")
            self.assertIn(merged_sha[:8], all_items[0]["summary"])
            self.assertIn("WI-11111111", all_items[0]["summary"])
            self.assertIn("AssertionError: boom", all_items[0]["summary"])

            # State recorded duration sample & effective_duration_s
            st_fail = full_suite_batch.load_state(sr, "loome")
            self.assertEqual(st_fail["last_full_outcome"], "failed")
            self.assertEqual(st_fail["effective_duration_s"], 42.5)

            # 2) Repeated tick at same head_sha dedups work_item (still 1 item)
            out2: dict = {"warnings": [], "errors": []}
            autopilot._batched_full_suite_phase(
                sr, ap_cfg, store, t_drain + dt.timedelta(seconds=5), out2,
                admit=True,
                resolve_repo=lambda name: repo if name == "loome" else None,
                project_root=repo,
                ready_reconcile_db=db,
                runner=failing_runner,
            )
            self.assertEqual(len(q.all()), 1)

            # 3) Passing run (after daily failure cooldown) clears pending state and subsequent tick skips as up_to_date
            out3: dict = {"warnings": [], "errors": []}
            autopilot._batched_full_suite_phase(
                sr, ap_cfg, store, t_drain + dt.timedelta(hours=25), out3,
                admit=True,
                resolve_repo=lambda name: repo if name == "loome" else None,
                project_root=repo,
                ready_reconcile_db=db,
                runner=lambda **kwargs: {"outcome": "passed", "duration_s": 50.0, "tail": "OK"},
            )
            self.assertEqual(len(out3["batched_full_suite"]["ran"]), 1)
            st_pass = full_suite_batch.load_state(sr, "loome")
            self.assertEqual(st_pass["last_full_sha"], merged_sha)
            self.assertEqual(st_pass["pending_commits"], [])
            self.assertEqual(st_pass["pending_items"], [])

            out4: dict = {"warnings": [], "errors": []}
            autopilot._batched_full_suite_phase(
                sr, ap_cfg, store, t_drain + dt.timedelta(hours=25, seconds=10), out4,
                admit=True,
                resolve_repo=lambda name: repo if name == "loome" else None,
                project_root=repo,
                ready_reconcile_db=db,
                runner=failing_runner,
            )
            self.assertEqual(out4["batched_full_suite"]["skipped"][0]["reason"], "up_to_date")

    def test_non_loome_cold_start_auto_records_and_launches_async_worker(self):
        import autopilot

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            sr = base / "state"
            sr.mkdir()
            proj = base / "app"
            (proj / ".loome" / "config").mkdir(parents=True)
            (proj / "tests").mkdir(parents=True)
            (proj / "tests" / "test_ok.py").write_text("import unittest\n", encoding="utf-8")
            write_json(
                proj / ".loome" / "config" / "project.json",
                {
                    "delivery": {
                        "project": "app",
                        "tests": {
                            "app": {
                                "files": ["tests/test_*.py"],
                                "commands": {
                                    "files": "python3 -m unittest",
                                    "full": "python3 -c \"print('Ran 2 tests\\n\\nOK')\"",
                                },
                                "count": r"Ran (?P<total>\d+) tests?",
                                "full_suite": "batched",
                                "batched": {"quiet_window_s": 60, "max_wait_s": 300, "schedule": "daily"},
                            }
                        },
                    }
                },
            )
            subprocess.run(["git", "init", "-q", "-b", "main", str(proj)], check=True)
            subprocess.run(["git", "-C", str(proj), "add", "."], check=True)
            subprocess.run(
                ["git", "-C", str(proj), "-c", "user.name=t", "-c", "user.email=t@e.invalid", "commit", "-q", "-m", "init"],
                check=True,
            )
            head_sha = subprocess.run(
                ["git", "-C", str(proj), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
            ).stdout.strip()

            ap_cfg = {"batched_full_suite": {"enabled": True, "interval_s": 0}, "maintenance_qos": False}
            store = autopilot.RunStore(autopilot.default_db_path(sr))
            t0 = dt.datetime(2026, 12, 25, 10, 0, 0, tzinfo=dt.timezone.utc)

            # Cold start: first tick auto-records head_sha and waits for quiet_window_s
            out1: dict = {"warnings": [], "errors": []}
            autopilot._batched_full_suite_phase(
                sr, ap_cfg, store, t0, out1,
                admit=True,
                resolve_repo=lambda name: proj if name == "app" else None,
                project_root=proj,
            )
            self.assertEqual(out1["batched_full_suite"]["skipped"][0]["reason"], "waiting")
            st1 = full_suite_batch.load_state(sr, "app")
            self.assertEqual(st1["pending_commits"], [head_sha])

            # After quiet_window_s: launches detached async worker without blocking tick
            out2: dict = {"warnings": [], "errors": []}
            autopilot._batched_full_suite_phase(
                sr, ap_cfg, store, t0 + dt.timedelta(seconds=90), out2,
                admit=True,
                resolve_repo=lambda name: proj if name == "app" else None,
                project_root=proj,
            )
            self.assertEqual(out2["batched_full_suite"]["repos"]["app"]["action"], "launched")
            worker_state_path = sr / "autopilot" / "batched-full-suite" / "app.json"
            self.assertTrue(worker_state_path.is_file())
            worker_pid = json.loads(worker_state_path.read_text(encoding="utf-8"))["pid"]

            # Wait for detached worker to finish and reap on next tick
            import time
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                if not autopilot.liveness.pid_exists(worker_pid):
                    break
                time.sleep(0.05)
            out3: dict = {"warnings": [], "errors": []}
            autopilot._batched_full_suite_phase(
                sr, ap_cfg, store, t0 + dt.timedelta(seconds=95), out3,
                admit=True,
                resolve_repo=lambda name: proj if name == "app" else None,
                project_root=proj,
            )
            self.assertEqual(len(out3["batched_full_suite"]["ran"]), 1)
            self.assertEqual(out3["batched_full_suite"]["ran"][0]["head"], head_sha)
            st_final = full_suite_batch.load_state(sr, "app")
            self.assertEqual(st_final["last_full_sha"], head_sha)

    def test_batched_full_suite_deferred_when_throttled(self) -> None:
        """[WI-e7412f3f][WI-02f44072][D-e9f65958][D-b316daef] Defer batched full suite on heavy throttle, NOT on light step-down."""
        import autopilot

        with tempfile.TemporaryDirectory() as td:
            sr = Path(td) / "state"
            sr.mkdir()
            store = autopilot.RunStore(autopilot.default_db_path(sr))
            t0 = dt.datetime(2026, 12, 29, 10, 0, 0, tzinfo=dt.timezone.utc)
            out: dict = {
                "admission": {"admit": True, "level": "throttled", "throttle_severity": "heavy", "max_background_slots": 1},
                "warnings": [], "errors": [],
            }
            runner = mock.MagicMock()
            autopilot._batched_full_suite_phase(
                sr, {"batched_full_suite": {"enabled": True, "interval_s": 0}}, store, t0, out,
                admit=True,
                resolve_repo=lambda _n: None,
                project_root=Path(td),
                runner=runner,
            )
            self.assertTrue(out["batched_full_suite"]["deferred"])
            self.assertEqual(out["batched_full_suite"]["reason"], "deferred_throttled")
            runner.assert_not_called()

            # Light step-down must NOT defer batched full suite.
            out_light: dict = {
                "admission": {"admit": True, "level": "throttled", "throttle_severity": "light", "max_background_slots": 2},
                "warnings": [], "errors": [],
            }
            autopilot._batched_full_suite_phase(
                sr, {"batched_full_suite": {"enabled": True, "interval_s": 0}}, store, t0, out_light,
                admit=True,
                resolve_repo=lambda _n: None,
                project_root=Path(td),
                runner=runner,
            )
            self.assertFalse(out_light["batched_full_suite"].get("deferred"))

    def test_batched_full_suite_deferred_when_budget_insufficient(self) -> None:
        """[WI-e7412f3f] [D-e9f65958] Defer batched full suite when weight budget is insufficient, allow when idle."""
        import autopilot

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sr = root / "state"
            proj = root / "app"
            (proj / ".loome" / "config").mkdir(parents=True)
            (proj / "tests").mkdir(parents=True)
            (proj / "tests" / "test_ok.py").write_text("import unittest\n", encoding="utf-8")
            write_json(
                proj / ".loome" / "config" / "project.json",
                {
                    "delivery": {
                        "project": "app",
                        "tests": {
                            "app": {
                                "files": ["tests/test_*.py"],
                                "commands": {"files": "python3 -m unittest", "full": "true"},
                                "full_suite": "batched",
                                "batched": {"quiet_window_s": 60, "max_wait_s": 300, "schedule": "daily"},
                            }
                        },
                    }
                },
            )
            subprocess.run(["git", "init", "-q", "-b", "main", str(proj)], check=True)
            subprocess.run(["git", "-C", str(proj), "add", "."], check=True)
            subprocess.run(
                ["git", "-C", str(proj), "-c", "user.name=t", "-c", "user.email=t@e.invalid", "commit", "-q", "-m", "init"],
                check=True,
            )
            head_sha = subprocess.run(
                ["git", "-C", str(proj), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
            ).stdout.strip()
            t0 = dt.datetime(2026, 12, 29, 10, 0, 0, tzinfo=dt.timezone.utc)
            full_suite_batch.record_change(sr, "app", head_sha, now=t0)
            store = autopilot.RunStore(autopilot.default_db_path(sr))
            out: dict = {
                "admission": {"admit": True, "level": "ok"},
                "budget": {"total": 4, "used": 3, "available": 1, "bg": 1, "self_apply": 2, "full_suite": 0, "busy": False},
                "warnings": [],
                "errors": [],
            }
            runner = mock.MagicMock()
            autopilot._batched_full_suite_phase(
                sr, {"batched_full_suite": {"enabled": True, "interval_s": 0}}, store,
                t0 + dt.timedelta(seconds=120), out,
                admit=True,
                resolve_repo=lambda name: proj if name == "app" else None,
                project_root=proj,
                runner=runner,
            )
            self.assertEqual(out["batched_full_suite"]["repos"]["app"]["reason"], "deferred_budget")
            runner.assert_not_called()

            # Completely idle default slots.background=1 (total=1, used=0, full_suite=0) must NOT starve.
            out_idle: dict = {
                "admission": {"admit": True, "level": "ok"},
                "budget": {"total": 1, "used": 0, "available": 1, "bg": 0, "self_apply": 0, "full_suite": 0, "busy": False},
                "warnings": [],
                "errors": [],
            }
            runner_idle = mock.MagicMock(return_value={"outcome": "passed", "duration_s": 1.0, "tail": ""})
            autopilot._batched_full_suite_phase(
                sr, {"batched_full_suite": {"enabled": True, "interval_s": 0}}, store,
                t0 + dt.timedelta(seconds=120), out_idle,
                admit=True,
                resolve_repo=lambda name: proj if name == "app" else None,
                project_root=proj,
                runner=runner_idle,
            )
            self.assertEqual(out_idle["batched_full_suite"]["repos"]["app"]["outcome"], "passed")
            runner_idle.assert_called_once()

    def test_batched_full_suite_launch_uses_maintenance_qos(self) -> None:
        """[WI-e7412f3f] [D-e9f65958] Delegate batched full-suite QoS wrapping to _wrap_background_cmd."""
        import autopilot

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sr = root / "state"
            sr.mkdir()
            repo = root / "app"
            repo.mkdir()
            t0 = dt.datetime(2026, 12, 29, 10, 0, 0, tzinfo=dt.timezone.utc)
            captured_cmds: list[list[str]] = []

            class _FakeProc:
                pid = 999999

                def wait(self, timeout=None):
                    return 0

            def _fake_popen(cmd, **_kwargs):
                captured_cmds.append(list(cmd))
                return _FakeProc()

            def _fake_wrap(argv, *, pinned=False):
                return ["WRAPPED", *argv] if pinned else list(argv)

            with mock.patch.object(autopilot, "_wrap_background_cmd", side_effect=_fake_wrap), \
                 mock.patch.object(autopilot.subprocess, "Popen", side_effect=_fake_popen), \
                 mock.patch.object(autopilot.liveness, "process_started_at", return_value="123"):
                autopilot._launch_batched_full_suite_async(
                    sr, "app", repo, "abc123", "true", 60,
                    count_pattern=None, decision={"reason": "drain"}, state={}, now=t0,
                    cfg={"maintenance_qos": True},
                )
                autopilot._launch_batched_full_suite_async(
                    sr, "app", repo, "abc123", "true", 60,
                    count_pattern=None, decision={"reason": "drain"}, state={}, now=t0,
                    cfg={"maintenance_qos": False},
                )
            self.assertEqual(captured_cmds[0][0], "WRAPPED")
            self.assertNotEqual(captured_cmds[1][0], "WRAPPED")


if __name__ == "__main__":
    unittest.main()
