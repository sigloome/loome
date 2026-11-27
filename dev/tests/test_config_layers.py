"""Tests for the config-layers research prototype (dev/research/config_layers).

Everything runs in temp dirs with a fake HOME and CODEX_HOME; nothing reads or writes the real home.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROTO = HERE.parent / "research" / "config_layers"
sys.path.insert(0, str(PROTO))

import layers  # noqa: E402
import retention  # noqa: E402

FAKE_TOKEN = "fake-" + "gitlab-token-for-tests-0001"


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


class TempRepo(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self._env = {k: os.environ.get(k) for k in ("HOME", "CODEX_HOME", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM")}
        os.environ.update(HOME=str(self.home), CODEX_HOME=str(self.home / ".codex"),
                          GIT_CONFIG_GLOBAL=str(self.home / ".gitconfig"), GIT_CONFIG_NOSYSTEM="1")
        self.repo = self.tmp / "repo"
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True)
        git(self.repo, "config", "user.email", "t@example.invalid")
        git(self.repo, "config", "user.name", "t")
        (self.repo / "AGENTS.md").write_text("# Rules\n\nkeep\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "init")

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def make_controlled(self):
        cfg = self.repo / ".loome/config/loome.json"
        cfg.parent.mkdir(parents=True)
        cfg.write_text("{}\n")
        git(self.repo, "add", ".loome/config")
        git(self.repo, "commit", "-qm", "loome config")

    def apply(self, modes, doctor_cmd=None):
        return retention.apply(self.repo, modes, f"{sys.executable} {PROTO / 'retention.py'} clean", doctor_cmd)


class ResolveTests(unittest.TestCase):
    def test_defaults_in_controlled_repo(self):
        m = retention.resolve({}, {}, True)
        self.assertEqual(m["install"], "commit")
        self.assertEqual(m["records"], "ignore")
        self.assertEqual(m["host-files"], "ignore")
        self.assertEqual(m["agents-block"], "commit")

    def test_uncontrolled_repo_is_all_strip(self):
        self.assertEqual(set(retention.resolve({}, {}, False).values()), {"strip"})

    def test_override_only_lowers(self):
        m = retention.resolve({"agents-block": "strip"}, {"agents-block": "commit"}, True)
        self.assertEqual(m["agents-block"], "strip")
        m = retention.resolve({}, {"install": "strip"}, True)
        self.assertEqual(m["install"], "strip")

    def test_required_and_locked_hold(self):
        m = retention.resolve({}, {"config": "commit", "records": "strip"}, True)
        self.assertEqual(m["config"], "commit")
        self.assertEqual(m["records"], "ignore")
        with self.assertRaises(SystemExit):
            retention.resolve({"records": "commit"}, {}, True)


class RetentionGitTests(TempRepo):
    def test_strip_block_never_committed_even_with_commit_a(self):
        modes = retention.resolve({"agents-block": "strip"}, {}, False)
        self.apply(modes)
        p = self.repo / "AGENTS.md"
        retention.place_block(self.repo, "AGENTS.md", "Use loome: see .loome/ROUTING.md")
        self.assertEqual(git(self.repo, "status", "--short", "AGENTS.md"), "")
        self.assertEqual(git(self.repo, "diff", "--cached", "--name-only"), "")
        p.write_text(p.read_text().replace("keep\n", "keep\nedited\n"))
        git(self.repo, "commit", "-qam", "edit")
        committed = git(self.repo, "show", "HEAD:AGENTS.md")
        self.assertIn("edited", committed)
        self.assertNotIn("loome", committed)
        self.assertIn("<!-- loome -->", p.read_text())
        self.assertEqual(retention.check(self.repo, modes), [])

    def test_refresh_never_stages_user_edits(self):
        modes = retention.resolve({}, {}, False)
        self.apply(modes)
        p = self.repo / "AGENTS.md"
        p.write_text(p.read_text() + "user edit\n")
        retention.place_block(self.repo, "AGENTS.md", "x")
        self.assertEqual(git(self.repo, "diff", "--cached", "--name-only"), "")
        self.assertEqual(git(self.repo, "status", "--short", "AGENTS.md"), " M AGENTS.md\n")

    def test_inject_is_idempotent_and_filter_exact(self):
        text = "# Rules\nno trailing newline"
        once = retention.inject_block(text, "x")
        self.assertEqual(retention.inject_block(once, "x"), once)
        self.assertEqual(retention.clean(once), text + "\n")

    def test_missing_filter_command_blocks_commit(self):
        modes = retention.resolve({}, {}, False)
        retention.apply(self.repo, modes, "/nonexistent/loome-clean")
        p = self.repo / "AGENTS.md"
        p.write_text(retention.inject_block(p.read_text(), "x"))
        r = subprocess.run(["git", "-C", str(self.repo), "commit", "-qam", "x"], capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("loome", git(self.repo, "show", "HEAD:AGENTS.md"))

    def test_uncontrolled_repo_uses_exclude_not_gitignore(self):
        modes = retention.resolve({}, {}, retention.controlled(self.repo))
        res = self.apply(modes)
        self.assertFalse((self.repo / ".gitignore").exists())
        self.assertIn("/.mcp.json", (self.repo / ".git/info/exclude").read_text())
        (self.repo / ".mcp.json").write_text("{}\n")
        git(self.repo, "add", "-A")
        self.assertNotIn(".mcp.json", git(self.repo, "diff", "--cached", "--name-only"))
        self.assertIn(".mcp.json", res["strip"])

    def test_forced_add_is_reported(self):
        modes = retention.resolve({}, {}, False)
        self.apply(modes)
        (self.repo / ".mcp.json").write_text("{}\n")
        git(self.repo, "add", "-f", ".mcp.json")
        self.assertTrue(any(".mcp.json is staged" in p for p in retention.check(self.repo, modes)))

    def test_controlled_repo_writes_marked_gitignore_lines_statelessly(self):
        self.make_controlled()
        (self.repo / ".gitignore").write_text("node_modules/\n")
        modes = retention.resolve({}, {}, retention.controlled(self.repo))
        self.apply(modes)
        self.apply(modes)
        lines = (self.repo / ".gitignore").read_text().splitlines()
        self.assertEqual(lines[0], "node_modules/")
        self.assertEqual(lines.count("/.loome/local/ # loome"), 1)
        modes["host-files"] = "strip"
        self.apply(modes)
        text = (self.repo / ".gitignore").read_text()
        self.assertNotIn(".mcp.json", text)
        self.assertIn("/.mcp.json", (self.repo / ".git/info/exclude").read_text())
        self.assertEqual((self.repo / ".git/info/exclude").read_text().count("# loome begin"), 1)

    def test_info_files_cover_linked_worktrees(self):
        modes = retention.resolve({}, {}, False)
        self.apply(modes)
        wt = self.tmp / "wt"
        git(self.repo, "worktree", "add", "-q", str(wt), "-b", "wt")
        self.assertTrue(git(wt, "check-attr", "filter", "AGENTS.md").strip().endswith("filter: loome"))
        (wt / ".mcp.json").write_text("{}\n")
        self.assertEqual(git(wt, "status", "--short", ".mcp.json"), "")

    def test_husky_hook_line_merged_while_working_and_stripped_on_commit(self):
        husky = self.repo / ".husky"
        (husky / "_").mkdir(parents=True)
        (husky / "pre-commit").write_text("npm test\n")
        git(self.repo, "add", ".husky/pre-commit")
        git(self.repo, "commit", "-qm", "husky")
        git(self.repo, "config", "core.hooksPath", ".husky/_")
        modes = retention.resolve({}, {}, False)
        res = self.apply(modes, doctor_cmd="loome doctor --quiet")
        self.assertEqual(res["hook_lines"], [".husky/pre-commit"])
        self.apply(modes, doctor_cmd="loome doctor --quiet")
        hook = (husky / "pre-commit").read_text()
        self.assertEqual(hook.count("# loome"), 1)
        self.assertEqual(git(self.repo, "status", "--short", ".husky/pre-commit"), "")
        (husky / "pre-commit").write_text(hook.replace("npm test", "npm test -- --ci"))
        git(self.repo, "commit", "-qam", "ci flag")
        committed = git(self.repo, "show", "HEAD:.husky/pre-commit")
        self.assertIn("--ci", committed)
        self.assertNotIn("loome", committed)


class LayersRestoreTests(TempRepo):
    def make_snapshot(self):
        snap = self.tmp / "snap"
        conn = {"servers": {
            "gitlab": {"command": "npx", "args": ["-y", "@zereight/mcp-gitlab"],
                       "env": {"GITLAB_API_URL": {"value": "https://gitlab.example.invalid/api/v4"},
                               "GITLAB_PERSONAL_ACCESS_TOKEN": {"secret": "GITLAB_PERSONAL_ACCESS_TOKEN"}}},
            "docs": {"url": "https://mcp.example.invalid/mcp", "bearer_secret": "DOCS_TOKEN"}}}
        files = {
            "project/.loome/config/connectors.json": conn,
            "project/.loome/config/claude-code.json": {"permissions": {"allow": ["Bash(npm test)"]}, "hooks": {}},
            "project/.loome/config/externals.json": {"externals": {}},
            "person/person.json": {"claude-code": {"permissions": {"allow": ["Bash(ls)"]}},
                                   "codex": {"model": "m"}, "enabled_connectors": ["gitlab", "docs"],
                                   "skill_hosts": {"mine": ["codex"]}},
            "person/connectors.json": {"servers": {}, "permissions": []},
            "person/externals.json": {"externals": {}},
            "person/secrets.names.json": {"secrets": {}},
            "environments/local.json": {"claude-code": {"permissions": {"defaultMode": "bypassPermissions"}},
                                        "codex": {"sandbox_mode": "workspace-write"}, "connectors": "all-enabled"},
            "environments/cloud.json": {"claude-code": {"permissions": {"defaultMode": "acceptEdits"}},
                                        "connectors": ["gitlab"]},
        }
        for rel, data in files.items():
            p = snap / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(data))
        skill = snap / "person/skills/mine"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: mine\n---\nx\n")
        return snap

    def secrets_file(self, mode=0o600):
        f = self.home / ".loome/secrets.env"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f"GITLAB_PERSONAL_ACCESS_TOKEN={FAKE_TOKEN}\nDOCS_TOKEN=fake-docs\n")
        f.chmod(mode)
        return f

    def test_local_restore_generates_references_not_values(self):
        snap = self.make_snapshot()
        report = layers.restore(snap, self.home, self.repo, "local", self.secrets_file())
        self.assertTrue(all(c["ok"] for c in report["checks"] if "secret" in c))
        for f in (self.repo / ".mcp.json", self.repo / ".codex/config.toml", self.home / ".codex/config.toml",
                  self.home / ".claude/settings.json", self.home / ".claude.json"):
            self.assertNotIn(FAKE_TOKEN, f.read_text(), f)
        mcp = json.loads((self.repo / ".mcp.json").read_text())["mcpServers"]
        self.assertEqual(mcp["gitlab"]["env"]["GITLAB_PERSONAL_ACCESS_TOKEN"], "${GITLAB_PERSONAL_ACCESS_TOKEN}")
        self.assertEqual(mcp["docs"]["headers"]["Authorization"], "Bearer ${DOCS_TOKEN}")
        codex = tomllib.loads((self.repo / ".codex/config.toml").read_text())["mcp_servers"]
        self.assertEqual(codex["gitlab"]["env_vars"], ["GITLAB_PERSONAL_ACCESS_TOKEN"])
        self.assertEqual(codex["docs"]["bearer_token_env_var"], "DOCS_TOKEN")
        user = tomllib.loads((self.home / ".codex/config.toml").read_text())
        self.assertEqual(user["projects"][str(self.repo)]["trust_level"], "trusted")
        settings = json.loads((self.home / ".claude/settings.json").read_text())
        self.assertEqual(settings["permissions"]["defaultMode"], "bypassPermissions")
        self.assertTrue((self.home / ".agents/skills/mine").is_symlink())
        self.assertFalse((self.home / ".claude/skills/mine").exists())

    def test_cloud_profile_narrows_connectors_and_posture(self):
        snap = self.make_snapshot()
        report = layers.restore(snap, self.home, self.repo, "cloud", self.secrets_file())
        mcp = json.loads((self.repo / ".mcp.json").read_text())["mcpServers"]
        self.assertEqual(list(mcp), ["gitlab"])
        settings = json.loads((self.home / ".claude/settings.json").read_text())
        self.assertEqual(settings["permissions"]["defaultMode"], "acceptEdits")
        self.assertEqual([c["secret"] for c in report["checks"] if "secret" in c], ["GITLAB_PERSONAL_ACCESS_TOKEN"])

    def test_open_secrets_file_is_flagged(self):
        snap = self.make_snapshot()
        report = layers.restore(snap, self.home, self.repo, "local", self.secrets_file(0o644))
        self.assertIn({"secrets_file": "mode too open", "ok": False}, report["checks"])


if __name__ == "__main__":
    unittest.main()
