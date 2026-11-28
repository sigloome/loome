"""Permission policy rendering: Claude settings.json rules and Codex rules files.

The parity test checks that loome's rendered allow rules cover every rule the
workspace harness ran with (fixtures/workspace-allow-20261128.json), at the
layer the fixture names. Fake HOME and CODEX_HOME throughout.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_install import LoomeTestCase  # noqa: E402

FIXTURE = json.loads((Path(__file__).resolve().parent / "fixtures/workspace-allow-20261128.json")
                     .read_text())
RULE_RE = re.compile(r"^prefix_rule\(pattern=\[(.*)\], decision=\"(allow|prompt|forbidden)\"\)$")


def parse(rule: str):
    """('cmd', words) for a Bash(...) rule, ('tool', (server, tool)) for an MCP tool rule."""
    if rule.startswith("Bash(") and rule.endswith(")"):
        body = rule[5:-1]
        body = body[:-2] if body.endswith(":*") else body.rstrip("*").rstrip()
        return "cmd", tuple(body.split())
    parts = rule.split("__")
    assert len(parts) == 3 and parts[0] == "mcp", rule
    return "tool", (parts[1], parts[2])


def covered(rule: str, rendered: list[str]) -> bool:
    kind, want = parse(rule)
    for have_kind, have in map(parse, rendered):
        if have_kind != kind:
            continue
        if kind == "tool" and have == want:
            return True
        if kind == "cmd" and want[: len(have)] == have:
            return True
    return False


def codex_rules(path: Path) -> dict:
    out = {"allow": [], "prompt": [], "forbidden": []}
    lines = path.read_text().splitlines()
    for line in lines[1:]:
        m = RULE_RE.match(line)
        assert m, line
        out[m.group(2)].append(tuple(json.loads(f"[{m.group(1)}]")))
    return out


class PermissionTestCase(LoomeTestCase):
    @property
    def codex_home(self) -> Path:
        return self.home / ".codex"  # CODEX_HOME is unset in the tests

    def restore_env(self, env: str):
        return self.ok(self.loome("restore", "--env", env))

    def claude_permissions(self, base: Path | None = None) -> dict:
        return json.loads(((base or self.home) / ".claude/settings.json").read_text())["permissions"]


class ParityTests(PermissionTestCase):
    def test_local_user_rules_cover_the_workspace_allow_list(self):
        self.restore_env("local")
        perms = self.claude_permissions()
        missing = [r for r in FIXTURE["allow"]["loome"] if not covered(r, perms["allow"])]
        self.assertEqual(missing, [])
        # The destructive commands still ask (or are refused outright).
        self.assertEqual([r for r in FIXTURE["ask"] if not covered(r, perms["ask"])], [])
        for words in (["git", "push", "--force"], ["git", "push", "-f"]):
            self.assertIn("Bash(" + " ".join(words) + ":*)", perms["deny"])
        # Person-layer rules are not loome's to add.
        self.assertEqual([r for r in FIXTURE["allow"]["person"] if covered(r, perms["allow"])], [])

    def test_codex_rules_cover_the_workspace_commands(self):
        self.restore_env("local")
        rules = codex_rules(self.codex_home / "rules/loome.rules")
        as_bash = ["Bash(" + " ".join(w) + ":*)" for w in rules["allow"]]
        commands = [r for r in FIXTURE["allow"]["loome"] if r.startswith("Bash(")]
        self.assertEqual([r for r in commands if not covered(r, as_bash)], [])
        prompts = ["Bash(" + " ".join(w) + ":*)" for w in rules["prompt"]]
        self.assertEqual([r for r in FIXTURE["ask"] if not covered(r, prompts)], [])
        self.assertIn(("git", "push", "--force"), rules["forbidden"])

    def test_project_layer_carries_project_connector_tools(self):
        tools = [list(parse(r)[1]) for r in FIXTURE["allow"]["project"]]
        (self.repo / ".loome/config").mkdir(parents=True)
        (self.repo / ".loome/config/permissions.json").write_text(
            json.dumps({"tools": {"allow": tools}}))
        self.ok(self.install_repo())
        perms = self.claude_permissions(self.repo)
        self.assertEqual([r for r in FIXTURE["allow"]["project"] if not covered(r, perms["allow"])], [])
        self.assertNotIn("additionalDirectories", perms)  # .loome is inside the repo
        # Codex has no rules-file form for MCP tools; only commands are rendered.
        self.assertNotIn("mcp", (self.repo / ".codex/rules/loome.rules").read_text())


class LayerTests(PermissionTestCase):
    def test_broad_rules_come_only_from_the_local_environment(self):
        self.ok(self.install_user())
        self.assertNotIn("Bash(python3:*)", self.claude_permissions()["allow"])
        self.restore_env("local")
        self.assertIn("Bash(python3:*)", self.claude_permissions()["allow"])
        self.restore_env("bot")
        perms = self.claude_permissions()
        self.assertNotIn("Bash(python3:*)", perms["allow"])
        self.assertIn("Bash(git status:*)", perms["allow"])
        self.assertNotIn(("python3",), codex_rules(self.codex_home / "rules/loome.rules")["allow"])

    def test_user_install_can_read_its_own_root(self):
        self.ok(self.install_user())
        self.assertEqual(self.claude_permissions()["additionalDirectories"],
                         [str((self.home / ".loome").resolve())])

    def test_user_rules_are_kept_and_loome_rules_removed_on_uninstall(self):
        settings = self.home / ".claude/settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({"permissions": {"allow": ["Bash(git log*)"],
                                                        "ask": ["Bash(make deploy)"]}}))
        self.restore_env("local")
        self.ok(self.loome("uninstall", "--user"))
        self.assertEqual(json.loads(settings.read_text()),
                         {"permissions": {"allow": ["Bash(git log*)"], "ask": ["Bash(make deploy)"]}})
        self.assertFalse((self.codex_home / "rules/loome.rules").exists())

    def test_config_layer_adds_rules_and_bad_policy_is_refused(self):
        cfg = self.home / ".loome/config"
        cfg.mkdir(parents=True)
        (cfg / "permissions.json").write_text(json.dumps(
            {"commands": {"allow": [["make", "test"]], "deny": [["make", "deploy"]]}}))
        self.ok(self.install_user())
        perms = self.claude_permissions()
        self.assertIn("Bash(make test:*)", perms["allow"])
        self.assertIn("Bash(make deploy:*)", perms["deny"])
        (cfg / "permissions.json").write_text(json.dumps({"commands": {"allow": [["make *"]]}}))
        proc = self.install_user()
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("permissions.json", proc.stdout + proc.stderr)


@unittest.skipUnless(shutil.which("codex"), "codex CLI not installed")
class CodexExecpolicyTests(PermissionTestCase):
    def check(self, *cmd) -> str:
        p = subprocess.run(["codex", "execpolicy", "check", "--rules",
                            str(self.codex_home / "rules/loome.rules"), *cmd],
                           capture_output=True, text=True, env=self.env, check=True)
        return json.loads(p.stdout)["decision"]

    def test_real_codex_reads_the_rules(self):
        self.restore_env("local")
        self.assertEqual(self.check("git", "status", "--short"), "allow")
        self.assertEqual(self.check("python3", "x.py"), "allow")
        self.assertEqual(self.check("git", "push", "origin", "main"), "prompt")
        self.assertEqual(self.check("rm", "-rf", "build"), "prompt")
        self.assertEqual(self.check("git", "push", "--force", "origin", "main"), "forbidden")


if __name__ == "__main__":
    unittest.main()
