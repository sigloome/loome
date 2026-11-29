"""Every always-on rule reaches every session on both hosts, within the hosts' caps.

The rules are the top-level bullets of the "Always-on rules" section of the
installed core/router.md. The session-start hook is run the way each host runs
it: the command registered in ~/.claude/settings.json and $CODEX_HOME/hooks.json,
for a fresh session and after compaction. Claude Code shows the model only a
preview of hook context over 10,000 characters, and Codex caps a hook message at
2,500 tokens by default (core/hooks/session_rules.py). Fake HOME and CODEX_HOME.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "core" / "hooks"))

import session_rules  # noqa: E402
from test_extensions import ExtensionsTestCase  # noqa: E402

CLAUDE_CAP = 10_000
CODEX_TOKEN_CAP = 2_500


def always_on_bullets(router: Path) -> list[str]:
    text = router.read_text(encoding="utf-8")
    section = text.split("\n## Always-on rules", 1)[1].split("\n## ", 1)[0]
    # Top-level bullets and their sub-bullets (e.g. the cases under "When to ask").
    return [line.strip()[2:].strip() for line in section.splitlines()
            if re.match(r"^ {0,4}- ", line)]


class AlwaysOnRulesTests(ExtensionsTestCase):
    def session_start(self, command: str, cwd: Path, source: str) -> str:
        proc = subprocess.run(["sh", "-c", command], input=json.dumps(
            {"cwd": str(cwd), "source": source, "hook_event_name": "SessionStart"}),
            text=True, capture_output=True, env=self.env, cwd=cwd)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]

    def commands(self) -> dict:
        out = {}
        claude = json.loads((self.home / ".claude/settings.json").read_text())
        codex = json.loads((self.codex / "hooks.json").read_text())
        for host, data in (("claude", claude), ("codex", codex)):
            cmds = [h["command"] for g in data["hooks"]["SessionStart"] for h in g["hooks"]
                    if "session_rules.py" in h["command"]]
            self.assertEqual(len(cmds), 1, (host, cmds))
            out[host] = cmds[0]
        return out

    def check(self, cwd: Path) -> None:
        bullets = always_on_bullets(self.home / ".loome/core/router.md")
        self.assertGreaterEqual(len(bullets), 10)
        for host, command in self.commands().items():
            for source in ("startup", "compact"):
                with self.subTest(host=host, source=source):
                    text = self.session_start(command, cwd, source)
                    missing = [b[:60] for b in bullets if b not in text]
                    self.assertEqual(missing, [])
                    self.assertLessEqual(len(text), CLAUDE_CAP)
                    self.assertLessEqual(session_rules.estimated_tokens(text), CODEX_TOKEN_CAP)

    def test_every_bullet_reaches_both_hosts(self):
        self.check(self.outside)

    def test_and_with_a_large_project_file_and_personal_rules(self):
        repo = self.git_init(self.tmp / "proj")
        rules = repo / ".loome/config/rules.md"
        rules.parent.mkdir(parents=True)
        rules.write_text("- 项目规则：每个目录保留索引。 Keep an index per directory.\n" * 900)
        self.assertGreater(len(rules.read_bytes()), 50_000)
        for n in range(3):
            src = self.src / f"r{n}.md"
            src.write_text(f"- Personal rule {n}: always do the thing.\n" * 30)
            self.ok(self.ext("add", "rule", f"bob-r{n}", "--from", str(src)))
        self.check(repo)
        text = self.session_start(self.commands()["claude"], repo, "startup")
        self.assertIn(str(rules), text)  # pointed to, not dropped


if __name__ == "__main__":
    unittest.main()
