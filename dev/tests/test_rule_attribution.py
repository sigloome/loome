"""Tests for Track B (B1) prompt-rule effectiveness attribution benchmark and
four-signal integration in core/delivery-workflow/assets.py (WI-be894e3b).

All tests run in isolated temporary directories with fake HOME and LOOME_STATE_ROOT.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DELIVERY_DIR = REPO_ROOT / "core" / "delivery-workflow"
DELIVERY_CLI = DELIVERY_DIR / "delivery.py"
BENCH_DIR = REPO_ROOT / "dev" / "bench" / "rule_attribution"

for p in (str(DELIVERY_DIR), str(BENCH_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import assets as assets_mod  # noqa: E402
import run_bench  # noqa: E402


class B1BenchmarkTest(unittest.TestCase):
    def test_frozen_manifest_and_winner_selection(self):
        report = run_bench.run_benchmark()
        self.assertTrue(report["manifest"]["frozen"])
        self.assertEqual(report["case_count"], 24)
        by_name = {r["pipeline"]: r for r in report["results"]}

        # V1 must fail the false-eviction safety ceiling on workload-spike confounders.
        self.assertFalse(by_name["V1_fp_zscore"]["gate_pass"])
        self.assertGreater(by_name["V1_fp_zscore"]["false_eviction_rate"], 0.05)

        # V2 clears all observational gates with zero false evictions and zero premature retirements.
        self.assertEqual(by_name["V2_did_shadow_canary"]["false_eviction_rate"], 0.0)
        self.assertEqual(by_name["V2_did_shadow_canary"]["dead_rule_recall"], 1.0)
        self.assertEqual(by_name["V2_did_shadow_canary"]["premature_shadow_retire"], 0)

        # V3 passes every gate and is selected as winner.
        self.assertTrue(by_name["V3_replay_hybrid_judge"]["gate_pass"])
        self.assertEqual(by_name["V3_replay_hybrid_judge"]["false_eviction_rate"], 0.0)
        self.assertEqual(by_name["V3_replay_hybrid_judge"]["dead_rule_recall"], 1.0)
        self.assertEqual(by_name["V3_replay_hybrid_judge"]["seeded_regression_catch_rate"], 1.0)
        self.assertEqual(by_name["V3_replay_hybrid_judge"]["premature_shadow_retire"], 0)
        self.assertEqual(report["winner"], "V3_replay_hybrid_judge")

    def test_bca_ci_bounds_and_paired_deltas(self):
        lo, hi = run_bench.bca_ci([0.0] * 10)
        self.assertEqual((lo, hi), (0.0, 0.0))
        lo2, hi2 = run_bench.bca_ci([0.0, 1.0, 1.0, 0.0, 1.0, 1.0, 1.0, 0.0, 1.0, 1.0])
        self.assertLessEqual(lo2, hi2)
        self.assertGreaterEqual(lo2, 0.0)
        self.assertLessEqual(hi2, 1.0)

        report = run_bench.run_benchmark()
        pairs = {p["pair"]: p for p in report["paired_deltas"]}
        self.assertGreater(pairs["V3_replay_hybrid_judge - V1_fp_zscore"]["exact_accuracy_delta"], 0.0)
        self.assertGreater(pairs["V2_did_shadow_canary - V1_fp_zscore"]["exact_accuracy_delta"], 0.0)


class AssetsRuleEvaluationTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.state_root = self.tmp / "state-root"
        self.state_root.mkdir()
        self.project = self.tmp / "project"
        self.project.mkdir()
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "LOOME_STATE_ROOT": str(self.state_root),
            "GIT_AUTHOR_NAME": "Test User",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test User",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        self.env.pop("LOOME_DATA_DB", None)
        self.env.pop("LOOME_PROJECT_CONFIG", None)
        subprocess.run(["git", "-C", str(self.project), "init", "-b", "main"], check=True, capture_output=True, env=self.env)
        (self.project / "rules").mkdir()
        (self.project / "rules" / "r1.md").write_text("Rule 1 short.\n", encoding="utf-8")
        (self.project / "rules" / "r2.md").write_text("Rule 2 " + ("verbose " * 900) + "\n", encoding="utf-8")
        (self.project / "rules" / "r3.md").write_text("Rule 3 shadow complete.\n", encoding="utf-8")
        (self.project / "rules" / "r4.md").write_text("Rule 4 shadow rebound.\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.project), "add", "."], check=True, capture_output=True, env=self.env)
        subprocess.run(["git", "-C", str(self.project), "commit", "-m", "init"], check=True, capture_output=True, env=self.env)

        assets_mod.register_asset(self.project, path_or_ref="rules/r1.md", asset_type="rule", status="active")
        assets_mod.register_asset(self.project, path_or_ref="rules/r2.md", asset_type="rule", status="active")
        assets_mod.register_asset(self.project, path_or_ref="rules/r3.md", asset_type="rule", status="shadow_demoted")
        assets_mod.register_asset(self.project, path_or_ref="rules/r4.md", asset_type="rule", status="shadow_demoted")

    def tearDown(self):
        self._td.cleanup()

    def test_signal_evaluation_variants_and_safety(self):
        # Workload-spike confounder: V2 DID protects the effective rule.
        ev_spike = assets_mod.evaluate_rule_signals(
            {"asset_id": "A-1", "path_or_ref": "rules/r1.md", "status": "active"},
            {
                "origin_signal": {
                    "pre_events": 12, "pre_sessions": 200,
                    "post_events": 16, "post_sessions": 200,
                    "control_pre_events": 12, "control_pre_sessions": 200,
                    "control_post_events": 44, "control_post_sessions": 200,
                },
                "citations": 2,
                "overrides": 0,
            },
        )
        self.assertEqual(ev_spike["action"], "keep")
        self.assertEqual(ev_spike["pipeline"], "V2_did_shadow_canary")

        # Seeded replay regression: V3 catches it immediately.
        ev_replay = assets_mod.evaluate_rule_signals(
            {"asset_id": "A-2", "path_or_ref": "rules/r1.md", "status": "active"},
            {
                "origin_signal": {
                    "pre_events": 2, "pre_sessions": 100,
                    "post_events": 2, "post_sessions": 100,
                    "control_pre_events": 2, "control_pre_sessions": 100,
                    "control_post_events": 2, "control_post_sessions": 100,
                },
                "replay_ablation": {
                    "tasks_total": 20, "rule_on_pass": 19, "rule_off_pass": 13,
                    "seeded_regressions_caught": 2, "seeded_regressions_total": 2,
                },
            },
        )
        self.assertEqual(ev_replay["action"], "keep")
        self.assertEqual(ev_replay["pipeline"], "V3_replay_hybrid_judge")

        # Shadow canary day 5/14 holds; never retires early.
        ev_early = assets_mod.evaluate_rule_signals(
            {"asset_id": "A-3", "path_or_ref": "rules/r3.md", "status": "shadow_demoted"},
            {"shadow_canary": {"window_days": 5, "baseline_rate": 0.0, "shadow_events": 0, "shadow_sessions": 20}},
        )
        self.assertEqual(ev_early["action"], "hold_shadow")
        self.assertFalse(ev_early["requires_confirm"])

        # Repeated user overrides trigger probation.
        ev_override = assets_mod.evaluate_rule_signals(
            {"asset_id": "A-4", "path_or_ref": "rules/r1.md", "status": "active"},
            {"citations": 1, "overrides": 4},
        )
        self.assertEqual(ev_override["action"], "probation")

    def test_evaluate_rules_read_only_default_and_reversible_apply(self):
        metrics = {
            "rules/r1.md": {"citations": 1, "overrides": 5},
            "rules/r2.md": {"citations": 0, "overrides": 0, "unused_days": 45},
            "rules/r3.md": {
                "shadow_canary": {"window_days": 21, "baseline_rate": 0.0, "shadow_events": 0, "shadow_sessions": 100},
                "replay_ablation": {"tasks_total": 20, "rule_on_pass": 20, "rule_off_pass": 20},
            },
            "rules/r4.md": {
                "shadow_canary": {"window_days": 9, "baseline_rate": 0.01, "shadow_events": 8, "shadow_sessions": 40},
            },
        }

        # Read-only default does not mutate statuses.
        ro = assets_mod.evaluate_rules(self.project, state_root=self.state_root, metrics_by_ref=metrics)
        self.assertTrue(ro["read_only"])
        self.assertTrue(ro["budget"]["pressure"])
        self.assertEqual(len(ro["applied"]), 0)
        self.assertTrue(len(ro["eviction_rank"]) > 0)

        statuses_ro = {r["path_or_ref"]: r["status"] for r in assets_mod.list_assets(self.project)["items"]}
        self.assertEqual(statuses_ro["rules/r1.md"], "active")
        self.assertEqual(statuses_ro["rules/r2.md"], "active")
        self.assertEqual(statuses_ro["rules/r3.md"], "shadow_demoted")
        self.assertEqual(statuses_ro["rules/r4.md"], "shadow_demoted")

        # Opt-in --apply performs ONLY reversible transitions; r3 stays shadow_demoted (never auto-retired).
        applied = assets_mod.evaluate_rules(
            self.project, state_root=self.state_root, metrics_by_ref=metrics, apply=True
        )
        self.assertFalse(applied["read_only"])
        statuses_after = {r["path_or_ref"]: r["status"] for r in assets_mod.list_assets(self.project)["items"]}
        self.assertEqual(statuses_after["rules/r1.md"], "probation")
        self.assertEqual(statuses_after["rules/r2.md"], "shadow_demoted")
        self.assertEqual(statuses_after["rules/r3.md"], "shadow_demoted")
        self.assertEqual(statuses_after["rules/r4.md"], "active")

        by_path = {ev["path_or_ref"]: ev for ev in applied["evaluations"]}
        self.assertEqual(by_path["rules/r3.md"]["action"], "propose_retire")
        self.assertTrue(by_path["rules/r3.md"]["requires_confirm"])

    def test_cli_evaluate_rules(self):
        mfile = self.tmp / "metrics.json"
        mfile.write_text(json.dumps({
            "rules/r1.md": {"citations": 0, "overrides": 3},
        }), encoding="utf-8")
        proc = subprocess.run(
            [
                sys.executable, "-B", str(DELIVERY_CLI),
                "assets", "evaluate-rules",
                "--project-root", str(self.project),
                "--metrics", str(mfile),
            ],
            capture_output=True, text=True, env=self.env, check=True,
        )
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"])
        data = payload["data"]
        self.assertTrue(data["read_only"])
        self.assertEqual(data["rule_count"], 4)
        by_path = {ev["path_or_ref"]: ev for ev in data["evaluations"]}
        self.assertEqual(by_path["rules/r1.md"]["action"], "probation")


if __name__ == "__main__":
    unittest.main()
