"""Tests for Claude Code MCP rendering, `loome restore`, `loome fingerprint` and the stub server.

Every test uses a fresh fake HOME (and CODEX_HOME / CLAUDE_CONFIG_DIR inside the
temporary directory when set) and throwaway clones; nothing touches the real home.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tomllib
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_install import LoomeTestCase, sh  # noqa: E402

SECRET_VALUE = "canary-value-7f3a9c"
GITLAB = {"command": "npx", "args": ["-y", "gitlab-mcp"],
          "env": {"GITLAB_TOKEN": {"secret": "GITLAB_TOKEN"}, "MODE": {"value": "readonly"}}}
FIGMA = {"url": "https://example.invalid/mcp", "bearer_secret": "FIGMA_TOKEN"}


class RestoreTestCase(LoomeTestCase):
    def write_json(self, path: Path, data) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2) + "\n")
        return path

    def make_person(self, base: Path | None = None, servers=None, skills=("my-notes",)) -> Path:
        person = base or self.tmp / "person"
        self.write_json(person / "connectors.json", {"servers": servers if servers is not None
                                                     else {"figma": FIGMA}})
        for name in skills:
            d = person / "skills" / name
            d.mkdir(parents=True)
            (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: test\n---\nbody\n")
        return person

    def make_clone(self, path: Path, servers=None, retention=None) -> Path:
        clone = self.git_init(path)
        (clone / "README.md").write_text("clone\n")
        self.write_json(clone / ".loome/config/connectors.json",
                        {"servers": servers if servers is not None else {"gitlab": GITLAB}})
        if retention is not None:
            self.write_json(clone / ".loome/config/loome.json", {"retention": retention})
        sh(clone, "git", "add", ".", env=self.env)
        sh(clone, "git", "commit", "-qm", "init", env=self.env)
        return clone

    def secrets_file(self, home: Path | None = None, names=("GITLAB_TOKEN", "FIGMA_TOKEN")) -> Path:
        path = (home or self.home) / ".loome" / "secrets.env"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(f"{n}={SECRET_VALUE}\n" for n in names))
        os.chmod(path, 0o600)
        return path

    def restore(self, *args, env=None):
        return self.loome("restore", *args, env=env)

    def claude_state(self, base: Path | None = None) -> dict:
        return json.loads(((base or self.home) / ".claude.json").read_text())


class ClaudeMcpTests(RestoreTestCase):
    def test_user_install_renders_claude_json_and_keeps_other_keys(self):
        self.write_json(self.home / ".claude.json", {"theme": "dark", "mcpServers": {
            "mine": {"type": "stdio", "command": "echo", "args": [], "env": {}}}})
        self.write_json(self.home / ".loome/config/connectors.json",
                        {"servers": {"gitlab": GITLAB, "figma": FIGMA}})
        self.ok(self.install_user())
        state = self.claude_state()
        self.assertEqual(state["theme"], "dark")
        self.assertIn("mine", state["mcpServers"])
        gitlab = state["mcpServers"]["gitlab"]
        root = self.home / ".loome"
        self.assertEqual(gitlab["args"][:3], [f"{root}/install/loome.py", "secret-exec", "GITLAB_TOKEN"])
        self.assertEqual(gitlab["env"], {"MODE": "readonly"})
        self.assertEqual(state["mcpServers"]["figma"]["headersHelper"],
                         f"python3 {root}/install/loome.py secret-headers --bearer FIGMA_TOKEN")
        before = (self.home / ".claude.json").read_bytes()
        self.assertIn("0 change(s)", self.ok(self.install_user()).stdout)
        self.assertEqual(before, (self.home / ".claude.json").read_bytes())
        self.ok(self.loome("uninstall"))
        state = self.claude_state()
        self.assertEqual(set(state["mcpServers"]), {"mine"})
        self.assertEqual(state["theme"], "dark")

    def test_foreign_entry_of_same_name_and_user_keys_block(self):
        self.write_json(self.home / ".claude.json", {"mcpServers": {
            "gitlab": {"type": "stdio", "command": "npx", "args": [], "env": {}}}})
        self.write_json(self.home / ".loome/config/connectors.json", {"servers": {"gitlab": GITLAB}})
        r = self.install_user()
        self.assertEqual(r.returncode, 1)
        self.assertIn("mcpServers.gitlab already exists", r.stdout)
        # A loome entry the user extended is not silently rewritten.
        self.write_json(self.home / ".claude.json", {})
        self.ok(self.install_user())
        state = self.claude_state()
        state["mcpServers"]["gitlab"]["timeout"] = 5
        self.write_json(self.home / ".claude.json", state)
        self.write_json(self.home / ".loome/config/connectors.json",
                        {"servers": {"gitlab": dict(GITLAB, args=["-y", "gitlab-mcp@2"])}})
        r = self.install_user()
        self.assertEqual(r.returncode, 1)
        self.assertIn("timeout", r.stdout)

    def test_repo_install_renders_mcp_json(self):
        self.write_json(self.repo / ".loome/config/connectors.json", {"servers": {"gitlab": GITLAB}})
        self.ok(self.install_repo())
        data = json.loads((self.repo / ".mcp.json").read_text())
        self.assertEqual(data["mcpServers"]["gitlab"]["args"][0],
                         f"{self.repo.resolve()}/.loome/install/loome.py")
        self.ok(self.loome("uninstall", "--repo", str(self.repo)))
        self.assertFalse((self.repo / ".mcp.json").exists())

    def test_claude_config_dir_relocates_claude_pointers(self):
        cfg = self.tmp / "claude-config"
        env = dict(self.env, CLAUDE_CONFIG_DIR=str(cfg))
        self.write_json(self.home / ".loome/config/connectors.json", {"servers": {"gitlab": GITLAB}})
        self.ok(self.loome("install", env=env))
        self.assertTrue((cfg / "skills/loome-doctor/SKILL.md").is_file())
        self.assertIn("permissions", json.loads((cfg / "settings.json").read_text()))
        self.assertIn("gitlab", json.loads((cfg / ".claude.json").read_text())["mcpServers"])
        self.assertFalse((self.home / ".claude").exists())
        self.assertFalse((self.home / ".claude.json").exists())
        self.ok(self.loome("doctor", "--user", env=env))
        self.ok(self.loome("uninstall", env=env))
        # The file held only loome's servers, so nothing is left of it.
        self.assertFalse((cfg / ".claude.json").exists())


class RestoreTests(RestoreTestCase):
    def fresh(self, n: int) -> tuple[dict, Path, Path]:
        """A new fake HOME, person layer and clone, at paths that differ per n."""
        base = self.tmp / f"env{n}"
        home = base / "home"
        home.mkdir(parents=True)
        env = dict(self.env, HOME=str(home))
        person = self.make_person(base / "person")
        # One clone copied to every place, as the benchmark restores the same snapshot.
        if not (self.tmp / "snapshot").exists():
            self.make_clone(self.tmp / "snapshot")
        clone = base / "clone"
        shutil.copytree(self.tmp / "snapshot", clone, symlinks=True)
        self.secrets_file(home)
        return env, person, clone

    def test_restore_into_fresh_homes_three_times_is_identical(self):
        digests = []
        for n in range(3):
            env, person, clone = self.fresh(n)
            r = self.restore("--env", "local", "--person", str(person), "--repo", str(clone), env=env)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            home = Path(env["HOME"])
            root = home / ".loome"
            # User level: person connectors and skills.
            self.assertIn("figma", self.claude_state(home)["mcpServers"])
            self.assertEqual(os.readlink(home / ".claude/skills/my-notes"),
                             "../../.loome/user/skills/my-notes")
            self.assertTrue((home / ".agents/skills/my-notes/SKILL.md").is_file())
            # Clone: project connectors with this install's launcher, trusted.
            mcp = json.loads((clone / ".mcp.json").read_text())["mcpServers"]
            self.assertEqual(mcp["gitlab"]["args"][0], f"{root}/install/loome.py")
            codex = tomllib.loads((clone / ".codex/config.toml").read_text())
            self.assertEqual(codex["mcp_servers"]["gitlab"]["env_vars"], ["GITLAB_TOKEN"])
            proj = self.claude_state(home)["projects"][str(clone.resolve())]
            self.assertEqual(proj["enabledMcpjsonServers"], ["gitlab"])
            user_codex = tomllib.loads((home / ".codex/config.toml").read_text())
            self.assertEqual(user_codex["projects"][str(clone.resolve())]["trust_level"], "trusted")
            # Generated files stay out of commits; no secret value lands anywhere.
            status = sh(clone, "git", "status", "--porcelain", "--ignored", env=self.env).stdout
            self.assertIn("!! .mcp.json", status)
            self.assertIn("!! .codex/", status)
            self.ok(self.loome("retention", "check", "--repo", str(clone), env=env))
            for p in list(home.rglob("*")) + list(clone.rglob("*")):
                if p.is_file() and not p.is_symlink() and p.name != "secrets.env":
                    self.assertNotIn(SECRET_VALUE, p.read_text(errors="ignore"), p)
            self.ok(self.loome("doctor", "--user", script=root / "install/loome.py", env=env))
            fp = json.loads(self.ok(self.loome("fingerprint", "--repo", str(clone),
                                               script=root / "install/loome.py", env=env)).stdout)
            self.assertEqual(fp["install"]["doctor_problems"], 0)
            digests.append(fp["digest"])
        self.assertEqual(len(set(digests)), 1, digests)

    def test_rerun_is_byte_identical(self):
        env, person, clone = self.fresh(0)
        args = ("--env", "local", "--person", str(person), "--repo", str(clone))
        self.ok(self.restore(*args, env=env))
        home = Path(env["HOME"])
        before = (self.snapshot(home), self.snapshot(clone))
        self.ok(self.restore(*args, env=env))
        self.assertEqual(before, (self.snapshot(home), self.snapshot(clone)))

    def test_missing_secrets_are_named_and_exit_3(self):
        env, person, clone = self.fresh(0)
        (Path(env["HOME"]) / ".loome/secrets.env").unlink()
        r = self.restore("--env", "local", "--person", str(person), "--repo", str(clone), env=env)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("MISSING secret FIGMA_TOKEN", r.stdout)
        self.assertIn("MISSING secret GITLAB_TOKEN", r.stdout)
        self.assertTrue((clone / ".mcp.json").is_file())

    def test_person_connector_replaces_project_one_by_name(self):
        own = dict(GITLAB, args=["-y", "my-gitlab-mcp"])
        person = self.make_person(servers={"gitlab": own})
        clone = self.make_clone(self.tmp / "clone")
        self.secrets_file()
        self.ok(self.restore("--env", "local", "--person", str(person), "--repo", str(clone)))
        args = json.loads((clone / ".mcp.json").read_text())["mcpServers"]["gitlab"]["args"]
        self.assertEqual(args[-1], "my-gitlab-mcp")

    def test_bot_environment_leaves_person_connectors_off(self):
        person = self.make_person()
        clone = self.make_clone(self.tmp / "clone")
        self.secrets_file()
        self.ok(self.restore("--env", "bot", "--person", str(person), "--repo", str(clone)))
        self.assertNotIn("figma", self.claude_state().get("mcpServers", {}))
        self.assertIn("gitlab", json.loads((clone / ".mcp.json").read_text())["mcpServers"])

    def test_person_environment_override_limits_connectors(self):
        person = self.make_person()
        self.write_json(person / "environments/cloud.json", {"enabled": ["gitlab"]})
        clone = self.make_clone(self.tmp / "clone")
        self.secrets_file()
        self.ok(self.restore("--env", "cloud", "--person", str(person), "--repo", str(clone)))
        self.assertNotIn("figma", self.claude_state().get("mcpServers", {}))
        self.assertIn("gitlab", json.loads((clone / ".mcp.json").read_text())["mcpServers"])

    def test_bad_inputs_change_nothing(self):
        person = self.make_person()
        clone = self.make_clone(self.tmp / "clone")
        before = (self.snapshot(self.home), self.snapshot(clone))
        r = self.restore("--env", "clodu", "--person", str(person), "--repo", str(clone))
        self.assertEqual(r.returncode, 2)
        self.assertIn("unknown environment", r.stderr)
        (person / "skills/link").symlink_to(self.tmp)
        r = self.restore("--env", "local", "--person", str(person), "--repo", str(clone))
        self.assertEqual(r.returncode, 2)
        self.assertIn("symlink", r.stderr)
        (person / "skills/link").unlink()
        self.write_json(person / "connectors.json", {"servers": {"x": {
            "command": "srv", "env": {"API_TOKEN": {"value": "literal"}}}}})
        r = self.restore("--env", "local", "--person", str(person), "--repo", str(clone))
        self.assertEqual(r.returncode, 2)
        self.assertEqual(before, (self.snapshot(self.home), self.snapshot(clone)))

    def test_hand_written_user_connectors_are_not_overwritten(self):
        self.write_json(self.home / ".loome/config/connectors.json", {"servers": {}})
        r = self.restore("--env", "local", "--person", str(self.make_person()))
        self.assertEqual(r.returncode, 2)
        self.assertIn("not written by restore", r.stderr)

    def test_foreign_mcp_json_entry_blocks_only_that_clone(self):
        clone = self.make_clone(self.tmp / "clone")
        self.write_json(clone / ".mcp.json", {"mcpServers": {"gitlab": {"command": "other"}}})
        self.secrets_file()
        r = self.restore("--env", "local", "--person", str(self.make_person()), "--repo", str(clone))
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("CONFLICT", r.stdout)
        self.assertEqual(json.loads((clone / ".mcp.json").read_text())["mcpServers"]["gitlab"],
                         {"command": "other"})
        self.assertIn("figma", self.claude_state()["mcpServers"])

    def test_uncontrolled_clone_gets_clone_local_pointers_only(self):
        clone = self.git_init(self.tmp / "plain")
        (clone / "README.md").write_text("x\n")
        sh(clone, "git", "add", ".", env=self.env)
        sh(clone, "git", "commit", "-qm", "init", env=self.env)
        self.ok(self.restore("--env", "local", "--repo", str(clone)))
        self.assertFalse((clone / ".gitignore").exists())
        exclude = (clone / ".git/info/exclude").read_text()
        self.assertIn("/.mcp.json", exclude)
        self.assertEqual(sh(clone, "git", "status", "--porcelain", env=self.env).stdout, "")

    def test_fingerprint_changes_with_inputs(self):
        env, person, clone = self.fresh(0)
        args = ("--env", "local", "--person", str(person), "--repo", str(clone))
        self.ok(self.restore(*args, env=env))
        fp = lambda: json.loads(self.ok(self.loome("fingerprint", "--repo", str(clone),
                                                   env=env)).stdout)
        first = fp()
        self.assertEqual(fp()["digest"], first["digest"])
        self.assertTrue(all(":" not in k or k.startswith("{") for k in first["host_files"]))
        # Claude rewriting its own state elsewhere in ~/.claude.json does not change the digest.
        state_path = Path(env["HOME"]) / ".claude.json"
        state = json.loads(state_path.read_text())
        state["numStartups"] = 3
        state_path.write_text(json.dumps(state))
        self.assertEqual(fp()["digest"], first["digest"])
        (person / "skills/my-notes/SKILL.md").write_text(
            "---\nname: my-notes\ndescription: changed\n---\n")
        self.ok(self.restore(*args, env=env))
        self.assertNotEqual(fp()["digest"], first["digest"])


class ReviewRegressionTests(RestoreTestCase):
    def test_bad_person_skill_changes_nothing(self):
        person = self.make_person(skills=())
        d = person / "skills/bad"
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text("---\nname: other\n---\n")
        before = self.snapshot(self.home)
        r = self.restore("--env", "local", "--person", str(person))
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(before, self.snapshot(self.home))

    def test_bot_keeps_project_connector_when_person_has_same_name(self):
        own = dict(GITLAB, args=["-y", "personal-gitlab"])
        person = self.make_person(servers={"gitlab": own})
        clone = self.make_clone(self.tmp / "clone")
        self.secrets_file()
        self.ok(self.restore("--env", "bot", "--person", str(person), "--repo", str(clone)))
        args = json.loads((clone / ".mcp.json").read_text())["mcpServers"]["gitlab"]["args"]
        self.assertEqual(args[-1], "gitlab-mcp")

    def test_user_uninstall_cleans_restored_clones(self):
        plain = self.git_init(self.tmp / "plain")
        (plain / "AGENTS.md").write_text("rules\n")
        sh(plain, "git", "add", ".", env=self.env)
        sh(plain, "git", "commit", "-qm", "init", env=self.env)
        clone = self.make_clone(self.tmp / "clone")
        self.secrets_file()
        self.ok(self.restore("--env", "local", "--person", str(self.make_person()),
                             "--repo", str(clone), "--repo", str(plain)))
        self.ok(self.loome("uninstall"))
        (plain / "AGENTS.md").write_text("rules\nmore\n")
        sh(plain, "git", "add", "AGENTS.md", env=self.env)  # the filter is gone, add works
        self.assertEqual(sh(plain, "git", "config", "--get-regexp", "filter", env=self.env,
                            check=False).stdout, "")
        self.assertFalse((clone / ".mcp.json").exists())
        self.assertNotIn("loome", (plain / ".git/info/exclude").read_text())
        self.assertFalse((clone / ".gitignore").exists())

    def test_uninstall_leaves_tracked_gitignore_byte_identical(self):
        clone = self.git_init(self.tmp / "clone")
        (clone / ".gitignore").write_text("node_modules\n\n")
        self.write_json(clone / ".loome/config/connectors.json", {"servers": {}})
        sh(clone, "git", "add", ".", env=self.env)
        sh(clone, "git", "commit", "-qm", "init", env=self.env)
        self.ok(self.restore("--env", "local", "--repo", str(clone)))
        self.assertIn("# loome begin", (clone / ".gitignore").read_text())
        self.ok(self.loome("uninstall"))
        self.assertEqual((clone / ".gitignore").read_text(), "node_modules\n\n")
        self.assertEqual(sh(clone, "git", "status", "--porcelain", env=self.env).stdout, "")

    def test_tracked_mcp_json_is_a_conflict(self):
        clone = self.make_clone(self.tmp / "clone")
        self.write_json(clone / ".mcp.json", {"mcpServers": {}})
        sh(clone, "git", "add", ".mcp.json", env=self.env)
        sh(clone, "git", "commit", "-qm", "mcp", env=self.env)
        self.secrets_file()
        r = self.restore("--env", "local", "--person", str(self.make_person()), "--repo", str(clone))
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("tracked by git", r.stdout)
        self.assertEqual(json.loads((clone / ".mcp.json").read_text()), {"mcpServers": {}})

    def test_clone_without_connectors_is_not_trusted(self):
        plain = self.git_init(self.tmp / "plain")
        (plain / "README.md").write_text("x\n")
        sh(plain, "git", "add", ".", env=self.env)
        sh(plain, "git", "commit", "-qm", "init", env=self.env)
        self.ok(self.restore("--env", "local", "--repo", str(plain)))
        state = self.home / ".claude.json"
        self.assertNotIn(str(plain.resolve()),
                         (json.loads(state.read_text()) if state.exists() else {}).get("projects", {}))

    def test_codex_inline_projects_table_is_reported_not_fatal(self):
        clone = self.make_clone(self.tmp / "clone")
        (self.home / ".codex").mkdir()
        (self.home / ".codex/config.toml").write_text('projects = { "/x" = { trust_level = "trusted" } }\n')
        self.secrets_file()
        r = self.restore("--env", "local", "--person", str(self.make_person()), "--repo", str(clone))
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("inline table", r.stdout)

    def test_fingerprint_ignores_repo_order_and_sees_trust(self):
        a = self.make_clone(self.tmp / "a")
        b = self.make_clone(self.tmp / "b", servers={})
        self.secrets_file()
        self.ok(self.restore("--env", "local", "--person", str(self.make_person()),
                             "--repo", str(a), "--repo", str(b)))
        fp = lambda *r: json.loads(self.ok(self.loome("fingerprint", *r)).stdout)["digest"]
        first = fp("--repo", str(a), "--repo", str(b))
        self.assertEqual(first, fp("--repo", str(b), "--repo", str(a)))
        state = self.claude_state()
        state["projects"][str(a.resolve())]["disabledMcpjsonServers"] = ["gitlab"]
        self.write_json(self.home / ".claude.json", state)
        self.assertNotEqual(first, fp("--repo", str(a), "--repo", str(b)))

    def test_project_clone_skip_tracked_false_rejects_and_true_projects_remaining_hosts(self):
        install_dir = str(self.source / "install")
        sys.path.insert(0, install_dir)
        try:
            from loome_install import common, restore as restore_mod
        finally:
            if install_dir in sys.path:
                sys.path.remove(install_dir)

        clone = self.make_clone(self.tmp / "clone-tracked-codex")
        codex_path = clone / ".codex/config.toml"
        codex_path.parent.mkdir(parents=True, exist_ok=True)
        original_codex = b'# teammate config\n[mcp_servers.teammate]\ncommand = "echo"\n'
        codex_path.write_bytes(original_codex)
        sh(clone, "git", "add", ".codex/config.toml", env=self.env)
        sh(clone, "git", "commit", "-qm", "track codex", env=self.env)

        user = common.Scope("user", self.home, self.home / ".loome")
        servers = {"gitlab": GITLAB}

        # Default skip_tracked=False keeps backwards-compatible conflict rejection.
        conflicts, names, rules = restore_mod.project_clone(self.source, user, clone, servers)
        self.assertTrue(any(".codex/config.toml is tracked by git" in c for c in conflicts), conflicts)
        self.assertEqual(names, [])
        self.assertEqual(rules, 0)
        self.assertFalse((clone / ".mcp.json").exists())
        self.assertFalse((clone / ".agents/mcp_config.json").exists())
        self.assertEqual(codex_path.read_bytes(), original_codex)

        # Opt-in skip_tracked=True skips tracked .codex/config.toml and projects remaining hosts.
        skipped: list[str] = []
        conflicts, names, rules = restore_mod.project_clone(
            self.source, user, clone, servers, skip_tracked=True, skipped_out=skipped,
        )
        self.assertEqual(conflicts, [])
        self.assertEqual(names, ["gitlab"])
        self.assertEqual(rules, 0)
        self.assertEqual(skipped, [".codex/config.toml"])
        self.assertEqual(codex_path.read_bytes(), original_codex)
        self.assertEqual(sh(clone, "git", "diff", "--", ".codex/config.toml", env=self.env).stdout, "")
        self.assertIn("gitlab", json.loads((clone / ".mcp.json").read_text())["mcpServers"])
        self.assertIn("gitlab", json.loads((clone / ".agents/mcp_config.json").read_text())["mcpServers"])

        # Non-tracked conflicts still fail even when skip_tracked=True, without mutating skipped_out.
        self.write_json(clone / ".mcp.json", {"mcpServers": {"gitlab": {"command": "foreign"}}})
        skipped_err: list[str] = ["existing"]
        conflicts, names, _rules = restore_mod.project_clone(
            self.source, user, clone, servers, skip_tracked=True, skipped_out=skipped_err,
        )
        self.assertTrue(any("already exists" in c for c in conflicts), conflicts)
        self.assertEqual(names, [])
        self.assertEqual(skipped_err, ["existing"])
        self.assertEqual(json.loads((clone / ".mcp.json").read_text())["mcpServers"]["gitlab"],
                         {"command": "foreign"})

    def test_project_clone_unchanged_tracked_mcp_and_all_tracked_cases(self):
        install_dir = str(self.source / "install")
        sys.path.insert(0, install_dir)
        try:
            from loome_install import common, pointers, restore as restore_mod
        finally:
            if install_dir in sys.path:
                sys.path.remove(install_dir)

        user = common.Scope("user", self.home, self.home / ".loome")
        servers = {"gitlab": GITLAB}

        # Case A: unchanged tracked .mcp.json + untracked .agents/mcp_config.json
        clone_u = self.make_clone(self.tmp / "clone-unchanged-mcp")
        scope_u = common.Scope("repo", clone_u, user.root)
        mcp_rec = next(r for r in pointers.connector_desired(self.source, scope_u, servers)
                       if r["file"] == ".mcp.json")
        pointers.apply(scope_u, mcp_rec)
        sh(clone_u, "git", "add", ".mcp.json", env=self.env)
        sh(clone_u, "git", "commit", "-qm", "commit matching mcp.json", env=self.env)

        skipped_u: list[str] = []
        conflicts, names, rules = restore_mod.project_clone(
            self.source, user, clone_u, servers, skip_tracked=True, skipped_out=skipped_u,
        )
        self.assertEqual(conflicts, [])
        self.assertEqual(names, ["gitlab"])
        self.assertEqual(rules, 0)
        self.assertEqual(skipped_u, [".mcp.json"])
        self.assertIn("gitlab", json.loads((clone_u / ".agents/mcp_config.json").read_text())["mcpServers"])

        # Case B: all connector files tracked -> names == [], rules == 0, skipped_out has all three.
        clone_all = self.make_clone(self.tmp / "clone-all-tracked")
        self.write_json(clone_all / ".mcp.json", {"mcpServers": {}})
        self.write_json(clone_all / ".agents/mcp_config.json", {"mcpServers": {}})
        (clone_all / ".codex").mkdir(parents=True, exist_ok=True)
        (clone_all / ".codex/config.toml").write_text("# tracked\n")
        sh(clone_all, "git", "add", ".mcp.json", ".agents/mcp_config.json", ".codex/config.toml", env=self.env)
        sh(clone_all, "git", "commit", "-qm", "track all connector hosts", env=self.env)

        skipped_all: list[str] = []
        conflicts, names, rules = restore_mod.project_clone(
            self.source, user, clone_all, servers, skip_tracked=True, skipped_out=skipped_all,
        )
        self.assertEqual(conflicts, [])
        self.assertEqual(names, [])
        self.assertEqual(rules, 0)
        self.assertEqual(skipped_all, [".agents/mcp_config.json", ".codex/config.toml", ".mcp.json"])

    def test_restore_skip_conflicts_skips_tracked_codex_and_projects_remaining_hosts(self):
        clone = self.make_clone(self.tmp / "clone-cli-skip")
        codex_path = clone / ".codex/config.toml"
        codex_path.parent.mkdir(parents=True, exist_ok=True)
        original_codex = b'# shared codex config\nmodel = "gpt-5"\n'
        codex_path.write_bytes(original_codex)
        sh(clone, "git", "add", ".codex/config.toml", env=self.env)
        sh(clone, "git", "commit", "-qm", "track codex", env=self.env)
        self.secrets_file()
        person = self.make_person()

        blocked = self.restore("--env", "local", "--person", str(person), "--repo", str(clone))
        self.assertEqual(blocked.returncode, 1, blocked.stdout + blocked.stderr)
        self.assertIn("tracked by git", blocked.stdout)
        self.assertFalse((clone / ".mcp.json").exists())

        ok = self.restore("--env", "local", "--person", str(person), "--repo", str(clone),
                          "--skip-conflicts")
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.assertIn("skipped tracked file .codex/config.toml; projected remaining hosts", ok.stdout)
        self.assertEqual(codex_path.read_bytes(), original_codex)
        self.assertIn("gitlab", json.loads((clone / ".mcp.json").read_text())["mcpServers"])
        self.assertIn("gitlab", json.loads((clone / ".agents/mcp_config.json").read_text())["mcpServers"])
        gitignore_text = (clone / ".gitignore").read_text() if (clone / ".gitignore").is_file() else ""
        exclude_path = clone / ".git/info/exclude"
        exclude_text = exclude_path.read_text() if exclude_path.is_file() else ""
        self.assertNotIn("/.codex/config.toml", gitignore_text)
        self.assertNotIn("/.codex/config.toml", exclude_text)
        self.assertIn("/.mcp.json", gitignore_text)
        self.assertIn("/.agents/mcp_config.json", gitignore_text)


class StubTests(RestoreTestCase):
    FIXTURE = {"tools": [{"name": "create_issue", "write": True,
                          "inputSchema": {"type": "object", "properties": {"title": {"type": "string"}}}},
                         {"name": "get_issue", "write": False, "result": {"id": 1}}]}

    def call(self, script: Path, args: list[str], messages: list[dict], env=None) -> list[dict]:
        text = "".join(json.dumps(m) + "\n" for m in messages)
        proc = subprocess.run([sys.executable, str(script), *args], input=text, capture_output=True,
                              text=True, env=env or self.env, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return [json.loads(line) for line in proc.stdout.splitlines()]

    def test_stub_server_answers_and_records(self):
        fixture = self.write_json(self.tmp / "stubs/gitlab.json", self.FIXTURE)
        log = self.tmp / "calls.jsonl"
        out = self.call(self.source / "install/loome.py",
                        ["stub-mcp", "--name", "gitlab", "--log", str(log), "--fixture", str(fixture)],
                        [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
                          "params": {"protocolVersion": "2025-06-18"}},
                         {"jsonrpc": "2.0", "method": "notifications/initialized"},
                         {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                         {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                          "params": {"name": "get_issue", "arguments": {"id": 1}}},
                         {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                          "params": {"name": "create_issue", "arguments": {"title": "t"}}},
                         {"jsonrpc": "2.0", "id": 5, "method": "nope"}])
        self.assertEqual([m["id"] for m in out], [1, 2, 3, 4, 5])
        self.assertEqual(out[0]["result"]["serverInfo"]["name"], "loome-stub-gitlab")
        self.assertEqual([t["name"] for t in out[1]["result"]["tools"]], ["create_issue", "get_issue"])
        self.assertNotIn("write", out[1]["result"]["tools"][0])
        self.assertEqual(out[2]["result"]["content"][0]["text"], '{"id": 1}')
        self.assertIn("error", out[4])
        calls = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual([(c["tool"], c["write"]) for c in calls],
                         [("get_issue", False), ("create_issue", True)])
        self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)

    def test_restore_with_stubs_needs_no_secrets_and_records_calls(self):
        stubs = self.tmp / "stubs"
        self.write_json(stubs / "gitlab.json", self.FIXTURE)
        self.write_json(stubs / "dingtalk.json", {"tools": [{"name": "send_message", "write": True}]})
        clone = self.make_clone(self.tmp / "clone")
        r = self.restore("--env", "local", "--person", str(self.make_person()), "--repo", str(clone),
                         "--stub-connectors", str(stubs))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        user = self.claude_state()["mcpServers"]
        # Person connectors become stubs; every fixture is available at user level.
        self.assertEqual(set(user), {"figma", "gitlab", "dingtalk"})
        self.assertNotIn("headersHelper", user["figma"])
        entry = json.loads((clone / ".mcp.json").read_text())["mcpServers"]["gitlab"]
        self.assertIn("stub-mcp", entry["args"])
        self.assertNotIn("npx", entry["args"])
        # Start the clone's gitlab stub exactly as the host would.
        idx = entry["args"].index("--")
        script, rest = Path(entry["args"][idx + 2]), entry["args"][idx + 3:]
        out = self.call(script, rest, [{"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                        "params": {"name": "create_issue", "arguments": {}}}])
        self.assertEqual(out[0]["id"], 1)
        log = self.home / ".loome/local/stub-calls.jsonl"
        self.assertEqual(json.loads(log.read_text())["write"], True)

    def test_bench_fixtures_load(self):
        stubs = Path(__file__).resolve().parents[1] / "bench" / "stubs"
        names = sorted(p.stem for p in stubs.glob("*.json"))
        self.assertEqual(names, ["dingtalk", "figma", "gitlab", "mcp-server-tapd"])
        for fixture in stubs.glob("*.json"):
            out = self.call(self.source / "install/loome.py",
                            ["stub-mcp", "--name", fixture.stem, "--log", str(self.tmp / "l"),
                             "--fixture", str(fixture)],
                            [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}])
            tools = out[0]["result"]["tools"]
            self.assertTrue(tools, fixture)
            data = json.loads(fixture.read_text())
            self.assertTrue(any(t.get("write") for t in data["tools"]), fixture)

    def test_stub_mode_refuses_repo_install_clone(self):
        self.write_json(self.repo / ".loome/config/connectors.json", {"servers": {"gitlab": GITLAB}})
        self.ok(self.install_repo())
        stubs = self.tmp / "stubs"
        stubs.mkdir()
        r = self.restore("--env", "local", "--repo", str(self.repo), "--stub-connectors", str(stubs))
        self.assertEqual(r.returncode, 2)
        self.assertIn("repo install", r.stderr)


if __name__ == "__main__":
    unittest.main()
