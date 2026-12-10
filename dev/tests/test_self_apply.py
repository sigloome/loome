"""Self-apply of loome's own autopilot branches (decision D-4ba728c7).

Ids [SELF-APPLY.ACn] name the checks. Temporary git repos with a stub `dev/check.sh`, a local bare
`origin` and a fake HOME; the reinstall commands are recorded, never run.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))

import self_apply  # noqa: E402

GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.test",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.test"}


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        env = mock.patch.dict(os.environ, {"HOME": str(self.home), "TMPDIR": str(self.tmp), **GIT_ENV})
        env.start()
        self.addCleanup(env.stop)
        self.calls: list[list[str]] = []
        self.fail_step: str | None = None
        self.during_check = lambda: None
        self.repo = self.make_loome()

    def make_loome(self) -> Path:
        repo = self.tmp / "loome"
        for rel, text in (("install/loome.py", "# stub\n"), ("core/router.md", "# router\n"), ("a.txt", "x\n"),
                          ("dev/check.sh", "#!/bin/sh\n[ -f \"$(dirname \"$0\")/../FAIL\" ] && { echo broken; exit 1; }\n"
                                          "echo 'dev/check.sh: PASS (changed suite, 1 tests, 0 skipped)'\n")):
            (repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (repo / rel).write_text(text, encoding="utf-8")
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        git(repo, "add", ".")
        git(repo, "commit", "-q", "-m", "init")
        origin = self.tmp / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        git(repo, "remote", "add", "origin", str(origin))
        git(repo, "push", "-q", "origin", "main")
        return repo

    def branch(self, name="autopilot/x", files=(("b.txt", "y\n"),)):
        git(self.repo, "checkout", "-q", "-b", name)
        for rel, text in files:
            (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / rel).write_text(text, encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", f"work on {name}")
        git(self.repo, "checkout", "-q", "main")

    def advance_main(self, rel="c.txt", text="z\n"):
        (self.repo / rel).write_text(text, encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "main moves")

    def run_cmd(self, argv, timeout):
        """Real git and sh; the reinstall commands (python) are recorded and succeed unless told not to."""
        self.calls.append(argv)
        if argv[0] == sys.executable:
            step = "install" if argv[-1] == "--user" else argv[-1]
            return subprocess.CompletedProcess(argv, 3 if step == self.fail_step else 0, "", "")
        if argv[0] == "sh":
            self.during_check()
        if "push" in argv and self.fail_step == "push":
            return subprocess.CompletedProcess(argv, 1, "", "rejected")
        return self_apply._run(argv, timeout)

    def apply(self, branch="autopilot/x"):
        return self_apply.apply(self.repo, branch, run=self.run_cmd, home=self.home)

    def origin_main(self):
        return git(self.tmp / "origin.git", "rev-parse", "main")

    def reinstall_calls(self):
        return [c[-2:] if c[-1] == "--user" else c[-1:] for c in self.calls if c[0] == sys.executable]


class ApplyTests(Base):
    def test_self_apply_ac1_clean_branch_is_rebased_checked_merged_pushed_and_reinstalled(self):
        """[SELF-APPLY.AC1] D-4ba728c7: checks pass -> main fast-forwards to the rebased branch, push, install/doctor/sync."""
        self.branch()
        self.advance_main()  # the branch is behind main: it is rebased first
        git(self.repo, "push", "-q", "origin", "main")
        out = self.apply()
        self.assertTrue(out["ok"], out)
        self.assertEqual(git(self.repo, "rev-parse", "main"), out["sha"])
        self.assertEqual(self.origin_main(), out["sha"])
        self.assertTrue((self.repo / "b.txt").is_file() and (self.repo / "c.txt").is_file())
        self.assertEqual(git(self.repo, "branch", "--list", "autopilot/x"), "")
        self.assertEqual(self.reinstall_calls(), [["install", "--user"], ["doctor"], ["sync"]])
        self.assertEqual(git(self.repo, "worktree", "list", "--porcelain").count("worktree "), 1)

    def test_self_apply_ac2_failing_check_leaves_main_and_origin_alone(self):
        """[SELF-APPLY.AC2] the check fails or prints no PASS line: nothing merged, pushed or installed."""
        before = git(self.repo, "rev-parse", "main")
        self.branch(files=(("FAIL", "a test fails\n"),))
        out = self.apply()
        self.assertEqual(out["code"], "check_failed", out)
        self.assertFalse(out["ok"])
        self.assertNotIn("sha", out)
        self.assertEqual((git(self.repo, "rev-parse", "main"), self.origin_main()), (before, before))
        self.assertEqual(self.reinstall_calls(), [])
        self.assertNotEqual(git(self.repo, "branch", "--list", "autopilot/x"), "")  # kept for the owner

    def test_self_apply_ac3_safety_relevant_paths_trip_the_guard(self):
        """[SELF-APPLY.AC3] a branch touching a hook, permission rules or secret handling is never applied."""
        before = git(self.repo, "rev-parse", "main")
        self.branch(files=(("core/hooks/rm_guard.py", "x = 1\n"), ("b.txt", "y\n")))
        out = self.apply()
        self.assertEqual(out["code"], "safety_guard", out)
        self.assertEqual(out["paths"], ["core/hooks/rm_guard.py"])
        self.assertIn("core/hooks/rm_guard.py", out["detail"])
        self.assertEqual((git(self.repo, "rev-parse", "main"), self.origin_main()), (before, before))
        self.assertFalse(any(c[:2] == ["sh", str(self.repo / "dev" / "check.sh")] for c in self.calls))

    def test_self_apply_ac3_moving_a_guarded_file_still_trips_the_guard(self):
        """[SELF-APPLY.AC3] a rename out of a guarded path, or an odd file name, cannot slip past the guard."""
        git(self.repo, "checkout", "-q", "main")
        (self.repo / "core/hooks").mkdir(parents=True)
        (self.repo / "core/hooks/rm_guard.py").write_text("a\nb\nc\nd\n", encoding="utf-8")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "hook")
        git(self.repo, "push", "-q", "origin", "main")
        self.branch(name="autopilot/mv", files=(("core/hooks/é x.py", "z\n"),))
        git(self.repo, "checkout", "-q", "autopilot/mv")
        git(self.repo, "mv", "core/hooks/rm_guard.py", "attic.py")
        git(self.repo, "commit", "-q", "-m", "move")
        git(self.repo, "checkout", "-q", "main")
        out = self.apply("autopilot/mv")
        self.assertEqual(out["code"], "safety_guard", out)
        self.assertEqual(sorted(out["paths"]), ["core/hooks/rm_guard.py", "core/hooks/é x.py"])

    def test_self_apply_ac3_guard_paths(self):
        """[SELF-APPLY.AC3] which paths count as safety-relevant."""
        hits = self_apply.guard_hits([
            "core/hooks/secret_guard.py", "core/hooks/pointers.json", "adapters/git/hooks/pre-push",
            "adapters/claude-code/permissions.json", "core/permissions.json", "install/loome_install/permissions.py",
            "adapters/claude-code/pointers.json", "adapters/codex/adapter.py", "adapters/claude-code/runner/claude_runner.py",
            "install/loome_install/secrets.py", "install/loome_install/posture.py", "core/delivery-workflow/signals.py",
            "core/delivery-workflow/self_apply.py", "dev/check.sh", "install/loome_install/pointers.py",
            "install/loome_install/extensions.py", "install/loome_install/confmerge.py",
            "core/formats/hooks-json/README.md", "core/runner/port.py", "dev/bench/arms/build_arm.py",
            "install/loome_install/restore.py", "install/loome_install/sync.py"])
        self.assertEqual(len(hits), 22)
        self.assertEqual(self_apply.guard_hits([
            "core/delivery-workflow/autopilot.py", "README.md", "core/skills/reviewing-changes/SKILL.md",
            "dev/tests/test_init.py", "core/workflow/plugins.py"]), [])

    def test_self_apply_ac4_rebase_conflict_is_reported_and_main_untouched(self):
        """[SELF-APPLY.AC4] a branch that does not rebase cleanly is left for the owner."""
        self.branch(files=(("a.txt", "branch\n"),))
        before_branch = git(self.repo, "rev-parse", "autopilot/x")
        self.advance_main(rel="a.txt", text="main\n")
        git(self.repo, "push", "-q", "origin", "main")
        before = git(self.repo, "rev-parse", "main")
        out = self.apply()
        self.assertEqual(out["code"], "rebase_conflict", out)
        self.assertEqual(git(self.repo, "rev-parse", "main"), before)
        self.assertEqual(git(self.repo, "rev-parse", "autopilot/x"), before_branch)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_self_apply_ac5_main_checkout_must_be_on_main_and_clean(self):
        """[SELF-APPLY.AC5] the checkout is on another branch or dirty: nothing is done."""
        self.branch()
        (self.repo / "a.txt").write_text("dirty\n", encoding="utf-8")
        self.assertEqual(self.apply()["code"], "main_dirty")
        git(self.repo, "checkout", "-q", "--", "a.txt")
        git(self.repo, "checkout", "-q", "autopilot/x")
        self.assertEqual(self.apply()["code"], "main_not_checked_out")
        git(self.repo, "checkout", "-q", "main")
        self.advance_main()  # not pushed yet
        self.assertEqual(self.apply()["code"], "main_not_synced")
        self.assertEqual(self.reinstall_calls(), [])

    def test_self_apply_ac5_checkout_changed_during_the_check_is_not_merged_or_installed(self):
        """[SELF-APPLY.AC5] someone switches branch or leaves a file (even untracked) while the check runs."""
        self.branch()
        before = git(self.repo, "rev-parse", "main")
        for code, change in (
                ("main_dirty", lambda: (self.repo / "core/new.py").write_text("x\n", encoding="utf-8")),
                ("main_not_checked_out", lambda: git(self.repo, "checkout", "-q", "-b", "owner-work"))):
            with self.subTest(code=code):
                (self.repo / "core/new.py").unlink(missing_ok=True)
                self.during_check = change
                self.assertEqual(self.apply()["code"], code)
                self.assertEqual((git(self.repo, "rev-parse", "HEAD"), self.origin_main()), (before, before))
                self.assertNotEqual(git(self.repo, "branch", "--list", "autopilot/x"), "")
        self.assertEqual(self.reinstall_calls(), [])

    def test_self_apply_ac6_push_failure_names_the_merged_sha_and_installs_nothing(self):
        """[SELF-APPLY.AC6] the push is rejected after the merge: reported with the sha, no reinstall."""
        self.branch()
        self.fail_step = "push"
        out = self.apply()
        self.assertEqual((out["code"], out["sha"]), ("push_failed", git(self.repo, "rev-parse", "main")))
        self.assertEqual(self.reinstall_calls(), [])

    def test_self_apply_ac6_reinstall_failure_names_the_merged_sha(self):
        """[SELF-APPLY.AC6] main was merged and pushed, then sync stopped: the result says so with the sha."""
        self.branch()
        self.fail_step = "sync"
        out = self.apply()
        self.assertEqual(out["code"], "sync_failed", out)
        self.assertEqual(out["sha"], git(self.repo, "rev-parse", "main"))
        self.assertEqual(self.origin_main(), out["sha"])

    def test_self_apply_ac7_only_loome_checkouts_are_applied(self):
        """[SELF-APPLY.AC7] the tick hook returns None for any other repository (its owner accepts it)."""
        other = self.tmp / "biz"
        other.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(other)], check=True)
        self.assertIsNone(self_apply.for_tick(str(other), "autopilot/x"))
        self.assertTrue(self_apply.is_loome_checkout(self.repo))


if __name__ == "__main__":
    unittest.main()
