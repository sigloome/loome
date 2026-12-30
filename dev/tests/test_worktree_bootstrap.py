"""Tests for per-repo worktree bootstrap and delivery->autopilot wiring (WI-923767c3)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
WORKFLOW_DIR = REPO / "core" / "delivery-workflow"

for _p in (str(REPO), str(WORKFLOW_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import autopilot  # noqa: E402
import delivery  # noqa: E402
import worktree_bootstrap  # noqa: E402


def _init_repo_with_origin(tmp: Path, name: str) -> Path:
    origin = tmp / f"{name}-origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    repo = tmp / name
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    (repo / "README.md").write_text(f"{name}\n", encoding="utf-8")
    (repo / "node_modules" / "pkg").mkdir(parents=True)
    (repo / "node_modules" / "pkg" / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    subprocess.run(["git", "remote", "add", "origin", str(origin)], cwd=repo, check=True)
    subprocess.run(["git", "push", "-q", "-u", "origin", "main"], cwd=repo, check=True)
    subprocess.run(["git", "remote", "set-head", "origin", "main"], cwd=repo, check=True)
    return repo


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

    def test_symlinks_excluded_from_git_status_and_invalid_paths_rejected(self) -> None:
        res = worktree_bootstrap.apply_repo_bootstrap(
            self.src,
            self.wt,
            {
                "symlinks": [
                    "node_modules",
                    "../escape",
                    "/etc/passwd",
                    ".git/config",
                    "node_modules\n/injected",
                    "node_modules\r/injected",
                ],
            },
        )
        self.assertEqual(res["symlinks"], ["node_modules"])
        wt_nm = self.wt / "node_modules"
        self.assertTrue(wt_nm.is_symlink())
        self.assertEqual(wt_nm.resolve(), (self.src / "node_modules").resolve())
        self.assertTrue((wt_nm / "pkg" / "index.js").is_file())
        self.assertEqual(len(res["warnings"]), 5)

        st = subprocess.run(["git", "status", "--porcelain"], cwd=self.wt, capture_output=True, text=True, check=True)
        self.assertEqual(st.stdout.strip(), "")

    def test_symlinked_git_exclude_and_parent_are_refused_with_warning(self) -> None:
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
        self.assertTrue(any("symlinked info/exclude" in w for w in res["warnings"]))

        # Also refuse a symlinked .git/info parent directory.
        wt2 = self.tmp / "wt_parent_link"
        wt2.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=wt2, check=True)
        outside = self.tmp / "outside_info"
        outside.mkdir()
        info_dir = wt2 / ".git" / "info"
        shutil.rmtree(info_dir, ignore_errors=True)
        os.symlink(str(outside), str(info_dir))
        res2 = worktree_bootstrap.apply_repo_bootstrap(self.src, wt2, {"symlinks": ["node_modules"]})
        self.assertEqual(res2["symlinks"], ["node_modules"])
        self.assertFalse((outside / "exclude").exists())
        self.assertTrue(any("symlinked info/exclude" in w for w in res2["warnings"]))

    def test_delivery_hook_to_autopilot_single_and_multi_repo_bootstrap(self) -> None:
        repo_a = _init_repo_with_origin(self.tmp, "repo_a")
        repo_b = _init_repo_with_origin(self.tmp, "repo_b")
        proj = self.tmp / "project"
        proj.mkdir()
        (proj / ".loome").mkdir()
        proj_cfg = proj / ".loome" / "project.json"
        proj_cfg.write_text(
            json.dumps({
                "delivery": {
                    "repositories": {
                        "repo_a": {"worktree_bootstrap": {"symlinks": ["node_modules"]}},
                        "repo_b": {"worktree_bootstrap": {"symlinks": ["node_modules"]}},
                    },
                },
            }),
            encoding="utf-8",
        )
        sr = self.tmp / "state"
        sr.mkdir()
        args = SimpleNamespace(config=str(proj_cfg), db=None)
        with mock.patch.dict(os.environ, {"LOOME_STATE_ROOT": str(sr)}):
            hooks = delivery.autopilot_hooks(args)

        repo_map = {"repo_a": repo_a, "repo_b": repo_b}
        out: dict = {"warnings": []}
        ctx = autopilot._Ctx(
            sr, store=None, cfg={}, items=None, ctx={}, launcher=None,
            intake_start=None, resolve_repo=lambda name: repo_map.get(name),
            intake_ready=None, sched_cfg={}, now=None, out=out,
            repo_bootstrap=hooks["repo_bootstrap"],
        )

        # Single-repo normal run applies bootstrap via delivery.autopilot_hooks.
        prep_one = autopilot._prepare_workspace(
            ctx, {"run_id": "run-000001"}, {"autopilot": {}}, ["repo_a"], "WI-1", repro=False,
        )
        self.assertTrue((prep_one["cwd"] / "node_modules").is_symlink())

        # Multi-repo normal run applies bootstrap to each cloned repo.
        prep_multi = autopilot._prepare_workspace(
            ctx, {"run_id": "run-000002"}, {"autopilot": {}}, ["repo_a", "repo_b"], "WI-2", repro=False,
        )
        self.assertEqual(len(prep_multi["entries"]), 2)
        for entry in prep_multi["entries"]:
            self.assertTrue((Path(entry["clone"]) / "node_modules").is_symlink())

        # Read-only prep run skips bootstrap.
        prep_ro = autopilot._prepare_workspace(
            ctx, {"run_id": "run-000003"}, {"autopilot": {"prep": True}}, ["repo_a"], "WI-3", repro=False,
        )
        self.assertFalse(os.path.lexists(prep_ro["cwd"] / "node_modules"))


if __name__ == "__main__":
    unittest.main()
