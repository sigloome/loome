"""Structural guardrails for loome's default-continue / hard-HITL-only stop rules.

Enforces only structural, rubric-ID, link, CLI-protocol, budget, and verbatim-quote
invariants (no natural-language copy or phrase enumerations).
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "hooks"))
import session_rules  # noqa: E402

ASKING_RULE = REPO / "core/rules/asking-the-user.md"
CHANGE_SCOPE_RULE = REPO / "core/rules/change-scope.md"
ROUTER = REPO / "core/router.md"
FDP_SKILL = REPO / "core/skills/following-development-process/SKILL.md"
FDP_REF = REPO / "core/skills/following-development-process/references/development-process.md"
DW_SKILL = REPO / "core/skills/development-workflow/SKILL.md"
DECISIONS_INDEX = REPO / "docs/decisions.md"
DECISIONS_PRINCIPLES = REPO / "docs/decisions/principles-and-process.md"

RUBRIC_HEADER = "| ID | Check: passes when | When | Level |"
ASKING_RULE_LINK = "<loome>/core/rules/asking-the-user.md"

VERBATIM_USER_WORDS = (
    "另外还看看这种情况怎么调整 loome 才能让 agent 直接自动进行，而不是停下来询问，"
    "默认需要在遇到必须 hitl 的地方才停下来，这里应该自动继续，调研测试后直接改到 loome 并应用"
)

HOST_TOOL_NAMES = ("edge-devtools", "antigravity", "run_workflow", "/swarm", "claude", "codex")


class AutonomyRulesTests(unittest.TestCase):
    def test_asking_rule_defines_hitl_rubric_structure(self):
        text = ASKING_RULE.read_text(encoding="utf-8")
        self.assertIn(RUBRIC_HEADER, text)
        for cid in ("HITL-1", "HITL-2", "HITL-3", "HITL-4", "HITL-5", "HITL-6", "HITL-7"):
            self.assertRegex(text, rf"(?m)^\|\s*`?{cid}`?\s*\|")
        self.assertIn("delivery.py personal-main sync", text)
        for tool in HOST_TOOL_NAMES:
            self.assertNotIn(tool, text.lower())

    def test_router_always_on_links_asking_rule_and_stays_host_neutral(self):
        router = ROUTER.read_text(encoding="utf-8")
        always_on = router.split("\n## Always-on rules\n", 1)[1].split("\n## ", 1)[0]
        self.assertIn("](rules/asking-the-user.md)", always_on)
        self.assertIn("delivery.py personal-main sync", always_on)
        for tool in ("edge-devtools", "antigravity", "run_workflow", "/swarm"):
            self.assertNotIn(tool, always_on.lower())

    def test_session_rules_budget_keeps_inline_project_rules_headroom(self):
        rules = session_rules.rules_text(REPO / "core")
        self.assertIsNotNone(rules)
        parallel_line = "Parallelism setting: `max` (from loome's default).\n"
        base = f"{rules}\n{parallel_line}"
        self.assertLessEqual(len(base), session_rules.BUDGET)
        self.assertLessEqual(session_rules.estimated_tokens(base), session_rules.TOKEN_BUDGET)
        # Keep enough token headroom for condensed project rules (~300 tokens) to fit inline.
        realistic_project_rules = (
            "Project rules (from ~/code/proj/.loome/config/rules.md):\n\n"
            + ("- Follow repo conventions and update directory indexes.\n" * 18)
        )
        combined = f"{base}\n{realistic_project_rules}"
        self.assertTrue(
            session_rules.fits(combined),
            f"Combined rules exceeded budget: chars={len(combined)}/{session_rules.BUDGET}, "
            f"tokens={session_rules.estimated_tokens(combined)}/{session_rules.TOKEN_BUDGET}",
        )

    def test_change_scope_links_asking_rule(self):
        text = CHANGE_SCOPE_RULE.read_text(encoding="utf-8")
        self.assertGreaterEqual(text.count(ASKING_RULE_LINK), 2)

    def test_delivery_skills_rubrics_links_and_doc_budget(self):
        fdp = FDP_SKILL.read_text(encoding="utf-8")
        self.assertIn(RUBRIC_HEADER, fdp)
        for cid in ("DP-1", "DP-2", "DP-3"):
            self.assertRegex(fdp, rf"(?m)^\|\s*`?{cid}`?\s*\|")
        self.assertIn(ASKING_RULE_LINK, fdp)
        self.assertIn("delivery.py checks verify", fdp)
        self.assertIn("loome/<username>/master", fdp)
        self.assertLessEqual(len(fdp.splitlines()), 200)
        self.assertLessEqual(len(fdp), 8000)

        fdp_ref = FDP_REF.read_text(encoding="utf-8")
        self.assertIn(ASKING_RULE_LINK, fdp_ref)

        dw = DW_SKILL.read_text(encoding="utf-8")
        self.assertIn(RUBRIC_HEADER, dw)
        for cid in ("DW-1", "DW-2", "DW-3"):
            self.assertRegex(dw, rf"(?m)^\|\s*`?{cid}`?\s*\|")
        self.assertIn(ASKING_RULE_LINK, dw)
        self.assertIn("delivery.py checks verify", dw)
        self.assertIn("delivery.py gate check", dw)
        self.assertIn("delivery.py gate advance", dw)
        self.assertLessEqual(len(dw.splitlines()), 200)
        self.assertLessEqual(len(dw), 8000)

    def test_all_skills_stay_within_200_line_cap(self):
        for path in sorted(REPO.rglob("SKILL.md")):
            lines = len(path.read_text(encoding="utf-8").splitlines())
            with self.subTest(skill=path.relative_to(REPO).as_posix()):
                self.assertLessEqual(lines, 200)

    def test_decision_record_and_index_capture_verbatim_user_words(self):
        section_heading = "## 2026-12-01 (default-continue autonomy: stop only at hard HITL gates)"
        anchor = "decisions/principles-and-process.md#2026-12-01-default-continue-autonomy-stop-only-at-hard-hitl-gates"
        principles = DECISIONS_PRINCIPLES.read_text(encoding="utf-8")
        index = DECISIONS_INDEX.read_text(encoding="utf-8")
        self.assertIn(section_heading, principles)
        section = principles.split(section_heading, 1)[1].split("\n## ", 1)[0]
        self.assertIn("Labels: type=process, scope=loome", section)
        self.assertIn("### 用户原话", section)
        self.assertIn(VERBATIM_USER_WORDS, section)
        self.assertIn(
            f"- 2026-12-01 [process|loome] [default-continue autonomy: stop only at hard HITL gates]({anchor})",
            index,
        )


if __name__ == "__main__":
    unittest.main()
