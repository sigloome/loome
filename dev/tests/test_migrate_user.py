"""loome migrate user: the user-level host settings -> the person layer (env repo checkout).

Synthetic host files only (fake HOME, CODEX_HOME in a temp dir); token values are made up.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_install import REPO, LoomeTestCase  # noqa: E402

sys.path.insert(0, str(REPO / "install"))
from loome_install import mcp_config, permissions, restore  # noqa: E402

FAKE_TOKEN = "glpat-" + "FAKEFAKEFAKE1234"
SETTINGS = {
    "permissions": {"allow": ["Bash(make test *)", "Bash(ssh devbox *)", "mcp__gitlab__get_merge_request",
                              "Bash(git status*)", "Bash(npm *)"],
                    "deny": ["Bash(make wipe *)"], "defaultMode": "bypassPermissions"},
    "skipDangerousModePermissionPrompt": True,
    "sandbox": {"enabled": False},
}
CLAUDE_JSON = {"mcpServers": {
    "gitlab": {"type": "stdio", "command": "npx", "args": ["-y", "gitlab-mcp"],
               "env": {"GITLAB_PERSONAL_ACCESS_TOKEN": FAKE_TOKEN, "GITLAB_API_URL": "https://git.example.invalid"}},
    "docs": {"type": "http", "url": "https://docs.example.invalid/mcp"},
}, "projects": {}}
CODEX = """
approval_policy = "on-request"
sandbox_mode = "workspace-write"

[sandbox_workspace_write]
network_access = true

[mcp_servers.search]
command = "npx"
args = ["-y", "search-mcp"]
"""


class MigrateUserTests(LoomeTestCase):
    def setUp(self):
        super().setUp()
        self.codex = self.tmp / "codex-home"
        self.env["CODEX_HOME"] = str(self.codex)
        self.env.pop("CLAUDE_CONFIG_DIR", None)
        self.write(self.home / ".claude/settings.json", SETTINGS)
        self.write(self.home / ".claude.json", CLAUDE_JSON)
        self.write(self.codex / "config.toml", CODEX)
        self.write(self.codex / "rules/mine.rules",
                   'prefix_rule(pattern=["make", "release"], decision="prompt")\n')
        self.person = self.tmp / "env-repo"
        self.person.mkdir()

    def write(self, path: Path, data) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data if isinstance(data, str) else json.dumps(data, indent=2))

    def migrate(self, *extra):
        return self.loome("migrate", "user", "--to", str(self.person), *extra)

    def files(self) -> dict:
        return {p.relative_to(self.person).as_posix(): p.read_bytes()
                for p in sorted(self.person.rglob("*")) if p.is_file()}

    def test_writes_posture_rules_and_connectors(self):
        proc = self.ok(self.migrate())
        files = self.files()
        self.assertEqual(sorted(files), ["connectors.json", "environments/local.json"])
        profile = json.loads(files["environments/local.json"])
        # The stricter value wins a clash: Codex's "ask" over Claude's bypass, Codex's sandbox over
        # Claude's disabled one; network comes from Codex only.
        self.assertEqual(profile["posture"], {"permission_mode": "ask", "sandbox": True, "network": True})
        pol = permissions.check(profile["permissions"], "p")
        self.assertIn(["make", "test"], pol["commands"]["allow"])
        self.assertIn(["ssh", "devbox"], pol["commands"]["allow"])  # the person's own, no host-alias split
        self.assertIn(["make", "release"], pol["commands"]["ask"])
        self.assertEqual(pol["commands"]["deny"], [["make", "wipe"]])
        self.assertEqual(pol["tools"]["allow"], [["gitlab", "get_merge_request"]])
        self.assertNotIn(["python3"], pol["commands"]["allow"])  # not one of the user's rules
        # Every rule of the user's is the user's, also one loome's own policy has too.
        self.assertIn(["git", "status"], pol["commands"]["allow"])
        self.assertIn(["npm"], pol["commands"]["allow"])
        servers = mcp_config.load_file(self.person / "connectors.json", "connectors.json")
        self.assertEqual(sorted(servers), ["docs", "gitlab", "search"])
        self.assertEqual(servers["gitlab"]["env"]["GITLAB_PERSONAL_ACCESS_TOKEN"],
                         {"secret": "GITLAB_PERSONAL_ACCESS_TOKEN"})
        self.assertEqual(servers["docs"], {"url": "https://docs.example.invalid/mcp"})
        self.assertNotIn(FAKE_TOKEN.encode(), b"".join(files.values()))
        self.assertNotIn(FAKE_TOKEN, proc.stdout + proc.stderr)
        self.assertIn("permission_mode", proc.stdout)
        restore.check_person(self.person)  # the layer restore accepts

    def test_lossy_codex_values_are_dropped_not_loosened(self):
        self.write(self.home / ".claude/settings.json", {"permissions": {"allow": []}})
        self.write(self.codex / "config.toml", 'approval_policy = "untrusted"\nsandbox_mode = "read-only"\n'
                   '[sandbox_workspace_write]\nnetwork_access = true\n')
        proc = self.ok(self.migrate())
        self.assertNotIn("posture", json.loads((self.person / "environments/local.json").read_text()))
        self.assertIn("untrusted", proc.stdout)
        self.assertIn("read-only", proc.stdout)

    def test_restore_on_the_same_machine_after_capture_has_no_conflict(self):
        self.write(self.codex / "config.toml", 'approval_policy = "never"\nsandbox_mode = "danger-full-access"\n')
        self.ok(self.loome("install"))
        self.ok(self.migrate())
        self.write(self.home / ".claude.json", {"projects": {}})  # the report's next step: servers moved
        proc = self.loome("restore", "--env", "local", "--person", str(self.person))
        self.assertIn(proc.returncode, (0, 3), proc.stdout + proc.stderr)
        self.assertNotIn("CONFLICT", proc.stdout)
        settings = json.loads((self.home / ".claude/settings.json").read_text())
        self.assertEqual(settings["permissions"]["defaultMode"], "bypassPermissions")
        # The user's own setting stays theirs: uninstall leaves it.
        self.ok(self.loome("uninstall", "--user"))
        settings = json.loads((self.home / ".claude/settings.json").read_text())
        self.assertEqual(settings["permissions"]["defaultMode"], "bypassPermissions")

    def test_a_new_machine_restores_the_captured_settings(self):
        self.ok(self.migrate())
        other = self.tmp / "machine2"
        other.mkdir()
        env2 = dict(self.env, HOME=str(other), CODEX_HOME=str(other / ".codex"))
        self.ok(self.loome("install", env=env2))
        proc = self.loome("restore", "--env", "local", "--person", str(self.person), env=env2)
        self.assertIn(proc.returncode, (0, 3), proc.stdout + proc.stderr)  # 3: secrets not on it yet
        settings = json.loads((other / ".claude/settings.json").read_text())
        self.assertEqual(settings["permissions"]["defaultMode"], "default")  # the stricter "ask"
        self.assertIn("Bash(make test:*)", settings["permissions"]["allow"])
        self.assertIn("Bash(npm:*)", settings["permissions"]["allow"])  # from the env repo
        self.assertNotIn("Bash(curl:*)", settings["permissions"]["allow"])  # not loome's any more
        self.assertTrue((other / ".codex/local.config.toml").is_file())

    def test_second_run_is_byte_identical(self):
        self.ok(self.migrate())
        first = self.files()
        rep = json.loads(self.ok(self.migrate("--json")).stdout)
        self.assertEqual(self.files(), first)
        self.assertEqual({w["action"] for w in rep["written"]}, {"unchanged"})

    def test_dry_run_writes_nothing(self):
        proc = self.ok(self.migrate("--dry-run"))
        self.assertEqual(self.files(), {})
        self.assertIn("dry run", proc.stdout)
        self.assertNotIn(FAKE_TOKEN, proc.stdout)

    def test_an_existing_env_repo_gets_this_machines_items_added(self):
        # Another machine's connector stays; this machine's are added; the diff is shown.
        theirs = {"servers": {"wiki": {"url": "https://wiki.example.invalid/mcp"}}}
        self.write(self.person / "connectors.json", theirs)
        proc = self.ok(self.migrate())
        servers = mcp_config.load_file(self.person / "connectors.json", "connectors.json")
        self.assertEqual(sorted(servers), ["docs", "gitlab", "search", "wiki"])
        self.assertIn("+ servers.docs", proc.stdout)

    def test_a_conflict_is_never_settled_silently(self):
        theirs = {"posture": {"permission_mode": "bypass"},
                  "permissions": {"commands": {"allow": [["make", "other"]]}}}
        self.write(self.person / "environments/local.json", theirs)
        before = (self.person / "environments/local.json").read_bytes()
        proc = self.migrate()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("CONFLICT", proc.stdout)
        self.assertIn("~ posture.permission_mode: repo \"bypass\", this machine \"ask\"", proc.stdout)
        self.assertEqual((self.person / "environments/local.json").read_bytes(), before)
        self.assertFalse((self.person / "connectors.json").exists())  # nothing else written either
        # theirs keeps the repo's value and still adds this machine's rules.
        self.ok(self.migrate("--strategy", "theirs"))
        prof = json.loads((self.person / "environments/local.json").read_text())
        self.assertEqual(prof["posture"]["permission_mode"], "bypass")
        self.assertIn(["make", "other"], prof["permissions"]["commands"]["allow"])
        self.assertIn(["make", "test"], prof["permissions"]["commands"]["allow"])

    def test_replace_and_mine(self):
        self.write(self.person / "environments/local.json",
                   {"posture": {"permission_mode": "bypass"},
                    "permissions": {"commands": {"allow": [["make", "other"]]}}})
        self.ok(self.migrate("--strategy", "mine"))
        prof = json.loads((self.person / "environments/local.json").read_text())
        self.assertEqual(prof["posture"]["permission_mode"], "ask")
        self.assertIn(["make", "other"], prof["permissions"]["commands"]["allow"])  # kept: added elsewhere
        self.ok(self.migrate("--replace"))
        prof = json.loads((self.person / "environments/local.json").read_text())
        self.assertNotIn(["make", "other"], prof["permissions"]["commands"]["allow"])

    def test_a_rule_removed_here_leaves_the_env_repo_but_others_stay(self):
        self.ok(self.migrate())  # the base: what this machine wrote
        self.ok(self.loome("install"))  # the base lives in the user install's state root
        self.ok(self.migrate())
        prof = self.person / "environments/local.json"
        data = json.loads(prof.read_text())
        data["permissions"]["commands"]["allow"].append(["make", "from-laptop"])  # another machine
        self.write(prof, data)
        settings = json.loads((self.home / ".claude/settings.json").read_text())
        settings["permissions"]["allow"].remove("Bash(npm *)")
        self.write(self.home / ".claude/settings.json", settings)
        self.ok(self.migrate())
        allow = json.loads(prof.read_text())["permissions"]["commands"]["allow"]
        self.assertNotIn(["npm"], allow)  # removed on this machine since it wrote it
        self.assertIn(["make", "from-laptop"], allow)  # another machine's stays

    def test_unmapped_mode_is_reported_not_written(self):
        self.write(self.home / ".claude/settings.json", {"permissions": {"defaultMode": "plan"}})
        rep = json.loads(self.ok(self.migrate("--json")).stdout)
        self.assertIn("permissions.defaultMode", [i["item"] for i in rep["dropped"]])
        profile = json.loads((self.person / "environments/local.json").read_text())
        self.assertEqual(profile["posture"]["permission_mode"], "ask")  # Codex's, Claude has none

    def test_loome_rendered_entries_are_skipped(self):
        root = self.home / ".loome"
        helper = f"python3 {root}/install/loome.py secret-headers --bearer X"
        data = json.loads((self.home / ".claude.json").read_text())
        data["mcpServers"]["own-stdio"] = {"type": "stdio", "command": "python3", "env": {},
                                           "args": [f"{root}/install/loome.py", "secret-exec", "--", "npx", "x"]}
        data["mcpServers"]["own-http"] = {"type": "http", "url": "https://x.example.invalid",
                                          "headers": {}, "headersHelper": helper}
        self.write(self.home / ".claude.json", data)
        settings = json.loads((self.home / ".claude/settings.json").read_text())
        settings["permissions"]["deny"] += [f"Read(/{root}/secrets.env)", "Read(~/.loome/secrets.env)"]
        settings["permissions"]["additionalDirectories"] = [str(root)]
        self.write(self.home / ".claude/settings.json", settings)
        rep = json.loads(self.ok(self.migrate("--json")).stdout)
        servers = mcp_config.load_file(self.person / "connectors.json", "connectors.json")
        self.assertEqual(sorted(servers), ["docs", "gitlab", "search"])
        self.assertEqual(rep["dropped"], [])
        self.assertFalse([i for i in rep["machine"] if "secrets.env" in i["item"]
                          or "additionalDirectories" in i["item"]])

    def test_connectors_inside_an_application_bundle_are_machine_layer(self):
        app = "/Applications/Chat.app/Contents/Resources/cua_node/bin/node_repl"
        with (self.codex / "config.toml").open("a") as f:
            f.write(f'\n[mcp_servers.node_repl]\ncommand = "{app}"\n'
                    '\n[mcp_servers.computer-use]\ncommand = "/Applications/Chat.app/Contents/x/use"\n')
        rep = json.loads(self.ok(self.migrate("--json")).stdout)
        servers = mcp_config.load_file(self.person / "connectors.json", "connectors.json")
        self.assertEqual(sorted(servers), ["docs", "gitlab", "search"])
        items = [i["item"] for i in rep["machine"]]
        self.assertTrue(any(i.startswith("server node_repl: command") for i in items), items)
        self.assertTrue(any(i.startswith("server computer-use: command") for i in items), items)

    def test_a_project_path_with_applications_in_it_is_not_an_application_bundle(self):
        from loome_install import migrate
        self.assertTrue(migrate._in_app_bundle("/Applications/Utilities/T.app/bin/x"))
        self.assertTrue(migrate._in_app_bundle("/Users/u/Applications/A.app/bin/x"))
        self.assertFalse(migrate._in_app_bundle("/Users/u/code/repo/Applications/B.app/run"))
        self.assertFalse(migrate._in_app_bundle("node"))

    def test_user_needs_to_and_not_from(self):
        self.assertEqual(self.loome("migrate", "user").returncode, 2)
        self.assertEqual(self.loome("migrate", "user", "--to", str(self.person),
                                    "--from", str(self.repo)).returncode, 2)

    def test_app_bundle_and_machine_local_connectors_stay_in_machine_layer(self):
        data = json.loads((self.home / ".claude.json").read_text())
        data["mcpServers"]["node_repl"] = {
            "type": "stdio",
            "command": "/Applications/ChatGPT.app/Contents/Resources/cua_node/bin/node_repl",
            "args": [],
        }
        data["mcpServers"]["computer-use"] = {
            "type": "stdio",
            "command": "./Codex Computer Use.app/Contents/SharedSupport/SkyComputerUseClient.app/Contents/MacOS/SkyComputerUseClient",
            "args": ["mcp"],
            "cwd": ".",
        }
        data["mcpServers"]["app-in-args"] = {
            "type": "stdio",
            "command": "node",
            "args": ["/Applications/Helper.app/Contents/Resources/mcp.js"],
        }
        data["mcpServers"]["local-ios-sim"] = {"type": "http", "url": "http://127.0.0.1:18302/mcp"}
        data["mcpServers"]["local-mobile"] = {"type": "http", "url": "http://localhost:18301/mcp"}
        data["mcpServers"]["ipv6-dev"] = {"type": "http", "url": "http://[::1]:18303/mcp"}
        data["mcpServers"]["bad-ipv6"] = {"type": "http", "url": "http://[::1/mcp"}
        data["mcpServers"]["rel-helper"] = {"type": "stdio", "command": "./local-bin/helper"}
        self.write(self.home / ".claude.json", data)
        rep = json.loads(self.ok(self.migrate("--json")).stdout)
        servers = mcp_config.load_file(self.person / "connectors.json", "connectors.json")
        self.assertEqual(sorted(servers), ["docs", "gitlab", "search"])
        machine_items = " ".join(i["item"] for i in rep["machine"])
        for name in ("node_repl", "computer-use", "app-in-args", "local-ios-sim",
                     "local-mobile", "ipv6-dev", "rel-helper"):
            self.assertNotIn(name, servers)
            self.assertIn(f"server {name}", machine_items)
        dropped_items = " ".join(i["item"] for i in rep["dropped"])
        self.assertNotIn("bad-ipv6", servers)
        self.assertIn("server bad-ipv6", dropped_items)

    def test_missing_settings_file_preserves_merge_base(self):
        self.ok(self.loome("install"))
        self.ok(self.migrate())
        import hashlib  # noqa: PLC0415
        key = hashlib.sha256(str(self.person.resolve()).encode()).hexdigest()[:16]
        base_file = self.home / ".loome/local/sync/base" / key / "environments/local.json"
        self.assertTrue(base_file.is_file())

        # Temporarily remove both settings files so environments/local.json has data=None.
        (self.home / ".claude/settings.json").unlink()
        (self.codex / "config.toml").unlink()
        (self.codex / "rules/mine.rules").unlink()
        self.ok(self.migrate())
        self.assertTrue(base_file.is_file())  # merge base must not be unlinked

        # Restore settings with one rule removed: three-way merge still sees the removal.
        reduced = json.loads(json.dumps(SETTINGS))
        reduced["permissions"]["allow"].remove("Bash(npm *)")
        self.write(self.home / ".claude/settings.json", reduced)
        self.ok(self.migrate())
        allow = json.loads((self.person / "environments/local.json").read_text())["permissions"]["commands"]["allow"]
        self.assertNotIn(["npm"], allow)


if __name__ == "__main__":
    unittest.main()
