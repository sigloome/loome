"""A project's .loome/config/permissions.json with a user-level install.

`loome restore --repo CLONE` renders the project layer into clone-local host files:
Claude's .claude/settings.local.json and Codex's .codex/rules/loome.rules. Fake HOME
and CODEX_HOME; temporary clones.
"""

from __future__ import annotations

import json
import sys
import tomllib
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_install import sh  # noqa: E402
from test_restore import GITLAB, RestoreTestCase  # noqa: E402

POLICY = {"commands": {"allow": [["make", "test"]], "ask": [["make", "deploy"]],
                       "deny": [["make", "wipe"]]},
          "tools": {"allow": [["gitlab", "get_merge_request"]]}}


class ClonePermissionTests(RestoreTestCase):
    def setUp(self):
        super().setUp()
        self.ok(self.install_user())
        self.clone = self.make_clone(self.tmp / "proj")
        self.write_json(self.clone / ".loome/config/permissions.json", POLICY)
        sh(self.clone, "git", "add", ".", env=self.env)
        sh(self.clone, "git", "commit", "-qm", "project permissions", env=self.env)
        self.secrets_file()

    def restore_clone(self, env="local"):
        return self.ok(self.restore("--env", env, "--repo", str(self.clone)))

    def claude_local(self) -> dict:
        return json.loads((self.clone / ".claude/settings.local.json").read_text())["permissions"]

    def codex_rules(self) -> str:
        return (self.clone / ".codex/rules/loome.rules").read_text()

    def test_both_hosts_get_the_project_rules_clone_locally(self):
        self.restore_clone()
        perms = self.claude_local()
        # Command allows are not applied in a clone; the project's own connector tools are.
        self.assertEqual(perms["allow"], ["mcp__gitlab__get_merge_request"])
        self.assertEqual(perms["ask"], ["Bash(make deploy:*)"])
        self.assertEqual(perms["deny"], ["Bash(make wipe:*)"])
        self.assertNotIn("additionalDirectories", perms)
        self.assertFalse((self.clone / ".claude/settings.json").exists())
        rules = self.codex_rules()
        self.assertIn('prefix_rule(pattern=["make", "deploy"], decision="prompt")', rules)
        self.assertIn('prefix_rule(pattern=["make", "wipe"], decision="forbidden")', rules)
        self.assertNotIn('"test"', rules)  # a Codex allow would run outside the sandbox
        # None of the generated host files shows up as a change to commit (the marked
        # .gitignore block of a repo with committed .loome/config/ is retention's own).
        status = sh(self.clone, "git", "status", "--porcelain", "--untracked-files=all",
                    env=self.env).stdout.split("\n")
        self.assertEqual([s for s in status if s and not s.endswith(".gitignore")], [])
        # Both hosts load project settings only from trusted folders.
        self.assertTrue(self.claude_state()["projects"][str(self.clone)]["hasTrustDialogAccepted"])
        codex = tomllib.loads((self.home / ".codex/config.toml").read_text())
        self.assertEqual(codex["projects"][str(self.clone)]["trust_level"], "trusted")

    def test_rerun_is_byte_identical_and_user_rules_stay(self):
        local = self.clone / ".claude/settings.local.json"
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_text(json.dumps({"permissions": {"allow": ["Bash(make test:*)", "Bash(ls)"]},
                                     "enabledMcpjsonServers": ["mine"]}))
        self.restore_clone()
        first = local.read_bytes()
        self.restore_clone()
        self.assertEqual(local.read_bytes(), first)
        perms = self.claude_local()
        self.assertEqual(perms["allow"], ["Bash(make test:*)", "Bash(ls)", "mcp__gitlab__get_merge_request"])
        # The user adds a rule after loome's: the next restore leaves the file as it is.
        data = json.loads(local.read_text())
        data["permissions"]["allow"].append("Bash(pwd)")
        local.write_text(json.dumps(data, indent=2) + "\n")
        edited = local.read_bytes()
        self.restore_clone()
        self.assertEqual(local.read_bytes(), edited)
        data["permissions"]["allow"].remove("Bash(pwd)")
        local.write_text(json.dumps(data))
        # The project drops its rules: loome's go, the user's (including the identical one) stay.
        (self.clone / ".loome/config/permissions.json").unlink()
        self.restore_clone()
        data = json.loads(local.read_text())
        self.assertEqual(data["permissions"], {"allow": ["Bash(make test:*)", "Bash(ls)"]})
        self.assertIn("mine", data["enabledMcpjsonServers"])
        self.assertFalse((self.clone / ".codex/rules/loome.rules").exists())

    def test_rules_without_connectors_do_not_trust_the_clone(self):
        self.write_json(self.clone / ".loome/config/connectors.json", {"servers": {}})
        proc = self.restore_clone()
        perms = self.claude_local()
        self.assertNotIn("allow", perms)  # gitlab is not a connector of this clone now
        self.assertEqual(perms["deny"], ["Bash(make wipe:*)"])
        self.assertIn("not applied", proc.stdout)
        state = self.claude_state() if (self.home / ".claude.json").exists() else {}
        self.assertNotIn(str(self.clone), state.get("projects", {}))

    def test_no_tool_allows_for_a_person_connector_of_the_same_name(self):
        person = self.make_person(servers={"gitlab": GITLAB})
        self.ok(self.restore("--env", "local", "--person", str(person), "--repo", str(self.clone)))
        perms = self.claude_local()
        self.assertNotIn("allow", perms)
        self.assertEqual(perms["deny"], ["Bash(make wipe:*)"])

    def test_a_project_cannot_add_a_codex_allow(self):
        self.write_json(self.clone / ".loome/config/permissions.json",
                        {"commands": {"allow": [["python3", "{loome}/install/loome.py"]]}})
        self.restore_clone()
        rules = self.clone / ".codex/rules/loome.rules"
        self.assertFalse(rules.exists() and "allow" in rules.read_text())
        self.assertNotIn("allow", json.loads((self.clone / ".claude/settings.local.json").read_text())
                         .get("permissions", {}) if (self.clone / ".claude/settings.local.json").exists() else {})

    def test_a_tracked_loome_file_is_never_deleted(self):
        self.restore_clone()
        rules = self.clone / ".codex/rules/loome.rules"
        sh(self.clone, "git", "add", "-f", str(rules), env=self.env)
        sh(self.clone, "git", "commit", "-qm", "committed by mistake", env=self.env)
        (self.clone / ".loome/config/permissions.json").unlink()
        proc = self.restore("--env", "local", "--repo", str(self.clone))
        self.assertNotEqual(proc.returncode, 0)
        self.assertTrue(rules.exists())
        self.assertEqual(sh(self.clone, "git", "status", "--porcelain", "--", str(rules),
                            env=self.env).stdout, "")

    def test_someone_elses_codex_rules_file_is_a_conflict(self):
        mine = self.clone / ".codex/rules/loome.rules"
        mine.parent.mkdir(parents=True, exist_ok=True)
        mine.write_text("# mine\n")
        proc = self.restore("--env", "local", "--repo", str(self.clone))
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(mine.read_text(), "# mine\n")

    def test_allow_only_policy_writes_no_codex_file(self):
        self.write_json(self.clone / ".loome/config/permissions.json",
                        {"tools": {"allow": [["gitlab", "get_merge_request"]]}})
        self.restore_clone()
        self.assertFalse((self.clone / ".codex/rules/loome.rules").exists())
        self.assertEqual(self.claude_local()["allow"], ["mcp__gitlab__get_merge_request"])

    def test_a_moved_clone_keeps_its_ownership(self):
        self.restore_clone()
        moved = self.tmp / "moved"
        self.clone.rename(moved)
        self.clone = moved
        (moved / ".loome/config/permissions.json").unlink()
        self.restore_clone()
        self.assertFalse((moved / ".claude/settings.local.json").exists())
        self.assertFalse((moved / ".codex/rules/loome.rules").exists())

    def test_uninstall_takes_the_rules_out(self):
        self.restore_clone()
        self.ok(self.loome("uninstall", "--user"))
        self.assertFalse((self.clone / ".claude/settings.local.json").exists())
        self.assertFalse((self.clone / ".codex/rules/loome.rules").exists())

    def test_a_tracked_local_settings_file_is_a_conflict(self):
        local = self.write_json(self.clone / ".claude/settings.local.json", {"permissions": {}})
        sh(self.clone, "git", "add", "-f", str(local), env=self.env)
        sh(self.clone, "git", "commit", "-qm", "tracked", env=self.env)
        proc = self.restore("--env", "local", "--repo", str(self.clone))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("tracked by git", proc.stdout)
        self.assertEqual(json.loads(local.read_text()), {"permissions": {}})

    def test_bad_project_policy_stops_before_any_write(self):
        self.write_json(self.clone / ".loome/config/permissions.json",
                        {"commands": {"allow": [["make *"]]}})
        proc = self.restore("--env", "local", "--repo", str(self.clone))
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertFalse((self.clone / ".claude/settings.local.json").exists())

    def test_fingerprint_counts_the_clone_rules(self):
        self.restore_clone()
        fp = json.loads(self.ok(self.loome("fingerprint", "--repo", str(self.clone),
                                           script=self.home / ".loome/install/loome.py")).stdout)
        files = fp["repos"][0]["host_files"]
        self.assertIn(".claude/settings.local.json", files)
        self.assertIn(".codex/rules/loome.rules", files)


if __name__ == "__main__":
    unittest.main()
