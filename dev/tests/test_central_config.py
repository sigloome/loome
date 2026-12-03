"""A project's config in the central place: `.loome/projects/<slug>/config/` on the default branch.

One resolver (install/loome_install/projectcfg.py) answers every config lookup: the central
config for any checkout or branch of the project and its mapped business repos, else the legacy
`.loome/config/` of the checkout. Fake HOME, temporary repos and a bare remote only.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_install import REPO, LoomeTestCase, sh  # noqa: E402

if str(REPO / "install") not in sys.path:
    sys.path.insert(0, str(REPO / "install"))
from loome_install import projectcfg  # noqa: E402

SLUG = "proj"
PROJECT_JSON = {"delivery": {"project": SLUG}, "paths": {"repositories": "project/repositories.md"}}
CENTRAL_CFG = f".loome/projects/{SLUG}/config"


class CentralConfigCase(LoomeTestCase):
    WITH_CORE_HOOKS = True

    def setUp(self):
        super().setUp()
        self.bare = self.tmp / "remote.git"
        sh(self.tmp, "git", "init", "-q", "--bare", "-b", "main", str(self.bare), env=self.env)
        self.proj = self.git_init(self.tmp / "proj")
        self.cfg = self.proj / ".loome/config"
        self.cfg.mkdir(parents=True)
        (self.cfg / "project.json").write_text(json.dumps(PROJECT_JSON))
        (self.cfg / "rules.md").write_text("LEGACY RULES\n")
        (self.proj / "project").mkdir()
        (self.proj / "project/repositories.md").write_text("# Repositories\n")
        for args in (("add", "-A"), ("commit", "-q", "-m", "init"), ("branch", "-M", "main"),
                     ("remote", "add", "origin", str(self.bare)), ("push", "-q", "-u", "origin", "main")):
            sh(self.proj, "git", *args, env=self.env)
        self.ok(self.install_user())
        # In-process calls of install code read the user install through $HOME.
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.root = self.home / ".loome"
        self.central = self.root / "local" / "central" / SLUG

    def make_central(self, move: bool = True, record_slug: bool = True) -> Path:
        """A central worktree of the project repo on origin/main, recorded in the environment."""
        sh(self.proj, "git", "worktree", "add", "-q", "--track", "-b", "loome-central",
           str(self.central), "origin/main", env=self.env)
        if move:
            self.move_config()
        env_file = self.root / "local" / "environment.json"
        env = json.loads(env_file.read_text()) if env_file.is_file() else {}
        env["central_dir"] = str(self.central)
        if record_slug:
            env["central_slug"] = SLUG
        env_file.parent.mkdir(parents=True, exist_ok=True)
        env_file.write_text(json.dumps(env))
        return self.central

    def move_config(self):
        c = self.central
        (c / ".loome/projects" / SLUG).mkdir(parents=True, exist_ok=True)
        sh(c, "git", "mv", ".loome/config", CENTRAL_CFG, env=self.env)
        sh(c, "git", "commit", "-q", "-m", "move", env=self.env)
        sh(c, "git", "push", "-q", "origin", "HEAD:main", env=self.env)
        # The project repo's own main now lacks `.loome/config`; feature branches keep it.
        sh(self.proj, "git", "fetch", "-q", env=self.env)

    def feature_branch(self, name="feat/x") -> Path:
        wt = self.tmp / "wt-feature"
        sh(self.proj, "git", "worktree", "add", "-q", "-b", name, str(wt), "HEAD", env=self.env)
        return wt

    def session_context(self, cwd: Path) -> str:
        proc = subprocess.run([sys.executable, str(self.root / "core/hooks/session_rules.py")],
                              input=json.dumps({"cwd": str(cwd), "hook_event_name": "SessionStart"}),
                              text=True, capture_output=True, env=self.env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"] if proc.stdout else ""

    def business_repo(self) -> Path:
        biz = self.git_init(self.tmp / "biz")
        (biz / "a.txt").write_text("a\n")
        sh(biz, "git", "add", "-A", env=self.env)
        sh(biz, "git", "commit", "-q", "-m", "init", env=self.env)
        (self.root / "local").mkdir(parents=True, exist_ok=True)
        (self.root / "local/repos.json").write_text(json.dumps(
            {"generated_by": "loome repos sync", "projects": {str(self.proj): [str(biz)]}}))
        return biz


class ResolverTests(CentralConfigCase):
    def test_without_a_central_place_the_legacy_config_is_used(self):
        found = projectcfg.project_config(self.proj, self.root)
        self.assertEqual((found.config_dir, found.project_root, found.central),
                         (self.cfg, self.proj, False))
        self.assertIsNone(projectcfg.project_config(self.outside, self.root))
        biz = self.business_repo()
        found = projectcfg.project_config(biz, self.root)
        self.assertEqual((found.config_dir, found.project_root), (self.cfg, self.proj))

    def test_central_config_wins_for_branches_worktrees_and_business_repos(self):
        self.feature = self.feature_branch()  # still carries the legacy copy
        self.make_central()
        want = self.central / CENTRAL_CFG
        self.assertTrue((self.feature / ".loome/config/rules.md").is_file())
        for path in (self.proj, self.feature):
            found = projectcfg.project_config(path, self.root)
            self.assertEqual((found.config_dir, found.project_root, found.slug, found.central),
                             (want, path.resolve(), SLUG, True), str(path))
        biz = self.business_repo()
        found = projectcfg.project_config(biz, self.root)
        self.assertEqual((found.config_dir, found.project_root), (want, self.proj.resolve()))
        # A subdirectory resolves like its checkout; an unrelated repo has no config.
        sub = self.feature / "project"
        self.assertEqual(projectcfg.project_config(sub, self.root).project_root, self.feature.resolve())
        other = self.git_init(self.tmp / "other")
        self.assertIsNone(projectcfg.project_config(other, self.root))

    def test_slug_is_found_without_the_recorded_one(self):
        self.make_central(record_slug=False)
        self.assertEqual(projectcfg.project_config(self.proj, self.root).slug, SLUG)

    def test_central_place_without_config_falls_back_to_legacy(self):
        self.make_central(move=False)
        found = projectcfg.project_config(self.proj, self.root)
        self.assertFalse(found.central)
        self.assertEqual(found.config_dir, self.cfg)


class HookTests(CentralConfigCase):
    def test_session_rules_read_central_rules_from_a_feature_branch_and_a_business_repo(self):
        self.feature = self.feature_branch()
        self.make_central()
        (self.central / CENTRAL_CFG / "rules.md").write_text("CENTRAL RULES\n")
        for cwd in (self.feature, self.business_repo()):
            ctx = self.session_context(cwd)
            self.assertIn("CENTRAL RULES", ctx, cwd)
            self.assertNotIn("LEGACY RULES", ctx, cwd)

    def test_session_rules_unchanged_without_a_central_place(self):
        self.assertIn("LEGACY RULES", self.session_context(self.proj))
        self.assertIn("LEGACY RULES", self.session_context(self.business_repo()))

    def test_delivery_config_root_is_the_checkout_and_paths_resolve_against_it(self):
        feature = self.feature_branch()
        self.make_central()
        biz = self.business_repo()
        script = self.root / "core/delivery-workflow/delivery.py"
        for cwd, root in ((feature, feature), (self.proj, self.proj), (biz, self.proj)):
            p = sh(cwd, sys.executable, "-B", str(script), "config", env=self.env, check=False)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            out = json.loads(p.stdout)
            out = out.get("data", out)
            self.assertEqual(Path(out["config"]).resolve(),
                             (self.central / CENTRAL_CFG / "project.json").resolve())
            self.assertEqual(Path(out["root"]).resolve(), root.resolve(), cwd)
            self.assertEqual(out["project"], SLUG)

    def test_doc_budget_comes_from_the_central_config(self):
        self.make_central()
        (self.central / CENTRAL_CFG / "doc-budget.conf").write_text("block 1 0 0 *.md\n")
        sys.path.insert(0, str(self.root / "core/hooks"))
        try:
            import importlib
            doc_size = importlib.import_module("doc_size")
            found = doc_size.find_config(self.proj, None)
        finally:
            sys.path.pop(0)
        self.assertEqual(found.resolve(), (self.central / CENTRAL_CFG / "doc-budget.conf").resolve())


class InstallSideTests(CentralConfigCase):
    def test_repos_accept_a_central_config_and_resolve_the_registry_against_the_checkout(self):
        from loome_install import repos, retention
        self.make_central()
        self.assertTrue(repos.has_config(self.proj, self.root))
        self.assertTrue(retention.controlled(self.proj))
        self.assertEqual(repos.registry_path(self.proj), self.proj / "project/repositories.md")
        biz = self.business_repo()
        self.assertEqual(repos.project_for(self.root, biz), self.proj)

    def test_restore_and_sync_treat_the_repo_as_a_project_repo(self):
        from loome_install import common, sync
        self.make_central()
        p = self.loome("restore", "--env", "local", "--repo", str(self.proj))
        self.assertNotIn("not a project repo", p.stdout + p.stderr)
        user = common.Scope("user", self.home, self.root)
        self.assertTrue(sync.is_project_repo(self.proj))
        self.assertEqual(sync.project_slug(self.proj), SLUG)

    def test_doctor_notes_a_stale_legacy_copy(self):
        from loome_install import common, sync
        feature = self.feature_branch()
        self.make_central()
        user = common.Scope("user", self.home, self.root)
        notes = sync.legacy_config(user, feature)
        self.assertTrue(any("stale copy" in n and str(feature) in n for n in notes), notes)

    def test_config_commit_writes_to_the_central_path(self):
        feature = self.feature_branch()
        self.make_central()
        (feature / ".loome/config/rules.md").write_text("NEW RULES\n")
        p = sh(feature, sys.executable, "-B", str(self.root / "install/loome.py"), "config", "commit",
               "--repo", str(feature), "-m", "rules", ".loome/config/rules.md", env=self.env, check=False)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        out = json.loads(p.stdout)
        self.assertEqual(out["data"]["paths"], [f"{CENTRAL_CFG}/rules.md"])
        shown = sh(self.bare, "git", "show", f"main:{CENTRAL_CFG}/rules.md", env=self.env).stdout
        self.assertEqual(shown, "NEW RULES\n")
        # Nothing was written under the legacy path on the target.
        gone = sh(self.bare, "git", "cat-file", "-e", "main:.loome/config/rules.md", env=self.env,
                  check=False)
        self.assertNotEqual(gone.returncode, 0)

    def test_move_config_commits_in_the_central_worktree(self):
        self.make_central(move=False)
        p = self.loome("sync", "--move-config", "--no-push", cwd=self.proj)
        self.assertTrue((self.central / CENTRAL_CFG / "project.json").is_file(), p.stdout + p.stderr)
        self.assertFalse((self.central / ".loome/config").exists())
        subject = sh(self.central, "git", "log", "-1", "--format=%s", env=self.env).stdout.strip()
        self.assertEqual(subject, f"chore(loome): project config moved to {CENTRAL_CFG} (central)")
        again = self.loome("sync", "--move-config", "--no-push", cwd=self.proj)
        self.assertIn("already there", again.stdout)

    def test_branch_guard_refuses_legacy_config_changes_but_not_their_removal(self):
        feature = self.feature_branch()
        self.make_central()
        sh(feature, "git", "config", "core.hooksPath", str(Path(sh(
            self.proj, "git", "rev-parse", "--path-format=absolute", "--git-common-dir",
            env=self.env).stdout.strip()) / "hooks"), env=self.env)
        from loome_install import common, sync
        user = common.Scope("user", self.home, self.root)
        (feature / ".loome/config/rules.md").write_text("EDITED\n")
        sh(feature, "git", "add", ".loome/config/rules.md", env=self.env)
        refusal, _ = sync.branch_guard(user, feature)
        self.assertIsNotNone(refusal)
        self.assertIn("config commit", "\n".join(refusal))
        sh(feature, "git", "reset", "-q", "--hard", env=self.env)
        sh(feature, "git", "rm", "-rq", ".loome/config", env=self.env)
        self.assertEqual(sync.branch_guard(user, feature), (None, None))


if __name__ == "__main__":
    unittest.main()
