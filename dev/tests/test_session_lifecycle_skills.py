"""Tests for host-neutral session-close / session-cleanup core skills and adapters.

Covers WI-fc047b9e using an isolated fake HOME via LoomeTestCase; never touches
the real home directory.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_install import LoomeTestCase  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
SKILLS = ("session-close", "session-cleanup")
HOST_NAMES_RE = re.compile(r"\b(orca|claude|codex|antigravity|gemini|agy)\b", re.I)
HOSTS = ("orca", "antigravity", "claude-code", "codex")


def _frontmatter(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    m = re.match(r"---\n(.*?)\n---\n", text, re.S)
    return m.group(1) if m else ""


class SessionLifecycleSkillsTests(unittest.TestCase):
    """[WI-fc047b9e] Static contract checks for core skills, router, and guides."""

    def test_core_skills_frontmatter_rubrics_and_router(self):
        router = (REPO / "core/router.md").read_text(encoding="utf-8")
        expected_rubrics = {
            "session-close": [f"SC-{i}" for i in range(1, 9)],
            "session-cleanup": [f"SL-{i}" for i in range(1, 9)],
        }
        for name in SKILLS:
            skill_md = REPO / "core/skills" / name / "SKILL.md"
            self.assertTrue(skill_md.is_file(), f"missing {skill_md}")
            fm = _frontmatter(skill_md)
            self.assertRegex(fm, rf"(?m)^name: {re.escape(name)}$")
            self.assertRegex(fm, r"(?m)^description: \S")
            self.assertRegex(fm, r"(?m)^  loome-kind: loome$")

            text = skill_md.read_text(encoding="utf-8")
            self.assertIn("| ID | Check: passes when | When | Level |", text)
            for cid in expected_rubrics[name]:
                self.assertIn(f"| {cid} |", text)

            self.assertIn(f"| `{name}` |", router)
            row = next(line for line in router.splitlines() if f"| `{name}` |" in line)
            self.assertIsNone(HOST_NAMES_RE.search(row), f"router row for {name} leaks host name: {row}")

        close_text = (REPO / "core/skills/session-close/SKILL.md").read_text(encoding="utf-8")
        for token in ("Clean & Authorized", 'stage != "done"', "pending_dispatch", "hitl list", "git -C <path> log"):
            self.assertIn(token, close_text)
        cleanup_text = (REPO / "core/skills/session-cleanup/SKILL.md").read_text(encoding="utf-8")
        for token in ('stage != "done"', "pending_dispatch", "hitl list"):
            self.assertIn(token, cleanup_text)

    def test_core_skills_are_host_neutral(self):
        for name in SKILLS:
            skill_dir = REPO / "core/skills" / name
            for path in sorted(skill_dir.rglob("*")):
                if not path.is_file() or path.suffix not in (".md", ".py"):
                    continue
                text = path.read_text(encoding="utf-8")
                m = HOST_NAMES_RE.search(text)
                self.assertIsNone(
                    m,
                    f"{path.relative_to(REPO)} must be host-neutral, found {m.group(0)!r}" if m else "",
                )

    def test_adapter_guides_exist_with_verified_guards(self):
        required_tokens = {
            "orca": (
                "$ORCA_AGENT_SESSION_ID",
                "$ORCA_TERMINAL_HANDLE",
                "orca agent show",
                "orca agent list --json",
                "orcaSessionId",
                "mainAgentState",
                "orca terminal list --include-visual-layouts --json",
                "orca terminal close",
                "Self-close warning",
                "orca orchestration worker-list --json",
                "reclaimable",
                "orca orchestration worker-release --dispatch",
                "orca bot chats [--bot <name>] --json",
                "orca bot chats close",
                "chat close",
                "orca worktree rm",
                "orca computer",
            ),
            "antigravity": (
                "$ANTIGRAVITY_LS_ADDRESS",
                "$ANTIGRAVITY_CSRF_TOKEN",
                "$ANTIGRAVITY_CONVERSATION_ID",
                "ListConversations",
                "GetConversation",
                "UpdateConversation",
                "HTTP_STATUS",
                "404",
                "DeleteConversation",
                "agy-sessions",
            ),
            "claude-code": (
                "claude agents --json",
                "claude stop",
                "claude rm",
                "claude purge",
            ),
            "codex": (
                "$CODEX_THREAD_ID",
                "rollout-*.jsonl",
                "adapters/codex/transcripts",
                "codex archive",
                "codex unarchive",
                "codex delete",
            ),
        }
        for host in HOSTS:
            guide = REPO / "adapters" / host / "session_lifecycle" / "guide.md"
            self.assertTrue(guide.is_file(), f"missing {guide}")
            text = guide.read_text(encoding="utf-8")
            for token in required_tokens[host]:
                with self.subTest(host=host, token=token):
                    self.assertIn(token, text)

    def test_session_lifecycle_trigger_benches_pass(self):
        """TA-10/TA-11: rerun dev/bench/skill_triggers when skill descriptions or router rows change."""
        bench = REPO / "dev/bench/skill_triggers"
        for corpus_name, results_name in (
            ("session_close.json", "results_session_close.json"),
            ("session_cleanup.json", "results_session_cleanup.json"),
        ):
            with self.subTest(corpus=corpus_name):
                proc = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        str(bench / "run_bench.py"),
                        "--corpus",
                        str(bench / corpus_name),
                        "--results",
                        str(bench / results_name),
                    ],
                    capture_output=True,
                    text=True,
                )
                report = json.loads(proc.stdout)
                self.assertEqual(report["failures"], [])
                self.assertTrue(report["current"], f"{corpus_name} bench results stale; rerun run_bench.py")
                self.assertTrue(report["pass"])
                self.assertEqual(proc.returncode, 0)


class SessionLifecycleInstallTests(LoomeTestCase):
    """[WI-fc047b9e] Fake-HOME install verification for session-close & session-cleanup."""

    def test_user_install_links_skills_and_passes_doctor(self):
        self.ok(self.install_user())
        root = self.home / ".loome"

        for name in SKILLS:
            for d in (".claude/skills", ".agents/skills"):
                link = self.home / d / name
                self.assertEqual(os.readlink(link), f"../../.loome/core/skills/{name}")
                self.assertTrue((link / "SKILL.md").is_file())
            gemini_link = self.home / ".gemini/config/skills" / name / "SKILL.md"
            self.assertTrue(gemini_link.is_file(), f"missing {gemini_link}")

        for host in HOSTS:
            installed_guide = root / "adapters" / host / "session_lifecycle" / "guide.md"
            self.assertTrue(installed_guide.is_file(), f"missing {installed_guide}")

        doc = self.ok(self.loome("doctor", script=root / "install/loome.py"))
        self.assertIn("user install", doc.stdout)
        self.assertEqual(list(root.rglob("__pycache__")), [])


if __name__ == "__main__":
    unittest.main()
