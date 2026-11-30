"""Tests for automatic feedback chain Step 4: structured review findings JSONL (§5.3)."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DELIVERY_DIR = ROOT / "core" / "delivery-workflow"
sys.path.insert(0, str(DELIVERY_DIR))

import findings  # noqa: E402


class StructuredFindingsTests(unittest.TestCase):
    def test_validate_write_read_and_collect_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            md = base / "req-1" / "review.md"
            md.parent.mkdir(parents=True)
            md.write_text("# Review\n", encoding="utf-8")

            out_path = findings.companion_path(md)
            self.assertEqual(out_path, base / "req-1" / "review.findings.jsonl")

            entries = [
                {
                    "id": "CR-1",
                    "location": "core/foo.py:42",
                    "level": " Must-Fix ",
                    "fixed_here": True,
                    "reusable": False,
                    "summary": "missing boundary\u2028check",
                    "waived_by": None,
                    "reason": "  ",
                },
                {
                    "id": "CK-1a2b3c4d",
                    "location": "core/bar.py:10",
                    "level": "suggestion",
                    "fixed_here": False,
                    "reusable": True,
                    "repo": "loome",
                    "at": "2026-11-30T22:00:00Z",
                    "waived_by": "D-1234abcd",
                    "reason": "deferred to next step",
                    "summary": "x" * 250,
                },
            ]
            findings.write_findings(out_path, entries)
            read_back = findings.read_findings(out_path)
            self.assertEqual(len(read_back), 2)
            self.assertEqual(read_back[0]["level"], "must-fix")
            self.assertEqual(read_back[0]["summary"], "missing boundary\u2028check")
            self.assertNotIn("waived_by", read_back[0])
            self.assertNotIn("reason", read_back[0])
            self.assertEqual(read_back[1]["id"], "CK-1a2b3c4d")
            self.assertEqual(read_back[1]["waived_by"], "D-1234abcd")
            self.assertEqual(read_back[1]["reason"], "deferred to next step")
            self.assertEqual(len(read_back[1]["summary"]), findings.MAX_SUMMARY)

            # Blank lines in JSONL are skipped cleanly.
            with out_path.open("a", encoding="utf-8") as fh:
                fh.write("\n   \n")
            self.assertEqual(len(findings.read_findings(out_path)), 2)

            # Empty findings file is valid (zero-finding review).
            empty = base / "req-2" / "findings.jsonl"
            findings.write_findings(empty, [])
            self.assertEqual(findings.read_findings(empty), [])

            collected, errors = findings.collect_findings(base)
            self.assertEqual(errors, [])
            self.assertEqual(len(collected), 2)
            self.assertEqual(collected[0][0], out_path)

    def test_validation_rejects_invalid_entries_and_atomic_write_preserves_existing(self):
        bad_cases = [
            "not-a-dict",
            {"id": "CR-1"},  # missing required keys
            {"id": "1bad", "location": "a.py:1", "level": "must-fix", "fixed_here": True, "reusable": False},
            {"id": "CR-1", "location": "  ", "level": "must-fix", "fixed_here": True, "reusable": False},
            {"id": "CR-1", "location": "a.py:1", "level": "blocker", "fixed_here": True, "reusable": False},
            {"id": "CR-1", "location": "a.py:1", "level": "must-fix", "fixed_here": "yes", "reusable": False},
            {"id": "CR-1", "location": "a.py:1", "level": "must-fix", "fixed_here": True, "reusable": 1},
            {"id": "CR-1", "location": "a.py:1", "level": "must-fix", "fixed_here": True, "reusable": False, "extra": 1},
            {"id": "CR-1", "location": "a.py:1", "level": "must-fix", "fixed_here": True, "reusable": False, 123: "bad"},
            {"id": "CR-1", "location": "a.py:1", "level": "must-fix", "fixed_here": True, "reusable": False, "summary": 42},
        ]
        for bad in bad_cases:
            with self.assertRaises(findings.FindingError, msg=f"should fail: {bad!r}"):
                findings.validate_finding(bad)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            target = base / "review.findings.jsonl"
            good = [{"id": "CR-1", "location": "a.py:1", "level": "must-fix", "fixed_here": True, "reusable": False}]
            findings.write_findings(target, good)
            before = target.read_text(encoding="utf-8")
            with self.assertRaises(findings.FindingError):
                findings.write_findings(target, [{"id": "CR-1"}])
            self.assertEqual(target.read_text(encoding="utf-8"), before)
            self.assertEqual([p.name for p in base.iterdir()], ["review.findings.jsonl"])

    def test_collect_handles_missing_root_symlinks_and_partial_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            # Missing root returns empty without error.
            self.assertEqual(findings.collect_findings(base / "missing"), ([], []))

            good_path = base / "ok" / "review.findings.jsonl"
            findings.write_findings(good_path, [
                {"id": "CR-1", "location": "a.py:1", "level": "must-fix", "fixed_here": True, "reusable": False}
            ])
            (base / "bad_json.findings.jsonl").write_text("{not json}\n", encoding="utf-8")
            (base / "bad_utf8.findings.jsonl").write_bytes(b"\xff\xfe\xfd\n")
            (base / "bad_schema.findings.jsonl").write_text('{"id": "CR-1"}\n', encoding="utf-8")

            # Symlinked file and symlinked dir are both skipped.
            outside = base / "outside"
            outside.mkdir()
            ext_file = outside / "secret.findings.jsonl"
            findings.write_findings(ext_file, [
                {"id": "TS-1", "location": "b.py:2", "level": "suggestion", "fixed_here": False, "reusable": True}
            ])
            scan_root = base / "scan"
            scan_root.mkdir()
            (scan_root / "good.findings.jsonl").write_text(good_path.read_text(encoding="utf-8"), encoding="utf-8")
            (scan_root / "link.findings.jsonl").symlink_to(ext_file)
            (scan_root / "link_dir").symlink_to(outside)

            with self.assertRaises(findings.FindingError):
                findings.read_findings(scan_root / "link.findings.jsonl")
            scan_items, scan_errors = findings.collect_findings(scan_root)
            self.assertEqual(scan_errors, [])
            self.assertEqual(len(scan_items), 1)

            # Partial errors on base do not abort valid file collection.
            all_items, all_errors = findings.collect_findings(base)
            self.assertGreaterEqual(len(all_items), 2)
            joined = "\n".join(all_errors)
            self.assertIn("invalid JSON", joined)
            self.assertIn("invalid UTF-8", joined)
            self.assertIn("bad_schema.findings.jsonl:1", joined)

    def test_reviewing_changes_skill_and_docs_specify_structured_findings(self):
        skill = (ROOT / "core" / "skills" / "reviewing-changes" / "SKILL.md").read_text(encoding="utf-8")
        proc = (ROOT / "core" / "skills" / "reviewing-changes" / "references" / "review-process.md").read_text(encoding="utf-8")
        std = (ROOT / "core" / "skills" / "reviewing-changes" / "references" / "standards.md").read_text(encoding="utf-8")
        for doc in (skill, proc, std):
            for token in ("findings.jsonl", "fixed_here", "reusable"):
                self.assertIn(token, doc)
        for rid in ("RF-1", "RF-2", "RF-3", "RF-4"):
            self.assertIn(f"| {rid} |", std)


if __name__ == "__main__":
    unittest.main()
