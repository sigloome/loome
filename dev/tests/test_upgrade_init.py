"""Re-running init over a real install made by an older loome (b544696, before 2026-11-30's
config sync): the user's rules move into the env repo, the second spellings that loome wrote
next to the user's own rules (`Bash(x:*)` beside `Bash(x *)`) go, and nothing is left orphaned.

The old loome is that commit's own source (`git archive`), run in a fake HOME.
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tarfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_init import InitTestCase  # noqa: E402
from test_install import REPO, sh  # noqa: E402
from test_permissions import FIXTURE, parse, spelling_key  # noqa: E402

OLD = "b544696"


class UpgradeFromOldInitTests(InitTestCase):
    def setUp(self):
        super().setUp()
        tar = subprocess.run(["git", "-C", str(REPO), "archive", OLD], capture_output=True)
        if tar.returncode != 0:
            self.skipTest(f"commit {OLD} is not in this clone's history")
        self.old = self.tmp / "old-source"
        with tarfile.open(fileobj=io.BytesIO(tar.stdout)) as t:
            t.extractall(self.old, filter="data")
        # The user's real rule shapes, another tool's startup hook, sandbox keys, bypass.
        rules = [r.replace("<host>", "devbox") for r in FIXTURE["allow"]["loome"] + FIXTURE["allow"]["person"]
                 if r.startswith("Bash(") and r.endswith("*)")]
        self.user = {"permissions": {"allow": rules, "ask": list(FIXTURE["ask"]),
                                     "defaultMode": "bypassPermissions"},
                     "hooks": {"SessionStart": [{"matcher": "startup", "hooks": [
                         {"type": "command", "command": f"node '{self.home}/.tool/entry.mjs' up"}]}]},
                     "sandbox": {"enabled": True, "autoAllowBashIfSandboxed": True}}
        self.settings = self.home / ".claude/settings.json"
        self.settings.parent.mkdir(parents=True)
        self.settings.write_text(json.dumps(self.user, indent=2))
        self.args = ["init", "--to", str(self.target), "--from", str(self.ws),
                     "--drop", "modules/mixed", "--drop", "modules/notes"]

    def keys(self, decision: str) -> list:
        perms = json.loads(self.settings.read_text())["permissions"]
        return [spelling_key(r) for r in perms.get(decision, []) if r.startswith("Bash(")]

    def test_rerun_moves_rules_and_leaves_no_duplicates_or_orphans(self):
        p = self.loome(*self.args, script=self.old / "install/loome.py")
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        # The old install: loome's broad rules next to the user's own spelling of them.
        allow = json.loads(self.settings.read_text())["permissions"]["allow"]
        self.assertIn("Bash(python3:*)", allow)
        self.assertIn("Bash(python3 *)", allow)
        env_repo = self.code / "loome-env"
        old_rules = json.loads((env_repo / "environments/local.json").read_text())["permissions"]
        self.assertLess(len(old_rules["commands"]["allow"]), 5)  # "minus what loome covers"

        p = self.loome(*self.args)  # the new loome, rerun from its checkout
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        # Every user rule is in the env repo, once, and nothing of loome's own is.
        prof = json.loads((env_repo / "environments/local.json").read_text())
        have = [tuple(w) for w in prof["permissions"]["commands"]["allow"]]
        want = {parse(r)[1] for r in self.user["permissions"]["allow"]}
        self.assertEqual(set(have), want)
        self.assertEqual(len(have), len(set(have)))
        self.assertEqual(len(prof["permissions"]["commands"]["ask"]), 3)
        self.assertFalse([w for w in have if "delivery.py" in " ".join(w)])
        self.assertEqual(prof["posture"]["permission_mode"], "bypass")
        self.assertIn("hooks", prof["hosts"]["claude-code"])
        self.assertEqual(sh(env_repo, "git", "status", "--porcelain", env=self.env).stdout, "")
        # The host settings: no rule in two spellings beyond the user's own repeats.
        for decision in ("allow", "ask"):
            k = self.keys(decision)
            theirs = [spelling_key(r) for r in self.user["permissions"][decision]]
            self.assertEqual(len(k) - len(set(k)), len(theirs) - len(set(theirs)), decision)
        allow = json.loads(self.settings.read_text())["permissions"]["allow"]
        self.assertNotIn("Bash(python3:*)", allow)
        for r in self.user["permissions"]["allow"]:
            self.assertIn(r, allow)  # the user's own spelling stays
        # Nothing orphaned: every rule the install records as its own is on disk and wanted.
        record = json.loads((self.home / ".loome/permission-rules.json").read_text())["rules"]
        on_disk = json.loads(self.settings.read_text())
        for f, path, value in record:
            p = self.home / f
            node = json.loads(p.read_text()) if p.is_file() and f.endswith(".json") else None
            for part in path if node is not None else []:
                node = node.get(part, {}) if isinstance(node, dict) else {}
            if node is not None:
                self.assertIn(value, node, (f, path, value))
        self.assertFalse([v for _f, _p, v in record if v in ("Bash(python3:*)", "Bash(npx tsc --noEmit:*)")])
        # ...and every rule on disk is the user's own or one the install records (stale ones
        # would also be doctor problems, below).
        recorded = {v for _f, _p, v in record}
        for decision in ("allow", "ask", "deny"):
            for r in on_disk["permissions"].get(decision, []):
                self.assertTrue(r in recorded or r in self.user["permissions"].get(decision, []), r)
        doc = self.loome("doctor", "--user")
        self.assertEqual(doc.returncode, 0, doc.stdout + doc.stderr)
        self.assertNotIn("differ", doc.stdout)
        self.assertNotIn("not yet synced", doc.stdout)
        # A third run changes nothing.
        before = (env_repo / "environments/local.json").read_bytes(), self.settings.read_bytes()
        self.loome(*self.args)
        self.assertEqual(before, ((env_repo / "environments/local.json").read_bytes(), self.settings.read_bytes()))


if __name__ == "__main__":
    unittest.main()
