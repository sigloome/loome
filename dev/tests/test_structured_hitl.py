"""Regression & decision-table tests for structured HITL fields and review_malformed separation (D-743674ba)."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "core" / "delivery-workflow"))

import acceptance  # noqa: E402
import landscape  # noqa: E402
from core.handoff import hitl  # noqa: E402
from core.handoff import structured_hitl  # noqa: E402



from _legacy_hitl_helper import open_legacy_hitl as _open_legacy_hitl

class StructuredHitlTests(unittest.TestCase):
    def test_clean_int_edge_cases(self):
        self.assertEqual(structured_hitl._clean_int(float("nan")), 0)
        self.assertEqual(structured_hitl._clean_int(float("inf")), 0)
        self.assertEqual(structured_hitl._clean_int(float("-inf")), 0)
        self.assertEqual(structured_hitl._clean_int(True), 0)
        self.assertEqual(structured_hitl._clean_int(False), 0)
        self.assertEqual(structured_hitl._clean_int(-5), 0)
        self.assertEqual(structured_hitl._clean_int("12"), 0)
        self.assertEqual(structured_hitl._clean_int(7.9), 7)

    def test_normalize_apply_status_and_review_decision_table(self):
        r = hitl.redact
        # not_applied alone must NOT be dropped as empty
        na = structured_hitl.normalize_apply_status({"not_applied": True}, r)
        self.assertIsNotNone(na)
        self.assertEqual(na["state"], "not_applied")
        self.assertTrue(na["not_applied"])

        # reasons capped at 10 even when code is prepended
        many = structured_hitl.normalize_apply_status({"code": "review_must_fix", "reasons": [f"r{i}" for i in range(12)]}, r)
        self.assertEqual(len(many["reasons"]), 10)
        self.assertEqual(many["reasons"][0], "review_must_fix")

        # Mixed/uppercase code & reasons deduplicate and map properly
        upper = structured_hitl.normalize_apply_status({"code": "REVIEW_MUST_FIX", "reasons": ["REVIEW_MUST_FIX"]}, r)
        self.assertEqual(upper["code"], "review_must_fix")
        self.assertEqual(upper["reasons"], ["review_must_fix"])
        self.assertTrue(upper["review_must_fix"])
        self.assertEqual(upper["state"], "not_applied")

        # Success codes, self_apply refusal codes, warning codes, raw_state override, reasons-only
        for ok_code in ("ok", "applied", "clean"):
            self.assertEqual(structured_hitl.normalize_apply_status({"code": ok_code}, r)["state"], "applied")
        for ref_code in ("safety_path_requires_human", "check_failed", "check_timeout"):
            st = structured_hitl.normalize_apply_status({"code": ref_code}, r)
            self.assertEqual(st["state"], "not_applied")
            self.assertTrue(st["not_applied"])
        for warn_code in ("safety_paths", "rebase_conflict", "main_not_synced"):
            self.assertEqual(structured_hitl.normalize_apply_status({"code": warn_code}, r)["state"], "warning")
        self.assertEqual(structured_hitl.normalize_apply_status({"code": "clean", "state": "warning"}, r)["state"], "warning")
        ro = structured_hitl.normalize_apply_status({"reasons": ["safety_paths"]}, r)
        self.assertTrue(ro["safety_paths"])
        self.assertEqual(ro["state"], "warning")
        ro_fail = structured_hitl.normalize_apply_status({"reasons": ["check_failed"]}, r)
        self.assertEqual(ro_fail["code"], "check_failed")
        self.assertTrue(ro_fail["not_applied"])
        self.assertEqual(ro_fail["state"], "not_applied")
        ro_multi = structured_hitl.normalize_apply_status({"reasons": ["safety_paths", "check_failed"]}, r)
        self.assertTrue(ro_multi["safety_paths"])
        self.assertTrue(ro_multi["not_applied"])
        self.assertEqual(ro_multi["state"], "not_applied")
        ro_ok_warn = structured_hitl.normalize_apply_status({"code": "ok", "reasons": ["check_failed"]}, r)
        self.assertEqual(ro_ok_warn["state"], "not_applied")

        # normalize_denials preserves kind & path_class, drops missing tool, caps at 50
        den = structured_hitl.normalize_denials([
            {"tool": "Bash", "kind": "permission", "path_class": "outside-path", "source": "hook"},
            {"kind": "missing_tool"},
            "not-a-dict",
            *[{"tool": f"T{i}"} for i in range(60)],
        ], r)
        self.assertEqual(len(den), 50)
        self.assertEqual(den[0]["kind"], "permission")
        self.assertEqual(den[0]["path_class"], "outside-path")
        self.assertEqual(structured_hitl.normalize_denials("bad", r), [])

        # normalize_git_stats validates commits_ahead, drops missing repo, caps at 20
        gs = structured_hitl.normalize_git_stats([
            {"repo": "loome", "commits_ahead": 3, "files_changed": 2, "insertions": 10, "deletions": 1},
            {"repo": "loome-b", "commits_ahead": True},
            {"repo": "loome-c", "commits_ahead": float("nan")},
            {"repo": "loome-d", "commits_ahead": -4},
            {"files_changed": 9},
            *[{"repo": f"r{i}"} for i in range(25)],
        ], r)
        self.assertEqual(len(gs), 20)
        self.assertEqual(gs[0]["commits_ahead"], 3)
        self.assertNotIn("commits_ahead", gs[1])
        self.assertNotIn("commits_ahead", gs[2])
        self.assertEqual(gs[3]["commits_ahead"], 0)
        self.assertEqual(structured_hitl.normalize_git_stats("bad", r), [])

        # Empty / invalid
        self.assertIsNone(structured_hitl.normalize_apply_status({}, r))
        self.assertIsNone(structured_hitl.normalize_apply_status("bad", r))

        # Shared canonical review code classification (bare + review_-prefixed)
        for code in ("malformed", "empty", "quota", "timeout", "unavailable",
                     "review_malformed", "review_empty", "review_quota", "review_timeout", "review_unavailable"):
            rev = structured_hitl.normalize_review({"code": code}, r)
            self.assertEqual(rev["status"], "ops_error", f"expected ops_error for {code}")
            self.assertTrue(rev["reason"], f"expected reason for {code}")
        for code in ("must_fix", "mismatch", "incomplete", "error", "failed", "fail",
                     "review_must_fix", "review_mismatch", "review_incomplete", "review_error", "review_failed"):
            rev = structured_hitl.normalize_review({"code": code}, r)
            self.assertEqual(rev["status"], "fail", f"expected fail for {code}")
        self.assertEqual(structured_hitl.normalize_review({"code": "clean"}, r)["status"], "pass")

        # must_fix_count inferred from must_fix_summary length
        mf = structured_hitl.normalize_review({"code": "must_fix", "must_fix_summary": ["a", "b"]}, r)
        self.assertEqual(mf["must_fix_count"], 2)

    def test_extract_review_detail_and_details_security_and_compatibility(self):
        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp)
            rev_dir = sr / "local" / "autopilot" / "reviews"
            rev_dir.mkdir(parents=True)
            (rev_dir / "malformed.json").write_text(
                json.dumps({"code": "malformed", "detail": "did not answer with one JSON verdict"}),
                encoding="utf-8",
            )
            (rev_dir / "quota.json").write_text(json.dumps({"code": "quota"}), encoding="utf-8")
            (rev_dir / "must_fix.json").write_text(
                json.dumps({
                    "code": "must_fix",
                    "detail": "4 issues token=ghp_1234567890abcdef1234",
                    "verdict": {
                        "must_fix": [
                            {"location": "a.py:12", "issue": "missing guard ghp_1234567890abcdef1234"},
                            {"location": "b.py:44", "issue": "wrong status"},
                            {"location": "c.py:3", "issue": "third issue"},
                            {"location": "d.py:9", "issue": "fourth issue omitted from top 3"},
                        ]
                    },
                }),
                encoding="utf-8",
            )

            r_mal = {"start_args": {"autopilot": {"review": "local/autopilot/reviews/malformed.json"}}}
            d_mal = acceptance._extract_review_detail(r_mal, state_root=sr)
            self.assertEqual(d_mal["status"], "ops_error")
            self.assertEqual(d_mal["code"], "malformed")
            self.assertIn("格式异常", d_mal["reason"])

            # _extract_review_details preserves legacy review_status='fail' while surfacing ops_error in review/review_verdict
            md = acceptance._extract_review_details(r_mal, state_root=sr)
            self.assertEqual(md["review_status"], "fail")
            self.assertEqual(md["review_verdict"], "ops_error")
            self.assertEqual(md["review"]["status"], "ops_error")

            r_quota = {"start_args": {"autopilot": {"review": "local/autopilot/reviews/quota.json"}}}
            self.assertEqual(acceptance._extract_review_detail(r_quota, state_root=sr)["status"], "ops_error")

            r_mf = {"start_args": {"autopilot": {"review": "local/autopilot/reviews/must_fix.json"}}}
            d_mf = acceptance._extract_review_detail(r_mf, state_root=sr)
            self.assertEqual(d_mf["status"], "fail")
            self.assertEqual(d_mf["must_fix_count"], 4)
            self.assertEqual(len(d_mf["must_fix_summary"]), 3)
            self.assertNotIn("ghp_1234567890abcdef1234", d_mf["detail"])
            self.assertNotIn("ghp_1234567890abcdef1234", d_mf["must_fix_summary"][0])

            # Malformed item['review'] dict without 'status' must not raise KeyError
            res_empty = acceptance._extract_review_details({}, item={"review": {}}, state_root=sr)
            self.assertEqual(res_empty["review_status"], "unknown")
            self.assertEqual(res_empty["review"]["status"], "unknown")

            # Unsafe rev_path must NOT leak item['review']
            unsafe_run = {"start_args": {"autopilot": {"review": "../outside.json"}}}
            res_unsafe = acceptance._extract_review_details(
                unsafe_run, item={"review": {"status": "pass", "code": "clean"}}, state_root=sr
            )
            self.assertEqual(res_unsafe["review_status"], "unknown")
            self.assertEqual(res_unsafe["review"]["status"], "unknown")

            # Fallback ops_error status in pre_review stays consistent with review
            fb = acceptance._extract_review_details(
                {"start_args": {"autopilot": {"pre_review": {"review_status": "malformed"}}}},
                state_root=sr,
            )
            self.assertEqual(fb["review_status"], "fail")
            self.assertEqual(fb["review_verdict"], "ops_error")
            self.assertEqual(fb["review"]["status"], "ops_error")

            self.assertEqual(acceptance._aggregate_status(["pass", "ops_error"]), "ops_error")
            self.assertEqual(acceptance._aggregate_status(["pass", "quota"]), "ops_error")
            self.assertEqual(acceptance._aggregate_status(["fail", "ops_error"]), "fail")

    def test_open_item_landscape_group_h4_chain_and_redaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp) / "state"
            fake_home = Path(tmp) / "home"
            fake_home.mkdir(parents=True)
            with patch.object(Path, "home", return_value=fake_home):
                item = _open_legacy_hitl(
                    sr,
                    hitl_type="acceptance_release",
                    title="Structured acceptance check",
                    body="- loome (6b24fe4): ordinary done bullet must not become denial",
                    choices=["accept", "rework"],
                    gate="H4",
                    origin={"kind": "run", "mode": "question", "run_id": "run-123"},
                    denials=[{
                        "tool": "Bash",
                        "denial_class": "HARD_GATE",
                        "source": "policy",
                        "command_prefix": "git push origin main token=ghp_1234567890abcdef",
                    }],
                    apply_status={
                        "state": "warning",
                        "code": "review_malformed",
                        "reason": "评审器未返回合法 JSON",
                        "detail": "see log",
                    },
                    review={
                        "code": "malformed",
                        "reason": "评审器输出格式异常",
                    },
                    git_stats=[
                        {"repo": "loome", "commit": "6b24fe4", "files_changed": 3, "insertions": 40, "deletions": 5},
                        {"repo": "loome-workspace", "commit": "3340e38", "files_changed": 1, "insertions": 2, "deletions": 1},
                    ],
                )
                loaded = hitl.get(sr, item["id"])
                self.assertEqual(len(loaded["denials"]), 1)
                self.assertNotIn("ghp_1234567890abcdef", loaded["denials"][0]["command_prefix"])
                self.assertEqual(loaded["review"]["status"], "ops_error")

                # Verify landscape.snapshot() preserves all 4 structured fields and flows into h4_groups
                snap = landscape.snapshot(sr)
                self.assertEqual(len(snap["hitl"]), 1)
                h = snap["hitl"][0]
                self.assertEqual(len(h["denials"]), 1)
                self.assertEqual(h["apply_status"]["code"], "review_malformed")
                self.assertEqual(h["review"]["status"], "ops_error")
                self.assertEqual(len(h["git_stats"]), 2)
                self.assertEqual(len(snap["h4_groups"]), 1)
                child = snap["h4_groups"][0]["items"][0]
                self.assertEqual(child["review_status"], "fail")
                self.assertEqual(child["review_verdict"], "ops_error")
                self.assertEqual(child["review"]["status"], "ops_error")
                self.assertEqual(snap["h4_groups"][0]["summary"]["review"], "ops_error")

    def test_persisted_verdict_precedence_and_state_root_none_path_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp)
            rev_dir = sr / "local" / "autopilot" / "reviews"
            rev_dir.mkdir(parents=True)
            (rev_dir / "mf.json").write_text(
                json.dumps({"code": "must_fix", "verdict": {"must_fix": [{"location": "x.py:1", "issue": "bug"}]}}),
                encoding="utf-8",
            )
            run = {"start_args": {"autopilot": {"review": "local/autopilot/reviews/mf.json"}}}
            # Persisted must_fix MUST override stale item['review'] claiming pass
            res = acceptance._extract_review_details(
                run, item={"review": {"status": "pass", "code": "clean"}}, state_root=sr
            )
            self.assertEqual(res["review_status"], "fail")
            self.assertEqual(res["review_verdict"], "must_fix")
            self.assertEqual(res["review"]["must_fix_count"], 1)

            # Precedence: item['review'] overrides auto_continue_stopped fallback when no persisted verdict file exists
            stopped_run = {"start_args": {"autopilot": {"auto_continue_stopped": True}}}
            stopped_res = acceptance._extract_review_details(
                stopped_run,
                item={"review": {"code": "malformed", "reason": "评审器输出格式异常"}},
                state_root=sr,
            )
            self.assertEqual(stopped_res["review_verdict"], "ops_error")
            self.assertEqual(stopped_res["review"]["status"], "ops_error")

            # Unsafe relative/absolute rev_path must be rejected even when state_root is None
            for bad_path in ("../../outside.json", "/etc/passwd"):
                bad_run = {"start_args": {"autopilot": {"review": bad_path}}}
                bad_res = acceptance._extract_review_details(
                    bad_run, item={"review": {"status": "pass", "code": "clean"}}, state_root=None
                )
                self.assertEqual(bad_res["review_status"], "unknown")
                self.assertNotIn("review_path", bad_res)


if __name__ == "__main__":
    unittest.main()
