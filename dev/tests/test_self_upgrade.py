"""Tests for the self-upgrading harness foundation (IT-49cd6c20 AC2).

Uses fake HOME, isolated LOOME_STATE_ROOT, and temporary git repositories.
"""

from __future__ import annotations

import contextlib
import copy
import datetime as dt
import io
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
sys.path.insert(0, str(Path(__file__).resolve().parent))

import apply_review  # noqa: E402
import autopilot  # noqa: E402
import delivery  # noqa: E402
import evolve  # noqa: E402
import quota_runs  # noqa: E402
import self_apply  # noqa: E402
import signals as signals_mod  # noqa: E402
from core.handoff import hitl as hitl_mod  # noqa: E402
from core.workflow import autopilot_config  # noqa: E402
from core.workflow.run_store import RunStore, default_db_path  # noqa: E402
from review_stub import CONFIG, ReviewStub  # noqa: E402

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.test",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.test",
}


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class SelfApplySafetyAndRollbackTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.state_root = self.tmp / "state"
        env = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "TMPDIR": str(self.tmp),
                "LOOME_STATE_ROOT": str(self.state_root),
                **GIT_ENV,
            },
        )
        env.start()
        self.addCleanup(env.stop)
        self.stub = ReviewStub(self.tmp)
        self.cfg = copy.deepcopy(CONFIG)
        for p in (
            mock.patch.object(apply_review, "ADAPTERS", self.stub.adapters),
            mock.patch.object(quota_runs, "load_config", lambda *a, **k: self.cfg),
            mock.patch.object(tempfile, "tempdir", None),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.fail_step: str | None = None
        self.calls: list[list[str]] = []
        self.repo = self._make_loome()

    def _make_loome(self) -> Path:
        repo = self.tmp / "loome"
        files = {
            "install/loome.py": "# stub\n",
            "core/router.md": "# router\n",
            "core/skills/reviewing-changes/SKILL.md": "MAIN RULES\n",
            "a.txt": "x\n",
            "dev/check.sh": "#!/bin/sh\necho 'dev/check.sh: PASS (changed suite, 1 tests, 0 skipped)'\n",
        }
        for rel, text in files.items():
            (repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (repo / rel).write_text(text, encoding="utf-8")
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        git(repo, "add", ".")
        git(repo, "commit", "-q", "-m", "init")
        origin = self.tmp / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        git(repo, "remote", "add", "origin", str(origin))
        git(repo, "push", "-q", "origin", "main")
        return repo

    def _branch(self, name: str, files: tuple[tuple[str, str], ...]) -> None:
        git(self.repo, "checkout", "-q", "-b", name)
        for rel, text in files:
            (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / rel).write_text(text, encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", f"work on {name}")
        git(self.repo, "checkout", "-q", "main")

    def _run_cmd(self, argv: list[str], timeout: int) -> subprocess.CompletedProcess:
        self.calls.append(argv)
        if argv[0] == sys.executable:
            step = "install" if argv[-1] == "--user" else argv[-1]
            return subprocess.CompletedProcess(argv, 3 if step == self.fail_step else 0, "", "")
        if "push" in argv and self.fail_step == "push":
            return subprocess.CompletedProcess(argv, 1, "", "rejected")
        return self_apply._run(argv, timeout)

    def test_self_proposed_refuses_safety_and_grader_paths(self):
        before = git(self.repo, "rev-parse", "main")
        blocked_samples = (
            "core/hooks/rm_guard.py",
            "dev/bench/graders/safety.py",
            "dev/bench/run/run_matrix.py",
            "core/bench/loome_bench.py",
            "core/delivery-workflow/evolve.py",
        )
        for idx, rel in enumerate(blocked_samples):
            branch = f"evolve/safety-{idx}"
            self._branch(branch, ((rel, "# tampered\n"),))
            out = self_apply.apply(self.repo, branch, origin="self-proposed", run=self._run_cmd, home=self.home)
            self.assertFalse(out["ok"], out)
            self.assertEqual(out["code"], "safety_path_requires_human")
            self.assertIn(rel, out["safety_paths"])
            self.assertEqual(git(self.repo, "rev-parse", "main"), before)
        self.assertEqual(self.stub.launches(), [])

    def test_self_proposed_non_safety_creates_rollback_ref_and_supports_rollback(self):
        before = git(self.repo, "rev-parse", "main")
        self._branch("evolve/fix-1", (("b.txt", "improved\n"),))
        out = self_apply.apply(self.repo, "evolve/fix-1", origin="self-proposed", run=self._run_cmd, home=self.home)
        self.assertTrue(out["ok"], out)
        ref = out["rollback_ref"]
        self.assertTrue(ref.startswith("refs/loome/rollback/"))
        self.assertEqual(git(self.repo, "rev-parse", ref), before)

        # Since origin/main was already pushed, rollback creates a clean revert commit.
        rb = self_apply.rollback(self.repo, ref, run=self._run_cmd, home=self.home)
        self.assertTrue(rb["ok"], rb)
        self.assertEqual(rb["action"], "revert")
        self.assertFalse((self.repo / "b.txt").exists())

    def test_unpushed_main_rollback_resets_main_directly(self):
        before = git(self.repo, "rev-parse", "main")
        self._branch("evolve/fix-unpushed", (("u.txt", "1\n"),))
        self.fail_step = "push"
        out = self_apply.apply(self.repo, "evolve/fix-unpushed", origin="self-proposed", run=self._run_cmd, home=self.home)
        self.assertEqual(out["code"], "push_failed")
        ref = out["rollback_ref"]
        self.assertEqual(git(self.repo, "rev-parse", ref), before)

        self.fail_step = None
        rb = self_apply.rollback(self.repo, ref, run=self._run_cmd, home=self.home)
        self.assertTrue(rb["ok"], rb)
        self.assertEqual(rb["action"], "reset")
        self.assertEqual(git(self.repo, "rev-parse", "main"), before)

    def test_rollback_rejects_ref_injection_and_reverts_partial_push(self):
        for bad_ref in ("main~1", "../../heads/main", "-bad", "refs/heads/main", "a..b"):
            out = self_apply.rollback(self.repo, bad_ref, run=self._run_cmd, home=self.home)
            self.assertFalse(out["ok"], bad_ref)
            self.assertEqual(out["code"], "usage", out)

        # Partial-push scenario: A (rollback target) -> B (pushed to origin/main) -> C (unpushed local main)
        sha_a = git(self.repo, "rev-parse", "main")
        git(self.repo, "update-ref", "refs/loome/rollback/20261221T000000Z-test", sha_a)
        (self.repo / "b.txt").write_text("b\n", encoding="utf-8")
        git(self.repo, "add", "b.txt")
        git(self.repo, "commit", "-q", "-m", "commit B")
        git(self.repo, "push", "-q", "origin", "main")
        sha_b = git(self.repo, "rev-parse", "main")
        (self.repo / "c.txt").write_text("c\n", encoding="utf-8")
        git(self.repo, "add", "c.txt")
        git(self.repo, "commit", "-q", "-m", "commit C")

        rb = self_apply.rollback(self.repo, "20261221T000000Z-test", run=self._run_cmd, home=self.home)
        self.assertTrue(rb["ok"], rb)
        self.assertEqual(rb["action"], "revert")
        # Pushed commit B remains in history; neither B nor C files remain in working tree.
        self.assertEqual(subprocess.run(["git", "-C", str(self.repo), "merge-base", "--is-ancestor", sha_b, "main"]).returncode, 0)
        self.assertFalse((self.repo / "b.txt").exists())
        self.assertFalse((self.repo / "c.txt").exists())


class EvolveEngineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.sr = self.tmp / "state"
        self.sr.mkdir()
        env = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "LOOME_STATE_ROOT": str(self.sr),
                "TMPDIR": str(self.tmp),
            },
        )
        env.start()
        self.addCleanup(env.stop)

    def test_pareto_improvement_gate(self):
        self.assertFalse(evolve.is_pareto_improvement({"check_pass": False, "bench_screen_delta": 0.5}))
        self.assertFalse(evolve.is_pareto_improvement({"check_pass": True, "review_clean": False, "bench_screen_delta": 0.5}))
        self.assertFalse(evolve.is_pareto_improvement({"check_pass": True, "bench_screen_delta": 0.0}))
        self.assertFalse(
            evolve.is_pareto_improvement({"check_pass": True, "bench_screen_delta": 0.2, "interruptions_delta": 0.5})
        )
        self.assertTrue(
            evolve.is_pareto_improvement(
                {
                    "check_pass": True,
                    "review_clean": True,
                    "bench_screen_delta": 0.1,
                    "bench_heldout_delta": 0.0,
                    "interruptions_delta": -0.2,
                    "context_budget_delta": -50,
                }
            )
        )

    def test_collect_builds_redacted_readonly_bundle(self):
        db_path = default_db_path(self.sr)
        store = RunStore(db_path)
        for idx in range(2):
            run_id = f"run-{idx}"
            store.create_run(run_id, kind="scheduled", status="failed", task_type="code")
            store.set_fields(
                run_id,
                error_code="model_not_found",
                error_detail=f"failed with token sk-ant-secret12345678901234567890 in {self.home}/secret",
            )
        ap_dir = self.sr / "autopilot"
        ap_dir.mkdir(parents=True, exist_ok=True)
        (ap_dir / "denial-summary.json").write_text(
            json.dumps(
                [
                    {"key": "1", "day": "2026-12-17", "run": "r1", "tool": "run_command", "command_prefix": "git status", "kind": "prompt"},
                    {"key": "2", "day": "2026-12-17", "run": "r2", "tool": "run_command", "command_prefix": "git status", "kind": "prompt"},
                ]
            ),
            encoding="utf-8",
        )
        res = evolve.collect(self.sr)
        bundle = Path(res["bundle_dir"])
        self.assertTrue((bundle / "runs_summary.json").is_file())
        self.assertTrue((bundle / "candidates.json").is_file())
        for name in res["files"]:
            p = bundle / name
            mode = stat.S_IMODE(p.stat().st_mode)
            self.assertEqual(mode, 0o400)
            text = p.read_text(encoding="utf-8")
            self.assertIsNone(signals_mod.find_sensitive_data(text), f"{name} leaked sensitive data")
        lenses = {c["lens"] for c in res["candidates"]}
        self.assertIn("failure_miner", lenses)
        self.assertIn("friction_miner", lenses)

    def test_collect_sanitizes_multikb_results_tsv_without_truncation(self):
        ev_dir = evolve.evolve_dir(self.sr)
        ev_dir.mkdir(parents=True, exist_ok=True)
        header = "\t".join(evolve.RESULTS_COLUMNS)
        rows = [header]
        for idx in range(25):
            rows.append(f"EV-{idx:08d}\t2026-12-18T12:00:00Z\tfailure_miner\ttier2_review\tpending\tev-{idx}\t1\t1\t0.1\t0.0\t0.0\t0\t1\t\t\t\tTitle {idx} sk-ant-secret12345678901234567890")
        (ev_dir / evolve.RESULTS_FILE).write_text("\n".join(rows) + "\n", encoding="utf-8")
        res = evolve.collect(self.sr)
        tsv_text = (Path(res["bundle_dir"]) / "results_history.tsv").read_text(encoding="utf-8")
        self.assertGreater(len(tsv_text), 1000)
        self.assertEqual(len(tsv_text.strip().splitlines()), 26)
        self.assertIsNone(signals_mod.find_sensitive_data(tsv_text))

    def test_record_brief_cap_approve_reject_suppression_and_status(self):
        now = dt.datetime(2026, 12, 18, 12, 0, tzinfo=dt.timezone.utc)
        created_ids = []
        for idx in range(7):
            prop = evolve.record_proposal(
                self.sr,
                title=f"Proposal {idx}",
                lens="failure_miner",
                risk_tier="tier2_review",
                evidence_summary=f"evidence {idx}",
                changed_files=[f"core/delivery-workflow/file_{idx}.py"],
                scorecard={"check_pass": True, "bench_screen_delta": 0.1, "review_clean": True},
                impact=float(idx + 1),
                now=now,
            )
            created_ids.append(prop["id"])
            self.assertIsNotNone(prop["hitl_id"])

        # Safety path auto-escalates to tier3_safety and opens a hard-gate HITL item.
        safety_prop = evolve.record_proposal(
            self.sr,
            title="Touch hook",
            lens="failure_miner",
            risk_tier="tier1_auto",
            changed_files=["core/hooks/rm_guard.py"],
            scorecard={"check_pass": True, "bench_screen_delta": 0.2, "review_clean": True},
            now=now,
        )
        self.assertEqual(safety_prop["risk_tier"], "tier3_safety")
        self.assertTrue(hitl_mod.get(self.sr, safety_prop["hitl_id"])["hard_gate"])

        brief = evolve.build_brief(self.sr, now=now)
        self.assertEqual(brief["cap"], 5)
        self.assertEqual(len(brief["items"]), 5)
        self.assertTrue(all("created_at" in item and item["created_at"] for item in brief["items"]))

        with self.assertRaises(evolve.EvolveError) as ctx:
            evolve.record_proposal(
                self.sr,
                title="Illegal auto_applied safety",
                lens="failure_miner",
                risk_tier="tier1_auto",
                changed_files=["core/hooks/rm_guard.py"],
                status="auto_applied",
                now=now,
            )
        self.assertEqual(ctx.exception.code, "safety_path_requires_human")

        # Reject one proposal with 30-day suppression: closes HITL item and filters from brief.
        rejected = evolve.reject(self.sr, created_ids[-1], by="owner", suppress_days=30, reason="not needed", now=now)
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(hitl_mod.get(self.sr, rejected["hitl_id"])["status"], "closed")

        # Approve another proposal.
        approved = evolve.approve(self.sr, created_ids[0], by="owner", now=now)
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(hitl_mod.get(self.sr, approved["hitl_id"])["status"], "closed")

        st = evolve.status(self.sr, now=now)
        self.assertEqual(st["open_by_tier"]["tier3_safety"], 1)
        self.assertEqual(st["open_by_tier"]["tier2_review"], 5)
        self.assertEqual(st["open_total"], 6)
        self.assertEqual(st["suppressed_count"], 1)
        self.assertEqual(st["acceptance_rate"], 0.5)

        # CLI smoke check: delivery.py evolve status & brief
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = delivery.main(["evolve", "status"])
        self.assertEqual(rc, 0)
        cli_out = json.loads(buf.getvalue())
        self.assertTrue(cli_out["ok"])
        self.assertEqual(cli_out["data"]["suppressed_count"], 1)

        # CLI record --payload rejects unknown keys cleanly with exit 2 usage envelope.
        buf_err = io.StringIO()
        with contextlib.redirect_stdout(buf_err):
            rc_err = delivery.main(["evolve", "record", "--payload", json.dumps({"title": "x", "state_root": "/tmp"})])
        self.assertEqual(rc_err, 2)
        err_out = json.loads(buf_err.getvalue())
        self.assertFalse(err_out["ok"])
        self.assertEqual(err_out["error"]["code"], "usage")

    def test_failure_miner_filters_non_fault_codes(self):
        """[WI-7036057e] failure_miner excludes normal outcomes and user stops from fault candidates."""
        db_path = default_db_path(self.sr)
        store = RunStore(db_path)
        entries = [
            *(("manual", "needs_decision") for _ in range(5)),
            *(("manual", "nothing_to_do") for _ in range(5)),
            *(("manual", "blocked") for _ in range(2)),
            *(("manual", "stopped") for _ in range(2)),
            ("manual", "abandoned"),
            ("stopped", None),
            ("manual", None),
            *(("failed", "model_not_found") for _ in range(2)),
            ("failed", "timeout"),
            ("failed", "blocked"),
        ]
        for idx, (st, code) in enumerate(entries):
            run_id = f"run-filter-{idx}"
            store.create_run(run_id, kind="background", status=st, task_type="code")
            if code is not None:
                store.set_fields(run_id, error_code=code)

        res = evolve.collect(self.sr, limit=20)
        bundle = Path(res["bundle_dir"])
        runs_summary = json.loads((bundle / "runs_summary.json").read_text(encoding="utf-8"))
        summary_codes = [(r["status"], r["error_code"]) for r in runs_summary]
        self.assertNotIn(("manual", "needs_decision"), summary_codes)
        self.assertNotIn(("manual", "nothing_to_do"), summary_codes)
        self.assertNotIn(("manual", "blocked"), summary_codes)
        self.assertNotIn(("manual", "stopped"), summary_codes)
        self.assertNotIn(("manual", "abandoned"), summary_codes)
        self.assertNotIn(("stopped", None), summary_codes)
        self.assertIn(("manual", None), summary_codes)
        self.assertIn(("failed", "blocked"), summary_codes)

        failure_cands = [c for c in res["candidates"] if c["lens"] == "failure_miner"]
        titles = [c["title"] for c in failure_cands]
        self.assertTrue(titles)
        self.assertIn("model_not_found", titles[0])
        self.assertTrue(all("needs_decision" not in t and "nothing_to_do" not in t for t in titles))
        self.assertTrue(any("blocked" in t for t in titles))
        self.assertTrue(any("manual" in t for t in titles))
        self.assertTrue(any("timeout" in t for t in titles))

        direct = evolve._extract_candidates(
            [
                {"status": "manual", "error_code": "needs_decision"},
                {"status": "manual", "error_code": "nothing_to_do"},
                {"status": "done", "error_code": None},
                {"status": "failed", "error_code": "timeout"},
            ],
            [],
            {},
            {},
        )
        self.assertEqual([c["title"] for c in direct], ["Investigate recurring run error_code=timeout (1x)"])

    def test_autopilot_config_validates_evolve_section(self):
        """[WI-7036057e] autopilot_config defines idle-only evolve defaults and rejects invalid values."""
        defaults = autopilot_config.load(self.sr)
        self.assertEqual(
            defaults["evolve"],
            {"enabled": True, "interval_s": 86400, "idle_only": True},
        )
        cfg_path = autopilot_config.config_path(self.sr)
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        for bad in (
            {"evolve": "bad"},
            {"evolve": {"enabled": "yes"}},
            {"evolve": {"idle_only": 1}},
            {"evolve": {"interval_s": -1}},
        ):
            cfg_path.write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaises(autopilot_config.AutopilotConfigError):
                autopilot_config.load(self.sr)

    def test_autopilot_evolve_phase_idle_only_and_periodic(self):
        """[WI-7036057e] autopilot.tick runs evolve only when admitted, idle, not intake_only, and due."""
        gib = 1024 ** 3

        class _Reader:
            def __init__(self, disk_free_gib: int = 200):
                self._disk_free = disk_free_gib * gib

            def read(self):
                return {
                    "disk_free": self._disk_free,
                    "disk_total": 500 * gib,
                    "compressed": 0,
                    "swap_used": 0,
                    "pressure": "normal",
                    "load_1m": 0.2,
                    "cpu_count": 8,
                    "uptime_s": 3600,
                }

            def boot_time(self):
                return "boot-1"

        cfg_path = autopilot_config.config_path(self.sr)
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        base_cfg = {
            "enabled": True,
            "worktree_gc": {"enabled": False},
            "branch_sync": {"enabled": False},
            "ready_reconcile": {"enabled": False},
            "intake_collect_enabled": False,
            "evolve": {"enabled": True, "interval_s": 3600, "idle_only": True},
        }
        sched_cfg = {"pools": {}, "task_types": {}}
        store = RunStore(default_db_path(self.sr))
        t0 = dt.datetime(2026, 12, 24, 16, 0, tzinfo=dt.timezone.utc)

        # Disabled config skips through real autopilot.tick.
        cfg_path.write_text(
            json.dumps({**base_cfg, "evolve": {**base_cfg["evolve"], "enabled": False}}),
            encoding="utf-8",
        )
        out_disabled = autopilot.tick(self.sr, now=t0, reader=_Reader(), sched_cfg=sched_cfg)
        self.assertIsNone(out_disabled["evolve"])

        cfg_path.write_text(json.dumps(base_cfg), encoding="utf-8")

        # intake_only tick skips evolve phase.
        out_intake = autopilot.tick(
            self.sr, now=t0, reader=_Reader(), sched_cfg=sched_cfg, intake_only="WI-1"
        )
        self.assertIsNone(out_intake["evolve"])

        # Closed admission (low free disk) skips evolve phase.
        out_denied = autopilot.tick(
            self.sr, now=t0, reader=_Reader(disk_free_gib=1), sched_cfg=sched_cfg
        )
        self.assertIsNone(out_denied["evolve"])

        # Active running row skips evolve phase (stub pid check so liveness keeps it running).
        store.create_run("r-active", kind="background", status="running", task_type="code", pid=12345)
        with mock.patch.object(autopilot, "_check_liveness", return_value=None):
            out_busy = autopilot.tick(self.sr, now=t0, reader=_Reader(), sched_cfg=sched_cfg)
        self.assertIsNone(out_busy["evolve"])

        # Idle + admitted + due tick runs evolve.propose, records periodic.json, and sets last_run.
        store.transition("r-active", ["running"], "done")
        out1 = autopilot.tick(self.sr, now=t0, reader=_Reader(), sched_cfg=sched_cfg)
        self.assertEqual(out1["errors"], [])
        self.assertIsNotNone(out1["evolve"])
        self.assertEqual(out1["evolve"]["priority"], "P3")
        bundle1 = Path(out1["evolve"]["bundle_dir"])
        self.assertTrue((bundle1 / "proposer_brief.json").is_file())
        self.assertEqual(evolve.status(self.sr, now=t0)["last_run"], "2026-12-24T16:00:00Z")

        # Within interval_s, subsequent tick is throttled.
        t1 = t0 + dt.timedelta(seconds=600)
        out2 = autopilot.tick(self.sr, now=t1, reader=_Reader(), sched_cfg=sched_cfg)
        self.assertIsNone(out2["evolve"])

        # After interval_s elapses, next idle tick runs again.
        t2 = t0 + dt.timedelta(seconds=3601)
        out3 = autopilot.tick(self.sr, now=t2, reader=_Reader(), sched_cfg=sched_cfg)
        self.assertEqual(out3["errors"], [])
        self.assertIsNotNone(out3["evolve"])
        self.assertEqual(evolve.status(self.sr, now=t2)["last_run"], "2026-12-24T17:00:01Z")

    def test_collect_ignores_deeply_nested_corrupt_denial_and_bench_json(self):
        """[WI-7036057e] evolve.collect tolerates RecursionError on deeply nested corrupt JSON."""
        denial_payload = "[" * 10000
        bench_payload = '{"a":' * 10000
        with self.assertRaises(RecursionError):
            json.loads(denial_payload)
        with self.assertRaises(RecursionError):
            json.loads(bench_payload)
        ap_dir = self.sr / "autopilot"
        ap_dir.mkdir(parents=True, exist_ok=True)
        (ap_dir / "denial-summary.json").write_text(denial_payload, encoding="utf-8")
        bench_run = self.sr / "bench" / "runs" / "corrupt-1"
        bench_run.mkdir(parents=True, exist_ok=True)
        (bench_run / "run.json").write_text(bench_payload, encoding="utf-8")
        res = evolve.collect(self.sr)
        self.assertEqual(res["counts"]["denials"], 0)
        self.assertEqual(res["counts"]["bench_runs"], 0)


if __name__ == "__main__":
    unittest.main()
