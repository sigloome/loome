"""Tests for a user's own extensions (`loome ext`, extensions.py) on both hosts.

A second user ("bob") with a fake HOME and CODEX_HOME adds a skill, hook, rule,
connector and external add-on to their env repo; nothing touches the real home.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_install import LoomeTestCase, sh  # noqa: E402

HOOK = ("import json, os, sys\n"
        "d = json.load(sys.stdin)\n"
        "open(os.path.join(os.environ['LOOME_EXT_STATE'], 'log'), 'a').write(d.get('cwd', '') + '\\n')\n")


class ExtensionsTestCase(LoomeTestCase):
    WITH_CORE_HOOKS = True  # the session-rules hook carries personal rules

    def setUp(self):
        super().setUp()
        self.codex = self.home / ".codex"
        self.env["CODEX_HOME"] = str(self.codex)
        self.person = self.tmp / "bob-env"
        (self.person / "skills").mkdir(parents=True)
        self.src = self.tmp / "src"
        self.src.mkdir()
        self.ok(self.install_user())
        self.ok(self.loome("restore", "--env", "local", "--person", str(self.person)))

    def skill_src(self, name: str) -> Path:
        d = self.src / name
        d.mkdir()
        (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: test\n---\nbody\n")
        return d

    def ext(self, *args):
        return self.loome("ext", *args)

    def links(self) -> tuple[set, set]:
        def names(d: Path) -> set:
            return {p.name for p in d.iterdir()} if d.is_dir() else set()
        return names(self.home / ".claude/skills"), names(self.home / ".agents/skills")

    def hook_commands(self) -> tuple[list, list]:
        def cmds(path: Path) -> list:
            if not path.is_file():
                return []
            data = json.loads(path.read_text())
            return [h["command"] for groups in (data.get("hooks") or {}).values()
                    for g in groups for h in g["hooks"]]
        return cmds(self.home / ".claude/settings.json"), cmds(self.codex / "hooks.json")

    def run_hook(self, command: str, cwd: Path) -> subprocess.CompletedProcess:
        return subprocess.run(["sh", "-c", command], input=json.dumps({"cwd": str(cwd)}),
                              text=True, capture_output=True, env=self.env, cwd=self.outside)

    def session_context(self, cwd: Path) -> str:
        proc = subprocess.run([sys.executable, str(self.home / ".loome/core/hooks/session_rules.py")],
                              input=json.dumps({"cwd": str(cwd)}), text=True,
                              capture_output=True, env=self.env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"] if proc.stdout else ""

    def project(self, deny: list) -> Path:
        repo = self.git_init(self.tmp / "proj")
        cfg = repo / ".loome/config/loome.json"
        cfg.parent.mkdir(parents=True)
        cfg.write_text(json.dumps({"user_extensions": {"deny": deny}}))
        return repo


class SkillTests(ExtensionsTestCase):
    def test_skill_links_into_both_hosts_and_hosts_limits_them(self):
        self.ok(self.ext("add", "skill", "bob-notes", "--from", str(self.skill_src("bob-notes"))))
        self.ok(self.ext("add", "skill", "cx-only", "--from", str(self.skill_src("cx-only")),
                         "--hosts", "codex"))
        self.ok(self.ext("add", "skill", "cc-only", "--from", str(self.skill_src("cc-only")),
                         "--hosts", "claude-code"))
        claude, agents = self.links()
        self.assertTrue({"bob-notes", "cc-only"} <= claude)
        self.assertNotIn("cx-only", claude)
        self.assertTrue({"bob-notes", "cx-only"} <= agents)
        self.assertNotIn("cc-only", agents)
        # Stored in the env repo with a manifest entry, landed in the user install.
        manifest = json.loads((self.person / "extensions.json").read_text())
        self.assertEqual(manifest["extensions"]["cx-only"]["hosts"], ["codex"])
        self.assertTrue((self.home / ".loome/user/skills/bob-notes/SKILL.md").is_file())
        self.ok(self.loome("doctor", script=self.home / ".loome/install/loome.py"))

    def test_disable_enable_and_remove(self):
        self.ok(self.ext("add", "skill", "bob-notes", "--from", str(self.skill_src("bob-notes"))))
        self.ok(self.ext("disable", "bob-notes"))
        self.assertNotIn("bob-notes", self.links()[0] | self.links()[1])
        listed = json.loads(self.ext("list", "--json").stdout)["extensions"]
        self.assertEqual([r["state"] for r in listed if r["name"] == "bob-notes"], ["off"])
        self.ok(self.ext("enable", "bob-notes"))
        self.assertIn("bob-notes", self.links()[0])
        out = self.ok(self.ext("remove", "bob-notes")).stdout
        self.assertIn("ext-removed", out)
        self.assertFalse((self.person / "skills/bob-notes").exists())
        self.assertEqual(list((self.home / ".loome/local/ext-removed").glob("*/skills/bob-notes/SKILL.md"))
                         [0].read_text().splitlines()[1], "name: bob-notes")
        self.assertNotIn("bob-notes", self.links()[0] | self.links()[1])

    def test_name_clash_with_loome_skill_is_refused(self):
        proc = self.ext("add", "skill", "reviewing-changes", "--from",
                        str(self.skill_src("reviewing-changes")))
        self.assertEqual(proc.returncode, 2)
        self.assertIn("a loome skill or hook already has this name", proc.stderr)
        self.assertFalse((self.person / "skills/reviewing-changes").exists())
        # A clash written into the env repo by hand stops restore before it changes anything.
        (self.person / "rules").mkdir()
        (self.person / "rules/session-rules.md").write_text("x\n")
        proc = self.loome("restore", "--env", "local", "--person", str(self.person))
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("session-rules", proc.stderr)

    def test_project_skill_clash_and_deny_are_doctor_warnings(self):
        self.ok(self.ext("add", "skill", "bob-notes", "--from", str(self.skill_src("bob-notes"))))
        repo = self.project(["bob-notes"])
        (repo / ".agents/skills/bob-notes").mkdir(parents=True)
        out = self.ok(self.loome("doctor", cwd=repo, script=self.home / ".loome/install/loome.py")).stdout
        self.assertIn("bob-notes (skill): denied by proj/.loome/config/loome.json", out)
        self.assertIn("proj/.agents/skills/bob-notes has the same name", out)

    def test_bad_manifest_is_refused(self):
        (self.person / "extensions.json").write_text(json.dumps(
            {"extensions": {"x": {"kind": "plugin"}}}))
        proc = self.loome("restore", "--env", "local", "--person", str(self.person))
        self.assertEqual(proc.returncode, 2)
        self.assertIn("kind must be one of", proc.stderr)


class HookAndRuleTests(ExtensionsTestCase):
    def add_hook(self):
        script = self.src / "guard.py"
        script.write_text(HOOK)
        self.ok(self.ext("add", "hook", "bob-guard", "--from", str(script),
                         "--event", "pre_tool_use", "--matcher", "Bash"))
        return self.home / ".loome/local/ext/bob-guard/log"

    def test_hook_is_registered_and_trusted_on_both_hosts(self):
        log = self.add_hook()
        claude, codex = self.hook_commands()
        mine = [c for c in claude if "ext-hook bob-guard" in c]
        self.assertEqual(len(mine), 1)
        self.assertEqual(len([c for c in codex if "ext-hook bob-guard" in c]), 1)
        # Trusted by default (docs/decisions.md 2026-11-28): Codex has a trust record for it.
        state = tomllib.loads((self.codex / "config.toml").read_text())["hooks"]["state"]
        hooks = json.loads((self.codex / "hooks.json").read_text())["hooks"]["PreToolUse"]
        index = next(i for i, g in enumerate(hooks) if "ext-hook bob-guard" in g["hooks"][0]["command"])
        self.assertTrue(any(f"pre_tool_use:{index}:0" in k for k in state), state)
        # It runs, and switches itself off in a project that denies hooks.
        self.assertEqual(self.run_hook(mine[0], self.outside).returncode, 0)
        self.assertEqual(log.read_text().splitlines(), [str(self.outside)])
        repo = self.project(["kind:hook"])
        self.assertEqual(self.run_hook(mine[0], repo).returncode, 0)
        self.assertEqual(len(log.read_text().splitlines()), 1)
        self.ok(self.ext("disable", "bob-guard"))
        self.assertEqual([c for c in self.hook_commands()[0] if "bob-guard" in c], [])

    def test_hook_hosts_limit(self):
        script = self.src / "guard.py"
        script.write_text(HOOK)
        self.ok(self.ext("add", "hook", "cc-guard", "--from", str(script), "--event", "stop",
                         "--hosts", "claude-code"))
        claude, codex = self.hook_commands()
        self.assertTrue(any("cc-guard" in c for c in claude))
        self.assertFalse(any("cc-guard" in c for c in codex))

    def test_rule_reaches_the_session_unless_denied(self):
        rule = self.src / "hi.md"
        rule.write_text("- Always greet Bob.\n")
        self.ok(self.ext("add", "rule", "bob-hi", "--from", str(rule)))
        ctx = self.session_context(self.outside)
        self.assertIn("loome always-on rules", ctx)
        self.assertIn("### bob-hi\n\n- Always greet Bob.", ctx)
        self.assertNotIn("Always greet Bob", self.session_context(self.project(["bob-hi"])))


class ConnectorExternalTests(ExtensionsTestCase):
    def test_connector_is_rendered_for_both_hosts(self):
        server = {"command": "npx", "args": ["bob-mcp"], "env": {"BOB_TOKEN": {"secret": "BOB_TOKEN"}}}
        proc = self.ext("add", "connector", "bob-mcp", "--server", json.dumps(server))
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)  # secret missing, by name
        self.assertIn("MISSING secret BOB_TOKEN", proc.stdout)
        self.assertIn("bob-mcp", json.loads((self.home / ".claude.json").read_text())["mcpServers"])
        self.assertIn("bob-mcp", tomllib.loads((self.codex / "config.toml").read_text())["mcp_servers"])
        bad = self.ext("add", "connector", "leak", "--server",
                       json.dumps({"command": "x", "env": {"API_TOKEN": {"value": "abc"}}}))
        self.assertEqual(bad.returncode, 2)
        self.assertNotIn("leak", json.loads((self.person / "connectors.json").read_text())["servers"])

    def test_external_is_recorded_and_linked_once_recovered(self):
        upstream = self.git_init(self.tmp / "upstream")
        (upstream / "team-skill").mkdir()
        (upstream / "team-skill/SKILL.md").write_text("---\nname: team-skill\ndescription: t\n---\n")
        sh(upstream, "git", "add", ".", env=self.env)
        sh(upstream, "git", "commit", "-qm", "v1", env=self.env)
        ref = sh(upstream, "git", "rev-parse", "HEAD", env=self.env).stdout.strip()
        self.ok(self.ext("add", "external", "team-skill", "--git", str(upstream), "--ref", ref,
                         "--path", "team-skill"))
        self.assertNotIn("team-skill", self.links()[0])
        out = self.loome("doctor", script=self.home / ".loome/install/loome.py").stdout
        self.assertIn("team-skill (external): not recovered; recover with: git clone", out)
        cmd = out.split("recover with: ", 1)[1].splitlines()[0]
        sh(self.outside, "sh", "-c", cmd, env=self.env)  # what the agent does
        self.ok(self.install_user())
        claude, agents = self.links()
        self.assertIn("team-skill", claude)
        self.assertIn("team-skill", agents)
        self.assertNotIn("team-skill", self.loome(
            "doctor", script=self.home / ".loome/install/loome.py").stdout)
        # Moved off the recorded ref: no longer linked, doctor says why.
        dest = self.home / ".loome/local/external/team-skill"
        sh(dest, "git", "config", "user.email", "test@example.invalid", env=self.env)
        sh(dest, "git", "config", "user.name", "loome test", env=self.env)
        (dest / "x").write_text("x")
        sh(dest, "git", "add", ".", env=self.env)
        sh(dest, "git", "commit", "-qm", "local", env=self.env)
        self.ok(self.install_user())
        self.assertNotIn("team-skill", self.links()[0])
        self.assertIn("expected " + ref, self.loome("ext", "list").stdout)


class ReviewFixTests(ExtensionsTestCase):
    def manifest(self, entries: dict) -> None:
        (self.person / "extensions.json").write_text(json.dumps({"extensions": entries}))

    def restore_fails(self, needle: str) -> None:
        proc = self.loome("restore", "--env", "local", "--person", str(self.person))
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn(needle, proc.stderr)

    def test_unsafe_manifest_values_are_refused(self):
        for entry, needle in (
                ({"kind": "hook", "event": "stop", "run": "a$(touch${IFS}PWNED).sh"}, "run must name"),
                ({"kind": "hook", "event": "stop", "run": "a.sh", "timeout": True}, "timeout"),
                ({"kind": "hook", "event": "stop", "run": "a.sh", "matcher": 3}, "matcher"),
                ({"kind": "external", "source": {"git": "x; echo HI", "ref": "abc1234"}}, "source git"),
                ({"kind": "external", "source": {"git": "-uhttps://x", "ref": "abc1234"}}, "source git"),
                ({"kind": "external", "source": {"git": "https://e.x/r.git", "ref": "abc1234",
                                                 "path": "../../../../tmp/evil"}}, "source path")):
            with self.subTest(entry=entry):
                self.manifest({"bad": entry})
                self.restore_fails(needle)
        self.assertFalse((self.outside / "PWNED").exists())

    def test_restore_without_person_does_not_approve_hand_edits(self):
        mine = self.home / ".loome/user/rules/mine.md"
        mine.parent.mkdir(parents=True)
        mine.write_text("- hand made\n")
        self.ok(self.loome("restore", "--env", "local"))
        self.restore_fails("rules/mine.md")
        self.assertTrue(mine.is_file())
        # ext refuses before it touches the env repo.
        proc = self.ext("add", "skill", "bob-notes", "--from", str(self.skill_src("bob-notes")))
        self.assertEqual(proc.returncode, 2)
        self.assertFalse((self.person / "skills/bob-notes").exists())

    def test_disabled_connector_is_not_rendered(self):
        self.ok(self.ext("add", "connector", "foo", "--server", json.dumps({"command": "foo-mcp"})))
        self.assertIn("foo", json.loads((self.home / ".claude.json").read_text())["mcpServers"])
        self.ok(self.ext("disable", "foo"))
        claude = json.loads((self.home / ".claude.json").read_text()) \
            if (self.home / ".claude.json").is_file() else {}
        self.assertNotIn("foo", claude.get("mcpServers", {}))
        codex = self.codex / "config.toml"
        self.assertNotIn("foo", tomllib.loads(codex.read_text()).get("mcp_servers", {})
                         if codex.is_file() else {})

    def test_recover_command_is_quoted(self):
        self.manifest({"team": {"kind": "external", "source": {
            "git": "https://e.x/team.git", "ref": "abc1234", "path": "skills/team"}}})
        self.ok(self.loome("restore", "--env", "local", "--person", str(self.person)))
        out = self.loome("ext", "check").stdout
        self.assertIn("git clone -- https://e.x/team.git ", out)

    def test_external_rule_reaches_the_session_once_recovered(self):
        upstream = self.git_init(self.tmp / "rules-up")
        (upstream / "style.md").write_text("- Team style rule.\n")
        sh(upstream, "git", "add", ".", env=self.env)
        sh(upstream, "git", "commit", "-qm", "v1", env=self.env)
        ref = sh(upstream, "git", "rev-parse", "HEAD", env=self.env).stdout.strip()
        self.ok(self.ext("add", "external", "team-style", "--git", str(upstream), "--ref", ref,
                         "--path", "style.md", "--of", "rule"))
        self.assertNotIn("Team style rule", self.session_context(self.outside))
        cmd = self.loome("ext", "check").stdout.split("recover with: ", 1)[1].splitlines()[0]
        sh(self.outside, "sh", "-c", cmd, env=self.env)
        self.assertIn("### team-style\n\n- Team style rule.", self.session_context(self.outside))
        out = self.ok(self.ext("remove", "team-style")).stdout
        self.assertIn("recovered checkout kept at", out)


class PortabilityTests(ExtensionsTestCase):
    def test_hand_edits_in_the_landed_copy_block_restore(self):
        self.ok(self.ext("add", "skill", "bob-notes", "--from", str(self.skill_src("bob-notes"))))
        hand = self.home / ".loome/user/skills/quick"
        hand.mkdir()
        (hand / "SKILL.md").write_text("---\nname: quick\ndescription: q\n---\n")
        proc = self.loome("restore", "--env", "local", "--person", str(self.person))
        self.assertEqual(proc.returncode, 2)
        self.assertIn("skills/quick/SKILL.md", proc.stderr)
        self.assertTrue((hand / "SKILL.md").is_file())  # nothing was replaced

    def test_bot_environment_keeps_person_skills_for_owner_runs_only(self):
        self.ok(self.ext("add", "skill", "bob-notes", "--from", str(self.skill_src("bob-notes"))))
        self.ok(self.loome("restore", "--env", "bot", "--person", str(self.person)))
        self.assertNotIn("bob-notes", self.links()[0] | self.links()[1])
        owner = json.loads((self.home / ".loome/local/owner-run.json").read_text())
        self.assertIn("bob-notes", owner["skills"])
        self.ok(self.loome("restore", "--env", "local", "--person", str(self.person)))
        self.assertIn("bob-notes", self.links()[0])

    def test_new_machine_gets_the_same_extensions_from_the_env_repo(self):
        self.ok(self.ext("add", "skill", "bob-notes", "--from", str(self.skill_src("bob-notes"))))
        rule = self.src / "hi.md"
        rule.write_text("- hi\n")
        self.ok(self.ext("add", "rule", "bob-hi", "--from", str(rule)))
        other = self.tmp / "machine2"
        other.mkdir()
        env2 = dict(self.env, HOME=str(other), CODEX_HOME=str(other / ".codex"))
        self.ok(self.loome("install", env=env2))
        self.ok(self.loome("restore", "--env", "colleague", "--person", str(self.person), env=env2))
        self.assertTrue((other / ".claude/skills/bob-notes").is_symlink())
        self.assertTrue((other / ".agents/skills/bob-notes").is_symlink())
        # A colleague restoring their own (empty) env repo gets none of bob's.
        third = self.tmp / "colleague"
        third.mkdir()
        (self.tmp / "carol-env").mkdir()
        env3 = dict(self.env, HOME=str(third), CODEX_HOME=str(third / ".codex"))
        self.ok(self.loome("install", env=env3))
        self.ok(self.loome("restore", "--env", "colleague", "--person", str(self.tmp / "carol-env"),
                           env=env3))
        self.assertFalse((third / ".claude/skills/bob-notes").exists())

    def test_uninstall_keeps_the_env_repo_and_landed_copy(self):
        self.ok(self.ext("add", "skill", "bob-notes", "--from", str(self.skill_src("bob-notes"))))
        self.ok(self.loome("uninstall"))
        self.assertTrue((self.person / "skills/bob-notes/SKILL.md").is_file())
        self.assertTrue((self.home / ".loome/user/skills/bob-notes/SKILL.md").is_file())
        self.assertFalse((self.home / ".claude/skills/bob-notes").exists())


if __name__ == "__main__":
    unittest.main()
