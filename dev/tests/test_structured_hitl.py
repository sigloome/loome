"""Regression tests for structured HITL fields and review_malformed separation (D-743674ba)."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "core" / "delivery-workflow"))

import acceptance  # noqa: E402
from core.handoff import hitl  # noqa: E402
from core.handoff import structured_hitl  # noqa: E402


class StructuredHitlTests(unittest.TestCase):
    def test_extract_review_detail_separates_ops_error_from_must_fix(self):
        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp)
            rev_dir = sr / "local" / "autopilot" / "reviews"
            rev_dir.mkdir(parents=True)
            (rev_dir / "malformed.json").write_text(
                json.dumps({"code": "malformed", "detail": "did not answer with one JSON verdict"}),
                encoding="utf-8",
            )
            (rev_dir / "empty.json").write_text(json.dumps({"code": "empty"}), encoding="utf-8")
            (rev_dir / "must_fix.json").write_text(
                json.dumps({
                    "code": "must_fix",
                    "detail": "4 issues",
                    "verdict": {
                        "must_fix": [
                            {"location": "a.py:12", "issue": "missing guard"},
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
            self.assertEqual(d_mal["must_fix_count"], 0)

            r_empty = {"start_args": {"autopilot": {"review": "local/autopilot/reviews/empty.json"}}}
            d_empty = acceptance._extract_review_detail(r_empty, state_root=sr)
            self.assertEqual(d_empty["status"], "ops_error")
            self.assertEqual(d_empty["code"], "empty")

            r_mf = {"start_args": {"autopilot": {"review": "local/autopilot/reviews/must_fix.json"}}}
            d_mf = acceptance._extract_review_detail(r_mf, state_root=sr)
            self.assertEqual(d_mf["status"], "fail")
            self.assertEqual(d_mf["code"], "must_fix")
            self.assertEqual(d_mf["must_fix_count"], 4)
            self.assertEqual(len(d_mf["must_fix_summary"]), 3)
            self.assertEqual(d_mf["must_fix_summary"][0], "a.py:12: missing guard")
            self.assertIn("4 条必改项", d_mf["reason"])

            self.assertEqual(acceptance._aggregate_status(["pass", "ops_error"]), "ops_error")
            self.assertEqual(acceptance._aggregate_status(["fail", "ops_error"]), "fail")

    def test_open_item_persists_structured_fields_and_redacts_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp)
            item = hitl.open_item(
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
            self.assertEqual(loaded["apply_status"]["code"], "review_malformed")
            self.assertEqual(loaded["apply_status"]["state"], "warning")
            self.assertEqual(loaded["review"]["status"], "ops_error")
            self.assertEqual(len(loaded["git_stats"]), 2)
            self.assertEqual(loaded["git_stats"][0]["repo"], "loome")
            self.assertEqual(loaded["git_stats"][1]["files_changed"], 1)

    def test_authoring_guidelines_present(self):
        self.assertIn("plain human language", hitl.HITL_AUTHORING_GUIDELINES)
        self.assertIn("git_stats", hitl.HITL_AUTHORING_GUIDELINES)
        self.assertIn("denials", structured_hitl.HITL_AUTHORING_GUIDELINES)


if __name__ == "__main__":
    unittest.main()
