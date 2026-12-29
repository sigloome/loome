"""Tests for per-repo worktree bootstrap and delivery->autopilot wiring (WI-923767c3)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
WORKFLOW_DIR = REPO / "core" / "delivery-workflow"

for _p in (str(REPO), str(WORKFLOW_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import autopilot  # noqa: E402
import worktree_bootstrap  # noqa: E402


class WorktreeBootstrapTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-wt-bootstrap-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.fake_home = self.tmp / "home"
        self.fake_home.mkdir()
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.fake_home),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
            },
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        self.src = self.tmp / "src_repo"
        self.wt = self.tmp / "wt_repo"
        self.src.mkdir()
        self.wt.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.wt, check=True)
        (self.src / "node_modules" / "pkg").mkdir(parents=True)
        (self.src / "node_modules" / "pkg" / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")

    def test_symlinks_excluded_from_git_status_and_traversal_rejected(self) -> None:
        res = worktree_bootstrap.apply_repo_bootstrap(
            self.src,
            self.wt,
            {
                "symlinks": ["node_modules", "../escape", "/etc/passwd", ".git/config"],
            },
        )
        self.assertEqual(res["symlinks"], ["node_modules"])
        wt_nm = self.wt / "node_modules"
        self.assertTrue(wt_nm.is_symlink())
        self.assertEqual(wt_nm.resolve(), (self.src / "node_modules").resolve())
        self.assertTrue((wt_nm / "pkg" / "index.js").is_file())
        self.assertEqual(len(res["warnings"]), 3)

        # Symlinked node_modules must be excluded from git status.
        st = subprocess.run(["git", "status", "--porcelain"], cwd=self.wt, capture_output=True, text=True, check=True)
        self.assertEqual(st.stdout.strip(), "")

    def test_symlinked_git_exclude_is_not_modified(self) -> None:
        victim = self.tmp / "victim.txt"
        victim.write_text("untouched\n", encoding="utf-8")
        excl = self.wt / ".git" / "info" / "exclude"
        excl.parent.mkdir(parents=True, exist_ok=True)
        if excl.exists() or excl.is_symlink():
            excl.unlink()
        os.symlink(str(victim), str(excl))

        res = worktree_bootstrap.apply_repo_bootstrap(self.src, self.wt, {"symlinks": ["node_modules"]})
        self.assertEqual(res["symlinks"], ["node_modules"])
        self.assertEqual(victim.read_text(encoding="utf-8"), "untouched\n")

    def test_commands_require_argv_lists_and_reject_bool_env(self) -> None:
        res = worktree_bootstrap.apply_repo_bootstrap(
            self.src,
            self.wt,
            {
                "commands": [
                    "echo should_not_run > shell.txt",
                    [sys.executable, "-c", "import os; open('boot.txt', 'w').write(os.environ['BOOT_FLAG'] + ':' + os.environ.get('BOOL_FLAG', 'missing'))"],
                    [sys.executable, "-c", "import sys; sys.exit(3)"],
                ],
                "env": {"BOOT_FLAG": "ok", "BOOL_FLAG": True},
                "timeout": 15,
            },
        )
        self.assertFalse((self.wt / "shell.txt").exists())
        self.assertEqual((self.wt / "boot.txt").read_text(encoding="utf-8"), "ok:missing")
        self.assertEqual(len(res["commands"]), 2)
        self.assertTrue(res["commands"][0]["ok"])
        self.assertFalse(res["commands"][1]["ok"])
        self.assertEqual(res["commands"][1]["returncode"], 3)
        self.assertTrue(any("rejected non-argv command" in w for w in res["warnings"]))
        self.assertTrue(any("exited 3" in w for w in res["warnings"]))

    def test_autopilot_prepare_workspace_applies_bootstrap_and_skips_prep(self) -> None:
        # Prepare a bare origin and local source checkout so _clone_checked resolves origin/main.
        origin = self.tmp / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        repo = self.tmp / "app_repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
        (repo / "README.md").write_text("hi\n", encoding="utf-8")
        (repo / "node_modules" / "pkg").mkdir(parents=True)
        (repo / "node_modules" / "pkg" / "index.js").write_text("1\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
        subprocess.run(["git", "remote", "add", "origin", str(origin)], cwd=repo, check=True)
        subprocess.run(["git", "push", "-q", "-u", "origin", "main"], cwd=repo, check=True)
        subprocess.run(["git", "remote", "set-head", "origin", "main"], cwd=repo, check=True)

        sr = self.tmp / "state"
        sr.mkdir()
        bcfg = {"symlinks": ["node_modules"]}
        out: dict = {"warnings": []}
        ctx = autopilot._Ctx(
            sr, store=None, cfg={}, items=None, ctx={}, launcher=None,
            intake_start=None, resolve_repo=lambda name: repo if name == "app_repo" else None,
            intake_ready=None, sched_cfg={}, now=None, out=out,
            repo_bootstrap=lambda name: bcfg if name == "app_repo" else None,
        )

        # Normal run applies bootstrap.
        prep_res = autopilot._prepare_workspace(
            ctx, {"run_id": "run-000001"}, {"autopilot": {}}, ["app_repo"], "WI-1", repro=False,
        )
        self.assertTrue((prep_res["cwd"] / "node_modules").is_symlink())

        # Read-only prep run skips bootstrap.
        prep_ro = autopilot._prepare_workspace(
            ctx, {"run_id": "run-000002"}, {"autopilot": {"prep": True}}, ["app_repo"], "WI-2", repro=False,
        )
        self.assertFalse(os.path.lexists(prep_ro["cwd"] / "node_modules"))


if __name__ == "__main__":
    unittest.main()
