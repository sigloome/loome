"""Structural checks for D-42c54d5c: verification surface matches input issue/requirement."""

from pathlib import Path
import re
import sys
import unittest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))

import autopilot  # noqa: E402


class VerificationSurfaceRuleTests(unittest.TestCase):
    def _read(self, rel: str) -> str:
        return (REPO / rel).read_text(encoding="utf-8")

    def _table_row(self, text: str, marker: str) -> str:
        return next(line for line in text.splitlines() if marker in line)

    def test_reviewing_changes_uv1_clause_and_decision_refs(self) -> None:
        text = self._read("core/skills/reviewing-changes/SKILL.md")
        self.assertIn("D-e0db09d7", text)
        self.assertIn("D-42c54d5c", text)
        uv1 = self._table_row(text, "| UV-1 |")
        self.assertIn("| Must-fix |", uv1)
        self.assertIn("UI", uv1)
        self.assertIn("UI not verified", uv1)

    def test_review_process_and_ui_md_reference_decision(self) -> None:
        rp = self._read("core/skills/reviewing-changes/references/review-process.md")
        row = self._table_row(rp, "[ui.md](ui.md)")
        self.assertIn("D-42c54d5c", row)
        ui = self._read("core/skills/reviewing-changes/references/ui.md")
        self.assertIn("D-42c54d5c", ui)
        self.assertIn("UV-1", ui)

    def test_development_process_has_dp11_must_fix_under_verification(self) -> None:
        text = self._read("core/skills/following-development-process/references/development-process.md")
        section = text.split("## Verification and delivery", 1)[1].split("## Merging branches locally", 1)[0]
        dp11 = self._table_row(section, "`DP-11`")
        self.assertIn("D-42c54d5c", dp11)
        self.assertIn("| Must-fix |", dp11)

    def test_feedback_test_first_links_dp11_and_uv1(self) -> None:
        text = self._read("core/skills/following-development-process/references/feedback-test-first.md")
        fb1 = self._table_row(text, "| `FB-1` |")
        fb3 = self._table_row(text, "| `FB-3` |")
        for row in (fb1, fb3):
            self.assertIn("D-42c54d5c", row)
            self.assertIn("DP-11", row)
            self.assertIn("UV-1", row)
            self.assertIn("| Must-fix |", row)

    def test_bug_workflow_step5_references_surface_rule(self) -> None:
        text = self._read("core/delivery-workflow/docs/bug-workflow.md")
        step5 = self._table_row(text, "5. **Implement and verify.**")
        self.assertIn("D-42c54d5c", step5)
        self.assertIn("DP-11", step5)
        self.assertIn("UV-1", step5)
        self.assertIn("red_then_green", step5)

    def test_stages_distinguishes_render_from_design_gates(self) -> None:
        text = self._read("core/delivery-workflow/docs/stages.md")
        line = self._table_row(text, "D-42c54d5c")
        self.assertIn("`render`", line)
        self.assertIn("`ui_basis`", line)
        self.assertIn("`design_check`", line)
        self.assertIn("`proposals`", line)
        self.assertIn("`no_ui_reason`", line)

    def test_test_coverage_rubric_tc3_and_clause_budget(self) -> None:
        text = self._read("core/delivery-workflow/docs/test-coverage-rubric.md")
        tc3 = self._table_row(text, "| TC-3 |")
        self.assertIn("D-42c54d5c", tc3)
        self.assertIn("DP-11", tc3)
        self.assertIn("UV-1", tc3)
        self.assertIn("| Must-fix |", tc3)
        clauses = re.findall(r"^\|\s*(TC|TA)-(\d+)\s*\|", text, re.MULTILINE)
        self.assertLessEqual(len(clauses), 25, f"Expected <= 25 clauses, got {len(clauses)}")

    def test_autopilot_background_prompt_formats_and_references_decision(self) -> None:
        rendered = autopilot.BACKGROUND_PROMPT.format(
            ref="WI-00000001",
            type="bug",
            title="UI button misaligned",
            summary="Summary line.",
        )
        self.assertIn("WI-00000001", rendered)
        self.assertIn("D-42c54d5c", rendered)
        self.assertIn("UI", rendered)
        self.assertIn("`summary` and the final report", rendered)
        self.assertIn("keeping `left: []`", rendered)
        self.assertNotIn("missing UI verification under what is left", rendered)

    def test_skill_line_and_char_budgets(self) -> None:
        for skill_md in (REPO / "core" / "skills").glob("*/SKILL.md"):
            lines = skill_md.read_text(encoding="utf-8").splitlines()
            self.assertLessEqual(len(lines), 200, f"{skill_md} exceeds 200 lines ({len(lines)})")
        fdp = self._read("core/skills/following-development-process/SKILL.md")
        self.assertLessEqual(len(fdp), 8000, f"following-development-process SKILL.md exceeds 8000 chars ({len(fdp)})")


if __name__ == "__main__":
    unittest.main()
