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

    def test_lost_race_is_retried_but_denial_is_not(self):
        hook = self.bare / "hooks" / "pre-receive"
        counter = self.tmp / "count"
        # The first push reports a lost race (the hook's words reach git's stderr as "remote:").
        hook.write_text(f'#!/bin/sh\nif [ ! -f "{counter}" ]; then touch "{counter}"; '
                        'echo "failed to update ref: the branch moved" >&2; exit 1; fi\nexit 0\n')
        hook.chmod(0o755)
        (self.a / CFG).write_text('{"v": 2}\n')
        res = self.cc(self.a, "-m", "cfg", CFG)
        self.assertTrue(res["data"]["pushed"])
        self.assertEqual(res["data"]["tries"], 2)
        hook.write_text('#!/bin/sh\necho "denied" >&2\nexit 1\n')
        (self.a / CFG).write_text('{"v": 3}\n')
        res = self.cc(self.a, "-m", "cfg", CFG, expect=1)
        self.assertEqual(res["data"]["tries"], 1)
        self.assertIn("next", res["data"])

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

    def advance_remote(self, path, text):
        git(self.b, "pull", "-q")
        p = self.b / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        git(self.b, "add", "-A")
        git(self.b, "commit", "-q", "-m", "remote edit")
        git(self.b, "push", "-q", "origin", "main")

    def test_f1_dirty_non_ascii_and_spaced_paths_block_fast_forward(self):
        for name in ("文档/说明.md", "my doc.md"):
            self.advance_remote(name, "v1\n")
        git(self.a, "pull", "-q")
        for name in ("文档/说明.md", "my doc.md"):
            self.advance_remote(name, "v2\n")
            (self.a / name).write_text("uncommitted\n")
        (self.a / CFG).write_text('{"v": 2}\n')
        res = self.cc(self.a, "-m", "cfg", CFG)
        self.assertTrue(res["data"]["pushed"])
        self.assertIn("not updated", res["data"]["local_branch"])
        for name in ("文档/说明.md", "my doc.md"):
            self.assertEqual((self.a / name).read_text(), "uncommitted\n")

    def test_f2_untracked_file_at_incoming_path_is_kept(self):
        self.advance_remote("incoming.txt", "remote\n")
        (self.a / "incoming.txt").write_text("my untracked\n")
        (self.a / CFG).write_text('{"v": 2}\n')
        res = self.cc(self.a, "-m", "cfg", CFG)
        self.assertIn("not updated", res["data"]["local_branch"])
        self.assertEqual((self.a / "incoming.txt").read_text(), "my untracked\n")

    def test_f3_no_merge_base_with_differing_remote_blob_conflicts(self):
        git(self.a, "checkout", "-q", "--orphan", "solo")
        git(self.a, "rm", "-rq", "--cached", ".")
        (self.a / GUIDE).write_text("ours\n")
        git(self.a, "add", GUIDE)
        git(self.a, "commit", "-q", "-m", "solo")
        self.cc(self.a, "--branch", "main", "-m", "g", GUIDE, expect=3)
        self.assertEqual(self.remote_file(GUIDE), "guide 1")

    def test_f4_only_config_and_not_ignored(self):
        local = self.a / ".loome/local"
        local.mkdir(parents=True)
        (local / "tok").write_text("secret\n")
        p = subprocess.run(["python3", str(LOOME), "config", "commit", "--repo", str(self.a),
                            "-m", "x", ".loome/local/tok"], capture_output=True, text=True,
                           env=self.env, stdin=subprocess.DEVNULL)
        self.assertEqual(p.returncode, 2)
        (self.a / ".gitignore").write_text(".loome/config/private.json\n")
        (self.a / ".loome/config/private.json").write_text("{}\n")
        p = subprocess.run(["python3", str(LOOME), "config", "commit", "--repo", str(self.a),
                            "-m", "x", ".loome/config/private.json"], capture_output=True,
                           text=True, env=self.env, stdin=subprocess.DEVNULL)
        self.assertEqual(p.returncode, 2)
        self.assertIn("ignored", p.stderr)

    def test_f5_failure_after_push_still_reports_pushed(self):
        import io
        import sys
        sys.path.insert(0, str(REPO / "install"))
        from loome_install import config_commit  # noqa: PLC0415

        def boom(*a, **k):
            raise RuntimeError("disk full")
        orig = config_commit._remember
        config_commit._remember = boom
        self.addCleanup(setattr, config_commit, "_remember", orig)
        old = os.environ.get("HOME")
        os.environ["HOME"] = str(self.home)
        self.addCleanup(lambda: os.environ.__setitem__("HOME", old) if old else None)
        (self.a / CFG).write_text('{"v": 2}\n')
        buf = io.StringIO()
        code = config_commit.run(self.a, [CFG], "cfg", None, False, buf)
        res = json.loads(buf.getvalue())
        self.assertEqual(code, 0)
        self.assertTrue(res["data"]["pushed"])
        self.assertTrue(any("disk full" in n for n in res["data"]["notes"]))
        self.assertEqual(self.remote_file(CFG), '{"v": 2}')

    def test_f6_case_only_mismatch_with_target_is_refused(self):
        self.advance_remote(".loome/config/sub/x.json", "{}\n")
        git(self.a, "pull", "-q")
        (self.a / ".loome/config/Sub").mkdir(exist_ok=True)
        (self.a / ".loome/config/Sub/x.json").write_text('{"a": 1}\n')
        p = subprocess.run(["python3", str(LOOME), "config", "commit", "--repo", str(self.a),
                            "-m", "x", ".loome/config/Sub/x.json"], capture_output=True,
                           text=True, env=self.env, stdin=subprocess.DEVNULL)
        self.assertEqual(p.returncode, 2)
        self.assertIn("case", p.stderr)

    def test_f8_dry_run_writes_nothing(self):
        (self.a / CFG).write_text('{"v": 2}\n')
        refs = git(self.a, "for-each-ref")
        objs = git(self.a, "count-objects", "-v")
        res = self.cc(self.a, "--dry-run", "-m", "cfg", CFG)
        self.assertTrue(res["data"]["dry_run"])
        self.assertTrue(res["data"]["would_commit"])
        self.assertEqual(git(self.a, "for-each-ref"), refs)
        self.assertEqual(git(self.a, "count-objects", "-v"), objs)
        self.assertEqual(self.remote_file(CFG), '{"v": 1}')

    def test_f8_conflict_names_the_next_command(self):
        self.advance_remote(CFG, '{"v": "theirs"}\n')
        (self.a / CFG).write_text('{"v": "ours"}\n')
        res = self.cc(self.a, "-m", "cfg", CFG, expect=3)
        self.assertIn("config commit", res["data"]["next"])

    def test_f10_f11_caller_git_env_and_missing_identity(self):
        git(self.a, "config", "--unset", "user.name")
        (self.a / CFG).write_text('{"v": 2}\n')
        self.env["GIT_DIR"] = str(self.bare)
        self.env["GIT_INDEX_FILE"] = str(self.tmp / "stray-index")
        res = self.cc(self.a, "-m", "cfg", CFG)
        self.assertTrue(res["data"]["pushed"])
        self.assertEqual(self.remote_file(CFG), '{"v": 2}')

    def test_r1_worktrees_do_not_share_last_pushed(self):
        w1, w2 = self.tmp / "w1", self.tmp / "w2"
        git(self.a, "worktree", "add", "-q", "-b", "f1", str(w1))
        git(self.a, "worktree", "add", "-q", "-b", "f2", str(w2))
        (w1 / GUIDE).write_text("A\n")
        self.cc(w1, "-m", "a", GUIDE)
        (w2 / GUIDE).write_text("C\n")
        self.cc(w2, "-m", "c", GUIDE, expect=3)
        self.assertEqual(self.remote_file(GUIDE), "A")

    def test_r2_runtime_failure_is_json_exit_1(self):
        git(self.a, "remote", "set-url", "origin", str(self.tmp / "nowhere.git"))
        (self.a / CFG).write_text('{"v": 2}\n')
        res = self.cc(self.a, "-m", "cfg", CFG, expect=1)
        self.assertFalse(res["ok"])
        self.assertIn("fetch", res["error"]["message"])
        self.assertIn("next", res["data"])

    def test_r3_path_unchanged_by_us_is_skipped_not_a_conflict(self):
        self.advance_remote(GUIDE, "guide theirs\n")
        (self.a / CFG).write_text('{"v": 2}\n')
        self.cc(self.a, "-m", "both", GUIDE, CFG)
        self.assertEqual(self.remote_file(CFG), '{"v": 2}')
        self.assertEqual(self.remote_file(GUIDE), "guide theirs")

    def test_r4_ignored_local_file_at_incoming_path_is_kept(self):
        (self.a / ".gitignore").write_text("ig.txt\n")
        git(self.a, "add", ".gitignore")
        git(self.a, "commit", "-q", "-m", "ignore")
        git(self.a, "push", "-q", "origin", "main")
        git(self.b, "pull", "-q")
        (self.b / "ig.txt").write_text("remote\n")
        git(self.b, "add", "-f", "ig.txt")
        git(self.b, "commit", "-q", "-m", "force add")
        git(self.b, "push", "-q", "origin", "main")
        (self.a / "ig.txt").write_text("mine ignored\n")
        (self.a / CFG).write_text('{"v": 2}\n')
        res = self.cc(self.a, "-m", "cfg", CFG)
        self.assertIn("not updated", res["data"]["local_branch"])
        self.assertEqual((self.a / "ig.txt").read_text(), "mine ignored\n")

    def test_r5_other_staged_content_of_our_path_stays_staged(self):
        (self.a / CFG).write_text('{"v": "staged"}\n')
        git(self.a, "add", CFG)
        (self.a / CFG).write_text('{"v": 3}\n')
        self.cc(self.a, "-m", "cfg", CFG)
        self.assertIn(CFG, git(self.a, "diff", "--cached", "--name-only"))

    def test_r6_status_rename_in_either_column_lists_its_source(self):
        from types import SimpleNamespace
        import sys
        sys.path.insert(0, str(REPO / "install"))
        from loome_install import config_commit  # noqa: PLC0415
        orig = config_commit._git
        self.addCleanup(setattr, config_commit, "_git", orig)
        for xy in ("R ", " R"):
            config_commit._git = lambda *a, _xy=xy, **k: SimpleNamespace(
                stdout=f"{_xy} new.txt\0old.txt\0?? other.txt\0")
            self.assertEqual(config_commit._dirty_paths(Path(".")),
                             {"new.txt", "old.txt", "other.txt"})

    def test_r7_mode_follows_the_target_not_the_disk(self):
        (self.a / CFG).write_text('{"v": 2}\n')
        (self.a / CFG).chmod(0o755)
        self.cc(self.a, "-m", "cfg", CFG)
        self.assertTrue(git(self.bare, "ls-tree", "main", CFG).startswith("100644"))

    def test_r8_help_names_the_config_dir(self):
        p = subprocess.run(["python3", str(LOOME), "config", "--help"], capture_output=True,
                           text=True, env=self.env, stdin=subprocess.DEVNULL)
        self.assertIn(".loome/config/", p.stdout)

    def test_explicit_branch(self):
        git(self.a, "push", "-q", "origin", "main:release")
        (self.a / CFG).write_text('{"v": 2}\n')
        res = self.cc(self.a, "--branch", "release", "-m", "cfg", CFG)
        self.assertEqual(res["data"]["target"], "release")
        self.assertEqual(self.remote_file(CFG, "release"), '{"v": 2}')
        self.assertEqual(self.remote_file(CFG), '{"v": 1}')


if __name__ == "__main__":
    unittest.main()
