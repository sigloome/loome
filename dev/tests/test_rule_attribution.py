"""Tests for Track B (B1) prompt-rule effectiveness attribution benchmark and
four-signal integration in core/delivery-workflow/assets.py (WI-be894e3b).

All tests run in isolated temporary directories with fake HOME and LOOME_STATE_ROOT.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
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

if str(DELIVERY_DIR) not in sys.path:
    sys.path.insert(0, str(DELIVERY_DIR))


def _load_bench_module(name: str, path: Path):
    """Load a standalone benchmark module by path without colliding in sys.modules."""
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load module {name!r} from {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return mod


import assets as assets_mod  # noqa: E402

# run_bench.py imports its sibling `pipelines` module and inserts HERE into sys.path.
pipelines_mod = _load_bench_module("b1_rule_attribution_pipelines", BENCH_DIR / "pipelines.py")
_prev_pipelines = sys.modules.get("pipelines")
_had_bench_dir = str(BENCH_DIR) in sys.path
sys.modules["pipelines"] = pipelines_mod
try:
    run_bench = _load_bench_module("b1_rule_attribution_run_bench", BENCH_DIR / "run_bench.py")
finally:
    if _prev_pipelines is None:
        sys.modules.pop("pipelines", None)
    else:
        sys.modules["pipelines"] = _prev_pipelines
    if not _had_bench_dir and str(BENCH_DIR) in sys.path:
        sys.path.remove(str(BENCH_DIR))


class B1BenchmarkTest(unittest.TestCase):
    def test_frozen_manifest_and_winner_selection(self):
        report = run_bench.run_benchmark()
        self.assertTrue(report["manifest"]["frozen"])
        self.assertEqual(report["case_count"], 24)
        by_name = {r["pipeline"]: r for r in report["results"]}

        # V1 must fail the false-eviction safety ceiling on workload-spike confounders.
        self.assertFalse(by_name["V1_fp_zscore"]["gate_pass"])
        self.assertGreater(by_name["V1_fp_zscore"]["false_eviction_rate"], 0.05)

        # V2 (wrapping shipped assets.py mode='v2') clears all observational gates.
        self.assertEqual(by_name["V2_did_shadow_canary"]["false_eviction_rate"], 0.0)
        self.assertEqual(by_name["V2_did_shadow_canary"]["dead_rule_recall"], 1.0)
        self.assertEqual(by_name["V2_did_shadow_canary"]["premature_shadow_retire"], 0)

        # V3 (wrapping shipped assets.py mode='v3') passes every gate and is selected as winner.
        self.assertTrue(by_name["V3_replay_hybrid_judge"]["gate_pass"])
        self.assertEqual(by_name["V3_replay_hybrid_judge"]["false_eviction_rate"], 0.0)
        self.assertEqual(by_name["V3_replay_hybrid_judge"]["dead_rule_recall"], 1.0)
        self.assertEqual(by_name["V3_replay_hybrid_judge"]["seeded_regression_catch_rate"], 1.0)
        self.assertEqual(by_name["V3_replay_hybrid_judge"]["premature_shadow_retire"], 0)
        self.assertEqual(report["winner"], "V3_replay_hybrid_judge")

    def test_benchmark_uses_production_evaluator(self):
        # Verify single source of truth: benchmark wrappers invoke assets.evaluate_rule_signals.
        self.assertIs(pipelines_mod.assets_mod, assets_mod)
        _, cases = run_bench.load_corpus()
        for case in cases:
            rec, metrics = pipelines_mod._case_to_assets_args(case)
            ev = assets_mod.evaluate_rule_signals(
                rec,
                metrics,
                budget_pressure=bool(case.get("budget_pressure", False)),
                chars=int(case.get("chars", 0)),
                estimated_tokens=int(case.get("estimated_tokens", 0)),
                mode="v3",
            )
            wrapped = pipelines_mod.v3_replay_hybrid_judge(case)
            self.assertEqual(wrapped.verdict, pipelines_mod._ACTION_TO_VERDICT[ev["action"]])

    def test_bca_ci_bounds_paired_deltas_and_empty_corpus(self):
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

        # Empty corpus must not raise ZeroDivisionError.
        empty_res = run_bench.evaluate_pipeline("V2_did_shadow_canary", pipelines_mod.v2_did_shadow_canary, [], {
            "max_false_eviction_rate": 0.05,
            "min_dead_rule_recall": 0.75,
            "min_seeded_regression_catch_rate": 0.80,
            "max_premature_shadow_retire": 0,
        })
        self.assertEqual(empty_res["exact_verdict_accuracy"], 0.0)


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

    def test_retired_and_non_active_guards(self):
        ev_ret = assets_mod.evaluate_rule_signals(
            {"asset_id": "A-ret", "path_or_ref": "rules/r1.md", "status": "retired"},
            {"overrides": 10},
        )
        self.assertEqual(ev_ret["action"], "none")
        self.assertEqual(ev_ret["pipeline"], "none")

        # Draft/probation rules must not emit active-only probation or shadow_demote.
        for st in ("draft", "probation", "suspect"):
            ev = assets_mod.evaluate_rule_signals(
                {"asset_id": f"A-{st}", "path_or_ref": "rules/r1.md", "status": st},
                {"citations": 0, "overrides": 5, "unused_days": 60},
            )
            self.assertEqual(ev["action"], "hold_insufficient_data")

        # shadow_demoted without canary telemetry holds instead of running active branches.
        ev_no_canary = assets_mod.evaluate_rule_signals(
            {"asset_id": "A-sh", "path_or_ref": "rules/r3.md", "status": "shadow_demoted"},
            {"citations": 0, "overrides": 5, "unused_days": 60},
        )
        self.assertEqual(ev_no_canary["action"], "hold_insufficient_data")

    def test_replay_decision_table_and_shadow_safety(self):
        # Active rule: pass_delta >= 0.15 without seeded regressions -> keep.
        ev_lift = assets_mod.evaluate_rule_signals(
            {"asset_id": "A-1", "path_or_ref": "rules/r1.md", "status": "active"},
            {"replay_ablation": {"tasks_total": 20, "rule_on_pass": 18, "rule_off_pass": 14}},
        )
        self.assertEqual(ev_lift["action"], "keep")
        self.assertEqual(ev_lift["pipeline"], "V3_replay_hybrid_judge")

        # shadow_demoted rule with protective replay lift -> restore_active (not keep).
        ev_sh_lift = assets_mod.evaluate_rule_signals(
            {"asset_id": "A-2", "path_or_ref": "rules/r3.md", "status": "shadow_demoted"},
            {"replay_ablation": {"tasks_total": 20, "rule_on_pass": 18, "rule_off_pass": 12}},
        )
        self.assertEqual(ev_sh_lift["action"], "restore_active")

        # shadow_demoted rule with seeded regression caught -> restore_active.
        ev_sh_sr = assets_mod.evaluate_rule_signals(
            {"asset_id": "A-3", "path_or_ref": "rules/r3.md", "status": "shadow_demoted"},
            {"replay_ablation": {"tasks_total": 10, "rule_on_pass": 10, "rule_off_pass": 9, "seeded_regressions_caught": 1, "seeded_regressions_total": 1}},
        )
        self.assertEqual(ev_sh_sr["action"], "restore_active")

        # Calibrated judge_delta >= 0.12 triggers keep; uncalibrated does not.
        ev_cal = assets_mod.evaluate_rule_signals(
            {"asset_id": "A-4", "path_or_ref": "rules/r1.md", "status": "active"},
            {"replay_ablation": {"judge_scores_on": [0.9, 0.9], "judge_scores_off": [0.7, 0.7], "judge_calibrated": True}},
        )
        self.assertEqual(ev_cal["action"], "keep")
        ev_uncal = assets_mod.evaluate_rule_signals(
            {"asset_id": "A-5", "path_or_ref": "rules/r1.md", "status": "active"},
            {"replay_ablation": {"judge_scores_on": [0.9, 0.9], "judge_scores_off": [0.7, 0.7], "judge_calibrated": False}},
        )
        self.assertEqual(ev_uncal["action"], "hold_insufficient_data")
        self.assertEqual(ev_uncal["pipeline"], "V2_did_shadow_canary")

        # Negative replay lift -> probation.
        ev_neg = assets_mod.evaluate_rule_signals(
            {"asset_id": "A-6", "path_or_ref": "rules/r1.md", "status": "active"},
            {"replay_ablation": {"tasks_total": 20, "rule_on_pass": 10, "rule_off_pass": 12}},
        )
        self.assertEqual(ev_neg["action"], "probation")

        # Zero-lift replay on active rule: quiet -> shadow_demote; non-quiet -> probation.
        ev_zero_quiet = assets_mod.evaluate_rule_signals(
            {"asset_id": "A-7", "path_or_ref": "rules/r1.md", "status": "active"},
            {"unused_days": 40, "citations": 0, "replay_ablation": {"tasks_total": 20, "rule_on_pass": 20, "rule_off_pass": 20}},
        )
        self.assertEqual(ev_zero_quiet["action"], "shadow_demote")
        ev_zero_active = assets_mod.evaluate_rule_signals(
            {"asset_id": "A-8", "path_or_ref": "rules/r1.md", "status": "active"},
            {"unused_days": 5, "citations": 0, "replay_ablation": {"tasks_total": 20, "rule_on_pass": 20, "rule_off_pass": 20}},
        )
        self.assertEqual(ev_zero_active["action"], "probation")

        # Ambiguous replay (pass_delta=0.08) returns hold_insufficient_data (matches benchmark).
        ev_amb = assets_mod.evaluate_rule_signals(
            {"asset_id": "A-9", "path_or_ref": "rules/r1.md", "status": "active"},
            {"replay_ablation": {"tasks_total": 25, "rule_on_pass": 17, "rule_off_pass": 15}},
        )
        self.assertEqual(ev_amb["action"], "hold_insufficient_data")
        self.assertEqual(ev_amb["pipeline"], "V3_replay_hybrid_judge")

        # Empty replay {} falls back to V2 instead of triggering zero-lift eviction.
        ev_empty = assets_mod.evaluate_rule_signals(
            {"asset_id": "A-10", "path_or_ref": "rules/r1.md", "status": "active"},
            {"unused_days": 10, "replay_ablation": {}},
        )
        self.assertEqual(ev_empty["action"], "hold_insufficient_data")
        self.assertEqual(ev_empty["pipeline"], "V2_did_shadow_canary")

        # metrics=None / omitted must succeed with default citations=0, overrides=0 (no KeyError).
        ev_none = assets_mod.evaluate_rule_signals(
            {"asset_id": "A-none", "path_or_ref": "rules/r1.md", "status": "active"},
        )
        self.assertEqual(ev_none["action"], "hold_insufficient_data")
        self.assertEqual(ev_none["signals"]["citations_vs_overrides"], {"citations": 0, "overrides": 0})

        # Uncaught seeded regression with zero tasks and no calibrated judge must NOT trigger
        # vacuous zero-lift eviction; it falls back to V2 observational DID signals.
        ev_sr_only = assets_mod.evaluate_rule_signals(
            {"asset_id": "A-sr", "path_or_ref": "rules/r1.md", "status": "active"},
            {
                "origin_signal": {
                    "pre_events": 18, "pre_sessions": 200,
                    "post_events": 2, "post_sessions": 200,
                    "control_pre_events": 16, "control_pre_sessions": 200,
                    "control_post_events": 15, "control_post_sessions": 200,
                },
                "replay_ablation": {
                    "tasks_total": 0,
                    "seeded_regressions_total": 1,
                    "seeded_regressions_caught": 0,
                },
            },
        )
        self.assertEqual(ev_sr_only["action"], "keep")
        self.assertEqual(ev_sr_only["pipeline"], "V2_did_shadow_canary")

        # shadow_demoted + zero-lift replay MUST still honor live shadow rebound and early window!
        ev_sh_rebound = assets_mod.evaluate_rule_signals(
            {"asset_id": "A-11", "path_or_ref": "rules/r3.md", "status": "shadow_demoted"},
            {
                "shadow_canary": {"window_days": 8, "baseline_rate": 0.01, "shadow_events": 6, "shadow_sessions": 40},
                "replay_ablation": {"tasks_total": 20, "rule_on_pass": 20, "rule_off_pass": 20},
            },
        )
        self.assertEqual(ev_sh_rebound["action"], "restore_active")

        ev_sh_early = assets_mod.evaluate_rule_signals(
            {"asset_id": "A-12", "path_or_ref": "rules/r3.md", "status": "shadow_demoted"},
            {
                "shadow_canary": {"window_days": 5, "baseline_rate": 0.0, "shadow_events": 0, "shadow_sessions": 20},
                "replay_ablation": {"tasks_total": 20, "rule_on_pass": 20, "rule_off_pass": 20},
            },
        )
        self.assertEqual(ev_sh_early["action"], "hold_shadow")

    def test_v2_did_and_shadow_edge_cases(self):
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

        # Worsening DID (z_did >= 1.645) -> probation.
        ev_worse = assets_mod.evaluate_rule_signals(
            {"asset_id": "A-2", "path_or_ref": "rules/r1.md", "status": "active"},
            {
                "origin_signal": {
                    "pre_events": 10, "pre_sessions": 180,
                    "post_events": 21, "post_sessions": 180,
                    "control_pre_events": 10, "control_pre_sessions": 180,
                    "control_post_events": 9, "control_post_sessions": 180,
                },
            },
        )
        self.assertEqual(ev_worse["action"], "probation")

        # Quiet zero-DID rule -> shadow_demote.
        ev_quiet = assets_mod.evaluate_rule_signals(
            {"asset_id": "A-3", "path_or_ref": "rules/r1.md", "status": "active"},
            {
                "unused_days": 45,
                "origin_signal": {
                    "pre_events": 14, "pre_sessions": 200,
                    "post_events": 1, "post_sessions": 200,
                    "control_pre_events": 14, "control_pre_sessions": 200,
                    "control_post_events": 1, "control_post_sessions": 200,
                },
            },
        )
        self.assertEqual(ev_quiet["action"], "shadow_demote")

        # Persistent recurrence with zero DID -> probation.
        ev_persist = assets_mod.evaluate_rule_signals(
            {"asset_id": "A-4", "path_or_ref": "rules/r1.md", "status": "active"},
            {
                "origin_signal": {
                    "pre_events": 18, "pre_sessions": 200,
                    "post_events": 18, "post_sessions": 200,
                    "control_pre_events": 17, "control_pre_sessions": 200,
                    "control_post_events": 17, "control_post_sessions": 200,
                },
            },
        )
        self.assertEqual(ev_persist["action"], "probation")

        # Zero observed sessions in shadow canary -> hold_shadow (never propose_retire).
        ev_zero_sess = assets_mod.evaluate_rule_signals(
            {"asset_id": "A-5", "path_or_ref": "rules/r3.md", "status": "shadow_demoted"},
            {"shadow_canary": {"window_days": 20, "baseline_rate": 0.0, "shadow_events": 0, "shadow_sessions": 0}},
        )
        self.assertEqual(ev_zero_sess["action"], "hold_shadow")
        self.assertFalse(ev_zero_sess["requires_confirm"])

        # Ambiguous mild rebound (1.0 <= r_z < 1.645): hold before max window, restore at max window.
        # p0 = 0.05, n = 100 -> se = sqrt(0.05*0.95/100) = 0.021794; k=8 -> p=0.08 -> z = 1.376.
        ev_mild_mid = assets_mod.evaluate_rule_signals(
            {"asset_id": "A-6", "path_or_ref": "rules/r3.md", "status": "shadow_demoted"},
            {"shadow_canary": {"window_days": 20, "baseline_rate": 0.05, "shadow_events": 8, "shadow_sessions": 100}},
        )
        self.assertEqual(ev_mild_mid["action"], "hold_shadow")
        ev_mild_max = assets_mod.evaluate_rule_signals(
            {"asset_id": "A-7", "path_or_ref": "rules/r3.md", "status": "shadow_demoted"},
            {"shadow_canary": {"window_days": 30, "baseline_rate": 0.05, "shadow_events": 8, "shadow_sessions": 100}},
        )
        self.assertEqual(ev_mild_max["action"], "restore_active")

        # Complete zero rebound -> propose_retire with requires_confirm=True.
        ev_ret = assets_mod.evaluate_rule_signals(
            {"asset_id": "A-8", "path_or_ref": "rules/r3.md", "status": "shadow_demoted"},
            {"shadow_canary": {"window_days": 21, "baseline_rate": 0.0, "shadow_events": 0, "shadow_sessions": 100}},
        )
        self.assertEqual(ev_ret["action"], "propose_retire")
        self.assertTrue(ev_ret["requires_confirm"])

    def test_token_estimate_parity_and_telemetry_unused_days(self):
        # Non-ASCII token estimation parity with core/hooks/session_rules.py.
        hooks_dir = REPO_ROOT / "core" / "hooks"
        if str(hooks_dir) not in sys.path:
            sys.path.insert(0, str(hooks_dir))
        import session_rules as sr_mod  # noqa: E402
        self.assertEqual(assets_mod.DEFAULT_RULE_BUDGET_CHARS, sr_mod.BUDGET)
        self.assertEqual(assets_mod.DEFAULT_RULE_BUDGET_TOKENS, sr_mod.TOKEN_BUDGET)
        for sample in ("plain ascii rule", "中文规则 rule mixed 123\n"):
            self.assertEqual(assets_mod._estimate_rule_tokens(sample), sr_mod.estimated_tokens(sample))

        # Telemetry-derived unused_days when omitted from metrics.
        future_now = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=45)
        res = assets_mod.evaluate_rules(self.project, state_root=self.state_root, now_dt=future_now)
        by_path = {ev["path_or_ref"]: ev for ev in res["evaluations"]}
        # r2 is verbose under budget pressure and unused >= 30d -> shadow_demote.
        self.assertEqual(by_path["rules/r2.md"]["action"], "shadow_demote")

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

        ro = assets_mod.evaluate_rules(self.project, state_root=self.state_root, metrics_by_ref=metrics)
        self.assertTrue(ro["read_only"])
        self.assertTrue(ro["budget"]["pressure"])
        self.assertEqual(len(ro["applied"]), 0)
        self.assertTrue(len(ro["eviction_rank"]) > 0)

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

    def test_validation_errors_and_cli_paths(self):
        # Invalid parameters raise AssetError('usage').
        with self.assertRaises(assets_mod.AssetError):
            assets_mod.evaluate_rules(self.project, budget_chars=0)
        with self.assertRaises(assets_mod.AssetError):
            assets_mod.evaluate_rules(self.project, warning_ratio=1.5)
        with self.assertRaises(assets_mod.AssetError):
            assets_mod.evaluate_rules(self.project, shadow_min_days=30, shadow_max_days=14)
        with self.assertRaises(assets_mod.AssetError):
            assets_mod.evaluate_rules(self.project, metrics_by_ref={"rules/r1.md": "not-a-dict"})
        with self.assertRaises(assets_mod.AssetError):
            assets_mod.evaluate_rules(self.project, metrics_by_ref={"rules/r1.md": {"citations": "two"}})
        with self.assertRaises(assets_mod.AssetError):
            assets_mod.evaluate_rules(self.project, metrics_by_ref={"rules/r1.md": {"replay_ablation": {"judge_scores_on": ["bad"]}}})
        with self.assertRaises(assets_mod.AssetError):
            assets_mod.evaluate_rules(
                self.project,
                metrics_by_ref={"rules/r3.md": {"shadow_canary": {"baseline_rate": 1.5, "shadow_events": 0, "shadow_sessions": 10}}},
            )
        with self.assertRaises(assets_mod.AssetError):
            assets_mod.evaluate_rules(
                self.project,
                metrics_by_ref={"rules/r3.md": {"shadow_canary": {"baseline_rate": 0.1, "shadow_events": 15, "shadow_sessions": 10}}},
            )
        with self.assertRaises(assets_mod.AssetError):
            assets_mod.evaluate_rules(
                self.project,
                metrics_by_ref={"rules/r1.md": {"origin_signal": {"pre_events": 50, "pre_sessions": 40}}},
            )
        with self.assertRaises(assets_mod.AssetError):
            assets_mod.evaluate_rules(
                self.project,
                metrics_by_ref={"rules/r1.md": {"replay_ablation": {"tasks_total": 10, "rule_on_pass": 11, "rule_off_pass": 5}}},
            )
        with self.assertRaises(assets_mod.AssetError):
            assets_mod.evaluate_rules(
                self.project,
                metrics_by_ref={"rules/r1.md": {"replay_ablation": {"tasks_total": 10, "rule_on_pass": 8, "rule_off_pass": 12}}},
            )
        with self.assertRaises(assets_mod.AssetError):
            assets_mod.evaluate_rules(
                self.project,
                metrics_by_ref={"rules/r1.md": {"replay_ablation": {"seeded_regressions_total": 1, "seeded_regressions_caught": 2}}},
            )

        # CLI read-only and --apply.
        mfile = self.tmp / "metrics.json"
        mfile.write_text(json.dumps({"rules/r1.md": {"citations": 0, "overrides": 3}}), encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, "-B", str(DELIVERY_CLI), "assets", "evaluate-rules", "--project-root", str(self.project), "--metrics", str(mfile)],
            capture_output=True, text=True, env=self.env, check=True,
        )
        data = json.loads(proc.stdout)["data"]
        self.assertTrue(data["read_only"])
        self.assertEqual({ev["path_or_ref"]: ev for ev in data["evaluations"]}["rules/r1.md"]["action"], "probation")

        proc_apply = subprocess.run(
            [sys.executable, "-B", str(DELIVERY_CLI), "assets", "evaluate-rules", "--project-root", str(self.project), "--metrics", str(mfile), "--apply"],
            capture_output=True, text=True, env=self.env, check=True,
        )
        data_apply = json.loads(proc_apply.stdout)["data"]
        self.assertFalse(data_apply["read_only"])
        self.assertEqual(len(data_apply["applied"]), 1)

        # CLI rejects invalid --budget-chars and malformed/wrong-type --metrics cleanly as JSON envelope.
        bad_flag = subprocess.run(
            [sys.executable, "-B", str(DELIVERY_CLI), "assets", "evaluate-rules", "--project-root", str(self.project), "--budget-chars", "0"],
            capture_output=True, text=True, env=self.env,
        )
        self.assertNotEqual(bad_flag.returncode, 0)
        self.assertFalse(json.loads(bad_flag.stdout)["ok"])

        bad_metrics = self.tmp / "bad.json"
        bad_metrics.write_text(json.dumps({"rules/r1.md": {"citations": None, "overrides": True}}), encoding="utf-8")
        bad_cli = subprocess.run(
            [sys.executable, "-B", str(DELIVERY_CLI), "assets", "evaluate-rules", "--project-root", str(self.project), "--metrics", str(bad_metrics)],
            capture_output=True, text=True, env=self.env,
        )
        self.assertNotEqual(bad_cli.returncode, 0)
        self.assertFalse(json.loads(bad_cli.stdout)["ok"])


if __name__ == "__main__":
    unittest.main()
