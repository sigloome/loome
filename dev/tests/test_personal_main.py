"""End-to-end CLI tests for `delivery.py personal-main <status|sync>`.

Runs the real CLI entrypoint via subprocess with a fake HOME, DEVNULL stdin, and
temporary bare remotes + working clones (CLI-12).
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
DELIVERY = REPO / "core/delivery-workflow/delivery.py"


class PersonalMainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-pm-test-"))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "GIT_AUTHOR_NAME": "Alice",
            "GIT_AUTHOR_EMAIL": "alice@example.com",
            "GIT_COMMITTER_NAME": "Alice",
            "GIT_COMMITTER_EMAIL": "alice@example.com",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": str(self.home / ".gitconfig"),
        }
        (self.home / ".gitconfig").write_text(
            "[user]\n\tname = Alice\n\temail = alice@example.com\n[init]\n\tdefaultBranch = master\n",
            encoding="utf-8",
        )
        self.remote = self.tmp / "origin.git"
        self.work = self.tmp / "app"
        self._git(self.tmp, "init", "--bare", str(self.remote))
        self._git(self.tmp, "clone", str(self.remote), str(self.work))
        self._commit_file(self.work, "base.txt", "base\n", "chore: initial commit")
        self._git(self.work, "push", "-u", "origin", "master")
        self._git(self.remote, "symbolic-ref", "HEAD", "refs/heads/master")
        self._git(self.work, "remote", "set-head", "origin", "master")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _git(self, cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True, text=True, stdin=subprocess.DEVNULL, env=self.env,
        )
        self.assertEqual(proc.returncode, 0, f"git {args} failed:\n{proc.stdout}\n{proc.stderr}")
        return proc.stdout.strip()

    def _commit_file(self, cwd: Path, name: str, content: str, msg: str) -> str:
        path = cwd / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        self._git(cwd, "add", name)
        self._git(cwd, "commit", "-m", msg)
        return self._git(cwd, "rev-parse", "HEAD")

    def _run_cli(self, *args: str, cwd: Path | None = None) -> tuple[int, dict]:
        proc = subprocess.run(
            [sys.executable, "-B", str(DELIVERY), "personal-main", *args],
            capture_output=True, text=True, stdin=subprocess.DEVNULL,
            env=self.env, cwd=str(cwd or self.tmp),
        )
        self.assertTrue(proc.stdout.strip(), f"empty stdout (rc={proc.returncode}, stderr={proc.stderr})")
        return proc.returncode, json.loads(proc.stdout)

    def test_sync_merges_linear_and_parallel_branches_dedups_ancestors_and_pushes(self):
        # Create a linear chain (simulating child worktrees) plus an independent branch,
        # plus an excluded backup branch and dirty shared checkout.
        self._git(self.work, "checkout", "-b", "feature/mall")
        sha_a = self._commit_file(self.work, "mall.txt", "v1\n", "feat: mall v1")
        self._git(self.work, "checkout", "-b", "feature/mall--child")
        sha_b = self._commit_file(self.work, "mall.txt", "v2\n", "feat: mall v2")
        self._git(self.work, "branch", "feature/mall--dup", sha_b)

        self._git(self.work, "checkout", "master")
        self._git(self.work, "checkout", "-b", "loome/alice/other")
        sha_c = self._commit_file(self.work, "other.txt", "ok\n", "feat: other")

        self._git(self.work, "checkout", "master")
        self._git(self.work, "checkout", "-b", "backup/old")
        self._commit_file(self.work, "backup.txt", "ignore\n", "chore: backup")

        # Leave the shared checkout dirty on master to prove sync never touches it.
        self._git(self.work, "checkout", "master")
        (self.work / "dirty.txt").write_text("unsaved\n", encoding="utf-8")

        rc, st = self._run_cli("status", "--repo", str(self.work))
        self.assertEqual(rc, 0, st)
        self.assertTrue(st["ok"])
        data = st["data"]
        self.assertEqual(data["branch"], "loome/alice/master")
        self.assertEqual(data["verdict"], "sync_needed")
        selected_names = {b["name"] for b in data["branches"]}
        # Between equal-commit branches outside <prefix>/<user>/, shorter name wins deterministically.
        self.assertEqual(selected_names, {"feature/mall--dup", "loome/alice/other"})
        subsumed_names = {b["name"]: b["reason"] for b in data["subsumed_branches"]}
        self.assertEqual(subsumed_names.get("feature/mall"), "ancestor")
        self.assertEqual(subsumed_names.get("feature/mall--child"), "same_commit")

        # Dry run writes nothing.
        rc, dry = self._run_cli("sync", "--repo", str(self.work), "--dry-run")
        self.assertEqual(rc, 0, dry)
        self.assertTrue(dry["data"]["dry_run"])
        self.assertTrue(dry["data"]["would_push"])
        self.assertEqual(
            self._git(self.remote, "branch", "--list", "loome/alice/master"),
            "",
        )

        # Real sync rebuilds and pushes automatically without disturbing the dirty checkout.
        rc, res = self._run_cli("sync", "--repo", str(self.work))
        self.assertEqual(rc, 0, res)
        self.assertTrue(res["ok"])
        d = res["data"]
        self.assertEqual(d["verdict"], "synced_and_pushed")
        self.assertTrue(d["rebuilt"])
        self.assertTrue(d["pushed"])
        self.assertEqual((self.work / "dirty.txt").read_text(encoding="utf-8"), "unsaved\n")
        self.assertEqual(self._git(self.work, "branch", "--show-current"), "master")

        # Remote now has loome/alice/master containing sha_a, sha_b, sha_c (and not backup/old).
        remote_tip = self._git(self.remote, "rev-parse", "refs/heads/loome/alice/master")
        self.assertEqual(remote_tip, d["tip"])
        self.assertIn("v2", self._git(self.remote, "show", "loome/alice/master:mall.txt"))
        self.assertIn("ok", self._git(self.remote, "show", "loome/alice/master:other.txt"))
        self.assertNotIn("backup.txt", self._git(self.remote, "ls-tree", "--name-only", "loome/alice/master"))
        # Both sha_b and sha_c are reachable on the remote.
        for sha in (sha_a, sha_b, sha_c):
            self._git(self.remote, "merge-base", "--is-ancestor", sha, remote_tip)

        # Rerunning sync immediately is an idempotent no-op.
        rc, res2 = self._run_cli("sync", "--repo", str(self.work))
        self.assertEqual(rc, 0, res2)
        self.assertEqual(res2["data"]["verdict"], "up_to_date")
        self.assertFalse(res2["data"]["rebuilt"])
        self.assertFalse(res2["data"]["pushed"])
        self.assertEqual(res2["data"]["tip"], remote_tip)

    def test_rebuild_force_with_lease_when_upstream_advances_and_archive_tag(self):
        self._git(self.work, "checkout", "-b", "loome/alice/feat1")
        self._commit_file(self.work, "feat1.txt", "1\n", "feat: one")
        self._git(self.work, "checkout", "master")

        rc, first = self._run_cli("sync", "--repo", str(self.work))
        self.assertEqual(rc, 0, first)
        first_tip = first["data"]["tip"]

        # Advance upstream master via a second clone.
        other = self.tmp / "other"
        self._git(self.tmp, "clone", str(self.remote), str(other))
        self._commit_file(other, "upstream.txt", "u\n", "feat: upstream change")
        self._git(other, "push", "origin", "master")

        # Sync rebuilds cleanly onto the new upstream master and force-with-lease pushes.
        rc, second = self._run_cli("sync", "--repo", str(self.work), "--archive")
        self.assertEqual(rc, 0, second)
        self.assertEqual(second["data"]["verdict"], "synced_and_pushed")
        self.assertNotEqual(second["data"]["tip"], first_tip)
        self.assertTrue(second["data"]["archived_tag"].startswith("archive/alice/master/"))
        self.assertEqual(
            self._git(self.remote, "rev-parse", "refs/heads/loome/alice/master"),
            second["data"]["tip"],
        )
        self.assertIn("u", self._git(self.remote, "show", "loome/alice/master:upstream.txt"))
        self.assertIn("1", self._git(self.remote, "show", "loome/alice/master:feat1.txt"))

    def test_conflict_aborts_cleanly_without_mutating_refs_or_leaving_worktrees(self):
        self._git(self.work, "checkout", "-b", "loome/alice/b1")
        self._commit_file(self.work, "shared.txt", "from b1\n", "feat: b1")
        self._git(self.work, "checkout", "master")
        self._git(self.work, "checkout", "-b", "loome/alice/b2")
        self._commit_file(self.work, "shared.txt", "from b2\n", "feat: b2")
        self._git(self.work, "checkout", "master")

        rc, err = self._run_cli("sync", "--repo", str(self.work))
        self.assertEqual(rc, 3, err)
        self.assertFalse(err["ok"])
        self.assertEqual(err["error"]["code"], "conflict")
        self.assertIn("shared.txt", err["error"]["conflicts"])
        # No temp worktrees leaked and no personal main ref created.
        wt_list = self._git(self.work, "worktree", "list")
        self.assertEqual(len(wt_list.splitlines()), 1)
        self.assertEqual(self._git(self.work, "branch", "--list", "loome/alice/master"), "")

    def test_config_opt_out_and_unsafe_segment_rejection(self):
        self._git(self.work, "checkout", "-b", "loome/alice/feat2")
        self._commit_file(self.work, "f2.txt", "2\n", "feat: two")
        self._git(self.work, "checkout", "master")

        # Invalid prefix / user rejected with usage exit code 2.
        rc, bad = self._run_cli("sync", "--repo", str(self.work), "--prefix", "../evil")
        self.assertEqual(rc, 2, bad)
        self.assertEqual(bad["error"]["code"], "usage")

        # Respect personal_main.push=false in ~/.loome/config/loome.json.
        cfg_file = self.home / ".loome/config/loome.json"
        cfg_file.parent.mkdir(parents=True)
        cfg_file.write_text(json.dumps({"personal_main": {"push": False}}), encoding="utf-8")

        rc, res = self._run_cli("sync", "--repo", str(self.work))
        self.assertEqual(rc, 0, res)
        self.assertEqual(res["data"]["verdict"], "synced_local")
        self.assertFalse(res["data"]["pushed"])
        self.assertEqual(res["data"]["push_disabled_reason"], "config:personal_main.push=false")
        self.assertEqual(self._git(self.remote, "branch", "--list", "loome/alice/master"), "")

    def test_sync_with_failing_repo_hook_after_branch_committed(self):
        self._git(self.work, "checkout", "-b", "loome/alice/hooked")
        self._commit_file(self.work, "h.txt", "ok\n", "feat: hooked")
        self._git(self.work, "checkout", "master")

        hooks = self.work / ".husky"
        hooks.mkdir()
        for name in ("pre-commit", "commit-msg", "post-checkout", "pre-push"):
            hook = hooks / name
            hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            hook.chmod(0o755)
        self._git(self.work, "config", "core.hooksPath", ".husky")

        rc, res = self._run_cli("sync", "--repo", str(self.work))
        self.assertEqual(rc, 0, res)
        self.assertEqual(res["data"]["verdict"], "synced_and_pushed")

    def test_holding_worktree_dirty_blocks_and_clean_updates_with_failing_hooks(self):
        self._git(self.work, "checkout", "-b", "loome/alice/f1")
        self._commit_file(self.work, "f1.txt", "1\n", "feat: f1")
        self._git(self.work, "checkout", "master")
        rc, first = self._run_cli("sync", "--repo", str(self.work))
        self.assertEqual(rc, 0, first)
        first_tip = first["data"]["tip"]

        # Check out personal main in a linked worktree and dirty it.
        pm_wt = self.tmp / "pm-wt"
        self._git(self.work, "worktree", "add", str(pm_wt), "loome/alice/master")
        (pm_wt / "wip.txt").write_text("unsaved\n", encoding="utf-8")

        self._git(self.work, "checkout", "-b", "loome/alice/f2")
        self._commit_file(self.work, "f2.txt", "2\n", "feat: f2")
        self._git(self.work, "checkout", "master")

        # Both dry-run and real sync must fail with exit 1 (state) and leave refs untouched.
        for extra in (("--dry-run",), ()):
            rc, err = self._run_cli("sync", "--repo", str(self.work), *extra)
            self.assertEqual(rc, 1, err)
            self.assertEqual(err["error"]["code"], "state")
            self.assertIn("next_command", err["error"])
            self.assertEqual(self._git(self.work, "rev-parse", "loome/alice/master"), first_tip)

        # Clean the holding worktree, install failing post-checkout & pre-push hooks, and sync.
        (pm_wt / "wip.txt").unlink()
        hooks = self.work / ".husky"
        hooks.mkdir()
        for name in ("post-checkout", "pre-push"):
            hook = hooks / name
            hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            hook.chmod(0o755)
        self._git(self.work, "config", "core.hooksPath", ".husky")

        rc, res = self._run_cli("sync", "--repo", str(self.work))
        self.assertEqual(rc, 0, res)
        self.assertEqual(res["data"]["verdict"], "synced_and_pushed")
        self.assertEqual(self._git(pm_wt, "branch", "--show-current"), "loome/alice/master")
        self.assertEqual(self._git(pm_wt, "rev-parse", "HEAD"), res["data"]["tip"])

    def test_cross_cwd_project_config_override_on_linked_worktree(self):
        # Put a project config inside the repo overriding personal_main_prefix by canonical repo name.
        cfg_dir = self.work / ".loome/config"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "project.json").write_text(
            json.dumps({"delivery": {"repositories": {"app": {"personal_main_prefix": "custom"}}}}),
            encoding="utf-8",
        )
        self._git(self.work, "add", ".loome/config/project.json")
        self._git(self.work, "commit", "-m", "chore: add project config")
        self._git(self.work, "push", "origin", "master")

        wt = self.tmp / "unrelated-wt-name"
        self._git(self.work, "worktree", "add", "-b", "feature/from-wt", str(wt), "master")
        self._commit_file(wt, "wt.txt", "ok\n", "feat: from wt")

        # Run from an unrelated cwd (self.tmp) pointing --repo at the linked worktree.
        rc, st = self._run_cli("status", "--repo", str(wt), cwd=self.tmp)
        self.assertEqual(rc, 0, st)
        self.assertEqual(st["data"]["branch"], "custom/alice/master")

        rc, res = self._run_cli("sync", "--repo", str(wt), cwd=self.tmp)
        self.assertEqual(rc, 0, res)
        self.assertEqual(res["data"]["branch"], "custom/alice/master")
        self.assertEqual(res["data"]["verdict"], "synced_and_pushed")

    def test_explicit_ancestor_branches_are_idempotent_and_flags_preserved(self):
        self._git(self.work, "checkout", "-b", "feature/parent")
        self._commit_file(self.work, "p.txt", "1\n", "feat: parent")
        self._git(self.work, "checkout", "-b", "feature/child")
        self._commit_file(self.work, "c.txt", "2\n", "feat: child")
        self._git(self.work, "checkout", "master")

        # Status next_command preserves explicit flags.
        rc, st = self._run_cli(
            "status", "--repo", str(self.work), "--prefix", "team", "--user", "bob",
            "--branch", "feature/child", "--branch", "feature/parent",
        )
        self.assertEqual(rc, 0, st)
        self.assertIn("--prefix team", st["data"]["next_command"])
        self.assertIn("--user bob", st["data"]["next_command"])
        self.assertIn("--branch feature/child", st["data"]["next_command"])

        rc, first = self._run_cli(
            "sync", "--repo", str(self.work), "--branch", "feature/child", "--branch", "feature/parent",
        )
        self.assertEqual(rc, 0, first)
        self.assertEqual([b["name"] for b in first["data"]["branches"]], ["feature/child"])
        self.assertEqual(first["data"]["subsumed_branches"][0]["name"], "feature/parent")
        self.assertEqual(first["data"]["subsumed_branches"][0]["reason"], "ancestor")

        # Rerunning with the same explicit args is an idempotent no-op.
        rc, second = self._run_cli(
            "sync", "--repo", str(self.work), "--branch", "feature/child", "--branch", "feature/parent",
        )
        self.assertEqual(rc, 0, second)
        self.assertEqual(second["data"]["verdict"], "up_to_date")
        self.assertFalse(second["data"]["rebuilt"])
        self.assertFalse(second["data"]["pushed"])

    def test_validation_rejects_bad_refnames_empty_flags_and_flag_like_remote(self):
        for bad_args in (
            ("--prefix", ""),
            ("--user", ""),
            ("--prefix", "a..b"),
            ("--user", "alice.lock"),
            ("--user", "alice."),
            ("--remote", "-evil"),
            ("--branch", "refs/heads/loome/alice/master"),
        ):
            with self.subTest(args=bad_args):
                rc, err = self._run_cli("sync", "--repo", str(self.work), *bad_args)
                self.assertEqual(rc, 2, err)
                self.assertEqual(err["error"]["code"], "usage")

    def test_local_only_repo_and_sync_push_override(self):
        local_repo = self.tmp / "local-only"
        local_repo.mkdir()
        self._git(local_repo, "init")
        self._commit_file(local_repo, "init.txt", "0\n", "chore: init")
        self._git(local_repo, "checkout", "-b", "feature/local")
        self._commit_file(local_repo, "l.txt", "1\n", "feat: local")
        self._git(local_repo, "checkout", "master")

        rc, res = self._run_cli("sync", "--repo", str(local_repo))
        self.assertEqual(rc, 0, res)
        self.assertEqual(res["data"]["verdict"], "synced_local")
        self.assertFalse(res["data"]["pushed"])
        self.assertEqual(res["data"]["push_disabled_reason"], "no_remote:origin")

        # sync.push=false disables push unless personal_main.push=true overrides it.
        cfg_file = self.home / ".loome/config/loome.json"
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(json.dumps({"sync": {"push": False}}), encoding="utf-8")
        self._git(self.work, "checkout", "-b", "feature/cfg")
        self._commit_file(self.work, "cfg.txt", "1\n", "feat: cfg")
        self._git(self.work, "checkout", "master")

        rc, res1 = self._run_cli("sync", "--repo", str(self.work))
        self.assertEqual(rc, 0, res1)
        self.assertFalse(res1["data"]["pushed"])
        rc, st1 = self._run_cli("status", "--repo", str(self.work))
        self.assertEqual(st1["data"]["verdict"], "up_to_date")  # no-op when push disabled

        cfg_file.write_text(
            json.dumps({"sync": {"push": False}, "personal_main": {"push": True}}),
            encoding="utf-8",
        )
        rc, res2 = self._run_cli("sync", "--repo", str(self.work))
        self.assertEqual(rc, 0, res2)
        self.assertTrue(res2["data"]["pushed"])
        self.assertEqual(res2["data"]["verdict"], "synced_and_pushed")

    def test_help_documents_exit_codes(self):
        for args in (("--help",), ("status", "--help"), ("sync", "--help")):
            proc = subprocess.run(
                [sys.executable, "-B", str(DELIVERY), "personal-main", *args],
                capture_output=True, text=True, stdin=subprocess.DEVNULL, env=self.env,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("Exit codes:", proc.stdout)

    def test_no_unmerged_branches_aligns_personal_main_with_upstream(self):
        rc, res = self._run_cli("sync", "--repo", str(self.work))
        self.assertEqual(rc, 0, res)
        master_sha = self._git(self.work, "rev-parse", "origin/master")
        self.assertEqual(res["data"]["tip"], master_sha)
        self.assertEqual(res["data"]["branches"], [])
        self.assertEqual(res["data"]["verdict"], "synced_and_pushed")
        self.assertEqual(
            self._git(self.remote, "rev-parse", "refs/heads/loome/alice/master"),
            master_sha,
        )

    def test_explicit_branch_and_no_push_flag(self):
        self._git(self.work, "checkout", "-b", "feature/one")
        self._commit_file(self.work, "one.txt", "1\n", "feat: one")
        self._git(self.work, "checkout", "master")
        self._git(self.work, "checkout", "-b", "feature/two")
        self._commit_file(self.work, "two.txt", "2\n", "feat: two")
        self._git(self.work, "checkout", "master")

        rc, res = self._run_cli("sync", "--repo", str(self.work), "--branch", "feature/one", "--no-push")
        self.assertEqual(rc, 0, res)
        self.assertEqual(res["data"]["verdict"], "synced_local")
        self.assertFalse(res["data"]["pushed"])
        self.assertEqual([b["name"] for b in res["data"]["branches"]], ["feature/one"])
        self.assertIn("1", self._git(self.work, "show", "loome/alice/master:one.txt"))
        self.assertNotIn("two.txt", self._git(self.work, "ls-tree", "--name-only", "loome/alice/master"))
        self.assertEqual(self._git(self.remote, "branch", "--list", "loome/alice/master"), "")


if __name__ == "__main__":
    unittest.main()
