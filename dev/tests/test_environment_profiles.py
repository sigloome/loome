"""Environment profiles on both hosts: posture, added permission rules, the bot's
owner-run skills, the secrets file on uninstall and the skill kind tag.

A fake HOME and CODEX_HOME per test; nothing touches the real home.
"""

from __future__ import annotations

import json
import os
import sys
import tomllib
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_install import LoomeTestCase  # noqa: E402

BYPASS = {"permission_mode": "bypass", "sandbox": True, "network": True}


class ProfileTestCase(LoomeTestCase):
    def setUp(self):
        super().setUp()
        self.codex = self.home / ".codex"
        self.env["CODEX_HOME"] = str(self.codex)
        self.person = self.tmp / "bob-env"
        (self.person / "skills").mkdir(parents=True)
        self.ok(self.install_user())

    def profile(self, env: str, data: dict) -> None:
        path = self.person / "environments" / f"{env}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))

    def skill(self, name: str, kind: str | None = None) -> None:
        d = self.person / "skills" / name
        d.mkdir(parents=True)
        meta = f"metadata:\n  loome-kind: {kind}\n" if kind else ""
        (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: test\n{meta}---\nbody\n")

    def restore(self, env: str):
        return self.loome("restore", "--env", env, "--person", str(self.person))

    def settings(self) -> dict:
        path = self.home / ".claude/settings.json"
        return json.loads(path.read_text()) if path.is_file() else {}

    def codex_profile(self, env: str) -> Path:
        return self.codex / f"{env}.config.toml"


class PostureTests(ProfileTestCase):
    def test_local_bypass_is_stored_rendered_and_removed(self):
        self.profile("local", {"posture": BYPASS})
        self.ok(self.restore("local"))
        s = self.settings()
        self.assertEqual(s["permissions"]["defaultMode"], "bypassPermissions")
        self.assertIs(s["skipDangerousModePermissionPrompt"], True)
        self.assertIs(s["sandbox"]["enabled"], True)
        prof = tomllib.loads(self.codex_profile("local").read_text())
        self.assertEqual(prof["approval_policy"], "never")
        self.assertEqual(prof["sandbox_mode"], "workspace-write")
        self.assertIs(prof["sandbox_workspace_write"]["network_access"], True)
        # The person layer keeps it: the posture is in the landed env repo copy.
        landed = json.loads((self.home / ".loome/user/environments/local.json").read_text())
        self.assertEqual(landed["posture"]["permission_mode"], "bypass")

        before = (self.home / ".claude/settings.json").read_bytes(), self.codex_profile("local").read_bytes()
        self.ok(self.restore("local"))
        self.assertEqual(before, ((self.home / ".claude/settings.json").read_bytes(),
                                  self.codex_profile("local").read_bytes()))
        self.ok(self.loome("doctor"))

        # Another environment does not inherit it.
        self.ok(self.restore("cloud"))
        self.assertNotIn("defaultMode", self.settings().get("permissions", {}))
        self.assertNotIn("skipDangerousModePermissionPrompt", self.settings())
        self.assertFalse(self.codex_profile("local").exists())
        self.assertFalse(self.codex_profile("cloud").exists())

        self.ok(self.restore("local"))
        self.ok(self.loome("uninstall", "--user"))
        self.assertNotIn("defaultMode", self.settings().get("permissions", {}))
        self.assertFalse(self.codex_profile("local").exists())

    def test_bot_writes_no_posture(self):
        self.profile("local", {"posture": BYPASS})
        self.ok(self.restore("bot"))
        self.assertNotIn("defaultMode", self.settings().get("permissions", {}))
        self.assertEqual(sorted(self.codex.glob("*.config.toml")), [])

    def test_only_local_may_loosen(self):
        self.profile("cloud", {"posture": {"permission_mode": "bypass"}})
        before = self.snapshot(self.home)
        proc = self.restore("cloud")
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("only the 'local' environment", proc.stderr)
        self.assertEqual(before, self.snapshot(self.home))
        for bad in ({"network": True}, {"sandbox": False}, {"permission_mode": "accept-edits"}):
            self.profile("colleague", {"posture": bad})
            self.assertEqual(self.restore("colleague").returncode, 2, bad)

    def test_tighter_posture_anywhere(self):
        self.profile("cloud", {"posture": {"permission_mode": "ask", "sandbox": True, "network": False}})
        self.ok(self.restore("cloud"))
        self.assertEqual(self.settings()["permissions"]["defaultMode"], "default")
        prof = tomllib.loads(self.codex_profile("cloud").read_text())
        self.assertEqual((prof["approval_policy"], prof["sandbox_mode"]), ("on-request", "workspace-write"))
        self.assertIs(prof["sandbox_workspace_write"]["network_access"], False)

    def test_bad_posture_is_refused(self):
        for bad in ({"permission_mode": "yolo"}, {"sandbox": "off"}, {"color": 1}, ["bypass"]):
            self.profile("local", {"posture": bad})
            self.assertEqual(self.restore("local").returncode, 2, bad)

    def test_the_users_own_mode_is_a_conflict(self):
        path = self.home / ".claude/settings.json"
        data = self.settings()
        data.setdefault("permissions", {})["defaultMode"] = "acceptEdits"
        path.write_text(json.dumps(data))
        self.profile("local", {"posture": {"permission_mode": "bypass"}})
        proc = self.restore("local")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("permissions.defaultMode", proc.stdout)
        self.assertEqual(self.settings()["permissions"]["defaultMode"], "acceptEdits")

    def test_a_single_value_conflict_says_already_exists(self):
        path = self.home / ".claude/settings.json"
        data = self.settings()
        data["skipDangerousModePermissionPrompt"] = False
        path.write_text(json.dumps(data))
        self.profile("local", {"posture": {"permission_mode": "bypass"}})
        proc = self.restore("local")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("skipDangerousModePermissionPrompt already exists", proc.stdout)

    def test_person_overrides_single_posture_keys(self):
        self.profile("local", {"posture": {"permission_mode": "accept-edits"}})
        self.ok(self.restore("local"))
        self.assertEqual(self.settings()["permissions"]["defaultMode"], "acceptEdits")
        self.assertNotIn("sandbox", self.settings())
        self.assertNotIn("sandbox_mode", tomllib.loads(self.codex_profile("local").read_text()))


class PermissionLayerTests(ProfileTestCase):
    def test_person_rules_add_to_the_profile_rules(self):
        self.profile("local", {"permissions": {"commands": {"allow": [["make", "test"]],
                                                            "deny": [["curl", "-T"]]}}})
        self.ok(self.restore("local"))
        perms = self.settings()["permissions"]
        self.assertIn("Bash(make test:*)", perms["allow"])
        self.assertIn("Bash(curl:*)", perms["allow"])  # the local profile's own rule stays
        self.assertIn("Bash(curl -T:*)", perms["deny"])

    def test_outside_local_the_person_layer_only_tightens(self):
        for bad in ({"extensions": {"person": True}},
                    {"permissions": {"commands": {"allow": [["curl"]]}}},
                    {"connectors": {"project": True, "person": True}},
                    {"connectors": {"project": True}}, {"connectors": {}}, {"connectors": None},
                    {"permissions": None}, {"extensions": {"person": []}}):
            self.profile("bot", bad)
            before = self.snapshot(self.home)
            proc = self.restore("bot")
            self.assertEqual(proc.returncode, 2, (bad, proc.stdout, proc.stderr))
            self.assertIn("may only tighten", proc.stderr)
            self.assertEqual(before, self.snapshot(self.home))
        self.profile("bot", {"extensions": {"person": False},
                             "permissions": {"commands": {"deny": [["curl"]]}}})
        self.ok(self.restore("bot"))
        self.assertIn("Bash(curl:*)", self.settings()["permissions"]["deny"])

    def test_bad_person_rules_are_refused(self):
        self.profile("local", {"permissions": {"commands": {"allow": ["make"]}}})
        self.assertEqual(self.restore("local").returncode, 2)


class BotOwnerTests(ProfileTestCase):
    def links(self) -> set:
        return {p.name for d in (self.home / ".claude/skills", self.home / ".agents/skills")
                if d.is_dir() for p in d.iterdir()}

    def test_owner_skills_only_for_owner_runs(self):
        self.skill("bob-notes")
        owner = self.home / ".loome/local/owner-run.json"
        self.ok(self.restore("bot"))
        self.assertNotIn("bob-notes", self.links())  # not for every run
        skills = json.loads(owner.read_text())["skills"]
        self.assertEqual(list(skills), ["bob-notes"])
        self.assertTrue((Path(skills["bob-notes"]) / "SKILL.md").is_file())
        self.assertIn("runs you trigger", self.loome("ext", "list").stdout)
        self.ok(self.restore("local"))
        self.assertIn("bob-notes", self.links())
        self.assertFalse(owner.exists())


class SecretsKeptTests(ProfileTestCase):
    def test_uninstall_keeps_the_secrets_file(self):
        path = self.home / ".loome/secrets.env"
        path.write_text("DUMMY_TOKEN=not-a-real-value\n")
        os.chmod(path, 0o600)
        proc = self.ok(self.loome("doctor"))
        self.assertNotIn("secrets.env", proc.stdout)
        before = path.read_bytes()
        self.ok(self.loome("uninstall", "--user"))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)


class SkillKindTests(ProfileTestCase):
    def test_a_person_skill_must_not_claim_another_kind(self):
        self.skill("bob-notes", kind="loome")
        proc = self.restore("local")
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("loome-kind", proc.stderr)
        (self.person / "skills/bob-notes/SKILL.md").write_text(
            "---\nname: bob-notes\ndescription: t\nmetadata:\n  loome-kind: user\n---\n")
        self.ok(self.restore("local"))
        self.assertTrue((self.home / ".claude/skills/bob-notes").is_symlink())


if __name__ == "__main__":
    unittest.main()
