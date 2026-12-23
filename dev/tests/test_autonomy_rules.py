"""Structural guardrails for loome's default-continue / hard-HITL-only stop rules.

Enforces only structural, rubric-ID, link, CLI-protocol, budget, and verbatim-quote
invariants (no natural-language copy or phrase enumerations).
"""

from __future__ import annotations

import re
import shutil
import sys
import tempfile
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

RUBRIC_HEADER = "| ID | Check: passes when | When | Level |"
ASKING_RULE_LINK = "<loome>/core/rules/asking-the-user.md"

HOST_TOOL_NAMES = ("edge-devtools", "antigravity", "run_workflow", "/swarm", "claude", "codex")


def installed_rules(core: Path) -> str | None:
    """The rules of `core` as the user install words them, so a budget never depends on the checkout's path."""
    text = session_rules.rules_text(core)
    user = session_rules.loome_name(Path.home() / ".loome" / "core")
    return text and text.replace(session_rules.loome_name(core), user, 1)


class AutonomyRulesTests(unittest.TestCase):
    def test_the_measured_rules_do_not_depend_on_the_checkout_path(self):
        # [IT-2e6c51a1] self-apply checks a branch in a temporary worktree with a longer path.
        with tempfile.TemporaryDirectory(prefix="loome-" + "long-path-" * 8) as tmp:
            core = Path(tmp).resolve() / "wt" / "core"
            core.mkdir(parents=True)
            shutil.copy(ROUTER, core / "router.md")
            self.assertEqual(installed_rules(core), installed_rules(REPO / "core"))
            self.assertIn("`<loome>` is `~/.loome`", installed_rules(core))

    def test_asking_rule_defines_hitl_rubric_structure(self):
        text = ASKING_RULE.read_text(encoding="utf-8")
        self.assertIn(RUBRIC_HEADER, text)
        for cid in ("HITL-1", "HITL-2", "HITL-3", "HITL-4", "HITL-5", "HITL-6", "HITL-7", "HITL-8", "HITL-9", "HITL-10"):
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
        rules = installed_rules(REPO / "core")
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
        # [IN-e43f8044] [IT-058b847b] Also keep headroom when hosts inject their longest Host parallelism line.
        hints = [
            f"Host parallelism: {h}\n"
            for cfg in sorted((REPO / "adapters").glob("*/parallelism.json"))
            for mode in session_rules.PARALLELISM
            if (h := session_rules.host_parallelism_hint(mode, cfg.parent.name, REPO / "core"))
        ]
        longest_hint = max(hints, key=session_rules.estimated_tokens, default="")
        hook_project_rules = (
            "Project rules (from ~/.loome/config/rules.md):\n\n"
            + ("- Team rule: keep index files current and link designs before merging.\n" * 13)
        )
        with_host_hint = f"{rules}\nParallelism setting: `conservative` (from ~/.loome/config/loome.json).\n{longest_hint}\n{hook_project_rules}"
        self.assertTrue(
            session_rules.fits(with_host_hint),
            f"Host-hint rules exceeded budget: chars={len(with_host_hint)}/{session_rules.BUDGET}, "
            f"tokens={session_rules.estimated_tokens(with_host_hint)}/{session_rules.TOKEN_BUDGET}",
        )

    def test_change_scope_links_asking_rule(self):
        text = CHANGE_SCOPE_RULE.read_text(encoding="utf-8")
        self.assertGreaterEqual(text.count(ASKING_RULE_LINK), 2)

    def test_shared_development_branches_have_one_rule(self):
        """Fetch and merge before a commit, push after it, and only a branch the user named goes without asking."""
        self.assertIn("references/development-process.md#shared-development-branches", FDP_SKILL.read_text(encoding="utf-8"))
        text = FDP_REF.read_text(encoding="utf-8")
        self.assertNotIn("shared feature or release branches", text)  # the old line gated every shared branch alike
        self.assertIn("[DP-5..DP-8](#shared-development-branches)", text)
        section = text.split("\n## Shared development branches\n", 1)[1].split("\n## ", 1)[0]
        self.assertIn(RUBRIC_HEADER, section)
        rows = {cid: next(ln for ln in section.splitlines() if ln.startswith(f"| `{cid}` |"))
                for cid in ("DP-5", "DP-6", "DP-7", "DP-8")}
        for cid, parts in {"DP-5": ("git fetch", "before the commit", "rerun the affected tests"),
                           "DP-6": ("ask the user", "never drop or overwrite"),
                           "DP-7": ("passed its tests and review", "Never force-push, rewrite pushed history or lose others' commits"),
                           "DP-8": ("the user named this branch", "ordinary pushes to that branch only", "approval of a single push covers that push only", "need their own authorization",
                                    "any other shared branch is asked about first")}.items():
            for part in parts:
                self.assertIn(part, rows[cid])
        self.assertIn("`personal-main sync` and loome's own `self-apply` keep their own rules", section)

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

    def test_hitl_9_no_piggyback_opt_out_and_pending_verification_triage(self):
        # [IN-e43f8044] [IT-058b847b]
        asking = ASKING_RULE.read_text(encoding="utf-8")
        self.assertRegex(asking, r"(?m)^\|\s*`HITL-9`\s*\|.*\|\s*A\s*\|\s*Must-fix\s*\|")
        hitl9_row = next(line for line in asking.splitlines() if line.startswith("| `HITL-9` |"))
        for marker in ("EB-1", "pending-verification", "opt-out", "reversible"):
            self.assertIn(marker, hitl9_row)
        self.assertIn("opt-out", asking.split("## Hard HITL gates vs. auto-continue", 1)[1])

        always_on = ROUTER.read_text(encoding="utf-8").split("\n## Always-on rules\n", 1)[1].split("\n## ", 1)[0]
        self.assertIn("HITL-3..10", always_on)
        self.assertIn("no piggyback", always_on.lower())
        self.assertIn("opt-out", always_on.lower())
        self.assertIn("non-gate review notes", always_on.lower())

        review_skill = (REPO / "core/skills/reviewing-changes/SKILL.md").read_text(encoding="utf-8")
        review_proc = (REPO / "core/skills/reviewing-changes/references/review-process.md").read_text(encoding="utf-8")
        review_std = (REPO / "core/skills/reviewing-changes/references/standards.md").read_text(encoding="utf-8")
        self.assertNotIn("a human decides whether they block", review_proc)
        for doc in (review_skill, review_proc, review_std):
            self.assertIn("HITL-2", doc)
            self.assertIn("HITL-9", doc)
            self.assertIn("pending-verification", doc)
            self.assertIn(ASKING_RULE_LINK, doc)
        pass_cond = review_proc.split("### Pass conditions", 1)[1].split("\n### ", 1)[0]
        self.assertIn("opt-out", pass_cond.lower())
        self.assertIn("EB-3", pass_cond)
        self.assertIn("DR-4", pass_cond)

    def test_hitl_10_asks_every_foreseeable_approval_once_before_the_work(self):
        # [IT-2e6c51a1] D-5ac924b4
        asking = ASKING_RULE.read_text(encoding="utf-8")
        row = next(line for line in asking.splitlines() if line.startswith("| `HITL-10` |"))
        for marker in ("before starting", "one message", "cannot be avoided", "exact", "not listed", "denied",
                       "already authorize", "`self-apply`", "unattended run"):
            self.assertIn(marker, row)
        always_on = ROUTER.read_text(encoding="utf-8").split("\n## Always-on rules\n", 1)[1].split("\n## ", 1)[0]
        self.assertIn("foreseeable", always_on)
        self.assertIn("before starting", always_on)
        delegation = (REPO / "core/rules/delegation.md").read_text(encoding="utf-8")
        self.assertIn("HITL-10", delegation)

    def test_loome_and_loome_env_updates_auto_commit_and_push_rules(self):
        # [IT-1ec315fe] D-f25849c9
        asking = ASKING_RULE.read_text(encoding="utf-8")
        for marker in ("loome-env", "loome.py ext", "loome.py sync", "`self-apply`"):
            self.assertIn(marker, asking)
        always_on = ROUTER.read_text(encoding="utf-8").split("\n## Always-on rules\n", 1)[1].split("\n## ", 1)[0]
        for marker in ("loome-env", "self-apply", "loome.py ext", "loome.py sync"):
            self.assertIn(marker, always_on)



if __name__ == "__main__":
    unittest.main()
