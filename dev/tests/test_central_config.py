"""A project's config in the central place: `.loome/projects/<slug>/config/` on the default branch.

One resolver (install/loome_install/projectcfg.py) answers every config lookup: the central
config for any checkout or branch of the project and its mapped business repos, else the legacy
`.loome/config/` of the checkout. Fake HOME, temporary repos and a bare remote only.
"""

from __future__ import annotations

import io
import json
import os
import shutil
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

    def py(self, code: str, path: Path | None = None) -> str:
        """Run `code` in a fresh interpreter (fake HOME) with the installed core importable."""
        pre = (f"import sys, json; from pathlib import Path; sys.path.insert(0, {str(path or self.root)!r});"
               f"sys.path.insert(0, {str(self.root / 'core/hooks')!r});"
               f"sys.path.insert(0, {str(self.root / 'core/delivery-workflow')!r});")
        p = subprocess.run([sys.executable, "-B", "-c", pre + code], capture_output=True, text=True,
                           env=self.env, stdin=subprocess.DEVNULL)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout.strip()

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


class MissingCentralTests(CentralConfigCase):
    def test_recorded_central_without_git_reads_no_stale_legacy_config(self):
        feature = self.feature_branch()
        self.make_central()
        shutil.rmtree(self.central)  # the recorded worktree is gone
        projectcfg._NOTED.clear()
        with mock.patch("sys.stderr", new=io.StringIO()) as err:
            self.assertIsNone(projectcfg.project_config(feature, self.root))
            self.assertIsNone(projectcfg.project_config(self.proj, self.root))
        self.assertIn("loome sync --central-from", err.getvalue())
        self.assertEqual(err.getvalue().count("loome sync --central-from"), 1)  # once per process

    def test_central_project_without_delivery_project_is_matched_by_its_remote(self):
        feature = self.feature_branch()
        self.make_central()
        (feature / ".loome/config/project.json").write_text("{}")
        shutil.rmtree(self.central)
        with mock.patch("sys.stderr", new=io.StringIO()):
            self.assertIsNone(projectcfg.project_config(feature, self.root))

    def test_unrelated_project_keeps_its_config_while_the_central_worktree_is_missing(self):
        self.make_central()
        shutil.rmtree(self.central)
        other = self.git_init(self.tmp / "other")
        (other / ".loome/config").mkdir(parents=True)
        (other / ".loome/config/project.json").write_text(json.dumps({"delivery": {"project": "b"}}))
        with mock.patch("sys.stderr", new=io.StringIO()) as err:
            found = projectcfg.project_config(other, self.root)
        self.assertEqual(found.config_dir, other / ".loome/config")
        self.assertEqual(err.getvalue(), "")

    def test_doctor_warns_that_the_recorded_central_worktree_is_missing(self):
        from loome_install import common, sync
        self.make_central()
        user = common.Scope("user", self.home, self.root)
        self.assertEqual(sync.central_missing(user), [])
        shutil.rmtree(self.central)
        notes = sync.central_missing(user)
        self.assertTrue(any(str(self.central) in n and "loome sync --central-from" in n for n in notes), notes)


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
        out = self.py(f"import doc_size; print(doc_size.find_config(Path({str(self.proj)!r}), None))",
                      path=self.root / "core/hooks")
        self.assertEqual(Path(out).resolve(), (self.central / CENTRAL_CFG / "doc-budget.conf").resolve())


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

    def _multiline_base(self):
        doc = {"delivery": {"project": SLUG}, "paths": {"repositories": "project/repositories.md"},
               "a": 1, "b": 2, "c": 3, "d": 4, "e": 5, "f": 6}
        (self.cfg / "project.json").write_text(json.dumps(doc, indent=1) + "\n")
        for args in (("add", "-A"), ("commit", "-q", "-m", "multiline"), ("push", "-q", "origin", "main")):
            sh(self.proj, "git", *args, env=self.env)
        return doc

    def _commit(self, feature):
        return sh(feature, sys.executable, "-B", str(self.root / "install/loome.py"), "config", "commit",
                  "--repo", str(feature), "-m", "cfg", ".loome/config/project.json", env=self.env,
                  check=False)

    def _target_edit(self, doc, **edit):
        """Main (central path) gets the base plus `edit`."""
        new = dict(doc, **edit)
        (self.central / CENTRAL_CFG / "project.json").write_text(json.dumps(new, indent=1) + "\n")
        sh(self.central, "git", "commit", "-qam", "target edit", env=self.env)
        sh(self.central, "git", "push", "-q", "origin", "HEAD:main", env=self.env)
        return new

    def test_config_commit_succeeds_when_ours_already_has_the_targets_change(self):
        doc = self._multiline_base()
        feature = self.feature_branch()
        self.make_central()
        theirs = self._target_edit(doc, a=10)
        (feature / ".loome/config/project.json").write_text(
            json.dumps(dict(theirs, f=60), indent=1) + "\n")
        p = self._commit(feature)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        shown = json.loads(sh(self.bare, "git", "show", f"main:{CENTRAL_CFG}/project.json",
                              env=self.env).stdout)
        self.assertEqual((shown["a"], shown["f"]), (10, 60))

    def test_config_commit_still_stops_on_a_real_conflict_after_the_move(self):
        doc = self._multiline_base()
        feature = self.feature_branch()
        self.make_central()
        self._target_edit(doc, a=10)
        (feature / ".loome/config/project.json").write_text(
            json.dumps(dict(doc, f=60), indent=1) + "\n")  # lacks the target's edit
        p = self._commit(feature)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)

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


class ResolverEdgeTests(CentralConfigCase):
    def test_config_dir_outside_the_central_worktree_or_through_a_symlink_is_ignored(self):
        self.make_central()
        cfg = self.central / CENTRAL_CFG
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "project.json").write_text("{}")
        for p in sorted(cfg.iterdir()):
            p.unlink()
        cfg.rmdir()
        cfg.symlink_to(elsewhere)
        found = projectcfg.project_config(self.proj, self.root)
        self.assertFalse(found is not None and found.central, found)

    def test_unsafe_recorded_slug_is_not_used(self):
        self.make_central()
        env_file = self.root / "local/environment.json"
        env = json.loads(env_file.read_text())
        env["central_slug"] = "../" + SLUG
        env_file.write_text(json.dumps(env))
        place = projectcfg.central_place(self.root)
        self.assertEqual(place[1], SLUG)  # the only real slug, not the recorded one

    def test_machine_without_a_central_place_reads_the_moved_config_in_its_own_tree(self):
        self.make_central()
        env_file = self.root / "local/environment.json"
        env_file.write_text("{}")  # no central_dir: a colleague or the bot
        sh(self.proj, "git", "pull", "-q", "origin", "main", env=self.env)
        self.assertFalse((self.proj / ".loome/config").exists())
        found = projectcfg.project_config(self.proj, self.root)
        self.assertEqual((found.config_dir, found.project_root, found.central),
                         (self.proj / CENTRAL_CFG, self.proj, False))
        self.assertTrue(projectcfg.has_config(self.proj, self.root))
        biz = self.business_repo()
        self.assertEqual(projectcfg.project_config(biz, self.root).config_dir, self.proj / CENTRAL_CFG)
        # Two moved configs in one tree are ambiguous: none is guessed.
        (self.proj / ".loome/projects/other/config").mkdir(parents=True)
        self.assertIsNone(projectcfg.project_config(self.proj, self.root))

    def test_central_location_names_a_moved_config_before_any_central_place(self):
        self.make_central()
        (self.root / "local/environment.json").write_text("{}")
        self.assertIn(f".loome/projects/{SLUG}/config", projectcfg.central_location(self.proj))


class EntryPointTests(CentralConfigCase):
    def setUp(self):
        super().setUp()
        self.feature = self.feature_branch()
        self.make_central()
        self.want = str((self.central / CENTRAL_CFG).resolve())

    def test_pre_push_check_resolves_the_central_project_config(self):
        out = self.py("import pre_push_check as m; r = m.resolve_project_and_repo("
                      f"Path({str(self.feature)!r}), install_root=Path({str(self.root)!r}));"
                      "print(json.dumps([str(r[0]), str(r[1])]))")
        proj_root, cfg = json.loads(out)
        self.assertEqual(Path(proj_root).resolve(), self.feature.resolve())
        self.assertEqual(Path(cfg).resolve(), Path(self.want) / "project.json")

    def test_pre_push_check_env_override_keeps_its_old_root(self):
        other = self.tmp / "other-config"
        other.mkdir()
        (other / "project.json").write_text("{}")
        self.env["LOOME_PROJECT_CONFIG"] = str(other / "project.json")
        out = self.py("import pre_push_check as m; r = m.resolve_project_and_repo("
                      f"Path({str(self.feature)!r}), install_root=Path({str(self.root)!r}));"
                      "print(str(r[0]))")
        self.assertEqual(Path(out).resolve(), other.resolve())  # cfg.parent, as before

    def test_pre_push_check_env_override_at_a_central_path_roots_at_the_pushed_checkout(self):
        self.env["LOOME_PROJECT_CONFIG"] = str(self.central / CENTRAL_CFG / "project.json")
        out = self.py("import pre_push_check as m; r = m.resolve_project_and_repo("
                      f"Path({str(self.feature)!r}), install_root=Path({str(self.root)!r}));"
                      "print(str(r[0]))")
        self.assertEqual(Path(out).resolve(), self.feature.resolve())

    def test_feedback_trigger_reads_the_central_config(self):
        out = self.py("import feedback_trigger as m;"
                      f"print(m._project_config({str(self.feature)!r}, Path({str(self.root / 'core')!r})))")
        self.assertEqual(Path(out).resolve(), Path(self.want) / "project.json")
        root = self.py("import feedback_trigger as m;"
                       f"print(m._project_root({str(self.feature)!r}, Path({out!r})))")
        self.assertEqual(Path(root).resolve(), self.feature.resolve())

    def test_signal_hook_pipeline_comes_from_the_central_config(self):
        cfg = self.central / CENTRAL_CFG / "project.json"
        data = json.loads(cfg.read_text())
        data["delivery"]["pipeline"] = {"marker": "central"}
        cfg.write_text(json.dumps(data))
        out = self.py("import signal_hook as m;"
                      f"print(json.dumps(m._project_pipeline({str(self.feature)!r}, Path({str(self.root)!r}),"
                      f" Path({str(self.root)!r}))))")
        self.assertEqual(json.loads(out), {"marker": "central"})

    def test_ledger_classifies_a_central_project_repo(self):
        out = self.py("import importlib.util as u;"
                      f"sp = u.spec_from_file_location('ledger_t', {str(self.root / 'core/decisions/ledger.py')!r});"
                      "m = u.module_from_spec(sp); sp.loader.exec_module(m);"
                      f"print(json.dumps(m.classify_repo({str(self.feature)!r}, Path({str(self.root)!r}))))")
        self.assertEqual(json.loads(out)[1], "project")

    def test_connectors_proxy_reads_the_central_connectors(self):
        (self.central / CENTRAL_CFG / "connectors.json").write_text(json.dumps({"servers": {"srv": {}}}))
        out = self.py("import importlib.util as u;"
                      f"sp = u.spec_from_file_location('proxy_t', {str(self.root / 'core/connectors/proxy.py')!r});"
                      "m = u.module_from_spec(sp); sys.modules['proxy_t'] = m; sp.loader.exec_module(m);"
                      f"print(json.dumps(sorted(m.load_project_connectors(Path({str(self.feature)!r})))))")
        self.assertEqual(json.loads(out), ["srv"])

    def test_restore_permission_policy_comes_from_the_central_config(self):
        from loome_install import common, permissions
        (self.central / CENTRAL_CFG / "permissions.json").write_text(
            json.dumps({"commands": {"allow": [["make", "central"]]}}))
        found = projectcfg.project_config(self.feature, self.root)
        policy = permissions.config_policy(
            common.Scope("repo", found.project_root, found.project_root / ".loome"), found.config_dir)
        self.assertEqual(policy["commands"]["allow"], [["make", "central"]])

    def test_delivery_config_reports_central_and_feedback_search_uses_it(self):
        out = self.py("import config as c; conf = c.load(cwd=Path("
                      f"{str(self.feature)!r})); print(json.dumps([conf.central, str(conf.root)]))")
        central, root = json.loads(out)
        self.assertTrue(central)
        self.assertEqual(Path(root).resolve(), self.feature.resolve())


class FeedbackSkillFieldsTests(CentralConfigCase):
    def test_skill_fields_come_from_the_moved_config_in_the_checkouts_own_tree(self):
        self.make_central()
        (self.root / "local/environment.json").write_text("{}")  # no central place on this machine
        sh(self.proj, "git", "pull", "-q", "origin", "main", env=self.env)
        skill = self.proj / CENTRAL_CFG / "skills/mine"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            "---\nname: mine\ndescription: t\n---\n\n## Feedback fields\n\n- `moved_slot`: slot\n")
        out = self.py("import config as c, feedback as f; conf = c.load(cwd=Path("
                      f"{str(self.proj)!r})); print(json.dumps([x['name'] for x in f.collect_skill_fields("
                      f"user_root=Path({str(self.root)!r}), project_root=conf.root, "
                      "config_dir=f.conf_config_dir(conf))]))")
        self.assertIn("moved_slot", json.loads(out))


class FailureAndGuardTests(CentralConfigCase):
    def test_move_config_refuses_a_dirty_central_config(self):
        self.make_central(move=False)
        (self.central / ".loome/config/extra.txt").write_text("uncommitted\n")
        p = self.loome("sync", "--move-config", "--no-push", cwd=self.proj)
        self.assertNotEqual(p.returncode, 0, p.stdout)
        self.assertIn("uncommitted", p.stdout + p.stderr)
        self.assertTrue((self.central / ".loome/config/project.json").is_file())
        self.assertFalse((self.central / CENTRAL_CFG).exists())

    def test_config_commit_takes_only_the_central_branch_and_updates_the_central_worktree(self):
        feature = self.feature_branch()
        self.make_central()
        (feature / ".loome/config/rules.md").write_text("NEWER RULES\n")
        loome = str(self.root / "install/loome.py")
        bad = sh(feature, sys.executable, "-B", loome, "config", "commit", "--repo", str(feature),
                 "-m", "x", "--branch", "other", ".loome/config/rules.md", env=self.env, check=False)
        self.assertEqual(bad.returncode, 2, bad.stdout + bad.stderr)
        ok = sh(feature, sys.executable, "-B", loome, "config", "commit", "--repo", str(feature),
                "-m", "x", "--branch", "main", ".loome/config/rules.md", env=self.env, check=False)
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.assertEqual((self.central / CENTRAL_CFG / "rules.md").read_text(), "NEWER RULES\n")

    def test_central_from_takes_the_slug_from_the_remote_and_refuses_a_second_project(self):
        from loome_install import common, sync
        self.make_central()
        (self.root / "local/environment.json").write_text("{}")
        sh(self.proj, "git", "worktree", "remove", "--force", str(self.central), env=self.env)
        clone = self.tmp / "fresh-clone-name"
        sh(self.tmp, "git", "clone", "-q", str(self.bare), str(clone), env=self.env)
        user = common.Scope("user", self.home, self.root)
        import io
        dest = sync.setup_central(user, clone, io.StringIO())
        self.assertEqual(dest.name, SLUG)
        self.assertEqual(projectcfg.central_place(self.root)[1], SLUG)
        other_bare = self.tmp / "other.git"
        sh(self.tmp, "git", "init", "-q", "--bare", "-b", "main", str(other_bare), env=self.env)
        other = self.git_init(self.tmp / "other")
        for args in (("commit", "-q", "--allow-empty", "-m", "i"), ("branch", "-M", "main"),
                     ("remote", "add", "origin", str(other_bare)), ("push", "-q", "-u", "origin", "main")):
            sh(other, "git", *args, env=self.env)
        with self.assertRaises(common.LoomeError) as cm:
            sync.setup_central(user, other, io.StringIO())
        self.assertIn("--force-central", str(cm.exception))

    def test_doctor_names_an_uncovered_moved_project_and_stale_schedules(self):
        from loome_install import common, sync
        self.make_central()
        user = common.Scope("user", self.home, self.root)
        (self.root / "local/restored-clones.json").write_text(json.dumps({"clones": [str(self.proj)]}))
        self.assertEqual(sync.central_coverage(user), [])
        agents = self.home / "Library/LaunchAgents"
        agents.mkdir(parents=True)
        legacy = f"{self.proj}/.loome/config/project.json"
        (agents / "com.loome.reconcile.plist").write_text(f"<string>--config</string><string>{legacy}</string>")
        notes = sync.config_schedules(user)
        self.assertTrue(any(legacy in n and "central" in n for n in notes), notes)
        env_file = self.root / "local/environment.json"
        env_file.write_text("{}")
        self.assertTrue(any("central-from" in n for n in sync.central_coverage(user)))

    def test_migrate_config_refuses_a_project_whose_config_is_central(self):
        self.make_central()
        p = self.loome("migrate", "config", "--from", str(self.proj), "--to", str(self.proj))
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("central place", p.stdout + p.stderr)


if __name__ == "__main__":
    unittest.main()
