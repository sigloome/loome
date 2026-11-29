"""`loome status` and the read-only launcher allows (fake HOME and CODEX_HOME)."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_install import LoomeTestCase  # noqa: E402

READ_ONLY = ("status", "--help", "install --dry-run", "install --user --dry-run")


class StatusTests(LoomeTestCase):
    def setUp(self):
        super().setUp()
        self.env["CODEX_HOME"] = str(self.home / ".codex")

    def test_status_before_and_after_restore(self):
        proc = self.ok(self.loome("status", "--user"))
        self.assertIn("installed: no", proc.stdout)
        self.ok(self.install_user())
        before = self.snapshot(self.home)
        proc = self.ok(self.loome("status"))
        self.assertEqual(before, self.snapshot(self.home))  # reads only
        self.assertIn("installed: yes", proc.stdout)
        self.assertIn("environment: none restored yet", proc.stdout)
        self.assertIn("python3 ~/.loome/install/loome.py doctor", proc.stdout)
        person = self.tmp / "env"
        (person / "environments").mkdir(parents=True)
        (person / "environments/local.json").write_text(json.dumps({"posture": {"permission_mode": "bypass"}}))
        self.ok(self.loome("restore", "--env", "local", "--person", str(person)))
        proc = self.ok(self.loome("status"))
        self.assertIn("environment: local (person extensions: True; posture: permission_mode=bypass)",
                      proc.stdout)
        self.assertIn(f"person layer: {person}", proc.stdout)

    def test_read_only_launcher_commands_are_allowed_on_both_hosts(self):
        self.ok(self.install_user())
        allow = json.loads((self.home / ".claude/settings.json").read_text())["permissions"]["allow"]
        rules = (self.home / ".codex/rules/loome.rules").read_text()
        for cmd in READ_ONLY:
            self.assertIn(f"Bash(python3 ~/.loome/install/loome.py {cmd}:*)", allow)
            words = ", ".join(json.dumps(w) for w in ["python3", "~/.loome/install/loome.py", *cmd.split()])
            self.assertIn(f"pattern=[{words}]", rules)
        self.assertNotIn("Bash(python3 ~/.loome/install/loome.py install:*)", allow)
        self.assertNotIn("Bash(python3 ~/.loome/install/loome.py restore:*)", allow)

    def test_router_tells_agents_to_run_loome_commands_alone(self):
        router = (self.source / "core/router.md").read_text()
        self.assertIn("install/loome.py status", router)
        self.assertIn("trailing `echo $?`", router)
        self.assertIn("except loome's own commands", router)


if __name__ == "__main__":
    unittest.main()
