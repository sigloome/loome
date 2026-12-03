"""loome.py config commit: shared config files reach the target branch without a checkout.

Fake HOME, temporary clones and a temporary bare remote only.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
LOOME = REPO / "install" / "loome.py"
CFG = ".loome/config/project.json"
GUIDE = ".loome/config/review-guide.md"


def git(cwd, *args, env=None):
    p = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, env=env,
                       stdin=subprocess.DEVNULL)
    if p.returncode != 0:
        raise AssertionError(f"git {args}: {p.stderr}")
    return p.stdout.strip()


class ConfigCommitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-cc-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.env = {**{k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "LOOME_"))},
                    "HOME": str(self.home), "GIT_CONFIG_NOSYSTEM": "1",
                    "PYTHONDONTWRITEBYTECODE": "1"}
        self.bare = self.tmp / "remote.git"
        git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.bare))
        self.a = self.clone("a")
        (self.a / ".loome/config").mkdir(parents=True)
        (self.a / CFG).write_text('{"v": 1}\n')
        (self.a / GUIDE).write_text("guide 1\n")
        (self.a / ".loome/config/connectors.json").write_text("{}\n")
        (self.a / "app.txt").write_text("app\n")
        git(self.a, "add", "-A")
        git(self.a, "commit", "-q", "-m", "init")
        git(self.a, "push", "-q", "origin", "main")
        git(self.bare, "symbolic-ref", "HEAD", "refs/heads/main")
        self.b = self.clone("b")

    def clone(self, name):
        d = self.tmp / name
        git(self.tmp, "clone", "-q", str(self.bare), str(d))
        git(d, "config", "user.email", "t@example.com")
        git(d, "config", "user.name", "t")
        return d

    def cc(self, repo, *args, expect=0):
        p = subprocess.run(["python3", str(LOOME), "config", "commit", "--repo", str(repo), *args],
                           capture_output=True, text=True, env=self.env, stdin=subprocess.DEVNULL)
        self.assertEqual(p.returncode, expect, p.stdout + p.stderr)
        return json.loads(p.stdout) if p.stdout.strip() else {}

    def remote_file(self, path, branch="main"):
        return git(self.bare, "show", f"{branch}:{path}")

    def test_clean_case_pushes_and_fast_forwards(self):
        (self.a / CFG).write_text('{"v": 2}\n')
        res = self.cc(self.a, "-m", "cfg v2", CFG)
        self.assertTrue(res["data"]["pushed"])
        self.assertEqual(res["data"]["local_branch"], "fast-forwarded")
        self.assertEqual(self.remote_file(CFG), '{"v": 2}')
        self.assertEqual(git(self.a, "rev-parse", "HEAD"), res["data"]["commit"])
        self.assertEqual(git(self.a, "status", "--porcelain"), "")
        self.assertEqual(git(self.bare, "log", "-1", "--format=%s", "main"), "cfg v2")

    def test_feature_branch_with_dirty_files_stays_untouched(self):
        git(self.a, "checkout", "-q", "-b", "feat/x")
        (self.a / "app.txt").write_text("app dirty\n")
        (self.a / ".loome/config/connectors.json").write_text('{"dirty": true}\n')
        (self.a / "new.txt").write_text("untracked\n")
        (self.a / GUIDE).write_text("guide 2\n")
        head = git(self.a, "rev-parse", "HEAD")
        res = self.cc(self.a, "-m", "guide", GUIDE)
        self.assertTrue(res["data"]["pushed"])
        self.assertEqual(res["data"]["local_branch"], "")
        self.assertEqual(self.remote_file(GUIDE), "guide 2")
        self.assertEqual(self.remote_file("app.txt"), "app")
        self.assertEqual(self.remote_file(".loome/config/connectors.json"), "{}")
        self.assertEqual(git(self.a, "rev-parse", "HEAD"), head)
        self.assertEqual(git(self.a, "branch", "--show-current"), "feat/x")
        self.assertEqual((self.a / "app.txt").read_text(), "app dirty\n")
        self.assertEqual(git(self.a, "diff", "--cached", "--name-only"), "")
        self.assertIn("connectors.json", git(self.a, "status", "--porcelain"))

    def test_dirty_other_file_on_target_branch_still_fast_forwards(self):
        (self.a / "app.txt").write_text("app dirty\n")
        (self.a / CFG).write_text('{"v": 3}\n')
        res = self.cc(self.a, "-m", "cfg", CFG)
        self.assertEqual(res["data"]["local_branch"], "fast-forwarded")
        self.assertEqual(git(self.a, "status", "--porcelain"), "M app.txt")

    def test_remote_moved_ahead_is_rebuilt_on_top(self):
        (self.b / "app.txt").write_text("app 2\n")
        git(self.b, "commit", "-q", "-am", "other")
        git(self.b, "push", "-q", "origin", "main")
        (self.a / CFG).write_text('{"v": 2}\n')
        res = self.cc(self.a, "-m", "cfg", CFG)
        self.assertTrue(res["data"]["pushed"])
        self.assertEqual(self.remote_file("app.txt"), "app 2")
        self.assertEqual(self.remote_file(CFG), '{"v": 2}')
        self.assertEqual((self.a / "app.txt").read_text(), "app 2\n")
        self.assertEqual(git(self.a, "status", "--porcelain"), "")

    def test_push_rejection_retries(self):
        hook = self.bare / "hooks" / "pre-receive"
        counter = self.tmp / "count"
        hook.write_text(f'#!/bin/sh\nif [ ! -f "{counter}" ]; then touch "{counter}"; '
                        'echo "busy" >&2; exit 1; fi\n')
        hook.chmod(0o755)
        (self.a / CFG).write_text('{"v": 2}\n')
        res = self.cc(self.a, "-m", "cfg", CFG)
        self.assertTrue(res["data"]["pushed"])
        self.assertEqual(res["data"]["tries"], 2)

    def test_conflicting_remote_change_exits_3(self):
        (self.b / CFG).write_text('{"v": "theirs"}\n')
        git(self.b, "commit", "-q", "-am", "theirs")
        git(self.b, "push", "-q", "origin", "main")
        (self.a / CFG).write_text('{"v": "ours"}\n')
        res = self.cc(self.a, "-m", "cfg", CFG, expect=3)
        self.assertEqual(res["data"]["conflicts"], [CFG])
        self.assertFalse(res["ok"])
        self.assertEqual(self.remote_file(CFG), '{"v": "theirs"}')

    def test_other_path_changed_remotely_is_not_a_conflict(self):
        (self.b / GUIDE).write_text("guide theirs\n")
        git(self.b, "commit", "-q", "-am", "theirs")
        git(self.b, "push", "-q", "origin", "main")
        (self.a / CFG).write_text('{"v": 2}\n')
        self.cc(self.a, "-m", "cfg", CFG)
        self.assertEqual(self.remote_file(GUIDE), "guide theirs")

    def test_refuses_paths_outside_loome_and_symlinks(self):
        (self.a / "app.txt").write_text("changed\n")
        p = subprocess.run(["python3", str(LOOME), "config", "commit", "--repo", str(self.a),
                            "-m", "x", "app.txt"], capture_output=True, text=True, env=self.env,
                           stdin=subprocess.DEVNULL)
        self.assertEqual(p.returncode, 2)
        self.assertIn(".loome/", p.stderr)
        (self.a / ".loome/config/link.json").symlink_to(self.a / "app.txt")
        p = subprocess.run(["python3", str(LOOME), "config", "commit", "--repo", str(self.a),
                            "-m", "x", ".loome/config/link.json"], capture_output=True, text=True,
                           env=self.env, stdin=subprocess.DEVNULL)
        self.assertEqual(p.returncode, 2)
        self.assertIn("symlink", p.stderr)
        self.assertEqual(self.remote_file("app.txt"), "app")

    def test_unchanged_is_a_noop(self):
        before = git(self.bare, "rev-parse", "main")
        res = self.cc(self.a, "-m", "cfg", CFG)
        self.assertIn("unchanged", res["data"]["notes"])
        self.assertFalse(res["data"]["pushed"])
        self.assertEqual(git(self.bare, "rev-parse", "main"), before)

    def test_no_push_keeps_commit_on_pending_ref(self):
        before = git(self.bare, "rev-parse", "main")
        (self.a / CFG).write_text('{"v": 2}\n')
        res = self.cc(self.a, "--no-push", "-m", "cfg", CFG)
        self.assertFalse(res["data"]["pushed"])
        self.assertEqual(git(self.bare, "rev-parse", "main"), before)
        self.assertEqual(git(self.a, "rev-parse", "refs/loome/config-pending/main"),
                         res["data"]["commit"])

    def test_install_config_sync_push_false_does_not_push(self):
        cfg = self.home / ".loome" / "config"
        cfg.mkdir(parents=True)
        (cfg / "loome.json").write_text('{"sync": {"push": false}}')
        before = git(self.bare, "rev-parse", "main")
        (self.a / CFG).write_text('{"v": 2}\n')
        res = self.cc(self.a, "-m", "cfg", CFG)
        self.assertFalse(res["data"]["pushed"])
        self.assertEqual(git(self.bare, "rev-parse", "main"), before)

    def test_second_commit_from_feature_branch_is_not_a_conflict(self):
        git(self.a, "checkout", "-q", "-b", "feat/x")
        (self.a / GUIDE).write_text("guide week 1\n")
        self.cc(self.a, "-m", "w1", GUIDE)
        (self.a / GUIDE).write_text("guide week 2\n")
        res = self.cc(self.a, "-m", "w2", GUIDE)
        self.assertTrue(res["data"]["pushed"])
        self.assertEqual(self.remote_file(GUIDE), "guide week 2")
        (self.a / GUIDE).write_text("guide week 3\n")
        self.cc(self.a, "-m", "w3", GUIDE)
        self.assertEqual(self.remote_file(GUIDE), "guide week 3")

    def test_third_party_change_between_two_commits_is_a_conflict(self):
        git(self.a, "checkout", "-q", "-b", "feat/x")
        (self.a / GUIDE).write_text("guide week 1\n")
        self.cc(self.a, "-m", "w1", GUIDE)
        git(self.b, "pull", "-q")
        (self.b / GUIDE).write_text("guide by a human\n")
        git(self.b, "commit", "-q", "-am", "human edit")
        git(self.b, "push", "-q", "origin", "main")
        (self.a / GUIDE).write_text("guide week 2\n")
        self.cc(self.a, "-m", "w2", GUIDE, expect=3)
        self.assertEqual(self.remote_file(GUIDE), "guide by a human")

    def test_uses_the_target_branchs_configured_remote(self):
        other = self.tmp / "other.git"
        git(self.tmp, "clone", "-q", "--bare", str(self.bare), str(other))
        git(self.a, "remote", "rename", "origin", "upstream")
        git(self.a, "config", "branch.main.remote", "upstream")
        git(self.a, "remote", "add", "origin", str(other))
        git(self.a, "fetch", "-q", "origin")
        (self.a / CFG).write_text('{"v": 2}\n')
        res = self.cc(self.a, "--branch", "main", "-m", "cfg", CFG)
        self.assertEqual(res["data"]["remote"], "upstream")
        self.assertEqual(self.remote_file(CFG), '{"v": 2}')
        self.assertEqual(git(other, "show", f"main:{CFG}"), '{"v": 1}')

    def test_explicit_branch(self):
        git(self.a, "push", "-q", "origin", "main:release")
        (self.a / CFG).write_text('{"v": 2}\n')
        res = self.cc(self.a, "--branch", "release", "-m", "cfg", CFG)
        self.assertEqual(res["data"]["target"], "release")
        self.assertEqual(self.remote_file(CFG, "release"), '{"v": 2}')
        self.assertEqual(self.remote_file(CFG), '{"v": 1}')


if __name__ == "__main__":
    unittest.main()
