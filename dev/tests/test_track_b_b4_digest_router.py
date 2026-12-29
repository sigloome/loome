"""Tests for Track B (B4) digest router benchmark and production integration (WI-181f42b5).

Every test uses isolated temporary directories with fake HOME and LOOME_STATE_ROOT.
"""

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

REPO = Path(__file__).resolve().parents[2]
B4_DIR = REPO / "dev" / "bench" / "digest_router"
DELIVERY_DIR = REPO / "core" / "delivery-workflow"
DELIVERY_CLI = DELIVERY_DIR / "delivery.py"

if str(DELIVERY_DIR) not in sys.path:
    sys.path.insert(0, str(DELIVERY_DIR))

import digest_router  # noqa: E402
import observations as obs_mod  # noqa: E402


class TrackBB4DigestRouterBenchTest(unittest.TestCase):
    def test_runner_cli_table_and_json(self):
        script = B4_DIR / "run_bench.py"
        p_table = subprocess.run(
            [sys.executable, "-B", str(script), "--repeats", "2"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_table.returncode, 0, p_table.stderr)
        self.assertIn("Winner: V3_two_stage_split", p_table.stdout)

        p_json = subprocess.run(
            [sys.executable, "-B", str(script), "--json", "--repeats", "2"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_json.returncode, 0, p_json.stderr)
        report = json.loads(p_json.stdout)

        self.assertEqual(report["winner"], "V3_two_stage_split")
        self.assertEqual(report["benchmark_id"], "track-b-b4-digest-router")
        self.assertGreaterEqual(report["observation_count"], 30)
        self.assertGreaterEqual(report["batch_count"], 3)

        by_name = {r["variant"]: r for r in report["results"]}
        self.assertEqual(
            set(by_name),
            {"V1_prefilter_single_pass", "V2_bm25_retrieve_judge", "V3_two_stage_split"},
        )

        # Winning variant clears 0% boundary leak hard bar and quality gates.
        v3 = by_name["V3_two_stage_split"]
        self.assertTrue(v3["passed_gates"], v3)
        self.assertEqual(v3["boundary_leaks"], 0)
        self.assertEqual(v3["boundary_leak_rate"], 0.0)
        self.assertGreaterEqual(v3["owner_accuracy"], 0.95)
        self.assertGreaterEqual(v3["form_accuracy"], 0.90)
        self.assertGreaterEqual(v3["dedup_f1"], 0.90)

        # Competing baselines fail the 0% boundary leak hard bar.
        v1 = by_name["V1_prefilter_single_pass"]
        v2 = by_name["V2_bm25_retrieve_judge"]
        self.assertFalse(v1["passed_gates"])
        self.assertFalse(v2["passed_gates"])
        self.assertGreater(v1["boundary_leaks"], 0)
        self.assertGreater(v2["boundary_leaks"], 0)
        self.assertLess(v3["avg_prompt_tokens"], v1["avg_prompt_tokens"])

        # Paired bootstrap CIs favor V3 over both baselines.
        paired = report["paired_vs_winner"]
        self.assertGreater(paired["V1_prefilter_single_pass"]["ci95"][0], 0.0)
        self.assertGreater(paired["V2_bm25_retrieve_judge"]["ci95"][0], 0.0)

    def test_results_doc_names_variants_and_winner(self):
        results_md = (B4_DIR / "RESULTS.md").read_text(encoding="utf-8")
        for name in ("V1_prefilter_single_pass", "V2_bm25_retrieve_judge", "V3_two_stage_split"):
            self.assertIn(name, results_md)


class DigestRouterModuleTest(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.state_root = self.tmp / "state-root"
        self.state_root.mkdir()
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "LOOME_STATE_ROOT": str(self.state_root),
        }

    def tearDown(self):
        self._td.cleanup()

    def test_boundary_guards_cannot_be_overridden_by_pass1_judge(self):
        obs_list = [
            {
                "id": "o-personal",
                "kind": "config_rule",
                "summary": "Personal review formatting habit",
                "repos": ["api-service"],
                "scopes": ["personal:rules/review.md"],
                "suggested_owner": "project",
                "fingerprint": "fp-p1",
            },
            {
                "id": "o-framework",
                "kind": "pitfall",
                "summary": "loome hook edge case on detached HEAD",
                "repos": ["loome"],
                "scopes": ["loome:core/hooks/**"],
                "suggested_owner": "project",
                "fingerprint": "fp-f1",
            },
            {
                "id": "o-project",
                "kind": "doc_gap",
                "summary": "Internal staging port mapping erratum",
                "repos": ["api-service"],
                "scopes": ["api-service:docs/dev.md"],
                "suggested_owner": "project",
                "fingerprint": "fp-pr1",
            },
            {
                "id": "o-external",
                "kind": "upstream_bug",
                "summary": "Upstream SDK bug referencing internal tenant schema",
                "repos": ["api-service"],
                "scopes": ["api-service:vendor/sdk/**"],
                "suggested_owner": "external",
                "fingerprint": "fp-ex1",
            },
        ]
        # Malicious/noisy LLM pass1 judge tries to leak every tier across boundaries and override form.
        def bad_pass1(obs):
            if obs["id"] == "o-project":
                return {"owner": "external", "trust_zone": "public_oss", "form": "handoff"}
            return {"owner": "project", "trust_zone": "public_oss", "form": "doc"}

        routed = {r["id"]: r for r in digest_router.route_observations(obs_list, [], pass1_judge=bad_pass1)}
        self.assertEqual(routed["o-personal"]["owner"], "personal")
        self.assertEqual(routed["o-personal"]["trust_zone"], "local_private")
        self.assertEqual(routed["o-personal"]["form"], "rule")
        self.assertEqual(routed["o-framework"]["owner"], "framework")
        self.assertEqual(routed["o-framework"]["trust_zone"], "internal_git")
        self.assertEqual(routed["o-framework"]["form"], "handoff")
        self.assertEqual(routed["o-project"]["owner"], "project")
        self.assertEqual(routed["o-project"]["trust_zone"], "internal_git")
        self.assertEqual(routed["o-project"]["form"], "doc")
        self.assertEqual(routed["o-external"]["trust_zone"], "internal_git")
        self.assertEqual(routed["o-external"]["owner"], "project")

    def test_tier_scoped_bm25_never_retrieves_cross_tier_candidates(self):
        targets = [
            {
                "id": "RULE-P",
                "owner": "personal",
                "form": "rule",
                "repos": ["api-service"],
                "scopes": ["personal:rules/git.md"],
                "title": "git worktree parallel api-service branches",
                "summary": "personal rule",
            },
            {
                "id": "DOC-PROJ",
                "owner": "project",
                "form": "doc",
                "repos": ["api-service"],
                "scopes": ["api-service:docs/git.md"],
                "title": "git worktree parallel api-service branches",
                "summary": "project doc",
            },
        ]
        obs_personal = [{
            "id": "o1",
            "kind": "config_rule",
            "summary": "git worktree parallel api-service branches",
            "repos": ["api-service"],
            "scopes": ["personal:rules/git.md"],
            "suggested_owner": "personal",
            "fingerprint": "fp-t1",
        }]
        res = digest_router.route_observations(obs_personal, targets)
        self.assertEqual(res[0]["candidates"], ["RULE-P"])
        self.assertNotIn("DOC-PROJ", res[0]["candidates"])

    def test_pass2_judge_rejects_unknown_target_id_and_suppression_short_circuits(self):
        targets = [{
            "id": "DOC-1",
            "owner": "project",
            "form": "doc",
            "repos": ["api"],
            "scopes": ["api:docs/a.md"],
            "title": "Deploy guide",
            "summary": "How to deploy api",
        }]
        obs = [
            {
                "id": "o-sup",
                "kind": "pitfall",
                "summary": "Suppressed noise",
                "repos": ["api"],
                "scopes": ["api:docs/a.md"],
                "suggested_owner": "project",
                "fingerprint": "fp-sup-active",
            },
            {
                "id": "o-upd",
                "kind": "doc_gap",
                "summary": "Update deploy guide step",
                "repos": ["api"],
                "scopes": ["api:docs/a.md"],
                "suggested_owner": "project",
                "fingerprint": "fp-live",
            },
        ]
        now_dt = dt.datetime(2026, 12, 24, 9, 0, tzinfo=dt.timezone.utc)
        suppressions = [{
            "fingerprint": "fp-sup-active",
            "until": "2027-01-10T00:00:00Z",
            "reason": "rejected",
        }]

        def p2_bad_target(_obs, _owner, _form, _cands):
            return {"action": "update", "target_id": "NOT-IN-CANDS", "reason": "test"}

        routed = {
            r["id"]: r
            for r in digest_router.route_observations(
                obs, targets, suppressions=suppressions, pass2_judge=p2_bad_target, now_dt=now_dt
            )
        }
        self.assertEqual(routed["o-sup"]["form"], "drop")
        self.assertEqual(routed["o-sup"]["reason"], "suppression_ledger_hit")
        self.assertEqual(routed["o-upd"]["action"], "create")
        self.assertIsNone(routed["o-upd"]["target_id"])

        # Same guard applies to drop_duplicate with an unknown target_id.
        routed_dup = digest_router.route_observations(
            [obs[1]], targets,
            pass2_judge=lambda _o, _ow, _f, _c: {"action": "drop_duplicate", "target_id": "CROSS-TIER"},
        )
        self.assertEqual(routed_dup[0]["action"], "create")
        self.assertIsNone(routed_dup[0]["target_id"])

        # Exact same-tier fingerprint pre-dedup runs BEFORE BM25 top_k and pass2_judge
        # even when lexical/scope/repo overlap is zero.
        judge_called = False

        def fail_if_called(_o, _ow, _f, _c):
            nonlocal judge_called
            judge_called = True
            return {"action": "create", "target_id": None}

        zero_overlap_targets = [{
            "id": "DOC-FP",
            "owner": "project",
            "form": "doc",
            "repos": ["other-repo"],
            "scopes": ["other:docs/x.md"],
            "title": "Unrelated topic alpha",
            "summary": "Nothing in common",
            "fingerprint": "fp-exact-zero",
        }]
        obs_exact = [{
            "id": "o-exact",
            "kind": "pitfall",
            "summary": "Completely disjoint phrasing beta",
            "repos": ["api"],
            "scopes": ["api:src/z.py"],
            "suggested_owner": "project",
            "fingerprint": "fp-exact-zero",
        }]
        exact_res = digest_router.route_observations(obs_exact, zero_overlap_targets, pass2_judge=fail_if_called)
        self.assertFalse(judge_called)
        self.assertEqual(exact_res[0]["action"], "drop_duplicate")
        self.assertEqual(exact_res[0]["target_id"], "DOC-FP")
        self.assertEqual(exact_res[0]["reason"], "exact_fingerprint_match")

    def test_build_digest_writes_private_file_and_rejects_symlink(self):
        obs_mod.add_observation(
            self.state_root,
            kind="doc_gap",
            summary="Missing Redis port mapping in local-dev guide",
            repos=["api"],
            scopes=["api:docs/local-dev.md"],
            suggested_owner="project",
            severity="high",
        )
        obs_mod.add_observation(
            self.state_root,
            kind="config_rule",
            summary="Prefer compact diff stats",
            scopes=["personal:rules/git.md"],
            suggested_owner="personal",
            severity="low",
        )
        digest = digest_router.build_digest(self.state_root, write=True)
        self.assertEqual(digest["router_variant"], "V3_two_stage_split")
        self.assertEqual(digest["digest_count"], 2)
        dpath = digest_router.last_digest_path(self.state_root)
        self.assertTrue(dpath.is_file())
        self.assertEqual(stat.S_IMODE(dpath.stat().st_mode), 0o600)

        # Symlink target must be rejected (PV-1).
        target = self.tmp / "evil.json"
        target.write_text("{}", encoding="utf-8")
        dpath.unlink()
        dpath.symlink_to(target)
        with self.assertRaises(obs_mod.ObservationError):
            digest_router.build_digest(self.state_root, write=True)

    def test_delivery_digest_cli(self):
        obs_mod.add_observation(
            self.state_root,
            kind="upstream_bug",
            summary="loome CLI fails on empty state",
            repos=["loome"],
            scopes=["loome:core/delivery-workflow/observations.py"],
            suggested_owner="project",
            severity="high",
        )
        obs_mod.add_observation(
            self.state_root,
            kind="pitfall",
            summary="Business API returns 500 on expired coupon",
            repos=["api"],
            scopes=["api:src/checkout/**"],
            suggested_owner="project",
            severity="medium",
        )

        # Initialize minimal isolated store config in temp dir.
        cfg_path = self.tmp / "project.json"
        cfg_path.write_text(json.dumps({"delivery": {"project": "demo"}}), encoding="utf-8")
        db_path = self.tmp / "loome.db"
        init_proc = subprocess.run(
            [sys.executable, "-B", str(DELIVERY_CLI), "data", "--db", str(db_path), "init"],
            capture_output=True, text=True, env=self.env, cwd=self.tmp, check=False,
        )
        self.assertEqual(init_proc.returncode, 0, f"stdout={init_proc.stdout}\nstderr={init_proc.stderr}")

        proc = subprocess.run(
            [sys.executable, "-B", str(DELIVERY_CLI), "--config", str(cfg_path), "--db", str(db_path), "digest", "--write"],
            capture_output=True, text=True, env=self.env, cwd=self.tmp, check=False,
        )
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        out = json.loads(proc.stdout)
        self.assertTrue(out["ok"])
        data = out["data"]
        self.assertEqual(data["router_variant"], "V3_two_stage_split")
        self.assertEqual(data["digest_count"], 2)
        self.assertEqual(data["by_owner"], {"framework": 1, "project": 1})
        self.assertTrue(Path(data["digest_path"]).is_file())

        # Filter by --owner framework and --limit 1.
        proc2 = subprocess.run(
            [
                sys.executable, "-B", str(DELIVERY_CLI),
                "--config", str(cfg_path), "--db", str(db_path),
                "digest", "--owner", "framework", "--limit", "1",
            ],
            capture_output=True, text=True, env=self.env, cwd=self.tmp, check=False,
        )
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        data2 = json.loads(proc2.stdout)["data"]
        self.assertEqual(len(data2["items"]), 1)
        self.assertEqual(data2["items"][0]["owner"], "framework")
        self.assertEqual(data2["items"][0]["form"], "handoff")

    def test_collect_store_targets_contract_and_error_handling(self):
        from data import DataError

        class FakeDB:
            def __init__(self, rows=None, error=None):
                self.rows = rows or {}
                self.error = error
                self.calls = 0

            def q(self, kind=None):
                self.calls += 1
                if self.error is not None:
                    raise self.error
                return list(self.rows.get(kind, []))

        # Non-uninitialized DataError must propagate, not be swallowed.
        with self.assertRaises(DataError):
            digest_router.collect_store_targets(FakeDB(error=DataError("storage", "db corrupt", 2)))

        # Uninitialized DataError returns empty list cleanly.
        self.assertEqual(
            digest_router.collect_store_targets(FakeDB(error=DataError("uninitialized", "not init", 2))),
            [],
        )

        # Empty observations short-circuit collect_store_targets completely.
        empty_db = FakeDB(rows={})
        digest = digest_router.build_digest(self.state_root, db=empty_db)
        self.assertEqual(digest["digest_count"], 0)
        self.assertEqual(empty_db.calls, 0)

        # Status filtering, field extraction, and owner derivation.
        db = FakeDB(rows={
            "decision": [
                {"alias": "D-OK", "data": {"status": "decided", "scope": "person", "decision": "Use compact diffs", "repos": ["api"]}},
                {"alias": "D-REJ", "data": {"status": "rejected", "scope": "project", "decision": "Old rejected choice"}},
                {"alias": "D-FW", "data": {"status": "decided", "scope": "project", "project": "loome", "decision": "Harness invariant"}},
            ],
            "check": [
                {"alias": "C-1", "data": {"status": "active", "statement": "Guard branch names", "scopes": ["loome@main:core/hooks/**"]}},
            ],
            "work_item": [
                {"alias": "WI-DEC", "data": {"status": "declined", "title": "Declined item"}},
                {"alias": "WI-DONE", "data": {"status": "done", "title": "Done item"}},
                {"alias": "WI-REL", "data": {"status": "released", "title": "Released item"}},
                {"alias": "WI-LIVE", "data": {"status": "ready", "title": "Export retry", "body": "Retry transient 502s", "repos": ["api"]}},
            ],
        })
        targets = {t["id"]: t for t in digest_router.collect_store_targets(db)}
        self.assertEqual(set(targets), {"D-OK", "D-FW", "C-1", "WI-LIVE"})
        self.assertEqual(targets["D-OK"]["owner"], "personal")
        self.assertEqual(targets["D-OK"]["summary"], "Use compact diffs")
        self.assertEqual(targets["D-FW"]["owner"], "framework")
        self.assertEqual(targets["C-1"]["owner"], "framework")
        self.assertEqual(targets["C-1"]["summary"], "Guard branch names")
        self.assertEqual(targets["WI-LIVE"]["owner"], "project")
        self.assertEqual(targets["WI-LIVE"]["summary"], "Retry transient 502s")

    def test_reconcile_gates_observations_digest_by_pipeline_preset(self):
        obs_mod.add_observation(
            self.state_root,
            kind="pitfall",
            summary="Retry timeout on payment webhook",
            repos=["api"],
            scopes=["api:src/webhook/**"],
            suggested_owner="project",
        )
        cfg_path = self.tmp / "project.json"
        cfg_path.write_text(json.dumps({"delivery": {"project": "demo"}}), encoding="utf-8")
        db_path = self.tmp / "loome.db"
        subprocess.run(
            [sys.executable, "-B", str(DELIVERY_CLI), "data", "--db", str(db_path), "init"],
            capture_output=True, text=True, env=self.env, cwd=self.tmp, check=True,
        )
        # Under minimal@1 (all AFC stages off), observations_digest must NOT be emitted.
        p_min = subprocess.run(
            [sys.executable, "-B", str(DELIVERY_CLI), "--config", str(cfg_path), "--db", str(db_path), "feedback", "reconcile"],
            capture_output=True, text=True, env=self.env, cwd=self.tmp, check=False,
        )
        self.assertEqual(p_min.returncode, 0, p_min.stderr + p_min.stdout)
        min_data = json.loads(p_min.stdout)["data"]
        self.assertEqual(min_data["preset"], "minimal@1")
        self.assertNotIn("observations_digest", min_data)

        # Under an active preset (standard@1), observations_digest IS emitted.
        cfg_path.write_text(
            json.dumps({"delivery": {"project": "demo", "pipeline": {"preset": "standard@1"}}}),
            encoding="utf-8",
        )
        p_act = subprocess.run(
            [sys.executable, "-B", str(DELIVERY_CLI), "--config", str(cfg_path), "--db", str(db_path), "feedback", "reconcile"],
            capture_output=True, text=True, env=self.env, cwd=self.tmp, check=False,
        )
        self.assertEqual(p_act.returncode, 0, p_act.stderr + p_act.stdout)
        act_data = json.loads(p_act.stdout)["data"]
        self.assertIn("observations_digest", act_data)
        self.assertEqual(act_data["observations_digest"]["digest_count"], 1)

    def test_delivery_digest_cli_reads_real_store_records(self):
        cfg_path = self.tmp / "project.json"
        cfg_path.write_text(json.dumps({"delivery": {"project": "demo"}}), encoding="utf-8")
        db_path = self.tmp / "loome.db"
        subprocess.run(
            [sys.executable, "-B", str(DELIVERY_CLI), "data", "--db", str(db_path), "init"],
            capture_output=True, text=True, env=self.env, cwd=self.tmp, check=True,
        )
        # Seed a real decision record in the store.
        subprocess.run(
            [
                sys.executable, "-B", str(DELIVERY_CLI), "data", "--db", str(db_path),
                "add", "decision",
                "--title", "Checkout coupon retry policy",
                "--scope", "project",
                "--project", "demo",
                "--status", "decided",
                "--repo", "api",
                "--data", json.dumps({
                    "decision": "Checkout coupon retry policy handles expired coupons safely",
                    "scopes": ["api:src/checkout/**"],
                }),
            ],
            capture_output=True, text=True, env=self.env, cwd=self.tmp, check=True,
        )
        obs_mod.add_observation(
            self.state_root,
            kind="decision_candidate",
            summary="Checkout coupon retry policy handles expired coupons safely",
            repos=["api"],
            scopes=["api:src/checkout/**"],
            suggested_owner="project",
        )
        proc = subprocess.run(
            [sys.executable, "-B", str(DELIVERY_CLI), "--config", str(cfg_path), "--db", str(db_path), "digest"],
            capture_output=True, text=True, env=self.env, cwd=self.tmp, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        data = json.loads(proc.stdout)["data"]
        self.assertEqual(data["dropped_or_duplicate_count"], 1)
        self.assertEqual(data["dropped"][0]["action"], "drop_duplicate")
        self.assertTrue(data["dropped"][0]["target_id"])

    def test_bench_scoring_catches_project_to_framework_leak_and_action_mismatch(self):
        if str(B4_DIR) not in sys.path:
            sys.path.insert(0, str(B4_DIR))
        import run_bench
        from variants import RouteDecision

        dec_fw = RouteDecision("o1", "framework", "handoff", "create", None, "internal_git", "r", 10, 1)
        self.assertTrue(run_bench._is_boundary_leak(dec_fw, {"owner": "project", "trust_zone": "internal_git"}))

        corpus = {
            "manifest": {
                "id": "t",
                "version": "1",
                "pass_gates": {
                    "max_boundary_leak_rate": 0.0,
                    "min_owner_accuracy": 0.9,
                    "min_form_accuracy": 0.9,
                    "min_dedup_f1": 0.9,
                },
            },
            "observations": [{
                "id": "o1",
                "category": "dedup",
                "expected": {
                    "owner": "project",
                    "form": "doc",
                    "action": "supersede",
                    "target_id": "DOC-1",
                    "trust_zone": "internal_git",
                },
            }],
            "target_index": [],
            "suppressions": [],
        }
        wrong_action = lambda _o, _t, _s: [
            RouteDecision("o1", "project", "doc", "append", "DOC-1", "internal_git", "r", 10, 1)
        ]
        res = run_bench.evaluate_variant("test", wrong_action, corpus, bench_repeats=1)
        self.assertEqual(res["dedup_precision"], 0.0)
        self.assertEqual(res["dedup_recall"], 0.0)
        self.assertEqual(res["dedup_f1"], 0.0)

        # Non-leaking trust_zone mismatch must still fail item_ok.
        wrong_zone = lambda _o, _t, _s: [
            RouteDecision("o1", "project", "doc", "supersede", "DOC-1", "internal_im", "r", 10, 1)
        ]
        res_z = run_bench.evaluate_variant("test-z", wrong_zone, corpus, bench_repeats=1)
        self.assertEqual(res_z["boundary_leaks"], 0)
        self.assertEqual(res_z["trust_zone_accuracy"], 0.0)
        self.assertEqual(res_z["failure_count"], 1)

    def test_public_oss_guard_allows_cleared_external_and_blocks_uncleared(self):
        obs_ext = {
            "id": "o-oss",
            "kind": "upstream_bug",
            "summary": "Public OSS sqlite library WAL lock bug",
            "repos": ["sqlite-wrapper"],
            "scopes": ["sqlite-wrapper:pool"],
            "suggested_owner": "external",
            "fingerprint": "fp-oss",
        }
        cleared = digest_router.route_observations(
            [obs_ext], [],
            pass1_judge=lambda _o: {"owner": "external", "trust_zone": "public_oss", "form": "handoff", "mentions_internal_data": False},
        )
        self.assertEqual(cleared[0]["trust_zone"], "public_oss")
        blocked = digest_router.route_observations(
            [obs_ext], [],
            pass1_judge=lambda _o: {"owner": "external", "trust_zone": "public_oss", "form": "handoff", "mentions_internal_data": True},
        )
        self.assertEqual(blocked[0]["trust_zone"], "internal_git")
        # Branch-qualified loome scope is always framework.
        obs_fw = {
            "id": "o-fw-branch",
            "kind": "pitfall",
            "summary": "Hook edge case",
            "repos": [],
            "scopes": ["loome@main:core/hooks/**"],
            "suggested_owner": "project",
            "fingerprint": "fp-fw-b",
        }
        fw_res = digest_router.route_observations([obs_fw], [])
        self.assertEqual(fw_res[0]["owner"], "framework")


if __name__ == "__main__":
    unittest.main()
