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

    def test_reviewing_changes_uv1_covers_input_ui_surface(self) -> None:
        text = self._read("core/skills/reviewing-changes/SKILL.md")
        self.assertIn("D-e0db09d7", text)
        self.assertIn("D-42c54d5c", text)
        uv1 = next(line for line in text.splitlines() if line.startswith("| UV-1 |"))
        self.assertIn("input issue", uv1)
        self.assertIn("backend-only", uv1)
        self.assertIn("never substitute", uv1)
        self.assertIn("UI not verified", uv1)
        self.assertIn("| Must-fix |", uv1)

    def test_review_process_ui_trigger_covers_input_surface(self) -> None:
        text = self._read("core/skills/reviewing-changes/references/review-process.md")
        row = next(line for line in text.splitlines() if "[ui.md](ui.md)" in line)
        self.assertIn("D-42c54d5c", row)
        self.assertIn("input issue", row)
        self.assertIn("backend", row)

    def test_development_process_has_dp11_under_verification_and_delivery(self) -> None:
        text = self._read("core/skills/following-development-process/references/development-process.md")
        section = text.split("## Verification and delivery", 1)[1].split("## Merging branches locally", 1)[0]
        self.assertIn("`DP-11`", section)
        self.assertIn("D-42c54d5c", section)
        self.assertIn("Must-fix", section)
        self.assertIn("backend-only", section)
        self.assertIn("never substitute", section)

    def test_feedback_test_first_keeps_ui_verification_required(self) -> None:
        text = self._read("core/skills/following-development-process/references/feedback-test-first.md")
        fb1 = next(line for line in text.splitlines() if "| `FB-1` |" in line)
        fb3 = next(line for line in text.splitlines() if "| `FB-3` |" in line)
        self.assertIn("D-42c54d5c", fb1)
        self.assertIn("DP-11", fb1)
        self.assertIn("UV-1", fb1)
        self.assertIn("does not waive", fb1)
        self.assertIn("DP-11", fb3)
        self.assertIn("UV-1", fb3)

    def test_bug_workflow_step5_requires_reported_surface(self) -> None:
        text = self._read("core/delivery-workflow/docs/bug-workflow.md")
        step5 = next(line for line in text.splitlines() if line.startswith("5. **Implement and verify.**"))
        self.assertIn("D-42c54d5c", step5)
        self.assertIn("DP-11", step5)
        self.assertIn("UV-1", step5)
        self.assertIn("red_then_green", step5)
        self.assertIn("never close", step5)

    def test_stages_no_ui_reason_excludes_ui_raised_inputs(self) -> None:
        text = self._read("core/delivery-workflow/docs/stages.md")
        line = next(ln for ln in text.splitlines() if "`no_ui_reason` does not apply" in ln)
        self.assertIn("D-42c54d5c", line)
        self.assertIn("frontend files", line)

    def test_test_coverage_rubric_tc3_and_clause_budget(self) -> None:
        text = self._read("core/delivery-workflow/docs/test-coverage-rubric.md")
        tc3 = next(line for line in text.splitlines() if line.startswith("| TC-3 |"))
        self.assertIn("D-42c54d5c", tc3)
        self.assertIn("DP-11", tc3)
        self.assertIn("UV-1", tc3)
        clauses = re.findall(r"^\|\s*(TC|TA)-(\d+)\s*\|", text, re.MULTILINE)
        self.assertLessEqual(len(clauses), 25, f"Expected <= 25 clauses, got {len(clauses)}")

    def test_autopilot_background_prompt_enforces_input_surface(self) -> None:
        prompt = autopilot.BACKGROUND_PROMPT
        self.assertIn("D-42c54d5c", prompt)
        self.assertIn("UI/user-visible surface", prompt)
        self.assertIn("backend-only", prompt)
        self.assertIn("what is left", prompt)

    def test_skill_line_and_char_budgets(self) -> None:
        for skill_md in (REPO / "core" / "skills").glob("*/SKILL.md"):
            lines = skill_md.read_text(encoding="utf-8").splitlines()
            self.assertLessEqual(len(lines), 200, f"{skill_md} exceeds 200 lines ({len(lines)})")
        fdp = self._read("core/skills/following-development-process/SKILL.md")
        self.assertLessEqual(len(fdp), 8000, f"following-development-process SKILL.md exceeds 8000 chars ({len(fdp)})")


if __name__ == "__main__":
    unittest.main()
