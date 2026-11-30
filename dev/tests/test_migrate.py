"""loome migrate config: host config of a repo -> its .loome/config/.

Synthetic host files only (fake HOME, temp repos); token values are made up.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_install import REPO, LoomeTestCase  # noqa: E402

sys.path.insert(0, str(REPO / "install"))
from loome_install import mcp_config, permissions, secrets  # noqa: E402

FAKE_PAT = "glpat-" + "FAKEFAKEFAKE1234"
FAKE_FIGMA = "figd_" + "FAKEFAKEFAKEFAKE99"
HOME_NPX = "/Users/someone/.nvm/versions/node/v24/bin/npx"

SETTINGS = {
    "permissions": {
        "allow": ["Bash(git status*)", "Bash(make test *)", "Bash(make lint)", "Bash(ssh devbox *)",
                  "Bash(/Users/someone/bin/tool *)", "Bash(npm *)", "Bash(echo $HOME)",
                  "mcp__gitlab__get_merge_request", "mcp__gitlab", "mcp__claude-in-chrome__find",
                  "mcp__other__read", "mcp__0a1b2c3d-1111-2222-3333-444455556666__read",
                  "Read(//Users/someone/notes/**)", "WebFetch(domain:example.com)"],
        "ask": ["Bash(make deploy *)"],
        "deny": ["Bash(make wipe *)", "mcp__gitlab__delete_project"],
        "defaultMode": "acceptEdits",
    },
    "hooks": {"PostToolUse": [{"matcher": "Write", "hooks": [
        {"type": "command", "command": 'sh "$CLAUDE_PROJECT_DIR/tools/post-edit.sh" project/doc-budget.conf'}]}]},
    "model": "some-model",
}
LOCAL = {"permissions": {"allow": ["Bash(make bench *)", "Read(//Users/someone/x/**)"]},
         "enabledMcpjsonServers": ["gitlab"]}
MCP = {"mcpServers": {
    "gitlab": {"type": "stdio", "command": "npx", "args": ["-y", "gitlab-mcp"],
               "env": {"GITLAB_PERSONAL_ACCESS_TOKEN": FAKE_PAT, "GITLAB_API_URL": "https://git.example.invalid"}},
    "figma": {"command": HOME_NPX, "args": ["-y", "figma-mcp", f"--figma-api-key={FAKE_FIGMA}", "--stdio"],
              "env": {"PATH": "/Users/someone/bin:/usr/bin"}},
    "tapd": {"command": "uvx", "args": ["--python", "/Users/someone/.local/python3", "tapd-mcp"],
             "env": {"TAPD_PASSWORD": "", "TAPD_USER": ""}},
}}
CODEX = f"""
approval_policy = "never"

[mcp_servers.gitlab]
command = "{HOME_NPX}"
args = ["-y", "gitlab-mcp"]
startup_timeout_sec = 120
env = {{ GITLAB_PERSONAL_ACCESS_TOKEN = "{FAKE_PAT}", GITLAB_API_URL = "https://git.example.invalid", PATH = "/usr/bin" }}

[mcp_servers.docs]
url = "https://docs.example.invalid/mcp"
bearer_token_env_var = "DOCS_TOKEN"
"""
RULES = '\n'.join(['prefix_rule(pattern=["make", "check"], decision="allow")',
                   'prefix_rule(pattern=["make", "release"], decision="prompt")',
                   'prefix_rule(pattern=["make", ["a", "b"]], decision="allow")'])
BUDGET = "block 200 0 16384 AGENTS.md\n"


class MigrateTestCase(LoomeTestCase):
    def write(self, rel: str, data, base: Path | None = None) -> Path:
        path = (base or self.repo) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data if isinstance(data, str) else json.dumps(data, indent=2))
        return path

    def setUp(self):
        super().setUp()
        self.write(".claude/settings.json", SETTINGS)
        self.write(".claude/settings.local.json", LOCAL)
        self.write(".mcp.json", MCP)
        self.write(".codex/config.toml", CODEX)
        self.write(".codex/rules/team.rules", RULES)
        self.write("project/doc-budget.conf", BUDGET)
        self.cfg = self.repo / ".loome/config"

    def migrate(self, *extra, src: Path | None = None):
        return self.loome("migrate", "config", "--from", str(src or self.repo), *extra)

    def report(self, *extra) -> dict:
        return json.loads(self.ok(self.migrate("--json", *extra)).stdout)

    def items(self, report: dict, section: str) -> list[str]:
        return [i["item"] for i in report[section]]


class MappingTests(MigrateTestCase):
    def test_layers_files_and_secrets(self):
        rep = self.report()
        pol = permissions.check(json.loads((self.cfg / "permissions.json").read_text()), "p")
        # The exact `Bash(make lint)` is not widened into a prefix.
        self.assertEqual(pol["commands"]["allow"], [["make", "check"], ["make", "test"], ["npm"]])
        self.assertEqual(pol["commands"]["ask"], [["make", "deploy"], ["make", "release"]])
        self.assertEqual(pol["commands"]["deny"], [["make", "wipe"]])
        self.assertEqual(pol["tools"]["allow"], [["gitlab", "get_merge_request"]])
        self.assertEqual(pol["tools"]["deny"], [["gitlab", "delete_project"]])
        servers = mcp_config.load_file(self.cfg / "connectors.json", "connectors.json")
        self.assertEqual(sorted(servers), ["docs", "figma", "gitlab", "tapd"])
        self.assertEqual(servers["figma"], {"command": "npx", "args": ["-y", "figma-mcp", "--stdio"],
                                            "env": {"FIGMA_API_KEY": {"secret": "FIGMA_API_KEY"}}})
        self.assertEqual(servers["tapd"]["args"], ["tapd-mcp"])
        self.assertEqual(servers["gitlab"]["env"]["GITLAB_PERSONAL_ACCESS_TOKEN"],
                         {"secret": "GITLAB_PERSONAL_ACCESS_TOKEN"})
        self.assertEqual(servers["docs"], {"url": "https://docs.example.invalid/mcp", "bearer_secret": "DOCS_TOKEN"})
        self.assertEqual(sorted(rep["secrets"]), ["DOCS_TOKEN", "FIGMA_API_KEY",
                                                  "GITLAB_PERSONAL_ACCESS_TOKEN", "TAPD_PASSWORD"])
        written = b"".join(p.read_bytes() for p in self.cfg.iterdir())
        self.assertNotIn(FAKE_PAT.encode(), written)
        self.assertNotIn(FAKE_FIGMA.encode(), written)
        self.assertNotIn(b"/Users/someone", written)
        self.assertTrue((self.cfg / "doc-budget.conf").read_text().endswith(BUDGET))
        # Where everything else went.
        self.assertIn("Bash(git status*)", self.items(rep, "covered"))
        # The local profile no longer holds broad rules (they are the owner's, in the env repo):
        # a project's own `npm *` stays the project's (above).
        self.assertIn("mcp__claude-in-chrome__find", self.items(rep, "covered"))
        self.assertIn("server gitlab", self.items(rep, "covered"))  # Codex's copy, same declaration
        person = self.items(rep, "person")
        for rule in ("Bash(ssh devbox *)", "mcp__other__read", "Bash(make bench *)",
                     "permissions.defaultMode"):  # the mode is the person's posture
            self.assertIn(rule, person)
        machine = self.items(rep, "machine")
        for item in ("Bash(/Users/someone/bin/tool *)", "mcp__0a1b2c3d-1111-2222-3333-444455556666__read",
                     "Read(//Users/someone/notes/**)", "enabledMcpjsonServers",
                     "approval_policy", "server figma: env PATH"):
            self.assertIn(item, machine)
        dropped = self.items(rep, "dropped")
        for item in ("Bash(echo $HOME)", "mcp__gitlab", "WebFetch(domain:example.com)"):
            self.assertIn(item, dropped)
        self.assertTrue(any(i.startswith("hook PostToolUse") for i in dropped))
        self.assertTrue(any("make\", [" in i for i in dropped))  # a Starlark rule loome can't read
        self.assertIn("model", machine)

    def test_dry_run_writes_nothing_and_text_report_has_no_values(self):
        out = self.ok(self.migrate("--dry-run")).stdout
        self.assertFalse((self.repo / ".loome").exists())
        self.assertIn("Secrets to place", out)
        self.assertNotIn(FAKE_PAT, out)
        self.assertNotIn(FAKE_FIGMA, out)

    def test_idempotent(self):
        self.ok(self.migrate())
        before = {p.name: p.read_bytes() for p in self.cfg.iterdir()}
        rep = self.report()
        self.assertEqual({w["action"] for w in rep["written"]}, {"unchanged"})
        self.assertEqual({p.name: p.read_bytes() for p in self.cfg.iterdir()}, before)

    def test_hand_written_config_is_a_conflict(self):
        mine = self.write(".loome/config/connectors.json", {"servers": {}})
        proc = self.migrate()
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertIn("CONFLICT", proc.stdout)
        self.assertEqual(json.loads(mine.read_text()), {"servers": {}})
        self.assertFalse((self.cfg / "permissions.json").exists())

    def test_refuses_an_unnamed_credential_in_args(self):
        mcp = json.loads(json.dumps(MCP))
        mcp["mcpServers"]["gitlab"]["args"].append(FAKE_PAT)
        self.write(".mcp.json", mcp)
        proc = self.migrate()
        self.assertEqual(proc.returncode, 3, proc.stdout)
        self.assertNotIn(FAKE_PAT, proc.stdout)
        self.assertFalse((self.repo / ".loome").exists())

    def test_to_another_repo_and_stale_generated_files_go(self):
        other = self.git_init(self.tmp / "other")
        self.ok(self.loome("migrate", "config", "--from", str(self.repo), "--to", str(other)))
        self.assertTrue((other / ".loome/config/connectors.json").is_file())
        self.assertFalse((self.repo / ".loome").exists())
        for rel in (".mcp.json", ".codex/config.toml"):
            (self.repo / rel).unlink()
        self.ok(self.loome("migrate", "config", "--from", str(self.repo), "--to", str(other)))
        self.assertFalse((other / ".loome/config/connectors.json").exists())

    def test_repo_install_renders_the_migrated_rules(self):
        rep = self.report()
        self.assertIn("next step", self.items(rep, "notes"))
        for rel in (".mcp.json", ".codex/config.toml"):  # the user's next step
            (self.repo / rel).unlink()
        self.ok(self.install_repo())
        allow = json.loads((self.repo / ".claude/settings.json").read_text())["permissions"]["allow"]
        # The repo's own `Bash(make test *)` already says it: no second spelling is added.
        self.assertIn("Bash(make test *)", allow)
        self.assertNotIn("Bash(make test:*)", allow)
        self.assertIn("Bash(make check:*)", allow)
        self.assertIn("mcp__gitlab__get_merge_request", allow)


class ReviewRegressionTests(MigrateTestCase):
    def setUp(self):
        super().setUp()
        for rel in (".claude/settings.local.json", ".codex/rules/team.rules", "project/doc-budget.conf"):
            (self.repo / rel).unlink()

    def test_credentials_in_rules_and_hooks_are_never_written_or_printed(self):
        settings = json.loads(json.dumps(SETTINGS))
        settings["permissions"]["allow"] += [f"Bash(git clone https://oauth2:{FAKE_PAT}@host/x.git:*)",
                                             "Bash(export GL_TOKEN=FAKEsecret12:*)"]
        settings["hooks"]["PreToolUse"] = [{"hooks": [
            {"type": "command", "command": "curl -H 'X-Key: Zk3q9VtP2wX8rL5mN1bC7dQ4' https://h"}]}]
        self.write(".claude/settings.json", settings)
        for flag in ("--json", None):
            proc = self.migrate(*([flag] if flag else []))
            self.assertEqual(proc.returncode, 0, proc.stdout)
            for value in (FAKE_PAT, "FAKEsecret12", "Zk3q9VtP2wX8rL5mN1bC7dQ4"):
                self.assertNotIn(value, proc.stdout)
        written = (self.cfg / "permissions.json").read_text()
        self.assertNotIn("oauth2", written)
        self.assertNotIn("GL_TOKEN", written)

    def test_flag_then_value_and_auth_headers_never_leak(self):
        settings = {"permissions": {"allow": ["Bash(mycli --token FAKEabc123:*)"],
                                    "deny": ["Bash(curl -H Authorization:FAKEzzz9)"]},
                    "hooks": {"PreToolUse": [{"hooks": [
                        {"type": "command", "command": "curl -H 'Authorization: Bearer FAKEbearHook1' -H 'X-Key: FAKEhook2'"}]}]}}
        self.write(".claude/settings.json", settings)
        self.write(".codex/rules/team.rules",
                   'prefix_rule(pattern=["deploy", "--password", "FAKEpw12"], decision="allow")\n')
        self.write(".mcp.json", {"mcpServers": {"h": {"url": "https://h.example.invalid/mcp",
                                                       "headers": {"X-Custom": "FAKEcustomhdr77",
                                                                   "Accept": "application/json"}}}})
        (self.repo / ".codex/config.toml").unlink()
        values = ("FAKEabc123", "FAKEzzz9", "FAKEbearHook1", "FAKEhook2", "FAKEpw12", "FAKEcustomhdr77")
        for flag in ("--json", None):
            proc = self.migrate(*([flag] if flag else []))
            self.assertEqual(proc.returncode, 0, proc.stdout)
            for value in values:
                self.assertNotIn(value, proc.stdout)
        written = b"".join(p.read_bytes() for p in self.cfg.iterdir())
        for value in values:
            self.assertNotIn(value.encode(), written)
        servers = json.loads((self.cfg / "connectors.json").read_text())["servers"]
        self.assertEqual(servers["h"]["headers"]["Accept"], {"value": "application/json"})
        self.assertEqual(servers["h"]["headers"]["X-Custom"], {"secret": "H_X_CUSTOM"})

    def test_codex_decision_after_other_arguments(self):
        self.write(".codex/rules/team.rules",
                   'prefix_rule(pattern=["git", "push"], justification="no pushes", decision="forbidden")\n'
                   'prefix_rule(pattern=["make", "x"], decision = "bogus")\n')
        rep = self.report()
        pol = json.loads((self.cfg / "permissions.json").read_text())
        self.assertNotIn(["git", "push"], pol.get("commands", {}).get("allow", []))
        self.assertNotIn(["make", "x"], pol.get("commands", {}).get("allow", []))
        self.assertIn(["git", "push"], pol["commands"]["deny"])
        self.assertTrue(any("bogus" in i for i in self.items(rep, "dropped")))

    def test_malformed_input_is_exit_2_without_values(self):
        cases = [
            (".mcp.json", {"mcpServers": {"g": {"command": "npx", "args": f"x {FAKE_PAT}"}}}),
            (".mcp.json", {"mcpServers": {"g": {"command": "npx", "env": {"N": 5}}}}),
            (".mcp.json", {"mcpServers": {"g": {"command": "npx", "args": ["a", 3]}}}),
            (".mcp.json", {"mcpServers": ["g"]}),
            (".claude/settings.json", {"permissions": ["Bash(ls)"]}),
        ]
        for rel, data in cases:
            with self.subTest(rel=rel, data=data):
                self.setUp()
                for f in (".codex/config.toml",):
                    (self.repo / f).unlink(missing_ok=True)
                self.write(rel, data)
                proc = self.migrate()
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)
                self.assertNotIn(FAKE_PAT, proc.stdout + proc.stderr)
                self.assertFalse((self.repo / ".loome").exists())

    def test_lost_ask_and_deny_rules_are_a_warning(self):
        settings = {"permissions": {"deny": ["Read(./.env)", "Bash(git push * --force)"],
                                    "ask": ["mcp__other__write"]}}
        self.write(".claude/settings.json", settings)
        rep = self.report()
        lost = self.items(rep, "posture_loss")
        for rule in ("Read(./.env)", "Bash(git push * --force)", "mcp__other__write"):
            self.assertIn(rule, lost)
        self.assertIn("WARNING", self.ok(self.migrate("--dry-run")).stdout)

    def test_secret_names_do_not_merge_two_credentials(self):
        self.write(".mcp.json", {"mcpServers": {
            "gl": {"command": "a", "args": ["--token", "FAKEone1"], "env": {"API_KEY": "FAKEkeyA1"}},
            "fig": {"command": "b", "args": ["--token=FAKEtwo2"], "env": {"API_KEY": "FAKEkeyB2"}},
            "ok": {"command": "c", "args": ["--author", "bob"]}}})
        (self.repo / ".codex/config.toml").unlink()
        rep = self.report()
        names = sorted(rep["secrets"])
        self.assertIn("GL_TOKEN", names)
        self.assertIn("FIG_TOKEN", names)
        self.assertEqual(len([n for n in names if n.endswith("API_KEY")]), 2)
        servers = json.loads((self.cfg / "connectors.json").read_text())["servers"]
        self.assertEqual(servers["ok"]["args"], ["--author", "bob"])

    def test_credentials_under_plain_keys_become_secrets(self):
        self.write(".mcp.json", {"mcpServers": {
            "g": {"command": "a", "env": {"GITLAB_URL": "https://u:FAKEpw99@host"}},
            "h": {"url": "https://h.example.invalid/mcp", "headers": {"X-Custom": "Zk3q9VtP2wX8rL5mN1bC7dQ4"}}}})
        (self.repo / ".codex/config.toml").unlink()
        self.ok(self.migrate())
        written = (self.cfg / "connectors.json").read_text()
        self.assertNotIn("FAKEpw99", written)
        self.assertNotIn("Zk3q9VtP2wX8rL5mN1bC7dQ4", written)


class SecretFlagTests(unittest.TestCase):
    def test_flags_ending_in_a_secret_word_are_caught(self):
        self.assertEqual(secrets.literal_in_args([f"--figma-api-key={FAKE_FIGMA}"]), "--figma-api-key")
        self.assertEqual(secrets.literal_in_args(["--gitlab-token", "x"]), "--gitlab-token")
        self.assertIsNone(secrets.literal_in_args(["--token-file", "path"]))
        self.assertIsNone(secrets.literal_in_args(["--stdio"]))


if __name__ == "__main__":
    unittest.main()
