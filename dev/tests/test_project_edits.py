"""Project-scoped file edits without a prompt, in the local environment only
(用户原话 "Keep, add allow"). Fake HOME and CODEX_HOME."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_install import LoomeTestCase  # noqa: E402

ALLOW = "Edit(./**)"
ASKS = ("Edit(./.claude/**)", "Edit(./.loome/**)", "Edit(./.codex/**)", "Edit(./.mcp.json)",
        "Edit(./**/secrets.env)", "Edit(./**/.env)", "Edit(./**/.ssh/**)",
        "Edit(./**/Library/LaunchAgents/**)", "Edit(./**/.npmrc)")


class ProjectEditTests(LoomeTestCase):
    def setUp(self):
        super().setUp()
        self.codex = self.home / ".codex"
        self.env["CODEX_HOME"] = str(self.codex)
        self.person = self.tmp / "env"
        (self.person / "skills").mkdir(parents=True)
        self.ok(self.install_user())

    def perms(self) -> dict:
        return json.loads((self.home / ".claude/settings.json").read_text())["permissions"]

    def restore(self, env: str):
        return self.loome("restore", "--env", env, "--person", str(self.person))

    def test_local_allows_project_edits_with_asks_and_others_do_not(self):
        self.ok(self.restore("local"))
        perms = self.perms()
        self.assertIn(ALLOW, perms["allow"])
        for rule in ASKS:
            self.assertIn(rule, perms["ask"])
        # loome's secrets file: Edit deny (no Read deny, which Claude Code turns into a
        # Seatbelt denyRead breaking sandboxed loome commands; reads are blocked by secret-guard).
        self.assertIn("Edit(~/.loome/secrets.env)", perms["deny"])
        self.assertNotIn("Read(~/.loome/secrets.env)", perms["deny"])
        self.assertNotIn("Edit", (self.codex / "rules/loome.rules").read_text())
        self.assertIn("project file edits: no prompt for **", self.ok(self.loome("status")).stdout)
        self.ok(self.loome("doctor"))
        before = (self.home / ".claude/settings.json").read_bytes()
        self.ok(self.restore("local"))
        self.assertEqual(before, (self.home / ".claude/settings.json").read_bytes())

        for env in ("colleague", "cloud", "bot"):
            self.ok(self.restore(env))
            perms = self.perms()
            self.assertNotIn(ALLOW, perms["allow"], env)
            self.assertFalse([r for r in perms.get("ask", []) if r.startswith("Edit(")], env)

    def test_a_hand_edited_record_never_allows_edits_elsewhere(self):
        self.ok(self.restore("cloud"))
        path = self.home / ".loome/local/environment.json"
        data = json.loads(path.read_text())
        data["permissions"] = {"files": {"allow": [["edit", "**"]]}}
        path.write_text(json.dumps(data))
        self.ok(self.install_user())
        self.assertNotIn(ALLOW, self.perms()["allow"])

    def test_doctor_reports_the_rule_when_it_is_gone(self):
        self.ok(self.restore("local"))
        path = self.home / ".claude/settings.json"
        data = json.loads(path.read_text())
        data["permissions"]["allow"].remove(ALLOW)
        path.write_text(json.dumps(data))
        proc = self.loome("doctor")
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn(f"pointer missing: .claude/settings.json permissions.allow item '{ALLOW}'",
                      proc.stdout)

    def test_bad_patterns_and_loosening_elsewhere_are_refused(self):
        prof = self.person / "environments"
        prof.mkdir()
        for bad in ("/etc/**", "~/x", "../up/**", "**/../x", "./a", "a b", "!x", "{a,b}"):
            (prof / "local.json").write_text(json.dumps(
                {"permissions": {"files": {"allow": [["edit", bad]]}}}))
            self.assertEqual(self.restore("local").returncode, 2, bad)
        (prof / "local.json").unlink()
        (prof / "cloud.json").write_text(json.dumps(
            {"permissions": {"files": {"allow": [["edit", "**"]]}}}))
        proc = self.restore("cloud")
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("files.allow", proc.stderr)


if __name__ == "__main__":
    unittest.main()
