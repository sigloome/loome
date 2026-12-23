"""End-to-end tests for cloud setup (`install/cloud-setup.sh`) and colleague onboarding.

Uses fake HOMEs and local bare git repositories only; secret values are synthetic.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_install import REPO, sh  # noqa: E402
from test_sync import PROJECT_RECORDS, SyncTestCase  # noqa: E402


class CloudSetupScriptTests(SyncTestCase):
    """Fresh-home tests of `install/cloud-setup.sh` (A6, N9)."""

    def setUp(self):
        super().setUp()
        self.first_machine()
        self.env_head = self.g(self.env_remote, "rev-parse", "main").stdout
        self.script = REPO / "install/cloud-setup.sh"

    def run_cloud_setup(self, *args: str, env: dict) -> subprocess.CompletedProcess:
        return subprocess.run(["sh", str(self.script), *args], cwd=self.outside, env=env,
                              capture_output=True, text=True)

    def test_cloud_setup_fresh_home_with_env_secret_exits_zero(self):
        home_c, env_c = self.home_env("cloud-fresh")
        env_c["SVC_TOKEN"] = "cloud-injected-token"
        target = home_c / "work/project-repo"
        p = self.run_cloud_setup(
            "--project-url", f"file://{self.project_remote}",
            "--env-url", f"file://{self.env_remote}",
            "--project-dir", str(target),
            "--loome-dir", str(REPO),
            env=env_c,
        )
        # With SVC_TOKEN provided via cloud env var and business repo not cloned, only business repo
        # NEEDS YOU remains (no missing secrets).
        self.assertIn(p.returncode, (0, 3), p.stdout + p.stderr)
        self.assertNotIn("MISSING secret", p.stdout)
        self.assertNotIn("cloud-injected-token", p.stdout + p.stderr)
        envj = json.loads((home_c / ".loome/local/environment.json").read_text())
        self.assertEqual(envj["env"], "cloud")
        # Clone-local connectors and retention pointers were applied to the new clone (N9).
        self.assertIn("svc", json.loads((target / ".mcp.json").read_text())["mcpServers"])
        self.assertEqual(self.g(target, "status", "--porcelain", env=env_c).stdout, "")
        # Records restored from both repos.
        self.assertEqual(self.numbers(env_c, "work_item", target, "--visibility", "shared"), ["9.9.9"])
        self.assertEqual(self.numbers(env_c, "work_item", target, "--visibility", "private"), ["IN-20260101-001"])
        # Local posture, hooks and broad allow rules did not leak into cloud.
        claude = json.loads((home_c / ".claude/settings.json").read_text())
        self.assertNotIn("defaultMode", claude.get("permissions", {}))
        self.assertNotIn("entry.mjs", json.dumps(claude))
        self.assertNotIn("Bash(curl:*)", claude["permissions"]["allow"])
        # Owner's env remote was not modified.
        self.assertEqual(self.g(self.env_remote, "rev-parse", "main").stdout, self.env_head)
        self.ok(self.loome("doctor", "--user", env=env_c))

        # Rerunning cloud-setup.sh on the already-cloned directory is idempotent.
        p2 = self.run_cloud_setup(
            "--project-url", f"file://{self.project_remote}",
            "--env-url", f"file://{self.env_remote}",
            "--project-dir", str(target),
            "--loome-dir", str(REPO),
            env=env_c,
        )
        self.assertIn(p2.returncode, (0, 3), p2.stdout + p2.stderr)
        self.assertEqual(self.g(target, "status", "--porcelain", env=env_c).stdout, "")

    def test_cloud_setup_with_env_vars_and_missing_secret_reports_name_only(self):
        home_c, env_c = self.home_env("cloud-envvars")
        target = home_c / "work/project-repo"
        env_c.update({
            "LOOME_PROJECT_URL": f"file://{self.project_remote}",
            "LOOME_ENV_URL": f"file://{self.env_remote}",
            "LOOME_PROJECT_DIR": str(target),
            "LOOME_DIR": str(REPO),
        })
        p = self.run_cloud_setup(env=env_c)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("SVC_TOKEN", p.stdout)
        self.assertTrue((target / ".loome/config/rules.md").is_file())

    def test_cloud_setup_without_env_repo_succeeds(self):
        home_c, env_c = self.home_env("cloud-no-env")
        env_c["SVC_TOKEN"] = "cloud-injected-token"
        target = home_c / "work/project-repo"
        p = self.run_cloud_setup(
            "--project-url", f"file://{self.project_remote}",
            "--project-dir", str(target),
            "--loome-dir", str(REPO),
            env=env_c,
        )
        self.assertIn(p.returncode, (0, 3), p.stdout + p.stderr)
        envj = json.loads((home_c / ".loome/local/environment.json").read_text())
        self.assertEqual(envj["env"], "cloud")
        self.assertNotIn("person_dir", envj)
        self.assertIn("svc", json.loads((target / ".mcp.json").read_text())["mcpServers"])
        self.ok(self.loome("doctor", "--user", env=env_c))

    def test_cloud_setup_with_stale_gitignore_and_no_git_identity_skips_commit(self):
        # Build a project remote whose .gitignore lacks the retention block.
        stale_remote = self.bare("stale-project.git")
        stale_work = self.git_init(self.tmp / "stale-project-src")
        (stale_work / ".loome/config").mkdir(parents=True)
        (stale_work / ".loome/config/project.json").write_text(json.dumps({"delivery": {"project": "stale"}}))
        (stale_work / ".loome/config/rules.md").write_text("- Stale cloud test.\n")
        (stale_work / ".loome/config/connectors.json").write_text(json.dumps({
            "servers": {"svc": {"command": "echo", "args": ["ok"], "env": {"SVC_TOKEN": {"secret": "SVC_TOKEN"}}}},
        }))
        self.g(stale_work, "add", "-A")
        self.g(stale_work, "commit", "-qm", "stale init")
        self.g(stale_work, "branch", "-M", "main")
        self.g(stale_work, "remote", "add", "origin", str(stale_remote))
        self.g(stale_work, "push", "-q", "-u", "origin", "main")
        orig_head = self.g(stale_remote, "rev-parse", "main").stdout

        home_c, env_c = self.home_env("cloud-no-git-id")
        for key in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
            env_c.pop(key, None)
        env_c["GIT_CONFIG_GLOBAL"] = "/dev/null"
        env_c["GIT_CONFIG_NOSYSTEM"] = "1"
        env_c["SVC_TOKEN"] = "cloud-injected-token"
        target = home_c / "work/stale-project"
        p = self.run_cloud_setup(
            "--project-url", f"file://{stale_remote}",
            "--project-dir", str(target),
            "--loome-dir", str(REPO),
            env=env_c,
        )
        self.assertIn(p.returncode, (0, 3), p.stdout + p.stderr)
        self.assertIn("not committed in cloud", p.stdout)
        self.assertEqual(self.g(target, "rev-parse", "HEAD", env=env_c).stdout, orig_head)
        self.ok(self.loome("retention", "check", "--repo", str(target), env=env_c))
        self.ok(self.loome("doctor", "--user", env=env_c))

    def test_cloud_setup_requires_project_url(self):
        home_c, env_c = self.home_env("cloud-bad")
        p = self.run_cloud_setup(env=env_c)
        self.assertEqual(p.returncode, 2)
        self.assertIn("--project-url", p.stderr)


class ColleagueOnboardingTests(SyncTestCase):
    """Colleague clones the project repo with their own env repo (A6)."""

    def setUp(self):
        super().setUp()
        # Owner has a personal skill in their env repo.
        self.first_machine()
        owner_skill = self.env_repo / "skills/owner-weekly"
        owner_skill.mkdir(parents=True)
        (owner_skill / "SKILL.md").write_text("---\nname: owner-weekly\ndescription: owner\n---\n")
        self.g(self.env_repo, "add", "skills/owner-weekly")
        self.g(self.env_repo, "commit", "-qm", "owner skill")
        self.g(self.env_repo, "push", "-q")
        self.env_head = self.g(self.env_remote, "rev-parse", "main").stdout

        # Colleague's own private env repo on a separate bare remote.
        self.col_remote = self.bare("colleague-env.git")
        col_src = self.git_init(self.tmp / "colleague-env-src")
        (col_src / "README.md").write_text("# colleague env\n")
        col_skill = col_src / "skills/col-notes"
        col_skill.mkdir(parents=True)
        (col_skill / "SKILL.md").write_text("---\nname: col-notes\ndescription: mine\n---\n")
        (col_src / "environments").mkdir()
        (col_src / "environments/colleague.json").write_text(json.dumps({
            "permissions": {"commands": {"deny": [["rm", "-rf", "/"]]}},
        }))
        self.g(col_src, "add", "-A")
        self.g(col_src, "commit", "-qm", "colleague env")
        self.g(col_src, "branch", "-M", "main")
        self.g(col_src, "remote", "add", "origin", str(self.col_remote))
        self.g(col_src, "push", "-q", "-u", "origin", "main")

    def test_colleague_clones_project_with_own_env_repo_and_syncs_decisions(self):
        home_col, env_col = self.home_env("colleague-fresh")
        target = home_col / "code/project-repo"
        p = self.loome(
            "init", "--env", "colleague",
            "--to", str(target),
            "--clone", f"file://{self.project_remote}",
            "--person", f"file://{self.col_remote}",
            "--yes",
            env=env_col,
        )
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)  # secret value & business repo
        # Project rules, connectors and shared records arrived.
        self.assertTrue((target / ".loome/config/rules.md").is_file())
        self.assertIn("svc", json.loads((target / ".mcp.json").read_text())["mcpServers"])
        self.assertEqual(self.numbers(env_col, "work_item", target, "--visibility", "shared"), ["9.9.9"])
        # Owner's private work items and owner's personal skill stay out; colleague's own skill is linked.
        self.assertEqual(self.numbers(env_col, "work_item", target, "--visibility", "private"), [])
        self.assertTrue((home_col / ".claude/skills/col-notes").is_symlink())
        self.assertFalse((home_col / ".claude/skills/owner-weekly").exists())
        # Colleague's stricter deny rule applied; owner's local rules did not.
        claude = json.loads((home_col / ".claude/settings.json").read_text())
        self.assertIn("Bash(rm -rf /:*)", claude["permissions"]["deny"])
        self.assertNotIn("Bash(curl:*)", claude["permissions"]["allow"])
        self.ok(self.loome("doctor", "--user", env=env_col))

        # Colleague records a new project decision and commits: project records sync; owner's env untouched.
        data = home_col / ".loome/core/store/loome_data.py"
        sh(target, sys.executable, "-B", str(data), "add", "decision", "--title", "colleague decision",
           "--project", "team-x", env=env_col)
        (target / "col-note.md").write_text("hi\n")
        self.g(target, "add", "col-note.md", env=env_col)
        self.g(target, "commit", "-qm", "colleague work", env=env_col)
        self.assertIn("colleague decision", (target / PROJECT_RECORDS).read_text())
        self.assertEqual(self.g(self.env_remote, "rev-parse", "main").stdout, self.env_head)

    def test_colleague_profile_refuses_loosening_posture(self):
        home_col, env_col = self.home_env("colleague-loose")
        loose_env = self.git_init(self.tmp / "loose-col-env")
        (loose_env / "environments").mkdir()
        (loose_env / "environments/colleague.json").write_text(json.dumps({
            "posture": {"permission_mode": "bypass"},
        }))
        self.g(loose_env, "add", "-A")
        self.g(loose_env, "commit", "-qm", "loose")
        target = home_col / "code/project-repo"
        p = self.loome(
            "init", "--env", "colleague",
            "--to", str(target),
            "--clone", f"file://{self.project_remote}",
            "--person", str(loose_env),
            "--yes",
            env=env_col,
        )
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("loosens", p.stdout + p.stderr)


if __name__ == "__main__":
    unittest.main()
