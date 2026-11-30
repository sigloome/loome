"""loome sync and the config repos: records and settings travel through the env repo and the
project repo (local bare repos as remotes), with the project repo's own commits and pushes, and
the same repos set up a second machine, a cloud run, a bot worktree and a colleague.

Synthetic workspace (test_init's), fake HOMEs and temp repos only; values are made up.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_init import InitTestCase  # noqa: E402
from test_install import sh  # noqa: E402

USER_RECORDS = "records.loome.jsonl"
PROJECT_RECORDS = ".loome/records.loome.jsonl"


class SyncTestCase(InitTestCase):
    def setUp(self):
        super().setUp()
        self.remotes = self.tmp / "remotes"
        self.env_remote = self.bare("env.git")
        self.project_remote = self.bare("project.git")
        settings = {"permissions": {"allow": ["Bash(make test *)", "Bash(curl *)"],
                                    "defaultMode": "acceptEdits"},
                    "hooks": {"SessionStart": [{"matcher": "startup", "hooks": [
                        {"type": "command", "command": f"node '{self.home}/.tool/entry.mjs' up"}]}]}}
        self.settings_file = self.home / ".claude/settings.json"
        self.settings_file.parent.mkdir(parents=True)
        self.settings_file.write_text(json.dumps(settings, indent=2))
        self.env_repo = self.code / "loome-env"

    def bare(self, name: str) -> Path:
        path = self.remotes / name
        path.mkdir(parents=True)
        sh(path, "git", "init", "-q", "--bare", "-b", "main", env=self.env)
        return path

    def g(self, repo: Path, *args, env=None):
        return sh(repo, "git", *args, env=env or self.env)

    def home_env(self, name: str) -> tuple[Path, dict]:
        h = self.tmp / name
        h.mkdir()
        return h, dict(self.env, HOME=str(h))

    def records(self, path: Path) -> list[dict]:
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    def numbers(self, env: dict, kind: str, cwd: Path) -> list[str]:
        script = Path(env["HOME"]) / ".loome/core/store/loome_data.py"
        p = sh(cwd, sys.executable, "-B", str(script), "q", "--kind", kind, "--brief", env=env)
        return sorted(str(r.get("number") or r.get("alias")) for r in json.loads(p.stdout)["data"])

    def first_machine(self):
        """Machine A: init from the workspace, then the user adds private remotes and pushes."""
        p = self.init("--drop", "modules/mixed", "--drop", "modules/notes")
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)  # the secret value is the user's
        for repo, remote in ((self.env_repo, self.env_remote), (self.target, self.project_remote)):
            self.g(repo, "remote", "add", "origin", str(remote))
            self.g(repo, "push", "-q", "-u", "origin", "main")
        return p


class SyncTests(SyncTestCase):
    def test_init_puts_records_and_settings_into_both_repos(self):
        p = self.first_machine()
        self.assertIn("sync: records and settings are in the config repos", p.stdout)
        # User data (the private intake) in the env repo, project data in the project repo.
        user = self.records(self.env_repo / USER_RECORDS)
        project = self.records(self.target / PROJECT_RECORDS)
        self.assertEqual(user[0], {"type": "meta", "schema": 1})  # stable: no device, no time
        kinds = lambda lines: sorted({l["kind"] for l in lines if l["type"] == "head"})  # noqa: E731
        self.assertEqual(kinds(user), ["intake"])
        self.assertEqual(kinds(project), ["decision", "iteration"])
        for repo, rel in ((self.env_repo, USER_RECORDS), (self.target, PROJECT_RECORDS)):
            self.assertIn(rel, self.tracked(repo))
            self.assertEqual(self.g(repo, "status", "--porcelain").stdout, "")
            self.assertIn(f"{rel} merge=loome-data", self.g(repo, "rev-parse", "--git-path",
                                                             "info/attributes").stdout and
                          Path(self.g(repo, "rev-parse", "--path-format=absolute", "--git-path",
                                      "info/attributes").stdout.strip()).read_text())
        prof = json.loads((self.env_repo / "environments/local.json").read_text())
        self.assertIn(["curl"], prof["permissions"]["commands"]["allow"])
        self.assertEqual(prof["posture"]["permission_mode"], "accept-edits")
        self.assertEqual(prof["hosts"]["claude-code"]["hooks"][0]["event"], "SessionStart")
        # The project repo's hooks are loome's; doctor finds nothing to sync.
        hooks = Path(self.g(self.target, "rev-parse", "--path-format=absolute", "--git-common-dir")
                     .stdout.strip()) / "hooks"
        self.assertIn("# loome sync hook", (hooks / "pre-commit").read_text())
        doc = self.ok(self.loome("doctor", "--user"))
        self.assertNotIn("not yet synced", doc.stdout)
        self.assertNotIn("differ", doc.stdout)
        self.assertNotIn("exists only on this machine", doc.stdout)

    def test_commit_and_push_in_the_project_repo_sync_both_repos(self):
        self.first_machine()
        data = self.home / ".loome/core/store/loome_data.py"
        sh(self.target, sys.executable, "-B", str(data), "add", "decision", "--title", "new one",
           "--project", "team-x", env=self.env)
        sh(self.target, sys.executable, "-B", str(data), "add", "intake", "--title", "a new request",
           env=self.env)
        settings = json.loads(self.settings_file.read_text())
        settings["permissions"]["allow"].append("Bash(make lint *)")
        self.settings_file.write_text(json.dumps(settings))
        doc = self.loome("doctor", "--user")
        self.assertIn("records not yet synced", doc.stdout)
        self.assertIn("the host settings and the env repo", doc.stdout)
        self.assertIn("make lint", doc.stdout)
        # The user commits in the project repo: the records file joins that commit, and the env
        # repo gets this machine's settings and the user's records in its own commit.
        (self.target / "notes.md").write_text("work\n")
        self.g(self.target, "add", "notes.md")
        self.g(self.target, "commit", "-qm", "work")
        self.assertEqual(sorted(self.g(self.target, "show", "--name-only", "--format=", "HEAD").stdout.split()),
                         [PROJECT_RECORDS, "notes.md"])
        self.assertIn("new one", (self.target / PROJECT_RECORDS).read_text())
        self.assertIn("a new request", (self.env_repo / USER_RECORDS).read_text())
        self.assertIn('"make",\n', (self.env_repo / "environments/local.json").read_text())
        self.assertIn("lint", (self.env_repo / "environments/local.json").read_text())
        self.assertEqual(self.g(self.env_repo, "status", "--porcelain").stdout, "")
        ahead = self.g(self.env_repo, "rev-list", "--count", "@{u}..HEAD").stdout.strip()
        self.assertNotEqual(ahead, "0")
        # The push of the project repo pushes the env repo too (to the remote the user set).
        self.g(self.target, "push", "-q")
        self.assertEqual(self.g(self.env_repo, "rev-list", "--count", "@{u}..HEAD").stdout.strip(), "0")
        doc = self.ok(self.loome("doctor", "--user"))
        self.assertNotIn("not yet synced", doc.stdout)
        self.assertNotIn("differ", doc.stdout)

        # Machine B restores the records and settings from the two repos alone.
        home_b, env_b = self.home_env("home-b")
        target_b = home_b / "code/project-repo"
        p = self.loome("init", "--to", str(target_b), "--clone", str(self.project_remote),
                       "--person", f"file://{self.env_remote}", env=env_b)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)  # only the secret value is missing
        self.assertTrue((home_b / "code/env/.git").is_dir())
        self.assertIn("new one", " ".join(self.numbers(env_b, "decision", target_b)) +
                      json.dumps(json.loads(sh(target_b, sys.executable, "-B",
                                               str(home_b / ".loome/core/store/loome_data.py"),
                                               "q", "--kind", "decision", env=env_b).stdout)))
        self.assertEqual(len(self.numbers(env_b, "intake", target_b)), 2)  # the user's own records
        b = json.loads((home_b / ".claude/settings.json").read_text())
        self.assertIn("Bash(curl:*)", b["permissions"]["allow"])
        self.assertIn("Bash(make lint:*)", b["permissions"]["allow"])
        self.assertEqual(b["permissions"]["defaultMode"], "acceptEdits")
        self.assertIn(f"{home_b}/.tool/entry.mjs", json.dumps(b["hooks"]["SessionStart"]))
        # Machine B's first sync changed nothing in the repos it came from.
        self.assertEqual(self.g(home_b / "code/env", "status", "--porcelain", env=env_b).stdout, "")
        self.assertEqual(self.g(target_b, "status", "--porcelain", env=env_b).stdout, "")

    def test_auto_off_and_no_push(self):
        self.first_machine()
        cfg = self.home / ".loome/config/loome.json"
        data = json.loads(cfg.read_text())
        data["sync"] = {"auto": False}
        cfg.write_text(json.dumps(data))
        before = self.g(self.env_repo, "rev-parse", "HEAD").stdout
        settings = json.loads(self.settings_file.read_text())
        settings["permissions"]["allow"].append("Bash(make doc *)")
        self.settings_file.write_text(json.dumps(settings))
        (self.target / "a.md").write_text("a\n")
        self.g(self.target, "add", "a.md")
        self.g(self.target, "commit", "-qm", "a")
        self.assertEqual(self.g(self.env_repo, "rev-parse", "HEAD").stdout, before)  # hooks off
        p = self.ok(self.loome("sync", "--no-push"))
        self.assertIn("committed in", p.stdout)
        self.assertNotEqual(self.g(self.env_repo, "rev-parse", "HEAD").stdout, before)
        self.assertNotEqual(self.g(self.env_repo, "rev-list", "--count", "@{u}..HEAD").stdout.strip(), "0")
        data["sync"] = {"push": False}
        cfg.write_text(json.dumps(data))
        p = self.ok(self.loome("sync"))
        self.assertNotIn("pushed", p.stdout)

    def test_a_conflict_with_another_machine_is_never_overwritten(self):
        self.first_machine()
        # Another machine set bypass; this machine still has acceptEdits.
        prof = self.env_repo / "environments/local.json"
        data = json.loads(prof.read_text())
        data["posture"]["permission_mode"] = "bypass"
        prof.write_text(json.dumps(data, indent=2))
        self.g(self.env_repo, "commit", "-qam", "other machine")
        settings = json.loads(self.settings_file.read_text())
        settings["permissions"]["defaultMode"] = "default"  # changed here too, differently
        self.settings_file.write_text(json.dumps(settings))
        p = self.loome("sync", "--no-push")
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("~ posture.permission_mode", p.stdout)
        self.assertEqual(json.loads(prof.read_text())["posture"]["permission_mode"], "bypass")
        # A hook keeps the repo's value and goes on; --strategy mine takes this machine's.
        (self.target / "b.md").write_text("b\n")
        self.g(self.target, "add", "b.md")
        self.g(self.target, "commit", "-qm", "b")
        self.assertEqual(json.loads(prof.read_text())["posture"]["permission_mode"], "bypass")
        self.ok(self.loome("sync", "--no-push", "--strategy", "mine"))
        self.assertEqual(json.loads(prof.read_text())["posture"]["permission_mode"], "ask")


class SafetyTests(SyncTestCase):
    """What sync must never do to the user's repos (found by the independent review)."""

    def setUp(self):
        super().setUp()
        self.first_machine()
        sys.path.insert(0, str(self.home / ".loome/install"))
        from loome_install import confmerge, sync  # noqa: PLC0415
        self.sync_mod, self.confmerge = sync, confmerge
        self.addCleanup(sys.path.remove, str(self.home / ".loome/install"))

    def test_a_partial_commit_leaves_the_real_index_alone(self):
        data = self.home / ".loome/core/store/loome_data.py"
        sh(self.target, sys.executable, "-B", str(data), "add", "decision", "--title", "later",
           "--project", "team-x", env=self.env)
        (self.target / "c.md").write_text("c\n")
        (self.target / "d.md").write_text("d\n")
        self.g(self.target, "add", "c.md", "d.md")
        self.g(self.target, "commit", "-qm", "only c", "--", "c.md")
        self.assertEqual(self.g(self.target, "show", "--name-only", "--format=", "HEAD").stdout.split(), ["c.md"])
        status = self.g(self.target, "status", "--porcelain").stdout
        self.assertIn(" M .loome/records.loome.jsonl", status)  # changed, not staged as a revert
        self.assertIn("A  d.md", status)

    def test_a_missing_settings_file_empties_nothing(self):
        prof = self.env_repo / "environments/local.json"
        before = prof.read_bytes()
        self.settings_file.unlink()
        self.ok(self.loome("sync", "--no-push"))
        self.assertEqual(prof.read_bytes(), before)

    def test_a_removal_in_a_hook_waits_for_a_person(self):
        prof = self.env_repo / "environments/local.json"
        settings = json.loads(self.settings_file.read_text())
        settings["permissions"]["allow"].remove("Bash(curl *)")
        self.settings_file.write_text(json.dumps(settings))
        (self.target / "e.md").write_text("e\n")
        self.g(self.target, "add", "e.md")
        self.g(self.target, "commit", "-qm", "e")
        self.assertIn(["curl"], json.loads(prof.read_text())["permissions"]["commands"]["allow"])
        self.ok(self.loome("sync", "--no-push", "--strategy", "mine"))  # a person runs it
        self.assertNotIn(["curl"], json.loads(prof.read_text())["permissions"]["commands"]["allow"])

    def test_pull_leaves_a_rebase_in_progress_and_push_goes_only_upstream(self):
        rebase = Path(self.g(self.env_repo, "rev-parse", "--path-format=absolute", "--git-path",
                             "rebase-merge").stdout.strip())
        rebase.mkdir()
        self.assertIn("rebase or merge in progress", self.sync_mod.pull(self.env_repo))
        self.assertTrue(rebase.is_dir())
        rebase.rmdir()
        fork = self.bare("fork.git")
        self.g(self.env_repo, "remote", "add", "fork", str(fork))
        self.g(self.env_repo, "config", "branch.main.pushRemote", "fork")
        self.g(self.env_repo, "config", "push.default", "matching")
        (self.env_repo / "README.md").write_text("changed\n")
        self.g(self.env_repo, "commit", "-qam", "x")
        import os  # noqa: PLC0415
        old = dict(os.environ)
        os.environ.update(self.env)
        try:
            done, note = self.sync_mod.push(self.env_repo)
        finally:
            os.environ.clear()
            os.environ.update(old)
        self.assertTrue(done, note)
        self.assertEqual(self.g(self.env_remote, "rev-parse", "main").stdout,
                         self.g(self.env_repo, "rev-parse", "HEAD").stdout)
        self.assertEqual(self.g(fork, "for-each-ref").stdout, "")  # nothing went to the fork

    def test_records_never_shrink_and_never_leave_the_repo(self):
        recs = self.target / ".loome/records.loome.jsonl"
        before = recs.read_bytes()
        cfg = self.target / ".loome/config/project.json"
        data = json.loads(cfg.read_text())
        data["delivery"]["project"] = "renamed"  # the store has nothing under this slug
        cfg.write_text(json.dumps(data))
        p = self.loome("sync", "--no-push", "--repo", str(self.target))
        self.assertIn("left as it is", p.stdout)
        self.assertEqual(recs.read_bytes(), before)
        cfg.write_text(json.dumps(dict(data, delivery=dict(data["delivery"], project="team-x"))))
        outside = self.tmp / "outside-file.jsonl"
        recs.unlink()
        recs.symlink_to(outside)
        p = self.loome("sync", "--no-push", "--repo", str(self.target))
        self.assertIn("a symlink or outside the repo", p.stdout)
        self.assertFalse(outside.exists())

    def test_a_worktree_exports_under_the_main_clones_name(self):
        repo = self.git_init(self.tmp / "plain-project")
        wt = self.tmp / "wt-feature"
        (repo / "x").write_text("x\n")
        self.g(repo, "add", "x")
        self.g(repo, "commit", "-qm", "x")
        self.g(repo, "worktree", "add", "-q", "-b", "feature", str(wt))
        self.assertEqual(self.sync_mod.project_slug(wt), "plain-project")

    def test_a_value_that_changes_shape_is_one_conflict(self):
        plan = self.confmerge.Plan({"a": {"b": 1}}, {"a": 2})
        self.assertEqual(list(plan.conflicts), [("a",)])
        self.assertEqual(plan.result("mine"), {"a": 2})
        self.assertEqual(plan.result("theirs"), {"a": {"b": 1}})


class OtherEnvironmentTests(SyncTestCase):
    """The same repos set up a cloud run, a bot worktree and a colleague, each with its own
    profile, which only tightens; none of them writes this machine's settings anywhere."""

    def setUp(self):
        super().setUp()
        self.first_machine()
        self.env_head = self.g(self.env_remote, "rev-parse", "main").stdout

    def test_cloud_setup_script(self):
        home_c, env_c = self.home_env("cloud-home")
        target = home_c / "work/project"
        p = self.loome("init", "--env", "cloud", "--to", str(target), "--clone", str(self.project_remote),
                       "--person", f"file://{self.env_remote}", "--yes", env=env_c)
        self.assertIn(p.returncode, (0, 3), p.stdout + p.stderr)
        envj = json.loads((home_c / ".loome/local/environment.json").read_text())
        self.assertEqual(envj["env"], "cloud")
        self.assertEqual(self.numbers(env_c, "iteration", target), ["9.9.9"])
        self.assertEqual(self.numbers(env_c, "intake", target), ["IN-20260101-001"])
        s = json.loads((home_c / ".claude/settings.json").read_text())
        self.assertNotIn("defaultMode", s.get("permissions", {}))  # the local posture is not loosened here
        self.assertNotIn("entry.mjs", json.dumps(s))  # hooks and host settings are local only
        self.assertNotIn("Bash(curl:*)", s["permissions"]["allow"])  # local's rules stay local
        self.assertEqual(self.g(self.env_remote, "rev-parse", "main").stdout, self.env_head)

    def test_bot_worktree_preparation(self):
        home_d, env_d = self.home_env("bot-home")
        clone = home_d / "repos/project"
        sh(self.tmp, "git", "clone", "-q", str(self.project_remote), str(clone), env=env_d)
        wt = home_d / "runs/run-1"
        sh(clone, "git", "worktree", "add", "-q", "-b", "run-1", str(wt), env=env_d)
        p = self.loome("init", "--env", "bot", "--to", str(wt), "--person", f"file://{self.env_remote}",
                       "--yes", env=env_d)
        self.assertIn(p.returncode, (0, 3), p.stdout + p.stderr)
        self.assertEqual(self.numbers(env_d, "iteration", wt), ["9.9.9"])
        self.assertEqual(self.numbers(env_d, "intake", wt), [])  # the owner's private records stay out
        self.assertTrue((home_d / ".loome/local/owner-run.json").is_file())
        s = json.loads((home_d / ".claude/settings.json").read_text())
        self.assertNotIn("Bash(curl:*)", s["permissions"]["allow"])
        self.assertEqual(self.g(self.env_remote, "rev-parse", "main").stdout, self.env_head)
        self.assertEqual(self.g(home_d / "code/env", "status", "--porcelain", env=env_d).stdout, "")

    def test_colleague_with_their_own_env_repo(self):
        home_e, env_e = self.home_env("colleague-home")
        (home_e / ".claude").mkdir()
        (home_e / ".claude/settings.json").write_text(json.dumps(
            {"permissions": {"allow": ["Bash(their-tool *)"]}}))
        target = home_e / "code/project"
        mine = home_e / "code/my-env"
        p = self.loome("init", "--env", "colleague", "--to", str(target), "--clone", str(self.project_remote),
                       "--person", str(mine), "--yes", env=env_e)
        self.assertIn(p.returncode, (0, 3), p.stdout + p.stderr)
        self.assertTrue((mine / ".git").is_dir())
        self.assertEqual(self.numbers(env_e, "iteration", target), ["9.9.9"])
        self.assertEqual(self.numbers(env_e, "intake", target), [])  # the owner's are not theirs
        s = json.loads((home_e / ".claude/settings.json").read_text())
        self.assertNotIn("Bash(curl:*)", s["permissions"]["allow"])  # the owner's rules stay theirs
        self.assertEqual(s["permissions"]["allow"].count("Bash(their-tool *)"), 1)  # theirs untouched
        self.assertFalse((mine / "environments").exists())  # nothing captured outside local
        self.assertEqual(self.g(self.env_remote, "rev-parse", "main").stdout, self.env_head)


if __name__ == "__main__":
    unittest.main()
