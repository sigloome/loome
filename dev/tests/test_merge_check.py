"""Tests for Step 7: merge/push detection in commit-gate, repo-level pre-push hook, MC rubric and skills."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_testing import TestsTestCase, write_json  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
COMMIT_GATE = REPO / "core" / "hooks" / "commit_gate.py"
PRE_PUSH_SCRIPT = REPO / "adapters" / "git" / "hooks" / "pre-push"


class MergeCheckTests(TestsTestCase):
    def setUp(self):
        super().setUp()
        self.write(".gitignore", "local/\n.loome/\n")
        self.bare = self.tmp / "remote.git"
        subprocess.run(["git", "init", "--bare", "-q", str(self.bare)], env=self.env, check=True)
        # Ensure default branch is `main` and push initial commit to origin/main.
        self.write("src/app.py", "def run(): return 1\n")
        self.write_test("tests/test_app.py", name="app", value="True")
        self.git("checkout", "-q", "-B", "main")
        self.commit("initial")
        self.git("remote", "add", "origin", str(self.bare))
        self.git("push", "-q", "-u", "origin", "main")

    def set_pipeline(self, pipe: dict) -> None:
        path = self.repo / ".loome" / "config" / "project.json"
        conf = json.loads(path.read_text(encoding="utf-8"))
        conf["delivery"]["pipeline"] = pipe
        write_json(path, conf)

    def run_commit_gate(self, command: str, cwd: Path | None = None):
        return subprocess.run(
            [sys.executable, "-B", str(COMMIT_GATE)],
            input=json.dumps({"tool_name": "Bash", "tool_input": {"command": command},
                              "cwd": str(cwd or self.repo)}),
            text=True, capture_output=True, env=self.env,
        )

    def _setup_enforced_test_check(self):
        dec = self.data_cli("add", "decision", "--data", json.dumps({
            "title": "App returns 2", "status": "decided", "scope": "project",
            "scopes": ["app:src/app.py"], "project": "demo", "created_at": "2026-12-01T00:00:00Z",
        }))["record"]
        ck = self.ok(
            "checks", "add", "--kind", "test", "--title", "App test check",
            "--statement", "passes when app test passes at HEAD",
            "--derived-from", dec["alias"], "--oracle-evidence", "TR-red00001",
        )
        self.ok("checks", "transition", ck["alias"], "--status", "active", "--approved-by", "rev-1")
        return ck

    def test_commit_gate_blocks_unverified_merge_and_push_to_main_under_enforce(self):
        ck = self._setup_enforced_test_check()

        # Feature branch modifying src/app.py without recording a testrun.
        self.git("checkout", "-q", "-b", "feat/update")
        self.write("src/app.py", "def run(): return 2\n")
        self.write_test("tests/test_app.py", name="app", value="True", tag=f"[{ck['alias']}]")
        self.commit("update app")

        # Under standard@1 (merge_check: observe), commit-gate allows push to main.
        self.set_pipeline({"preset": "standard@1"})
        r_obs = self.run_commit_gate("git push origin HEAD:main")
        self.assertEqual(r_obs.returncode, 0, r_obs.stderr)

        # Under full@1 (merge_check: enforce), push to feat/update is allowed,
        # --dry-run / --delete are allowed, but push to main is blocked (exit 2).
        self.set_pipeline({"preset": "full@1"})
        self.assertEqual(self.run_commit_gate("git push origin feat/update").returncode, 0)
        self.assertEqual(self.run_commit_gate("git push --dry-run origin HEAD:main").returncode, 0)
        self.assertEqual(self.run_commit_gate("git push origin :main").returncode, 0)

        r_blk = self.run_commit_gate("git push origin HEAD:main")
        self.assertEqual(r_blk.returncode, 2, r_blk.stdout)
        self.assertIn("merge check blocked push to origin/main", r_blk.stderr)

        # Chained checkout + merge, --repo=origin, bundled short flags, and octopus merge are all caught.
        self.assertEqual(self.run_commit_gate("git checkout main && git merge feat/update").returncode, 2)
        self.assertEqual(self.run_commit_gate("git push --repo=origin HEAD:main").returncode, 2)
        self.assertEqual(self.run_commit_gate("git checkout main && git merge -sm msg feat/update").returncode, 2)

        # Switch to main and try `git merge feat/update` and octopus merge -> blocked (exit 2).
        self.git("checkout", "-q", "main")
        r_mblk = self.run_commit_gate("git merge feat/update")
        self.assertEqual(r_mblk.returncode, 2, r_mblk.stdout)
        self.assertIn("merge check blocked merge", r_mblk.stderr)
        self.assertEqual(self.run_commit_gate("git merge main feat/update").returncode, 2)

        # Invalid --head raises error rather than silently disabling commit freshness.
        self.fails("checks", "verify", "--repo", "app", "--path", "app:src/app.py", "--head", "no-such-ref",
                   code=2, error="usage")

        # Merging onto a non-main branch is not blocked.
        self.git("checkout", "-q", "-b", "feat/other")
        self.assertEqual(self.run_commit_gate("git merge feat/update").returncode, 0)

        # Record passing testrun on feat/update -> both merge into main and push to main now pass!
        self.git("checkout", "-q", "feat/update")
        self.tcli("run", "--repo", "app", "--item", ck["alias"])
        self.assertEqual(self.run_commit_gate("git push origin HEAD:main").returncode, 0)

        self.git("checkout", "-q", "main")
        r_mok = self.run_commit_gate("git merge feat/update")
        self.assertEqual(r_mok.returncode, 0, r_mok.stderr)

    def test_repo_pre_push_hook_enforces_checks_on_real_git_push(self):
        ck = self._setup_enforced_test_check()

        # Also add an enforced rubric check to verify pre-push loads gate-evidence.json.
        dec_r = self.data_cli("add", "decision", "--data", json.dumps({
            "title": "App rubric", "status": "decided", "scope": "project",
            "scopes": ["app:src/app.py"], "project": "demo", "created_at": "2026-12-01T00:00:00Z",
        }))["record"]
        ck_rubric = self.ok(
            "checks", "add", "--kind", "rubric", "--title", "App rubric check",
            "--statement", "passes when reviewed", "--derived-from", dec_r["alias"],
            "--oracle-evidence", "examples",
        )
        self.ok("checks", "transition", ck_rubric["alias"], "--status", "active", "--approved-by", "rev-1")

        # Run the REAL adapters/git/hooks/pre-push script by symlinking .loome/core -> REPO/core
        # and pointing core.hooksPath at a dir holding a symlink to adapters/git/hooks/pre-push.
        (self.repo / ".loome").mkdir(parents=True, exist_ok=True)
        (self.repo / ".loome" / "core").symlink_to(REPO / "core")
        hooks_dir = self.tmp / "real-pre-push-dir"
        hooks_dir.mkdir()
        (hooks_dir / "pre-push").symlink_to(PRE_PUSH_SCRIPT)
        self.git("config", "core.hooksPath", str(hooks_dir))
        self.assertTrue(PRE_PUSH_SCRIPT.is_file())
        self.assertTrue(PRE_PUSH_SCRIPT.stat().st_mode & 0o111)

        # Create unverified commit on feat/unverified and stay on clean main:
        # `git push origin feat/unverified:main` must check local_sha (not HEAD) and block!
        self.git("checkout", "-q", "-b", "feat/unverified")
        self.write("src/app.py", "def run(): return 3\n")
        self.write_test("tests/test_app.py", name="app", value="True", tag=f"[{ck['alias']}]")
        self.commit("unverified feat")
        self.git("checkout", "-q", "main")

        self.set_pipeline({"preset": "full@1"})
        proc_feat_to_main = subprocess.run(
            ["git", "push", "origin", "feat/unverified:main"],
            cwd=self.repo, env=self.env, capture_output=True, text=True,
        )
        self.assertNotEqual(proc_feat_to_main.returncode, 0)
        self.assertIn("loome pre-push: merge check blocked push to origin/main", proc_feat_to_main.stderr)

        # Pushing to a feature branch is allowed even under full@1.
        proc_feat = subprocess.run(
            ["git", "push", "origin", "feat/unverified:refs/heads/feat/wip"],
            cwd=self.repo, env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(proc_feat.returncode, 0, proc_feat.stderr)

        # Record passing testrun + rubric evidence for feat/unverified -> push to main succeeds!
        self.git("checkout", "-q", "feat/unverified")
        self.tcli("run", "--repo", "app", "--item", ck["alias"])
        ev_file = self.repo / "local" / "requirements" / "IT-1" / "gate-evidence.json"
        write_json(ev_file, {"requirement_id": "IT-1", "branches": ["feat/unverified"], "evidence": {}})
        self.ok("checks", "record", "--check", ck_rubric["alias"], "--outcome", "passed",
                "--by", "rev-1", "--proof", "shot.png", "--repo", "app", "--evidence", str(ev_file))
        self.env["LOOME_STATE_ROOT"] = str(self.repo / "local")
        proc_ok = subprocess.run(
            ["git", "push", "origin", "feat/unverified:main"],
            cwd=self.repo, env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr)

    def test_mc_rubric_ci_template_and_development_skills_updated(self):
        doc = (REPO / "core/delivery-workflow/docs/merge-check.md").read_text(encoding="utf-8")
        for mc in ("MC-1", "MC-2", "MC-3", "MC-4", "MC-5", "MC-6"):
            self.assertIn(f"| {mc} |", doc)
        self.assertIn("GitLab CI", doc)
        self.assertIn("GitHub Actions", doc)

        dw = (REPO / "core/skills/development-workflow/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("checks verify", dw)
        fdp = (REPO / "core/skills/following-development-process/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("checks verify", fdp)


if __name__ == "__main__":
    unittest.main()
