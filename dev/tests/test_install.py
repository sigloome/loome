"""End-to-end tests for loome install / doctor / uninstall.

Every test gets a fresh fake HOME and throwaway git repositories under a
temporary directory, and drives the real command line (install/loome.py)
through subprocess. Nothing touches the real home directory.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SOURCE_ITEMS = ("core", "profiles", "practices", "install", "adapters")
SKILL = "core/skills/loome-doctor"
CORE_HOOKS = "core/hooks"
HOST_HOME_VARS = ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "ANTIGRAVITY_HOME", "ANTIGRAVITY_CLI_HOME")


def sh(cwd, *args, env=None, check=True):
    # No stdin: a test run from a terminal must never reach loome's interactive prompts.
    proc = subprocess.run(args, cwd=cwd, capture_output=True, text=True, env=env,
                          stdin=subprocess.DEVNULL)
    if check and proc.returncode != 0:
        raise AssertionError(f"{args} failed:\n{proc.stdout}\n{proc.stderr}")
    return proc


class LoomeTestCase(unittest.TestCase):
    WITH_CORE_HOOKS = False

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        # Host homes that override $HOME (e.g. CODEX_HOME) must not leak in:
        # they would point the tests at the developer's real config.
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("LOOME_", "GIT_")) and k not in HOST_HOME_VARS}
        self.env.update(
            HOME=str(self.home),
            GIT_CONFIG_NOSYSTEM="1",
            PYTHONDONTWRITEBYTECODE="1",
            GIT_CONFIG_COUNT="2",
            GIT_CONFIG_KEY_0="maintenance.auto",
            GIT_CONFIG_VALUE_0="0",
            GIT_CONFIG_KEY_1="gc.auto",
            GIT_CONFIG_VALUE_1="0",
        )
        # A private copy of the source so tests can simulate upgrades.
        self.source = self.tmp / "source"
        self.source.mkdir()
        for item in SOURCE_ITEMS:
            shutil.copytree(REPO / item, self.source / item,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        # The built-in hooks (core/hooks) would add entries to every host file;
        # tests about install mechanics run without them, test_hooks.py with them.
        if not self.WITH_CORE_HOOKS:
            shutil.rmtree(self.source / CORE_HOOKS)
        self.repo = self.git_init(self.tmp / "repo")
        (self.repo / "README.md").write_text("repo\n")
        self.outside = self.tmp / "outside"
        self.outside.mkdir()

    def git_init(self, path: Path) -> Path:
        path.mkdir(parents=True)
        sh(path, "git", "init", "-q", env=self.env)
        sh(path, "git", "config", "user.email", "test@example.invalid", env=self.env)
        sh(path, "git", "config", "user.name", "loome test", env=self.env)
        return path

    def git(self, *args, check=True):
        return sh(self.repo, "git", *args, env=self.env, check=check)

    def loome(self, *args, cwd=None, script=None, env=None):
        script = script or self.source / "install" / "loome.py"
        return sh(cwd or self.outside, sys.executable, "-B", str(script), *args,
                  env=env or self.env, check=False)

    def ok(self, proc):
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return proc

    def install_user(self, *extra):
        return self.loome("install", *extra)

    def install_repo(self, *extra):
        return self.loome("install", "--repo", str(self.repo), *extra)

    def ledger(self, root: Path) -> dict:
        return json.loads((root / "install-ledger.json").read_text())

    def snapshot(self, base: Path) -> dict:
        """Bytes of every file and target of every symlink under base (not .git)."""
        out = {}
        for p in sorted(base.rglob("*")):
            rel = p.relative_to(base).as_posix()
            if rel == ".git" or rel.startswith(".git/"):
                continue
            if p.is_symlink():
                out[rel] = "-> " + os.readlink(p)
            elif p.is_file():
                out[rel] = p.read_bytes()
        return out


class UserInstallTests(LoomeTestCase):
    def test_fresh_user_install(self):
        self.ok(self.install_user())
        root = self.home / ".loome"
        led = self.ledger(root)
        self.assertNotIn("pointers", led)
        files = {f["path"]: f for f in led["files"]}
        self.assertEqual(files[f"{SKILL}/SKILL.md"]["owner"], "loome")
        self.assertEqual(len(files[f"{SKILL}/SKILL.md"]["sha256"]), 64)
        self.assertEqual(files["config/loome.json"], {"path": "config/loome.json", "owner": "user"})
        self.assertFalse(any(p.startswith("dev/") for p in files))
        for d in (".claude/skills", ".agents/skills"):
            link = self.home / d / "loome-doctor"
            self.assertEqual(os.readlink(link), "../../.loome/core/skills/loome-doctor")
            self.assertTrue((link / "SKILL.md").is_file())
        settings = json.loads((self.home / ".claude/settings.json").read_text())
        # The doctor rule comes first; the rest of loome's policy follows (test_permissions).
        self.assertEqual(settings["permissions"]["allow"][0],
                         "Bash(python3 ~/.loome/install/loome.py doctor:*)")
        self.assertTrue((root / "local").is_dir())
        # The installed copy checks itself from any directory.
        d = self.ok(self.loome("doctor", script=root / "install/loome.py"))
        self.assertIn("user install", d.stdout)
        self.assertFalse(list(root.rglob("__pycache__")))

    def test_reinstall_unchanged_is_byte_identical(self):
        self.ok(self.install_user())
        before = self.snapshot(self.home)
        r = self.ok(self.install_user())
        self.assertIn("0 change(s)", r.stdout)
        self.assertEqual(before, self.snapshot(self.home))

    def test_uninstall_then_install_reproduces_same_state(self):
        self.ok(self.install_user())
        before = self.snapshot(self.home)
        self.ok(self.loome("uninstall"))
        self.ok(self.install_user())
        self.assertEqual(before, self.snapshot(self.home))

    def test_reinstall_with_local_edit_blocks(self):
        self.ok(self.install_user())
        root = self.home / ".loome"
        edited = root / "core/README.md"
        edited.write_text("local edit\n")
        upstream = self.source / "core/formats/README.md"
        upstream.write_text(upstream.read_text() + "\nupstream change\n")
        r = self.install_user()
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("CONFLICT core/README.md: modified locally", r.stdout)
        self.assertEqual(edited.read_text(), "local edit\n")
        self.assertNotIn("upstream change", (root / "core/formats/README.md").read_text())

        r = self.install_user("--skip-conflicts")
        self.assertEqual(r.returncode, 3, r.stdout)
        self.assertEqual(edited.read_text(), "local edit\n")
        self.assertIn("upstream change", (root / "core/formats/README.md").read_text())
        d = self.loome("doctor")
        self.assertEqual(d.returncode, 1)
        self.assertIn("modified: core/README.md", d.stdout)

    def test_upgrade_rewrites_and_deletes_unmodified(self):
        self.ok(self.install_user())
        root = self.home / ".loome"
        (self.source / "practices/README.md").write_text("new practices index\n")
        (self.source / "profiles/README.md").unlink()
        (self.source / "profiles/NEW.md").write_text("new\n")
        self.ok(self.install_user())
        self.assertEqual((root / "practices/README.md").read_text(), "new practices index\n")
        self.assertFalse((root / "profiles/README.md").exists())
        self.assertTrue((root / "profiles/NEW.md").exists())
        self.ok(self.loome("doctor"))

    def test_unmanaged_file_in_the_way_blocks(self):
        (self.home / ".loome/core").mkdir(parents=True)
        (self.home / ".loome/core/README.md").write_text("mine\n")
        r = self.install_user()
        self.assertEqual(r.returncode, 1)
        self.assertIn("unmanaged file in the way", r.stdout)
        self.assertFalse((self.home / ".loome/install-ledger.json").exists())
        self.assertFalse((self.home / ".claude").exists())

    def test_pointers_follow_source_without_ledger(self):
        self.ok(self.install_user())
        # A new skill gets links; a removed one loses them on the next install.
        new = self.source / "practices/skills/demo-skill"
        new.mkdir(parents=True)
        (new / "SKILL.md").write_text("---\nname: demo-skill\ndescription: demo\n---\n")
        self.ok(self.install_user())
        self.assertTrue((self.home / ".claude/skills/demo-skill/SKILL.md").is_file())
        shutil.rmtree(new)
        self.ok(self.install_user())
        self.assertFalse(os.path.lexists(self.home / ".claude/skills/demo-skill"))
        self.assertFalse(os.path.lexists(self.home / ".agents/skills/demo-skill"))
        self.ok(self.loome("doctor"))

    def test_deleted_pointers_are_regenerated(self):
        self.ok(self.install_user())
        before = self.snapshot(self.home)
        (self.home / ".claude/settings.json").unlink()
        (self.home / ".agents/skills/loome-doctor").unlink()
        d = self.loome("doctor")
        self.assertEqual(d.returncode, 1)
        self.assertIn("pointer missing: symlink .agents/skills/loome-doctor", d.stdout)
        self.assertIn("pointer missing: .claude/settings.json", d.stdout)
        self.ok(self.install_user())
        self.assertEqual(before, self.snapshot(self.home))

    def test_user_content_in_host_locations_is_left_alone(self):
        own_skill = self.tmp / "my-skills/mine"
        own_skill.mkdir(parents=True)
        (self.home / ".claude/skills").mkdir(parents=True)
        os.symlink(own_skill, self.home / ".claude/skills/mine")
        (self.home / ".claude/settings.json").write_text(
            json.dumps({"model": "x", "permissions": {"allow": ["Read"]}}))
        self.ok(self.install_user())
        settings = json.loads((self.home / ".claude/settings.json").read_text())
        self.assertEqual(settings["model"], "x")
        self.assertEqual(settings["permissions"]["allow"][0], "Read")
        self.ok(self.loome("uninstall"))
        self.assertTrue(os.path.islink(self.home / ".claude/skills/mine"))
        self.assertEqual(json.loads((self.home / ".claude/settings.json").read_text()),
                         {"model": "x", "permissions": {"allow": ["Read"]}})

    def test_foreign_file_at_link_path_blocks(self):
        (self.home / ".claude/skills/loome-doctor").mkdir(parents=True)
        r = self.install_user()
        self.assertEqual(r.returncode, 1)
        self.assertIn(".claude/skills/loome-doctor: already exists", r.stdout)
        self.assertFalse((self.home / ".loome").exists())

    def test_user_config_is_never_overwritten(self):
        self.ok(self.install_user())
        cfg = self.home / ".loome/config/loome.json"
        cfg.write_text('{"schema": 1, "state_root": "state"}\n')
        (self.source / "install/templates/config/loome.json").write_text('{"changed": true}\n')
        self.ok(self.install_user())
        self.assertIn('"state"', cfg.read_text())

    def test_refuses_installed_copy_as_source(self):
        self.ok(self.install_user())
        r = self.loome("install", "--repo", str(self.repo),
                       script=self.home / ".loome/install/loome.py")
        self.assertEqual(r.returncode, 2)
        self.assertIn("not an installed copy", r.stderr)

    def test_doctor_without_install(self):
        self.assertEqual(self.loome("doctor").returncode, 2)


class RepoInstallTests(LoomeTestCase):
    def test_fresh_repo_install(self):
        self.ok(self.install_repo())
        root = self.repo / ".loome"
        self.assertTrue((root / "install-ledger.json").is_file())
        self.assertEqual(os.readlink(self.repo / ".claude/skills/loome-doctor"),
                         "../../.loome/core/skills/loome-doctor")
        settings = json.loads((self.repo / ".claude/settings.json").read_text())
        # The doctor rule comes first; the rest of loome's policy follows (test_permissions).
        self.assertEqual(settings["permissions"]["allow"][0],
                         "Bash(python3 .loome/install/loome.py doctor:*)")
        self.assertEqual(self.git("config", "--get", "core.hooksPath").stdout.strip(),
                         ".loome/adapters/git/hooks")
        self.assertIn("# loome\n/.loome/local/\n", (self.repo / ".gitignore").read_text())
        self.assertFalse((self.home / ".loome").exists())
        self.assertFalse((self.home / ".claude").exists())
        self.ok(self.loome("doctor", cwd=self.repo, script=root / "install/loome.py"))

    def test_reinstall_unchanged_is_byte_identical(self):
        self.ok(self.install_repo())
        before = self.snapshot(self.repo)
        self.ok(self.install_repo())
        self.assertEqual(before, self.snapshot(self.repo))

    def test_existing_ignore_rule_is_reused(self):
        (self.repo / ".gitignore").write_text("/.loome/local/\n")
        self.ok(self.install_repo())
        self.assertEqual((self.repo / ".gitignore").read_text(), "/.loome/local/\n")
        self.ok(self.loome("doctor", cwd=self.repo))

    def test_install_result_is_committable(self):
        self.ok(self.install_repo())
        (self.repo / ".loome/local/state.db").write_text("x\n")
        self.git("add", "-A")
        status = self.git("status", "--porcelain", "--ignored").stdout
        self.assertIn("!! .loome/local/", status)
        tracked = self.git("ls-files").stdout
        self.assertIn(".loome/install-ledger.json", tracked)
        self.assertIn(".claude/skills/loome-doctor", tracked)

    def test_pre_commit_hook_blocks_broken_install(self):
        self.ok(self.install_repo())
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "install loome")
        (self.repo / ".loome/core/README.md").write_text("tampered\n")
        self.git("add", "-A")
        r = self.git("commit", "-q", "-m", "tamper", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("modified: core/README.md", r.stderr)

    def test_existing_hooks_block(self):
        (self.repo / ".git/hooks/pre-commit").write_text("#!/bin/sh\nexit 0\n")
        r = self.install_repo()
        self.assertEqual(r.returncode, 1)
        self.assertIn("would disable existing hooks in .git/hooks: pre-commit", r.stdout)
        self.git("config", "core.hooksPath", ".husky")
        r = self.install_repo()
        self.assertIn("core.hooksPath is already '.husky'", r.stdout)

    def test_repo_must_be_git_root(self):
        r = self.loome("install", "--repo", str(self.outside))
        self.assertEqual(r.returncode, 2)

    def test_uninstall_keeps_config_local_and_ignore(self):
        self.ok(self.install_repo())
        (self.repo / ".loome/local/state.db").write_text("x\n")
        self.ok(self.loome("uninstall", "--repo", str(self.repo)))
        self.assertFalse((self.repo / ".loome/core").exists())
        self.assertFalse((self.repo / ".loome/install-ledger.json").exists())
        self.assertFalse((self.repo / ".claude").exists())
        self.assertFalse((self.repo / ".agents").exists())
        self.assertTrue((self.repo / ".loome/config/loome.json").exists())
        self.assertTrue((self.repo / ".loome/local/state.db").exists())
        self.assertIn("/.loome/local/", (self.repo / ".gitignore").read_text())
        self.assertNotEqual(self.git("config", "--get", "core.hooksPath", check=False)
                            .returncode, 0)

    def test_uninstall_blocks_on_modified(self):
        self.ok(self.install_repo())
        (self.repo / ".loome/core/README.md").write_text("edit\n")
        r = self.loome("uninstall", "--repo", str(self.repo))
        self.assertEqual(r.returncode, 1)
        self.assertTrue((self.repo / ".loome/practices/README.md").exists())


class DoctorTests(LoomeTestCase):
    def setUp(self):
        super().setUp()
        self.ok(self.install_repo())
        self.root = self.repo / ".loome"

    def doctor(self):
        return self.loome("doctor", cwd=self.repo)

    def test_tampered_file(self):
        f = self.root / "install/loome_install/common.py"
        f.write_text(f.read_text() + "# tampered\n")
        d = self.doctor()
        self.assertEqual(d.returncode, 1)
        self.assertIn("modified: install/loome_install/common.py", d.stdout)

    def test_codex_bench_state_is_not_unmanaged(self):
        # ~/.loome/codex-bench/ is machine-local bench state (a Codex login and logs), not install content.
        (self.root / "codex-bench/log").mkdir(parents=True)
        (self.root / "codex-bench/auth.json").write_text("{}\n")
        (self.root / "codex-bench/log/codex-login.log").write_text("x\n")
        d = self.doctor()
        self.assertNotIn("codex-bench", d.stdout)

    def test_metadata_never_index_is_not_unmanaged(self):
        # [IN-c39cf783] macOS Spotlight exclusion marker must not make doctor report unmanaged.
        (self.root / ".metadata_never_index").write_text("")
        (self.root / "core/.metadata_never_index").write_text("")
        d = self.doctor()
        self.assertEqual(d.returncode, 0, d.stdout + d.stderr)
        self.assertNotIn(".metadata_never_index", d.stdout)

    def test_missing_and_unmanaged(self):
        (self.root / "practices/README.md").unlink()
        (self.root / "core/extra.md").write_text("x\n")
        (self.root / "local/state.db").write_text("ignored\n")
        (self.root / "config/repos.json").write_text("{}\n")
        d = self.doctor()
        self.assertEqual(d.returncode, 1)
        self.assertIn("missing: practices/README.md", d.stdout)
        self.assertIn("unmanaged: core/extra.md", d.stdout)
        self.assertNotIn("state.db", d.stdout)
        self.assertNotIn("repos.json", d.stdout)

    def test_broken_and_stale_pointers(self):
        (self.repo / ".agents/skills/loome-doctor").unlink()
        os.symlink("../../.loome/core/skills/gone", self.repo / ".agents/skills/gone")
        self.git("config", "--unset", "core.hooksPath")
        (self.repo / ".claude/settings.json").write_text("{}\n")
        (self.repo / ".gitignore").write_text("")
        out = self.doctor().stdout
        self.assertIn("pointer missing: symlink .agents/skills/loome-doctor", out)
        self.assertIn("pointer stale: symlink .agents/skills/gone", out)
        self.assertIn("pointer missing: git config core.hooksPath", out)
        self.assertIn("pointer missing: .claude/settings.json", out)
        self.assertIn(".loome/local/ is not git-ignored", out)
        self.ok(self.install_repo())
        self.assertFalse(os.path.lexists(self.repo / ".agents/skills/gone"))
        self.ok(self.doctor())

    def test_no_ledger(self):
        (self.root / "install-ledger.json").unlink()
        self.assertEqual(self.loome("doctor", "--repo", str(self.repo)).returncode, 2)


class CommandMatchedEntryTests(LoomeTestCase):
    """Hook-style settings entries identified by their .loome/ command path."""

    def setUp(self):
        super().setUp()
        pkg = self.source / "adapters/test-hooks"
        pkg.mkdir()
        self.hook = {"matcher": "Read", "hooks": [
            {"type": "command", "command": "python3 {loome}/adapters/test-hooks/hook.py"}]}
        (pkg / "pointers.json").write_text(json.dumps({"pointers": [{
            "kind": "json-list-item", "file": ".claude/settings.json",
            "path": ["hooks", "PreToolUse"], "match": "command", "value": self.hook}]}))
        self.settings = self.home / ".claude/settings.json"

    def entries(self):
        return json.loads(self.settings.read_text())["hooks"]["PreToolUse"]

    def test_install_writes_and_uninstall_removes_by_command_path(self):
        self.settings.parent.mkdir(parents=True)
        mine = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo mine"}]}
        self.settings.write_text(json.dumps({"hooks": {"PreToolUse": [mine]}}))
        self.ok(self.install_user())
        cmd = self.entries()[1]["hooks"][0]["command"]
        self.assertEqual(cmd, "python3 ~/.loome/adapters/test-hooks/hook.py")
        # An entry written by another loome generator (same location, own value)
        # is found by its command path: install treats it as stale ...
        other = {"matcher": "Edit", "hooks": [
            {"type": "command", "command": f"python3 {self.home}/.loome/x/hook.py"}]}
        data = json.loads(self.settings.read_text())
        data["hooks"]["PreToolUse"].append(other)
        self.settings.write_text(json.dumps(data))
        d = self.loome("doctor")
        self.assertEqual(d.returncode, 1)
        self.assertIn("pointer stale", d.stdout)
        # ... and uninstall removes every loome entry but keeps the user's.
        self.ok(self.loome("uninstall"))
        self.assertEqual(self.entries(), [mine])

    def test_repo_scope_does_not_claim_user_scope_commands(self):
        settings = self.repo / ".claude/settings.json"
        settings.parent.mkdir(parents=True)
        user_entry = {"matcher": "Edit", "hooks": [
            {"type": "command", "command": "python3 ~/.loome/x/hook.py"}]}
        settings.write_text(json.dumps({"hooks": {"PreToolUse": [user_entry]}}))
        self.ok(self.install_repo())
        entries = json.loads(settings.read_text())["hooks"]["PreToolUse"]
        self.assertEqual(entries[0], user_entry)
        self.assertEqual(entries[1]["hooks"][0]["command"],
                         "python3 .loome/adapters/test-hooks/hook.py")
        self.ok(self.loome("uninstall", "--repo", str(self.repo)))
        self.assertEqual(json.loads(settings.read_text())["hooks"]["PreToolUse"], [user_entry])

    def test_reinstall_is_byte_identical(self):
        self.ok(self.install_user())
        before = self.snapshot(self.home)
        self.ok(self.install_user())
        self.assertEqual(before, self.snapshot(self.home))


class ScopeAndStateTests(LoomeTestCase):
    def state_root(self, cwd, **env):
        return self.loome("state-root", cwd=cwd, env=dict(self.env, **env)).stdout.split("\t")[0]

    def test_repo_install_wins_inside_its_repo(self):
        self.ok(self.install_user())
        self.ok(self.install_repo())
        sub = self.repo / "sub"
        sub.mkdir()
        self.assertEqual(self.state_root(sub), str(self.repo / ".loome/local"))
        self.assertEqual(self.state_root(self.outside), str(self.home / ".loome/local"))
        other = self.git_init(self.tmp / "other")
        self.assertEqual(self.state_root(other), str(self.home / ".loome/local"))
        d = self.ok(self.loome("doctor", cwd=self.repo))
        self.assertIn("repo install", d.stdout)
        self.assertIn("a user-level install also exists", d.stdout)
        self.assertIn("user install", self.ok(self.loome("doctor", cwd=other)).stdout)

    def test_state_root_order(self):
        self.ok(self.install_user())
        self.ok(self.install_repo())
        self.assertEqual(self.state_root(self.repo), str(self.repo / ".loome/local"))
        (self.repo / ".loome/config/loome.json").write_text(
            '{"schema": 1, "state_root": "var/st"}\n')
        self.assertEqual(self.state_root(self.repo), str(self.repo / "var/st"))
        self.assertEqual(self.state_root(self.repo, LOOME_STATE_ROOT="/elsewhere"), "/elsewhere")
        # The user install's config does not leak into the repo install.
        (self.home / ".loome/config/loome.json").write_text('{"schema": 1, "state_root": "u"}\n')
        self.assertEqual(self.state_root(self.outside), str(self.home / "u"))
        self.assertEqual(self.state_root(self.repo), str(self.repo / "var/st"))
        d = self.loome("doctor", cwd=self.repo)
        self.assertEqual(d.returncode, 1)
        self.assertIn("state root var/st/", d.stdout)


if __name__ == "__main__":
    unittest.main()
