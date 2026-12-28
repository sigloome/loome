"""Tests for WI-912fd3df Slice 1: self_apply check_timeout, SIGTERM capture, Stage A ff,
rebase_conflict diagnostics, and config defaults/validation.

All tests use isolated temp directories, fake HOME/LOOME_STATE_ROOT, and synthetic git repos.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import apply_review  # noqa: E402
import config as cfg_mod  # noqa: E402
import full_suite_batch  # noqa: E402
import quota_runs  # noqa: E402
import self_apply  # noqa: E402
from review_stub import CONFIG, ReviewStub  # noqa: E402

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.test",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.test",
}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class SelfApplyRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.sr = self.tmp / "state"
        self.sr.mkdir()
        env = mock.patch.dict(os.environ, {
            "HOME": str(self.home),
            "TMPDIR": str(self.tmp),
            "LOOME_STATE_ROOT": str(self.sr),
            **GIT_ENV,
        })
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("LOOME_PROJECT_CONFIG", None)
        os.environ.pop("LOOME_SELF_APPLY_CHECK_TIMEOUT", None)

        self.stub = ReviewStub(self.tmp)
        self.cfg = copy.deepcopy(CONFIG)
        for patcher in (
            mock.patch.object(apply_review, "ADAPTERS", self.stub.adapters),
            mock.patch.object(quota_runs, "load_config", lambda *a, **k: self.cfg),
            mock.patch.object(tempfile, "tempdir", None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

        self.repo, self.origin = self._make_loome()

    def _make_loome(self) -> tuple[Path, Path]:
        repo = self.tmp / "loome"
        for rel, text in (
            ("install/loome.py", "# stub\n"),
            ("core/router.md", "# router\n"),
            ("a.txt", "base\n"),
            ("core/skills/reviewing-changes/SKILL.md", "MAIN RULES\n"),
            (
                "dev/check.sh",
                "#!/bin/sh\necho 'dev/check.sh: PASS (changed suite, 1 tests, 0 skipped)'\n",
            ),
        ):
            (repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (repo / rel).write_text(text, encoding="utf-8")
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "init")
        origin = self.tmp / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        _git(repo, "remote", "add", "origin", str(origin))
        _git(repo, "push", "-q", "origin", "main")
        return repo, origin

    def _branch(self, name: str = "autopilot/x", files: tuple[tuple[str, str], ...] = (("b.txt", "y\n"),)) -> None:
        _git(self.repo, "checkout", "-q", "-b", name)
        for rel, text in files:
            (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / rel).write_text(text, encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-q", "-m", f"work on {name}")
        _git(self.repo, "checkout", "-q", "main")

    def _run_cmd(self, argv: list[str], timeout: int) -> subprocess.CompletedProcess:
        if argv[0] == sys.executable:
            return subprocess.CompletedProcess(argv, 0, "ok\n", "")
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)

    def test_wi_912fd3df_resolve_check_timeout_priority_and_scaling(self):
        self.assertEqual(self_apply.CHECK_TIMEOUT, 3600)
        self.assertEqual(self_apply._resolve_check_timeout(self.repo, state_root=self.sr), 3600)

        # Project config self_apply.check_timeout_s overrides default 3600
        dev_cfg = self.repo / "dev" / "loome-project.json"
        dev_cfg.write_text(json.dumps({
            "delivery": {
                "project": "loome",
                "self_apply": {"check_timeout_s": 4200},
            },
        }), encoding="utf-8")
        self.assertEqual(self_apply._resolve_check_timeout(self.repo, state_root=self.sr), 4200)

        # full_suite_batch effective_duration_s scales up when 1.5x > base (capped at 7200)
        st = full_suite_batch.load_state(self.sr, "loome")
        st["effective_duration_s"] = 3200.0  # 1.5x = 4800 > 4200
        full_suite_batch.save_state(self.sr, "loome", st)
        self.assertEqual(self_apply._resolve_check_timeout(self.repo, state_root=self.sr), 4800)

        st["effective_duration_s"] = 6000.0  # 1.5x = 9000 -> capped at 7200
        full_suite_batch.save_state(self.sr, "loome", st)
        self.assertEqual(self_apply._resolve_check_timeout(self.repo, state_root=self.sr), 7200)

        # LOOME_SELF_APPLY_CHECK_TIMEOUT env pins above config and scaling
        with mock.patch.dict(os.environ, {"LOOME_SELF_APPLY_CHECK_TIMEOUT": "1500"}):
            self.assertEqual(self_apply._resolve_check_timeout(self.repo, state_root=self.sr), 1500)
            # Explicit arg beats env
            self.assertEqual(self_apply._resolve_check_timeout(self.repo, state_root=self.sr, explicit=900), 900)

    def test_wi_912fd3df_run_check_sigterm_flushes_diagnostic_output(self):
        script = self.tmp / "trap_check.sh"
        script.write_text(
            "#!/bin/sh\n"
            "trap 'echo \"FLUSHED_DIAGNOSTIC_ON_SIGTERM\"; exit 143' TERM\n"
            "echo \"STARTING_CHECK\"\n"
            "sleep 30 &\n"
            "wait $!\n",
            encoding="utf-8",
        )
        rc, output, timed_out = self_apply._run_check(["sh", str(script)], timeout=1, cwd=self.tmp, grace_s=5.0)
        self.assertTrue(timed_out)
        self.assertEqual(rc, 143)
        self.assertIn("STARTING_CHECK", output)
        self.assertIn("FLUSHED_DIAGNOSTIC_ON_SIGTERM", output)

    def test_wi_912fd3df_run_check_sigkill_fallback_when_sigterm_ignored(self):
        script = self.tmp / "ignore_term.sh"
        script.write_text(
            "#!/bin/sh\n"
            "trap '' TERM\n"
            "echo \"IGNORING_TERM\"\n"
            "sleep 30\n",
            encoding="utf-8",
        )
        rc, output, timed_out = self_apply._run_check(["sh", str(script)], timeout=1, cwd=self.tmp, grace_s=0.3)
        self.assertTrue(timed_out)
        self.assertNotEqual(rc, 0)
        self.assertIn("IGNORING_TERM", output)

    def test_wi_912fd3df_apply_check_timeout_and_multiline_check_failed(self):
        self._branch()

        def timeout_run(argv, timeout):
            if "check.sh" in str(argv):
                return subprocess.CompletedProcess(
                    argv, 124,
                    "line 1\nFAIL: test_slow_case\n",
                    "TimeoutExpired: timed out\n",
                )
            return self._run_cmd(argv, timeout)

        with mock.patch.dict(os.environ, {"LOOME_SELF_APPLY_CHECK_TIMEOUT": "42"}):
            out = self_apply.apply(self.repo, "autopilot/x", run=timeout_run, home=self.home)
        self.assertFalse(out["ok"])
        self.assertEqual(out["code"], "check_timeout")
        self.assertEqual(out["timeout_s"], 42)
        self.assertIn("check timed out after 42s", out["detail"])
        self.assertIn("FAIL: test_slow_case", out["detail"])

        # check_failed preserves up to 30 lines of traceback/output
        lines = [f"trace line {i}" for i in range(1, 35)]

        def fail_run(argv, timeout):
            if "check.sh" in str(argv):
                return subprocess.CompletedProcess(argv, 1, "\n".join(lines) + "\n", "")
            return self._run_cmd(argv, timeout)

        out_fail = self_apply.apply(self.repo, "autopilot/x", run=fail_run, home=self.home)
        self.assertEqual(out_fail["code"], "check_failed")
        self.assertIn("trace line 34", out_fail["detail"])
        self.assertIn("trace line 5", out_fail["detail"])
        self.assertNotIn("trace line 4\n", out_fail["detail"])

    def test_wi_912fd3df_stage_a_fast_forwards_behind_main_and_rejects_ahead_main(self):
        self._branch()

        # Simulate another machine pushing a disjoint commit to origin/main
        peer = self.tmp / "peer"
        subprocess.run(["git", "clone", "-q", "-b", "main", str(self.origin), str(peer)], check=True)
        (peer / "peer.txt").write_text("from peer\n", encoding="utf-8")
        _git(peer, "add", "peer.txt")
        _git(peer, "commit", "-q", "-m", "peer commit")
        _git(peer, "push", "-q", "origin", "HEAD:refs/heads/main")
        peer_sha = _git(peer, "rev-parse", "HEAD")

        out = self_apply.apply(self.repo, "autopilot/x", run=self._run_cmd, home=self.home)
        self.assertTrue(out["ok"], out)
        self.assertEqual(_git(self.repo, "merge-base", peer_sha, "main"), peer_sha)

        # When local main is ahead of origin/main, main_not_synced is still returned
        self._branch(name="autopilot/y", files=(("c.txt", "z\n"),))
        (self.repo / "local_only.txt").write_text("ahead\n", encoding="utf-8")
        _git(self.repo, "add", "local_only.txt")
        _git(self.repo, "commit", "-q", "-m", "local ahead")
        out_ahead = self_apply.apply(self.repo, "autopilot/y", run=self._run_cmd, home=self.home)
        self.assertFalse(out_ahead["ok"])
        self.assertEqual(out_ahead["code"], "main_not_synced")

    def test_wi_912fd3df_rebase_conflict_captures_files_and_base_sha_before_abort(self):
        self._branch(files=(("a.txt", "branch change\n"),))
        (self.repo / "a.txt").write_text("main change\n", encoding="utf-8")
        _git(self.repo, "add", "a.txt")
        _git(self.repo, "commit", "-q", "-m", "main conflict")
        _git(self.repo, "push", "-q", "origin", "main")
        base_sha = _git(self.repo, "rev-parse", "main")

        out = self_apply.apply(self.repo, "autopilot/x", run=self._run_cmd, home=self.home)
        self.assertFalse(out["ok"])
        self.assertEqual(out["code"], "rebase_conflict")
        self.assertEqual(out["conflicted_files"], ["a.txt"])
        self.assertEqual(out["base_sha"], base_sha)
        self.assertTrue(out.get("rebase_commit"))
        self.assertIn("a.txt", out["detail"])
        self.assertIn(base_sha[:12], out["detail"])
        self.assertEqual(_git(self.repo, "status", "--porcelain"), "")

    def test_wi_912fd3df_config_defaults_and_self_apply_validation(self):
        defaults = cfg_mod.validate_auto_accept(True)
        self.assertEqual(
            defaults["continue_on"],
            ["check_failed", "review_must_fix", "rebase_conflict", "check_timeout"],
        )
        loome_policy = cfg_mod.resolve_repo_auto_accept(REPO)
        self.assertIn("rebase_conflict", loome_policy["continue_on"])
        self.assertIn("check_timeout", loome_policy["continue_on"])

        self.assertEqual(cfg_mod.validate_self_apply({"check_timeout_s": 5400}), {"check_timeout_s": 5400})
        for bad in (
            "fast",
            {"unknown": 1},
            {"check_timeout_s": 0},
            {"check_timeout_s": -10},
            {"check_timeout_s": True},
            {"check_timeout_s": "3600"},
        ):
            with self.subTest(bad=bad), self.assertRaises(cfg_mod.ConfigError):
                cfg_mod.validate_self_apply(bad)

        bad_cfg = self.tmp / "bad-project.json"
        bad_cfg.write_text(json.dumps({"delivery": {"self_apply": {"check_timeout_s": -1}}}), encoding="utf-8")
        with self.assertRaises(cfg_mod.ConfigError):
            cfg_mod.load(explicit=str(bad_cfg), cwd=self.tmp)


if __name__ == "__main__":
    unittest.main()
