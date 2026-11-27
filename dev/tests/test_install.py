"""End-to-end tests for loome install / doctor / uninstall.

Each test works on throwaway git repositories under a temporary directory
and drives the real command line (install/loome.py) through subprocess.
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


def sh(cwd, *args, env=None, check=True):
    proc = subprocess.run(args, cwd=cwd, capture_output=True, text=True, env=env)
    if check and proc.returncode != 0:
        raise AssertionError(f"{args} failed:\n{proc.stdout}\n{proc.stderr}")
    return proc


def git_init(path: Path) -> Path:
    path.mkdir(parents=True)
    sh(path, "git", "init", "-q")
    sh(path, "git", "config", "user.email", "test@example.invalid")
    sh(path, "git", "config", "user.name", "loome test")
    return path


class LoomeTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        # A private copy of the source so tests can simulate upgrades.
        self.source = self.tmp / "source"
        self.source.mkdir()
        for item in SOURCE_ITEMS:
            shutil.copytree(REPO / item, self.source / item,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        self.target = git_init(self.tmp / "target")
        (self.target / "README.md").write_text("target\n")
        self.env = {k: v for k, v in os.environ.items() if k != "LOOME_STATE_ROOT"}

    def loome(self, *args, cwd=None, env=None, script=None):
        script = script or self.source / "install" / "loome.py"
        return sh(cwd or self.target, sys.executable, str(script), *args,
                  env=env or self.env, check=False)

    def install(self, *extra):
        return self.loome("install", "--target", str(self.target), *extra)

    def doctor(self):
        return self.loome("doctor", "--target", str(self.target))

    def ledger(self) -> dict:
        return json.loads((self.target / ".loome/install-ledger.json").read_text())


class InstallTests(LoomeTestCase):
    def test_fresh_install_and_ledger(self):
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        led = self.ledger()
        paths = {f["path"]: f for f in led["files"]}
        skill = ".loome/core/skills/loome-doctor/SKILL.md"
        self.assertEqual(paths[skill]["owner"], "loome")
        self.assertEqual(len(paths[skill]["sha256"]), 64)
        self.assertEqual(paths[".loome/config/loome.json"], {"path": ".loome/config/loome.json",
                                                             "owner": "user"})
        self.assertFalse(any(p.startswith(".loome/dev") or "/dev/" in p for p in paths))
        kinds = sorted(p["kind"] for p in led["pointers"])
        self.assertEqual(kinds, ["git-config", "gitignore-line", "json-list-item",
                                 "symlink", "symlink"])
        self.assertTrue(all(p["written"] for p in led["pointers"]))
        link = self.target / ".agents/skills/loome-doctor"
        self.assertTrue((link / "SKILL.md").is_file())
        self.assertTrue((self.target / ".claude/skills/loome-doctor/SKILL.md").is_file())
        self.assertIn("/.loome/local/", (self.target / ".gitignore").read_text())
        self.assertTrue((self.target / ".loome/local").is_dir())
        hooks = sh(self.target, "git", "config", "--get", "core.hooksPath").stdout.strip()
        self.assertEqual(hooks, ".loome/adapters/git/hooks")
        self.assertTrue(os.access(self.target / ".loome/adapters/git/hooks/pre-commit", os.X_OK))
        d = self.doctor()
        self.assertEqual(d.returncode, 0, d.stdout + d.stderr)
        # The installed copy can run doctor by itself, without the source.
        d2 = self.loome("doctor", script=self.target / ".loome/install/loome.py")
        self.assertEqual(d2.returncode, 0, d2.stdout + d2.stderr)
        self.assertFalse(list((self.target / ".loome").rglob("__pycache__")))

    def test_reinstall_unchanged_is_noop(self):
        self.assertEqual(self.install().returncode, 0)
        before = (self.target / ".loome/install-ledger.json").read_bytes()
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("0 change(s)", r.stdout)
        self.assertEqual(before, (self.target / ".loome/install-ledger.json").read_bytes())

    def test_reinstall_with_local_edit_blocks(self):
        self.install()
        edited = self.target / ".loome/core/README.md"
        edited.write_text("local edit\n")
        # Upstream also changed an unmodified file: it must not be written while blocked.
        upstream = self.source / "core/formats/README.md"
        upstream.write_text(upstream.read_text() + "\nupstream change\n")
        r = self.install()
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("CONFLICT .loome/core/README.md: modified locally", r.stdout)
        self.assertEqual(edited.read_text(), "local edit\n")
        self.assertNotIn("upstream change",
                         (self.target / ".loome/core/formats/README.md").read_text())

        r = self.install("--skip-conflicts")
        self.assertEqual(r.returncode, 3, r.stdout)
        self.assertEqual(edited.read_text(), "local edit\n")
        self.assertIn("upstream change",
                      (self.target / ".loome/core/formats/README.md").read_text())
        d = self.doctor()
        self.assertEqual(d.returncode, 1)
        self.assertIn("modified: .loome/core/README.md", d.stdout)

    def test_upgrade_rewrites_and_deletes_unmodified(self):
        self.install()
        (self.source / "practices/README.md").write_text("new practices index\n")
        (self.source / "profiles/README.md").unlink()
        (self.source / "profiles/NEW.md").write_text("new\n")
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual((self.target / ".loome/practices/README.md").read_text(),
                         "new practices index\n")
        self.assertFalse((self.target / ".loome/profiles/README.md").exists())
        self.assertTrue((self.target / ".loome/profiles/NEW.md").exists())
        self.assertEqual(self.doctor().returncode, 0)

    def test_unmanaged_file_in_the_way_blocks(self):
        (self.target / ".loome/core").mkdir(parents=True)
        (self.target / ".loome/core/README.md").write_text("mine\n")
        r = self.install()
        self.assertEqual(r.returncode, 1)
        self.assertIn("unmanaged file in the way", r.stdout)
        self.assertFalse((self.target / ".loome/install-ledger.json").exists())

    def test_user_config_is_never_overwritten(self):
        self.install()
        cfg = self.target / ".loome/config/loome.json"
        cfg.write_text('{"schema": 1, "state_root": "var/state"}\n')
        (self.source / "install/templates/config/loome.json").write_text('{"changed": true}\n')
        self.assertEqual(self.install().returncode, 0)
        self.assertIn("var/state", cfg.read_text())

    def test_existing_settings_and_hooks(self):
        settings = self.target / ".claude/settings.json"
        settings.parent.mkdir()
        settings.write_text(json.dumps({"model": "x", "permissions": {"allow": ["Read"]}}))
        hook = self.target / ".git/hooks/pre-commit"
        hook.write_text("#!/bin/sh\nexit 0\n")
        r = self.install()
        self.assertEqual(r.returncode, 1)
        self.assertIn("would disable existing hooks in .git/hooks: pre-commit", r.stdout)
        hook.unlink()
        self.assertEqual(self.install().returncode, 0)
        data = json.loads(settings.read_text())
        self.assertEqual(data["model"], "x")
        self.assertEqual(data["permissions"]["allow"][0], "Read")
        self.assertEqual(len(data["permissions"]["allow"]), 2)

    def test_conflicting_hooks_path(self):
        sh(self.target, "git", "config", "core.hooksPath", ".husky")
        r = self.install()
        self.assertEqual(r.returncode, 1)
        self.assertIn("core.hooksPath is already '.husky'", r.stdout)

    def test_refuses_installed_copy_as_source(self):
        self.install()
        other = git_init(self.tmp / "other")
        r = self.loome("install", "--target", str(other),
                       script=self.target / ".loome/install/loome.py")
        self.assertEqual(r.returncode, 2)
        self.assertIn("not an installed copy", r.stderr)

    def test_not_a_git_repo(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        r = self.loome("install", "--target", str(plain), cwd=plain)
        self.assertEqual(r.returncode, 2)


class DoctorTests(LoomeTestCase):
    def setUp(self):
        super().setUp()
        r = self.install()
        assert r.returncode == 0, r.stdout

    def test_tampered_file(self):
        f = self.target / ".loome/install/loome_install/common.py"
        f.write_text(f.read_text() + "# tampered\n")
        d = self.doctor()
        self.assertEqual(d.returncode, 1)
        self.assertIn("modified: .loome/install/loome_install/common.py", d.stdout)

    def test_missing_and_unmanaged(self):
        (self.target / ".loome/practices/README.md").unlink()
        (self.target / ".loome/core/extra.md").write_text("x\n")
        (self.target / ".loome/local/state.db").write_text("ignored\n")
        (self.target / ".loome/config/repos.json").write_text("{}\n")
        d = self.doctor()
        self.assertEqual(d.returncode, 1)
        self.assertIn("missing: .loome/practices/README.md", d.stdout)
        self.assertIn("unmanaged: .loome/core/extra.md", d.stdout)
        self.assertNotIn("local/state.db", d.stdout)
        self.assertNotIn("repos.json", d.stdout)

    def test_broken_pointers(self):
        (self.target / ".agents/skills/loome-doctor").unlink()
        sh(self.target, "git", "config", "--unset", "core.hooksPath")
        (self.target / ".claude/settings.json").write_text("{}\n")
        (self.target / ".gitignore").write_text("")
        d = self.doctor()
        self.assertEqual(d.returncode, 1)
        out = d.stdout
        self.assertIn(".agents/skills/loome-doctor: symlink missing", out)
        self.assertIn("git config core.hooksPath is None", out)
        self.assertIn(".claude/settings.json: permissions.allow lacks", out)
        self.assertIn(".loome/local/ is not git-ignored", out)
        # Reinstall repairs everything that was not modified by hand.
        self.assertEqual(self.install().returncode, 0)
        self.assertEqual(self.doctor().returncode, 0)

    def test_no_ledger(self):
        (self.target / ".loome/install-ledger.json").unlink()
        self.assertEqual(self.doctor().returncode, 2)

    def test_state_root_order(self):
        def root(env=None):
            e = dict(self.env, **(env or {}))
            return self.loome("state-root", env=e).stdout.split("\t")[0]
        self.assertEqual(root(), str(self.target / ".loome/local"))
        cfg = self.target / ".loome/config/loome.json"
        cfg.write_text('{"schema": 1, "state_root": "var/state"}\n')
        self.assertEqual(root(), str(self.target / "var/state"))
        self.assertEqual(root({"LOOME_STATE_ROOT": "/elsewhere"}), "/elsewhere")
        # An in-repo state root that git does not ignore is a problem.
        d = self.doctor()
        self.assertEqual(d.returncode, 1)
        self.assertIn("state root var/state/", d.stdout)

    def test_pre_commit_hook_blocks_broken_install(self):
        sh(self.target, "git", "add", "-A")
        sh(self.target, "git", "commit", "-q", "-m", "install loome")
        f = self.target / ".loome/core/README.md"
        f.write_text("tampered\n")
        sh(self.target, "git", "add", "-A")
        r = sh(self.target, "git", "commit", "-q", "-m", "tamper", check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("modified: .loome/core/README.md", r.stderr)

    def test_install_result_is_committable(self):
        (self.target / ".loome/local/state.db").write_text("x\n")
        sh(self.target, "git", "add", "-A")
        status = sh(self.target, "git", "status", "--porcelain", "--ignored").stdout
        self.assertIn("!! .loome/local/", status)
        tracked = sh(self.target, "git", "ls-files").stdout
        self.assertIn(".loome/install-ledger.json", tracked)
        self.assertIn(".agents/skills/loome-doctor", tracked)


class UninstallTests(LoomeTestCase):
    def test_uninstall_removes_managed_keeps_user(self):
        self.install()
        (self.target / ".loome/local/state.db").write_text("x\n")
        r = self.loome("uninstall", "--target", str(self.target))
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertFalse((self.target / ".loome/core").exists())
        self.assertFalse((self.target / ".loome/install-ledger.json").exists())
        self.assertFalse((self.target / ".agents").exists())
        # settings.json was created by install and is removed once empty.
        self.assertFalse((self.target / ".claude").exists())
        self.assertTrue((self.target / ".loome/config/loome.json").exists())
        self.assertTrue((self.target / ".loome/local/state.db").exists())
        self.assertIn("/.loome/local/", (self.target / ".gitignore").read_text())
        hooks = sh(self.target, "git", "config", "--get", "core.hooksPath", check=False)
        self.assertNotEqual(hooks.returncode, 0)

    def test_uninstall_keeps_preexisting_entries(self):
        settings = self.target / ".claude/settings.json"
        settings.parent.mkdir()
        value = "Bash(python3 .loome/install/loome.py doctor:*)"
        settings.write_text(json.dumps({"permissions": {"allow": [value]}}))
        self.install()
        self.loome("uninstall", "--target", str(self.target))
        self.assertIn(value, settings.read_text())

    def test_uninstall_blocks_on_modified(self):
        self.install()
        (self.target / ".loome/core/README.md").write_text("edit\n")
        r = self.loome("uninstall", "--target", str(self.target))
        self.assertEqual(r.returncode, 1)
        self.assertTrue((self.target / ".loome/practices/README.md").exists())


if __name__ == "__main__":
    unittest.main()
