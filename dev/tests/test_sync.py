"""loome sync and the config repos: records and settings travel through the env repo and the
project repo (local bare repos as remotes), with the project repo's own commits and pushes, and
the same repos set up a second machine, a cloud run, a bot worktree and a colleague.

Synthetic workspace (test_init's), fake HOMEs and temp repos only; values are made up.
"""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_init import InitTestCase  # noqa: E402
from test_install import REPO, sh  # noqa: E402

if str(REPO / "install") not in sys.path:
    sys.path.insert(0, str(REPO / "install"))
from loome_install import common, confmerge, sync  # noqa: E402

USER_RECORDS = "records.loome.jsonl"
PROJECT_RECORDS = ".loome/records.loome.jsonl"
BACKGROUND = ("--records-only", "--debounce", "0", "--restore-person")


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

    def numbers(self, env: dict, kind: str, cwd: Path, *extra: str) -> list[str]:
        script = Path(env["HOME"]) / ".loome/core/store/loome_data.py"
        p = sh(cwd, sys.executable, "-B", str(script), "q", "--kind", kind, *extra, "--brief", env=env)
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
        # User data (the private work_item) in the env repo, shared project data in the project repo.
        user = self.records(self.env_repo / USER_RECORDS)
        project = self.records(self.target / PROJECT_RECORDS)
        self.assertEqual(user[0], {"type": "meta", "schema": 1})  # stable: no device, no time
        kinds = lambda lines: sorted({l["kind"] for l in lines if l["type"] == "head"})  # noqa: E731
        self.assertEqual(kinds(user), ["work_item"])
        self.assertEqual(kinds(project), ["decision", "work_item"])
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
        sh(self.target, sys.executable, "-B", str(data), "add", "work_item", "--title", "a new request",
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
        self.assertEqual(len(self.numbers(env_b, "work_item", target_b, "--visibility", "private")), 2)  # the user's own records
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
        self.sync_mod, self.confmerge = sync, confmerge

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
        with mock.patch.dict(os.environ, self.env, clear=True):
            done, note = self.sync_mod.push(self.env_repo)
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

    def test_clean_env_keeps_identity_and_auth_vars(self):
        import os  # noqa: PLC0415
        old = dict(os.environ)
        os.environ.update({
            "GIT_DIR": "/tmp/hook/.git",
            "GIT_INDEX_FILE": "/tmp/hook/.git/index",
            "GIT_WORK_TREE": "/tmp/hook",
            "GIT_COMMON_DIR": "/tmp/hook/.git",
            "GIT_OBJECT_DIRECTORY": "/tmp/hook/.git/objects",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": "/tmp/hook/.git/objects",
            "GIT_QUARANTINE_PATH": "/tmp/hook/.git/quarantine",
            "GIT_PREFIX": "sub/",
            "GIT_IMPLICIT_WORK_TREE": "1",
            "GIT_AUTHOR_NAME": "Alice",
            "GIT_AUTHOR_EMAIL": "alice@example.invalid",
            "GIT_COMMITTER_NAME": "Alice",
            "GIT_COMMITTER_EMAIL": "alice@example.invalid",
            "GIT_SSH_COMMAND": "ssh -i /tmp/key",
            "GIT_ASKPASS": "/tmp/askpass",
            "GIT_CONFIG_GLOBAL": "/tmp/gitconfig",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_SSL_CAINFO": "/tmp/ca.pem",
        })
        try:
            cleaned = self.sync_mod._clean_env()
        finally:
            os.environ.clear()
            os.environ.update(old)
        for dropped in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE", "GIT_COMMON_DIR",
                        "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                        "GIT_QUARANTINE_PATH", "GIT_PREFIX", "GIT_IMPLICIT_WORK_TREE"):
            self.assertNotIn(dropped, cleaned)
        for kept in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME",
                     "GIT_COMMITTER_EMAIL", "GIT_SSH_COMMAND", "GIT_ASKPASS",
                     "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "GIT_SSL_CAINFO"):
            self.assertIn(kept, cleaned)
        # GIT_SSH_COMMAND reaches `loome init --person <ssh url>` when cloning env_repo.
        marker = self.tmp / "ssh-called"
        ssh_cmd = self.tmp / "fake-ssh.sh"
        ssh_cmd.write_text(f"#!/bin/sh\necho called > '{marker}'\nexit 1\n")
        ssh_cmd.chmod(0o755)
        h_ssh, env_ssh = self.home_env("home-ssh")
        env_ssh["GIT_SSH_COMMAND"] = str(ssh_cmd)
        p = self.loome("init", "--to", str(h_ssh / "code/proj"), "--from", str(self.ws),
                       "--person", "ssh://example.invalid/org/env.git", env=env_ssh)
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertTrue(marker.is_file())

    def test_uninstall_cleans_sync_hooks_and_merge_driver_in_project_and_env_repos(self):
        hooks_dir = Path(self.g(self.target, "rev-parse", "--path-format=absolute",
                                "--git-common-dir").stdout.strip()) / "hooks"
        custom_hook = hooks_dir / "post-commit"
        custom_hook.write_text("#!/bin/sh\nexit 0\n")
        custom_hook.chmod(0o755)
        self.assertTrue((hooks_dir / "pre-commit").is_file())
        self.assertTrue((hooks_dir / "pre-push").is_file())
        for repo in (self.target, self.env_repo):
            self.assertIn("merge.loome-data.driver=", self.g(repo, "config", "--local", "--list").stdout)
            attrs = Path(self.g(repo, "rev-parse", "--path-format=absolute", "--git-path",
                                "info/attributes").stdout.strip())
            self.assertIn("merge=loome-data", attrs.read_text())

        self.ok(self.loome("uninstall", "--user"))

        self.assertFalse((hooks_dir / "pre-commit").exists())
        self.assertFalse((hooks_dir / "pre-push").exists())
        self.assertTrue(custom_hook.is_file())  # user's own hook stays
        for repo in (self.target, self.env_repo):
            self.assertNotIn("merge.loome-data.driver", self.g(repo, "config", "--local", "--list").stdout)
            attrs = Path(self.g(repo, "rev-parse", "--path-format=absolute", "--git-path",
                                "info/attributes").stdout.strip())
            self.assertNotIn("merge=loome-data", attrs.read_text() if attrs.is_file() else "")
        # Subsequent 3-way git merge where both branches modify .loome/records.loome.jsonl
        # works with git's default merge driver instead of failing on deleted loome_data.py.
        rec = self.target / PROJECT_RECORDS
        base_lines = [f"line-{i}\n" for i in range(8)]
        rec.write_text("".join(base_lines))
        self.g(self.target, "add", PROJECT_RECORDS)
        self.g(self.target, "commit", "-qm", "base records")
        self.g(self.target, "checkout", "-qb", "side")
        side_lines = ["line-0-side\n", *base_lines[1:]]
        rec.write_text("".join(side_lines))
        self.g(self.target, "add", PROJECT_RECORDS)
        self.g(self.target, "commit", "-qm", "side")
        self.g(self.target, "checkout", "-q", "main")
        main_lines = [*base_lines[:-1], "line-7-main\n"]
        rec.write_text("".join(main_lines))
        self.g(self.target, "add", PROJECT_RECORDS)
        self.g(self.target, "commit", "-qm", "main")
        merged = self.g(self.target, "merge", "-q", "--no-edit", "side")
        self.assertEqual(merged.returncode, 0, merged.stdout + merged.stderr)
        with self.assertRaises(self.sync_mod.LoomeError):
            self.sync_mod.remove_merge_driver(self.tmp / "missing-source", self.target)

    def test_two_machine_record_conflict_surfaces_in_store_and_resolves(self):
        home_b, env_b = self.home_env("home-b-conflict")
        target_b = home_b / "code/project-repo"
        p = self.loome("init", "--to", str(target_b), "--clone", str(self.project_remote),
                       "--person", f"file://{self.env_remote}", env=env_b)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)

        # Machine A updates a decision and pushes.
        data_a = self.home / ".loome/core/store/loome_data.py"
        sh(self.target, sys.executable, "-B", str(data_a), "update", "9.9.9/D-01",
           "--status", "rejected", env=self.env)
        self.ok(self.loome("sync"))

        # Machine B updates the same decision locally and commits without pulling first.
        data_b = home_b / ".loome/core/store/loome_data.py"
        sh(target_b, sys.executable, "-B", str(data_b), "update", "9.9.9/D-01",
           "--title", "changed on B", env=env_b)
        self.ok(self.loome("sync", "--no-push", env=env_b))
        remote_before = self.g(self.project_remote, "rev-parse", "main").stdout

        # Machine B syncs: rebase merge-driver stops on conflict, sync surfaces it as NEEDS YOU (exit 3)
        # without losing the conflict or pushing an unresolved conflict upstream.
        res = self.loome("sync", env=dict(env_b, GIT_EDITOR="false"))
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
        self.assertIn("loome data conflicts", res.stdout)
        self.assertFalse(self.sync_mod._busy(target_b))
        self.assertEqual(self.g(self.project_remote, "rev-parse", "main").stdout, remote_before)
        conflicts = json.loads(sh(target_b, sys.executable, "-B", str(data_b),
                                  "conflicts", env=env_b).stdout)["data"]
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["ours"]["data"]["title"], "changed on B")
        self.assertEqual(conflicts[0]["theirs"]["data"]["status"], "rejected")

        # Resolve and sync: pushes cleanly and Machine A fast-forwards.
        sh(target_b, sys.executable, "-B", str(data_b), "resolve", "9.9.9/D-01",
           "--take", "theirs", env=env_b)
        self.ok(self.loome("sync", env=env_b))
        self.assertNotEqual(self.g(self.project_remote, "rev-parse", "main").stdout, remote_before)
        self.ok(self.loome("sync"))
        got = json.loads(sh(self.target, sys.executable, "-B", str(data_a),
                            "get", "9.9.9/D-01", env=self.env).stdout)["data"]
        self.assertEqual(got["data"]["status"], "rejected")
        self.assertEqual(got["conflicts"], [])

        # Push-time race: upstream advances between Step 1 pull and Step 5 push; Step 5
        # commits the re-exported conflict state cleanly so resolve + next sync succeeds.
        sh(self.target, sys.executable, "-B", str(data_a), "update", "9.9.9/D-01",
           "--title", "race A", env=self.env)
        self.ok(self.loome("sync", "--no-push"))
        sh(target_b, sys.executable, "-B", str(data_b), "update", "9.9.9/D-01",
           "--title", "race B", env=env_b)
        import io, os  # noqa: E401, PLC0415
        buf = io.StringIO()
        orig_pull = self.sync_mod.pull
        pushed_a = False

        def pull_then_race(repo: Path):
            nonlocal pushed_a
            res_pull = orig_pull(repo)
            if not pushed_a and repo.resolve() == target_b.resolve():
                pushed_a = True
                self.g(self.target, "push", "-q", "origin", "main")
            return res_pull

        # [WI-abba7f7f] Guard against caller LOOME_STATE_ROOT leaking into in-process sync.central_slugs and sync.unsynced.
        sentinel_state = self.tmp / "sentinel-state-root"
        with mock.patch.dict(os.environ, {**os.environ, "LOOME_STATE_ROOT": str(sentinel_state)}, clear=True):
            with mock.patch.dict(os.environ, env_b, clear=True), \
                    mock.patch.object(self.sync_mod, "pull", pull_then_race):
                code = self.sync_mod.run(home_b / ".loome", common.user_scope(), target_b.resolve(),
                                         None, False, None, buf)
        self.assertFalse(sentinel_state.exists(), f"in-process sync.run leaked into {sentinel_state}")
        self.assertEqual(code, 3, buf.getvalue())
        self.assertIn("loome data conflicts", buf.getvalue())
        self.assertEqual(self.g(target_b, "status", "--porcelain", "--untracked-files=no",
                                env=env_b).stdout, "")
        sh(target_b, sys.executable, "-B", str(data_b), "resolve", "9.9.9/D-01",
           "--take", "theirs", env=env_b)
        self.ok(self.loome("sync", env=env_b))

    def test_pull_and_push_failures_exit_nonzero(self):
        # _records_export_ok rejects files with meta on line 1 followed by git conflict markers or truncation.
        bad_markers = self.tmp / "bad-markers.jsonl"
        bad_markers.write_text('{"schema": 1, "type": "meta"}\n<<<<<<< HEAD\nx\n=======\ny\n>>>>>>> b\n')
        self.assertFalse(self.sync_mod._records_export_ok(bad_markers))
        bad_trunc = self.tmp / "bad-trunc.jsonl"
        bad_trunc.write_text('{"schema": 1, "type": "meta"}\n')
        self.assertFalse(self.sync_mod._records_export_ok(bad_trunc))

        # Pull failure: dirty tracked file in project repo blocks pull, leaves records/HEAD untouched, exits 1.
        (self.target / "AGENTS_LOCAL.md").write_text("x\n")
        self.g(self.target, "add", "AGENTS_LOCAL.md")
        self.g(self.target, "commit", "-qm", "track")
        data_a = self.home / ".loome/core/store/loome_data.py"
        sh(self.target, sys.executable, "-B", str(data_a), "add", "decision",
           "--title", "blocked write", "--project", "team-x", env=self.env)
        head_before = self.g(self.target, "rev-parse", "HEAD").stdout
        rec_before = (self.target / PROJECT_RECORDS).read_bytes()
        (self.target / "AGENTS_LOCAL.md").write_text("dirty\n")
        p = self.loome("sync")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("PROBLEM", p.stdout)
        self.assertIn("uncommitted changes", p.stdout)
        self.assertEqual(self.g(self.target, "rev-parse", "HEAD").stdout, head_before)
        self.assertEqual((self.target / PROJECT_RECORDS).read_bytes(), rec_before)
        self.g(self.target, "checkout", "--", "AGENTS_LOCAL.md")
        # Busy repo (--no-push during rebase-merge): skipped without mutating records or detached HEAD.
        rebase_dir = Path(self.g(self.target, "rev-parse", "--path-format=absolute",
                                 "--git-path", "rebase-merge").stdout.strip())
        rebase_dir.mkdir()
        try:
            pb = self.loome("sync", "--no-push")
        finally:
            rebase_dir.rmdir()
        self.assertEqual(pb.returncode, 1, pb.stdout + pb.stderr)
        self.assertIn("rebase or merge in progress", pb.stdout)
        self.assertEqual(self.g(self.target, "rev-parse", "HEAD").stdout, head_before)
        self.assertEqual((self.target / PROJECT_RECORDS).read_bytes(), rec_before)

        # Push failure: remote pre-receive hook rejects push, sync exits 1.
        hook = self.project_remote / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\necho rejected >&2\nexit 1\n")
        hook.chmod(0o755)
        (self.target / "push_fail.md").write_text("x\n")
        self.g(self.target, "add", "push_fail.md")
        self.g(self.target, "commit", "-qm", "local ahead")
        p = self.loome("sync")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("PROBLEM", p.stdout)
        self.assertIn("push to", p.stdout)

        # Pull rebase failure on non-records conflict aborts rebase cleanly and exits 1.
        hook.unlink()
        self.ok(self.loome("sync"))
        other = self.tmp / "other-conflict-clone"
        sh(self.tmp, "git", "clone", "-q", str(self.project_remote), str(other), env=self.env)
        (other / "CONFLICT.md").write_text("from other\n")
        self.g(other, "add", "CONFLICT.md")
        self.g(other, "commit", "-qm", "other")
        self.g(other, "push", "-q", "origin", "main")
        (self.target / "CONFLICT.md").write_text("from local\n")
        self.g(self.target, "add", "CONFLICT.md")
        self.g(self.target, "commit", "-qm", "local")
        p = self.loome("sync")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("PROBLEM", p.stdout)
        self.assertFalse(self.sync_mod._busy(self.target))

    def test_remote_env_repo_changes_auto_restore_on_sync_and_clear_doctor(self):
        """[IT-5d48a84c.AC3] `loome sync` pulls remote env-repo changes and auto-restores when conflict-free."""
        home_b, env_b = self.home_env("home-b-drift")
        target_b = home_b / "code/project-repo"
        p = self.loome("init", "--to", str(target_b), "--clone", str(self.project_remote),
                       "--person", f"file://{self.env_remote}", env=env_b)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)

        # Machine B adds a new allow rule, a new user connector, a new skill, and a new rule, then syncs.
        sb = json.loads((home_b / ".claude/settings.json").read_text())
        sb["permissions"]["allow"].append("Bash(make fmt *)")
        (home_b / ".claude/settings.json").write_text(json.dumps(sb))
        env_b_repo = home_b / "code/env"
        (env_b_repo / "connectors.json").write_text(json.dumps(
            {"servers": {"wiki": {"url": "https://wiki.example.invalid/mcp"}}}))
        (env_b_repo / "skills/b-skill").mkdir(parents=True)
        (env_b_repo / "skills/b-skill/SKILL.md").write_text("---\nname: b-skill\ndescription: b\n---\n")
        (env_b_repo / "rules").mkdir(exist_ok=True)
        (env_b_repo / "rules/b-rule.md").write_text("- Rule from B.\n")
        (env_b_repo / "extensions.json").write_text(json.dumps({
            "extensions": {
                "b-skill": {"kind": "skill"},
                "b-rule": {"kind": "rule"},
                "wiki": {"kind": "connector"},
            }
        }))
        # A manual edit must be committed explicitly before sync can publish it.
        self.g(env_b_repo, "add", "extensions.json", "skills", "rules", "connectors.json", env=env_b)
        self.g(env_b_repo, "commit", "-qm", "configuration from B", env=env_b)
        self.ok(self.loome("sync", env=env_b))
        self.assertEqual(self.g(env_b_repo, "status", "--porcelain", env=env_b).stdout, "")

        # Machine A syncs: pulls Machine B's changes and auto-restores ~/.loome/user/ and host pointers.
        sa = self.ok(self.loome("sync"))
        self.assertIn("restored person layer from", sa.stdout)
        self.assertIn("Bash(make fmt:*)", json.loads(self.settings_file.read_text())["permissions"]["allow"])
        self.assertIn("wiki", json.loads((self.home / ".claude.json").read_text())["mcpServers"])
        self.assertTrue((self.home / ".claude/skills/b-skill").is_symlink())
        self.assertTrue((self.home / ".agents/skills/b-skill").is_symlink())
        self.assertTrue((self.home / ".loome/user/rules/b-rule.md").is_file())
        doc = self.ok(self.loome("doctor", "--user"))
        self.assertNotIn("not yet applied on this machine", doc.stdout)

    def test_sync_auto_restore_blocks_on_local_hand_edits_and_host_conflicts(self):
        """[IT-5d48a84c.AC3] Auto-restore refuses to overwrite local ~/.loome/user/ hand-edits or host conflicts."""
        home_b, env_b = self.home_env("home-b-conflict")
        target_b = home_b / "code/project-repo"
        p = self.loome("init", "--to", str(target_b), "--clone", str(self.project_remote),
                       "--person", f"file://{self.env_remote}", env=env_b)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)

        env_b_repo = home_b / "code/env"
        (env_b_repo / "skills/b-skill").mkdir(parents=True)
        (env_b_repo / "skills/b-skill/SKILL.md").write_text("---\nname: b-skill\ndescription: b\n---\n")
        self.g(env_b_repo, "add", "skills", env=env_b)
        self.g(env_b_repo, "commit", "-qm", "skill from B", env=env_b)
        self.ok(self.loome("sync", env=env_b))

        # 1) Local hand-edit inside ~/.loome/user/ blocks auto-restore without overwriting it.
        hand = self.home / ".loome/user/rules/local-hand.md"
        hand.parent.mkdir(parents=True, exist_ok=True)
        hand.write_text("- Local hand edit\n")
        s1 = self.loome("sync")
        self.assertEqual(s1.returncode, 3, s1.stdout + s1.stderr)
        self.assertIn("NEEDS YOU", s1.stdout)
        self.assertIn("restore --env local --person", s1.stdout)
        self.assertTrue(hand.is_file())
        self.assertFalse((self.home / ".claude/skills/b-skill").exists())
        doc1 = self.ok(self.loome("doctor", "--user"))
        self.assertIn("not yet applied on this machine", doc1.stdout)
        hand.unlink()

        # 2) Conflicting unmanaged directory at ~/.claude/skills/b-skill blocks auto-restore and rolls back.
        blocker = self.home / ".claude/skills/b-skill"
        blocker.mkdir(parents=True)
        (blocker / "KEEP.md").write_text("do not overwrite\n")
        s2 = self.loome("sync")
        self.assertEqual(s2.returncode, 3, s2.stdout + s2.stderr)
        self.assertIn("CONFLICT", s2.stdout)
        self.assertIn("NEEDS YOU", s2.stdout)
        self.assertIn("restore --env local --person", s2.stdout)
        self.assertTrue((blocker / "KEEP.md").is_file())
        # Rollback ensures ~/.loome/user/ was not partially updated when host pointers conflicted.
        self.assertFalse((self.home / ".loome/user/skills/b-skill").exists())
        doc2 = self.ok(self.loome("doctor", "--user"))
        self.assertIn("not yet applied on this machine", doc2.stdout)

        # 3) Clearing the host conflict lets the next sync auto-restore cleanly.
        (blocker / "KEEP.md").unlink()
        blocker.rmdir()
        s3 = self.ok(self.loome("sync"))
        self.assertIn("restored person layer from", s3.stdout)
        self.assertTrue((self.home / ".claude/skills/b-skill").is_symlink())
        self.assertTrue((self.home / ".agents/skills/b-skill").is_symlink())
        doc3 = self.ok(self.loome("doctor", "--user"))
        self.assertNotIn("not yet applied on this machine", doc3.stdout)

    @unittest.skipIf(sync.fcntl is None, "requires advisory locks")
    def test_debounce_coalesces_by_restore_intent(self):
        """[IT-5d48a84c.AC4] Concurrent stops coalesce without losing a restore behind intake."""
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        entered, release = Event(), Event()

        def pause_stop(user, **kwargs):
            if kwargs.get("restore_person"):
                entered.set()
                release.wait(10)
            return {"exit_code": 0, "restored": kwargs.get("restore_person")}

        # [WI-abba7f7f] Guard against caller LOOME_STATE_ROOT leaking into debounced_records_sync.
        sentinel_state = self.tmp / "sentinel-state-debounce"
        with mock.patch.dict(os.environ, {**os.environ, "LOOME_STATE_ROOT": str(sentinel_state)}, clear=True):
            with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(sync, "records_sync", pause_stop), \
                    ThreadPoolExecutor(max_workers=2) as executor:
                user = common.user_scope()
                first = executor.submit(sync.debounced_records_sync, user, 0, restore_person=True)
                try:
                    self.assertTrue(entered.wait(3))
                    second = executor.submit(sync.debounced_records_sync, user, 0, restore_person=True)
                    self.assertEqual(second.result(timeout=3)["skipped"], "debouncer_active")
                    self.assertFalse(sync.debounced_records_sync(user, 0)["restored"])
                finally:
                    release.set()
                self.assertTrue(first.result()["restored"])
        self.assertFalse(sentinel_state.exists(), f"in-process debounced_records_sync leaked into {sentinel_state}")

    def test_auto_restore_fails_closed_on_status_error(self):
        """[IT-5d48a84c.AC3] [WI-abba7f7f] An unreadable index cannot authorize a config write."""
        sentinel_state = self.tmp / "sentinel-state-auto-restore-status"
        with mock.patch.dict(os.environ, {**os.environ, "LOOME_STATE_ROOT": str(sentinel_state)}, clear=True):
            with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(sync, "_unapplied", return_value=["rule"]), \
                    mock.patch.object(sync, "git", return_value=subprocess.CompletedProcess([], 1, "", "")), \
                    mock.patch("loome_install.restore.apply_person", return_value=(0, [], [])) as apply:
                user = common.user_scope()
                self.assertNotIn("LOOME_STATE_ROOT", os.environ)
                self.assertEqual(common.resolve_state_root(user)[0], (self.home / ".loome/local").resolve())
                result = sync.auto_restore_person(user.root, user, self.env_repo, allow_dirty=False)
                apply.assert_not_called()
                self.assertIn("status", str(result["needs"]))
        self.assertFalse(sentinel_state.exists(), f"in-process auto_restore_person leaked into {sentinel_state}")

    def test_auto_restore_rolls_back_host_writes(self):
        """[IT-5d48a84c.AC3] [WI-abba7f7f] A late pointer failure must not leave half a host update."""
        from loome_install import restore, pointers

        new = self.env_repo / "skills/rollback/SKILL.md"
        new.parent.mkdir(parents=True)
        new.write_text("---\nname: rollback\ndescription: test\n---\n")
        user = self.home / ".loome/user"
        metadata = self.home / ".loome/local/person-landed.json"
        before = metadata.read_bytes()
        apply = pointers.apply

        def fail_after_write(scope, rec):
            apply(scope, rec)
            if rec["kind"] == "symlink" and rec["path"].endswith("/rollback"):
                raise OSError("simulated host failure")

        sentinel_state = self.tmp / "sentinel-state-rollback"
        sentinel_codex = self.tmp / "sentinel-codex-rollback"
        with mock.patch.dict(os.environ, {**os.environ, "LOOME_STATE_ROOT": str(sentinel_state), "CODEX_HOME": str(sentinel_codex)}, clear=True):
            with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(pointers, "apply", fail_after_write):
                code, issues, _ = restore.apply_person(common.user_scope(), "local", self.env_repo)
                self.assertNotEqual(code, 0)
                self.assertIn("simulated host failure", str(issues))
        self.assertFalse(sentinel_state.exists(), f"in-process restore.apply_person leaked into {sentinel_state}")
        self.assertFalse(sentinel_codex.exists(), f"in-process restore.apply_person leaked into {sentinel_codex}")
        self.assertEqual(metadata.read_bytes(), before)
        self.assertFalse((user / "skills/rollback").exists())
        for host in (".agents", ".claude"):
            self.assertFalse((self.home / host / "skills/rollback").is_symlink())
            self.assertTrue((self.home / host / "skills/reviewing-changes").is_symlink())

    def test_hook_leaves_extension_drafts_unpublished(self):
        """[IT-5d48a84c.AC1] Project Git hooks must not publish staged or untracked extensions."""
        draft = self.env_repo / "rules/draft.md"
        draft.parent.mkdir(exist_ok=True)
        draft.write_text("- staged\n")
        self.g(self.env_repo, "add", "rules/draft.md")
        draft.write_text("- more work\n")
        (draft.parent / "another.md").write_text("- untracked\n")
        before = self.g(self.env_repo, "status", "--porcelain").stdout
        self.g(self.target, "commit", "--allow-empty", "-qm", "project change")
        self.g(self.target, "push", "-q")
        self.assertEqual(self.g(self.env_repo, "status", "--porcelain").stdout, before)
        self.assertEqual(self.g(self.env_repo, "show", ":rules/draft.md").stdout, "- staged\n")
        self.assertNotIn("draft.md", self.g(self.env_remote, "ls-tree", "-r", "main").stdout)

    def test_background_validates_retention_and_respects_local_deletion(self):
        """[IT-5d48a84c.AC3] Invalid profiles and deleted landed files block automatic writes."""
        other = self.tmp / "other"
        self.g(self.tmp, "clone", "-q", str(self.env_remote), str(other))
        profile = other / "environments/local.json"
        before = profile.read_bytes()
        profile.write_text(json.dumps(dict(json.loads(before), retention={"unknown": "bad"})))
        self.g(other, "commit", "-qam", "invalid retention")
        self.g(other, "push", "-q")
        with self.subTest("invalid profile"):
            failed = self.loome("sync", *BACKGROUND)
            self.assertEqual(failed.returncode, 3, failed.stdout)
            self.assertIn("retention", failed.stdout)
        profile.write_bytes(before)
        self.g(other, "commit", "-qam", "restore retention")
        self.g(other, "push", "-q")
        landed = self.home / ".loome/user/environments/local.json"
        self.assertEqual(landed.read_bytes(), before)
        landed.unlink()
        (other / "rules").mkdir(exist_ok=True)
        (other / "rules/incoming.md").write_text("- Incoming")
        self.g(other, "add", "rules")
        self.g(other, "commit", "-qm", "new rule")
        self.g(other, "push", "-q")
        failed = self.loome("sync", *BACKGROUND)
        self.assertEqual(failed.returncode, 3, failed.stdout)
        self.assertFalse(landed.exists())

    def test_background_removes_generated_connector_when_remote_file_is_deleted(self):
        """[IT-5d48a84c.AC3] A deleted remote file must not leave a stale managed connector."""
        other = self.tmp / "env-other"
        self.g(self.tmp, "clone", "-q", str(self.env_remote), str(other))
        config = other / "connectors.json"
        config.write_text(json.dumps({"servers": {"wiki": {"url": "https://wiki.example.invalid/mcp"}}}))
        self.g(other, "add", "connectors.json")
        self.g(other, "commit", "-qm", "add connector")
        self.g(other, "push", "-q")
        local = self.home / ".loome/config/connectors.json"
        saved = local.read_bytes()
        private = b'{"servers": {}}'
        local.write_bytes(private)
        failed = self.loome("sync", *BACKGROUND)
        self.assertEqual(failed.returncode, 3, failed.stdout)
        self.assertIn("not written by restore", failed.stdout)
        self.assertEqual(local.read_bytes(), private)
        local.write_bytes(saved)
        self.ok(self.loome("sync", *BACKGROUND))
        host = self.home / ".claude.json"
        self.assertIn("wiki", json.loads(host.read_text())["mcpServers"])
        config.unlink()
        self.g(other, "commit", "-qam", "remove managed file")
        self.g(other, "push", "-q")
        self.ok(self.loome("sync", *BACKGROUND))
        self.assertNotIn("wiki", json.loads(host.read_text()).get("mcpServers", {}))

    def test_e2e_ext_push_and_records_only_background_auto_restore(self):
        """[IT-5d48a84c.AC3] End-to-end: `loome ext` pushes from A, `stop-hook worker` auto-restores on B."""
        home_b, env_b = self.home_env("home-b-bg")
        env_b["CODEX_HOME"] = str(home_b / ".codex")
        target_b = home_b / "code/project-repo"
        p = self.loome("init", "--to", str(target_b), "--clone", str(self.project_remote),
                       "--person", f"file://{self.env_remote}", env=env_b)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)

        # Machine A adds a skill and a rule using `loome ext`: auto-commits & pushes to env_remote.
        src = self.tmp / "ext-src"
        skill_dir = src / "sync-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("---\nname: sync-skill\ndescription: s\n---\nbody\n")
        rule_file = src / "sync-rule.md"
        rule_file.write_text("- Synced rule.\n")
        self.ok(self.loome("ext", "add", "skill", "sync-skill", "--from", str(skill_dir)))
        self.ok(self.loome("ext", "add", "rule", "sync-rule", "--from", str(rule_file)))

        # Machine B runs background-equivalent `stop-hook command`: pulls & auto-restores.
        pb = self.ok(self.loome("sync", *BACKGROUND, env=env_b,
                                script=home_b / ".loome/install/loome.py"))
        self.assertIn("restored person layer from", pb.stdout)
        self.assertTrue((home_b / ".loome/user/skills/sync-skill/SKILL.md").is_file())
        self.assertTrue((home_b / ".claude/skills/sync-skill").is_symlink())
        self.assertTrue((home_b / ".agents/skills/sync-skill").is_symlink())
        self.assertTrue((home_b / ".loome/user/rules/sync-rule.md").is_file())

        # Machine A disables the skill; Machine B with sync.push=false still pulls & removes symlink via --records-only.
        self.ok(self.loome("ext", "disable", "sync-skill"))
        cfg_b = home_b / ".loome/config/loome.json"
        data_b = json.loads(cfg_b.read_text())
        data_b["sync"] = {"push": False}
        cfg_b.write_text(json.dumps(data_b))
        pb2 = self.ok(self.loome("sync", *BACKGROUND, env=env_b,
                                 script=home_b / ".loome/install/loome.py"))
        self.assertIn("restored person layer from", pb2.stdout)
        self.assertFalse((home_b / ".claude/skills/sync-skill").exists())
        self.assertFalse((home_b / ".agents/skills/sync-skill").exists())

        # Uncommitted non-records WIP in Machine B's env repo causes --records-only to skip auto-restore safely.
        self.ok(self.loome("ext", "enable", "sync-skill"))
        env_b_repo = home_b / "code/env"
        (env_b_repo / "rules/wip.md").write_text("- uncommitted wip\n")
        pb3 = self.ok(self.loome("sync", *BACKGROUND, env=env_b,
                                 script=home_b / ".loome/install/loome.py"))
        self.assertIn("auto-restore skipped", pb3.stdout)
        self.assertFalse((home_b / ".loome/user/rules/wip.md").exists())
        (env_b_repo / "rules/wip.md").unlink()

        # Once WIP is removed, --records-only auto-restores and re-links sync-skill.
        self.ok(self.loome("sync", *BACKGROUND, env=env_b,
                           script=home_b / ".loome/install/loome.py"))
        self.assertTrue((home_b / ".claude/skills/sync-skill").is_symlink())

    def test_sync_push_false_still_pulls_remote_changes(self):
        home_b, env_b = self.home_env("home-b-pull")
        target_b = home_b / "code/project-repo"
        self.assertEqual(self.loome("init", "--to", str(target_b), "--clone", str(self.project_remote),
                                    "--person", f"file://{self.env_remote}", env=env_b).returncode, 3)
        data_b = home_b / ".loome/core/store/loome_data.py"
        sh(target_b, sys.executable, "-B", str(data_b), "add", "decision", "--title", "from B",
           "--project", "team-x", env=env_b)
        self.ok(self.loome("sync", env=env_b))

        cfg = self.home / ".loome/config/loome.json"
        data = json.loads(cfg.read_text())
        data["sync"] = {"push": False}
        cfg.write_text(json.dumps(data))
        data_a = self.home / ".loome/core/store/loome_data.py"
        sh(self.target, sys.executable, "-B", str(data_a), "add", "decision", "--title", "local A only",
           "--project", "team-x", env=self.env)
        remote_before = self.g(self.project_remote, "rev-parse", "main").stdout
        p = self.ok(self.loome("sync"))
        self.assertIn("no push", p.stdout)
        self.assertNotIn("pushed", p.stdout)
        self.assertEqual(self.g(self.project_remote, "rev-parse", "main").stdout, remote_before)
        titles = [r["data"]["title"] for r in json.loads(
            sh(self.target, sys.executable, "-B", str(data_a), "q", "--kind", "decision",
               env=self.env).stdout)["data"]]
        self.assertIn("from B", titles)

    def test_doctor_unsynced_detects_repo_records_with_empty_or_missing_store(self):
        # Empty store (store initialized, 0 records for project) while repo file has records.
        db = self.home / ".loome/local/data/loome.db"
        db.unlink()
        sh(self.target, sys.executable, "-B", str(self.home / ".loome/core/store/loome_data.py"),
           "init", env=self.env)
        doc = self.ok(self.loome("doctor", "--user"))
        self.assertIn("records not yet synced", doc.stdout)
        self.assertIn(PROJECT_RECORDS, doc.stdout)
        # Missing store completely while repo file has records.
        db.unlink()
        doc2 = self.ok(self.loome("doctor", "--user"))
        self.assertIn("records not yet synced", doc2.stdout)
        self.assertIn(PROJECT_RECORDS, doc2.stdout)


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
        self.assertEqual(self.numbers(env_c, "work_item", target, "--visibility", "shared"), ["9.9.9"])
        self.assertEqual(self.numbers(env_c, "work_item", target, "--visibility", "private"), ["IN-20260101-001"])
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
        self.assertEqual(self.numbers(env_d, "work_item", wt, "--visibility", "shared"), ["9.9.9"])
        self.assertEqual(self.numbers(env_d, "work_item", wt, "--visibility", "private"), [])  # the owner's private records stay out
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
        self.assertEqual(self.numbers(env_e, "work_item", target, "--visibility", "shared"), ["9.9.9"])
        self.assertEqual(self.numbers(env_e, "work_item", target, "--visibility", "private"), [])  # the owner's are not theirs
        s = json.loads((home_e / ".claude/settings.json").read_text())
        self.assertNotIn("Bash(curl:*)", s["permissions"]["allow"])  # the owner's rules stay theirs
        self.assertEqual(s["permissions"]["allow"].count("Bash(their-tool *)"), 1)  # theirs untouched
        self.assertFalse((mine / "environments").exists())  # nothing captured outside local
        self.assertEqual(self.g(self.env_remote, "rev-parse", "main").stdout, self.env_head)

    def test_bot_sync_does_not_pull_env_repo_or_flag_user_records(self):
        home_d, env_d = self.home_env("bot-no-pull")
        target = home_d / "code/project"
        p = self.loome("init", "--env", "bot", "--to", str(target), "--clone", str(self.project_remote),
                       "--person", f"file://{self.env_remote}", "--yes", env=env_d)
        self.assertIn(p.returncode, (0, 3), p.stdout + p.stderr)
        bot_env_repo = home_d / "code/env"
        bot_env_before = self.g(bot_env_repo, "rev-parse", "HEAD", env=env_d).stdout
        # Owner pushes a new commit to env_remote.
        (self.env_repo / "README.md").write_text("owner update\n")
        self.g(self.env_repo, "commit", "-qam", "owner update")
        self.ok(self.loome("sync"))
        self.assertNotEqual(self.g(self.env_remote, "rev-parse", "main").stdout, self.env_head)
        # Bot's sync must not pull or touch the owner's env repo, and doctor does not ask bot to sync user records.
        self.ok(self.loome("sync", env=env_d))
        self.assertEqual(self.g(bot_env_repo, "rev-parse", "HEAD", env=env_d).stdout, bot_env_before)
        doc = self.ok(self.loome("doctor", "--user", env=env_d))
        self.assertNotIn("records.loome.jsonl", doc.stdout)

    def test_bot_never_auto_restores_personal_extensions_on_records_sync(self):
        """[IT-5d48a84c.AC3] Bot pulling env_repo via --records-only never applies personal extensions."""
        home_d, env_d = self.home_env("bot-no-ext")
        target = home_d / "code/project"
        p = self.loome("init", "--env", "bot", "--to", str(target), "--clone", str(self.project_remote),
                       "--person", f"file://{self.env_remote}", "--yes", env=env_d)
        self.assertIn(p.returncode, (0, 3), p.stdout + p.stderr)

        # Owner adds a personal skill via `loome ext add` (auto-pushes to env_remote).
        skill_dir = self.tmp / "bot-skip-skill"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text("---\nname: bot-skip-skill\ndescription: s\n---\n")
        self.ok(self.loome("ext", "add", "skill", "bot-skip-skill", "--from", str(skill_dir)))

        # Bot pulls env_repo via --records-only (e.g. intake sync): personal extensions stay unapplied.
        pb = self.ok(self.loome("sync", "--records-only", "--pull-only", env=env_d,
                                script=home_d / ".loome/install/loome.py"))
        self.assertNotIn("restored person layer", pb.stdout)
        self.ok(self.loome("sync", *BACKGROUND, env=env_d,
                           script=home_d / ".loome/install/loome.py"))
        self.assertFalse((home_d / ".claude/skills/bot-skip-skill").exists())
        self.assertFalse((home_d / ".agents/skills/bot-skip-skill").exists())
        self.assertFalse((home_d / ".loome/user/skills/bot-skip-skill").exists())

    def test_non_local_envs_without_person_on_fresh_home(self):
        proj_head = self.g(self.project_remote, "rev-parse", "main").stdout
        for env_name in ("cloud", "bot", "colleague"):
            with self.subTest(env_name=env_name):
                h, env = self.home_env(f"fresh-{env_name}")
                target = h / "code/project"
                p = self.loome("init", "--env", env_name, "--to", str(target),
                               "--clone", str(self.project_remote), "--yes", env=env)
                self.assertIn(p.returncode, (0, 3), p.stdout + p.stderr)
                self.assertIn(f"none (environment {env_name}: no person layer", p.stdout)
                self.assertFalse((h / "code/loome-env").exists())
                # IN-1554f090: first init on a fresh home leaves stable records untouched (no noise commit).
                self.assertEqual(self.g(target, "rev-parse", "HEAD", env=env).stdout, proj_head)
                self.assertEqual(self.g(target, "status", "--porcelain", env=env).stdout, "")
                self.assertEqual(self.records(target / PROJECT_RECORDS)[0], {"type": "meta", "schema": 1})
                self.ok(self.loome("doctor", "--user", env=env))


CENTRAL_RECORDS = ".loome/projects/{}/records.loome.jsonl"


class CentralRepoTests(SyncTestCase):
    """One central repo holds each project's shared records (.loome/projects/<slug>/records.loome.jsonl);
    project repos no longer carry them."""

    def setUp(self):
        super().setUp()
        self.central_remote = self.bare("central.git")
        self.central = self.code / "loome-central"

    def make_central(self, path: Path | None = None, env=None) -> Path:
        path = path or self.central
        self.g(path.parent, "clone", "-q", str(self.central_remote), str(path), env=env)
        return path

    def with_central(self):
        """Machine A as in first_machine, plus a central repo (empty remote, first commit pushed)."""
        self.first_machine()
        self.make_central()
        (self.central / "README.md").write_text("central\n")
        self.g(self.central, "add", "README.md")
        self.g(self.central, "commit", "-qm", "init")
        self.g(self.central, "push", "-q", "-u", "origin", "HEAD:main")
        self.g(self.central, "branch", "-M", "main")
        self.g(self.central, "branch", "-u", "origin/main")
        self.ok(self.loome("restore", "--env", "local", "--central", str(self.central)))

    def add(self, kind: str, title: str, *extra, env=None):
        env = env or self.env
        script = Path(env["HOME"]) / ".loome/core/store/loome_data.py"
        sh(self.target, sys.executable, "-B", str(script), "add", kind, "--title", title, *extra, env=env)

    def export_to(self, db: Path, out: Path, slug: str, title: str):
        script = self.home / ".loome/core/store/loome_data.py"
        sh(self.tmp, sys.executable, "-B", str(script), "--db", str(db), "init", env=self.env)
        sh(self.tmp, sys.executable, "-B", str(script), "--db", str(db), "add", "decision", "--title", title,
           "--project", slug, env=self.env)
        out.parent.mkdir(parents=True, exist_ok=True)
        sh(self.tmp, sys.executable, "-B", str(script), "--db", str(db), "export", "--project", slug,
           "--stable", "--out", str(out), env=self.env)

    def test_restore_records_central_dir_and_keeps_it(self):
        self.with_central()
        env_file = self.home / ".loome/local/environment.json"
        self.assertEqual(json.loads(env_file.read_text())["central_dir"], str(self.central.resolve()))
        self.ok(self.loome("restore", "--env", "local"))  # no flag: carried forward
        self.assertEqual(json.loads(env_file.read_text())["central_dir"], str(self.central.resolve()))
        bad = self.loome("restore", "--env", "local", "--central", str(self.tmp / "missing"))
        self.assertEqual(bad.returncode, 2, bad.stdout + bad.stderr)

    def test_init_records_central_dir(self):
        self.first_machine()
        home_b, env_b = self.home_env("home-b-central")
        central_b = self.tmp / "central-b"
        self.g(self.tmp, "clone", "-q", str(self.central_remote), str(central_b), env=env_b)
        p = self.loome("init", "--to", str(home_b / "code/project-repo"), "--clone", str(self.project_remote),
                       "--person", f"file://{self.env_remote}", "--central", str(central_b), "--yes", env=env_b)
        self.assertIn(p.returncode, (0, 3), p.stdout + p.stderr)
        self.assertEqual(json.loads((home_b / ".loome/local/environment.json").read_text())["central_dir"],
                         str(central_b.resolve()))
        missing = self.loome("init", "--to", str(home_b / "code/other"), "--clone", str(self.project_remote),
                             "--central", str(self.tmp / "nope"), "--yes", env=env_b)
        self.assertEqual(missing.returncode, 2, missing.stdout + missing.stderr)

    def test_sync_exports_each_slug_to_the_central_repo_and_pushes(self):
        self.with_central()
        self.add("decision", "central one", "--project", "team-x")
        self.add("decision", "other one", "--project", "other-y")
        self.add("work_item", "private request")
        self.add("feedback", "private chat excerpt", "--project", "team-x",
                 "--set", 'channel_origin={"channel":"chat"}')
        self.ok(self.loome("sync"))
        for slug, own, foreign in (("team-x", "central one", "other one"), ("other-y", "other one", "central one")):
            text = (self.central / CENTRAL_RECORDS.format(slug)).read_text()
            self.assertIn(own, text)
            self.assertNotIn(foreign, text)
            self.assertNotIn("private request", text)
            self.assertNotIn("private chat excerpt", text)
        self.assertEqual(self.g(self.central, "status", "--porcelain").stdout, "")
        self.assertRegex(self.g(self.central, "log", "-1", "--format=%s").stdout.strip(),
                         r"^loome sync: records \+4 new ~0 updated \(decision 3, work_item 1\)$")
        self.assertEqual(sorted(self.g(self.central, "show", "--name-only", "--format=", "HEAD").stdout.split()),
                         sorted([CENTRAL_RECORDS.format("team-x"), CENTRAL_RECORDS.format("other-y")]))
        self.assertEqual(self.g(self.central, "rev-list", "--count", "@{u}..HEAD").stdout.strip(), "0")
        attrs = Path(self.g(self.central, "rev-parse", "--path-format=absolute", "--git-path",
                            "info/attributes").stdout.strip()).read_text()
        self.assertIn(".loome/projects/*/records.loome.jsonl merge=loome-data", attrs)
        self.assertIn("a request", (self.env_repo / USER_RECORDS).read_text())
        self.assertIn("private chat excerpt", (self.env_repo / USER_RECORDS).read_text())
        doc = self.ok(self.loome("doctor", "--user"))
        self.assertNotIn("not yet synced", doc.stdout)

    def test_work_item_visibility_promotion_moves_from_user_to_central_cleanly(self):
        self.with_central()
        script = self.home / ".loome/core/store/loome_data.py"
        wi = json.loads(sh(self.target, sys.executable, "-B", str(script), "add", "work_item",
                           "--title", "promotable item", "--project", "team-x", env=self.env).stdout)["data"]["record"]
        fb = json.loads(sh(self.target, sys.executable, "-B", str(script), "add", "feedback",
                           "--title", "raw chat", "--project", "team-x",
                           "--set", 'channel_origin={"channel":"dingtalk"}', env=self.env).stdout)["data"]["record"]
        sh(self.target, sys.executable, "-B", str(script), "link", fb["alias"], "sources", wi["alias"], env=self.env)
        self.ok(self.loome("sync"))
        # Before promotion: work_item and feedback are both in env_repo; neither is in central.
        self.assertIn(wi["id"], (self.env_repo / USER_RECORDS).read_text())
        self.assertIn(fb["id"], (self.env_repo / USER_RECORDS).read_text())
        self.assertNotIn(wi["id"], (self.central / CENTRAL_RECORDS.format("team-x")).read_text())
        self.assertNotIn(fb["id"], (self.central / CENTRAL_RECORDS.format("team-x")).read_text())

        # Promote work_item to shared: it moves to central; feedback + sources link stay in env_repo only.
        sh(self.target, sys.executable, "-B", str(script), "update", wi["alias"],
           "--status", "ready", "--visibility", "shared", env=self.env)
        self.ok(self.loome("sync"))
        central_text = (self.central / CENTRAL_RECORDS.format("team-x")).read_text()
        user_text = (self.env_repo / USER_RECORDS).read_text()
        self.assertIn(wi["id"], central_text)
        self.assertNotIn(fb["id"], central_text)
        self.assertNotIn("raw chat", central_text)
        self.assertNotIn('"rel": "sources"', central_text)
        self.assertIn(fb["id"], user_text)
        self.assertIn('"rel": "sources"', user_text)
        # wi head is no longer in user export (only referenced as dst of fb's sources link).
        user_heads = {json.loads(l)["id"] for l in user_text.splitlines() if json.loads(l)["type"] == "head"}
        self.assertNotIn(wi["id"], user_heads)
        self.assertIn(fb["id"], user_heads)

    def test_a_remote_central_change_is_pulled_and_merged(self):
        self.with_central()
        self.add("decision", "mine", "--project", "team-x")
        self.ok(self.loome("sync"))
        other = self.make_central(self.tmp / "central-2")
        self.export_to(self.tmp / "other.db", other / CENTRAL_RECORDS.format("team-x"), "team-x", "from elsewhere")
        self.g(other, "add", "-A")
        self.g(other, "commit", "-qm", "elsewhere")
        self.g(other, "push", "-q")
        # A merge of two exports (this machine's store has "mine", the remote has "from elsewhere").
        self.ok(self.loome("sync", "--records-only"))
        titles = {r["title"] for r in json.loads(sh(self.target, sys.executable, "-B", str(
            self.home / ".loome/core/store/loome_data.py"), "q", "--project", "team-x", "--brief",
            env=self.env).stdout)["data"]}
        self.assertIn("from elsewhere", titles)
        self.assertIn("mine", titles)
        text = (self.central / CENTRAL_RECORDS.format("team-x")).read_text()
        self.assertIn("from elsewhere", text)
        self.assertIn("mine", text)
        self.assertEqual(self.g(self.central, "rev-list", "--count", "@{u}..HEAD").stdout.strip(), "0")

    def test_project_repo_commits_carry_no_records_with_a_central_repo(self):
        self.with_central()
        before = (self.target / PROJECT_RECORDS).read_text()
        self.add("decision", "central only", "--project", "team-x")
        (self.target / "notes.md").write_text("work\n")
        self.g(self.target, "add", "notes.md")
        self.g(self.target, "commit", "-qm", "work")
        self.assertEqual(self.g(self.target, "show", "--name-only", "--format=", "HEAD").stdout.split(),
                         ["notes.md"])
        self.assertEqual((self.target / PROJECT_RECORDS).read_text(), before)
        self.assertNotIn("central only", before)
        # The commit's hook did the central export (committed there, not pushed until a push).
        self.assertIn("central only", (self.central / CENTRAL_RECORDS.format("team-x")).read_text())
        self.assertEqual(self.g(self.central, "status", "--porcelain").stdout, "")
        self.g(self.target, "push", "-q")
        self.assertEqual(self.g(self.central, "rev-list", "--count", "@{u}..HEAD").stdout.strip(), "0")

    def test_a_legacy_project_records_file_is_merged_and_noted(self):
        self.with_central()
        legacy = self.tmp / "legacy.jsonl"
        self.export_to(self.tmp / "legacy.db", legacy, "team-x", "legacy one")
        (self.target / PROJECT_RECORDS).write_text(legacy.read_text())
        p = self.ok(self.loome("sync", "--no-push"))
        self.assertIn("superseded by the central repo", p.stdout)
        self.assertIn("legacy one", (self.central / CENTRAL_RECORDS.format("team-x")).read_text())
        self.assertEqual((self.target / PROJECT_RECORDS).read_text(), legacy.read_text())  # read, never written
        doc = self.ok(self.loome("doctor", "--user"))
        self.assertIn("superseded by the central repo", doc.stdout)

    def test_without_a_central_repo_nothing_changes(self):
        self.first_machine()
        self.add("decision", "stays in the project repo", "--project", "team-x")
        p = self.ok(self.loome("sync", "--no-push"))
        self.assertNotIn("central", p.stdout)
        self.assertIn("stays in the project repo", (self.target / PROJECT_RECORDS).read_text())
        self.assertFalse((self.code / "loome-central").exists())
        self.assertNotIn("central_dir", (self.home / ".loome/local/environment.json").read_text())

    def test_doctor_names_an_unsynced_central_and_a_missing_checkout(self):
        self.with_central()
        self.add("decision", "not exported yet", "--project", "team-x")
        doc = self.ok(self.loome("doctor", "--user"))
        self.assertIn("records not yet synced into", doc.stdout)
        self.assertIn(".loome/projects/team-x/records.loome.jsonl", doc.stdout)
        self.ok(self.loome("sync", "--no-push"))
        self.assertNotIn("not yet synced", self.ok(self.loome("doctor", "--user")).stdout)
        import shutil  # noqa: PLC0415
        shutil.rmtree(self.central)
        doc = self.ok(self.loome("doctor", "--user"))
        self.assertIn("is recorded but is not a git checkout", doc.stdout)

    def test_a_symlinked_projects_dir_is_not_written_through(self):
        self.with_central()
        outside = self.tmp / "escape-target"
        outside.mkdir()
        (self.central / ".loome").mkdir()
        (self.central / ".loome/projects").symlink_to(outside)
        self.add("decision", "no escape", "--project", "team-x")
        p = self.loome("sync", "--no-push")
        self.assertIn("a symlink or outside the repo; not read or written", p.stdout)
        self.assertEqual(list(outside.iterdir()), [])

    def store(self, *args, db=None, env=None):
        env = env or self.env
        script = Path(env["HOME"]) / ".loome/core/store/loome_data.py"
        db_args = ["--db", str(db)] if db else []
        return json.loads(sh(self.tmp, sys.executable, "-B", str(script), *db_args, *args, env=env).stdout)

    def record_id(self, slug: str) -> str:
        return self.store("q", "--project", slug)["data"][0]["id"]

    def test_a_diverged_pull_with_a_non_ascii_slug_settles_through_the_merge_driver(self):
        self.with_central()
        slug = "示例商城"
        self.add("decision", "base", "--project", slug)
        self.ok(self.loome("sync"))
        rel = CENTRAL_RECORDS.format(slug)
        self.assertIn(rel, self.g(self.central, "-c", "core.quotePath=false", "ls-files", "--", ".loome/projects")
                      .stdout.split())
        other = self.make_central(self.tmp / "central-2")
        rid = self.record_id(slug)
        db = self.tmp / "b.db"
        self.store("init", db=db)
        self.store("merge", str(other / rel), db=db)
        self.store("update", rid, "--title", "B edit", db=db)
        self.store("export", "--project", slug, "--stable", "--out", str(other / rel), db=db)
        self.g(other, "commit", "-qam", "B edit")
        self.g(other, "push", "-q")
        self.store("update", rid, "--title", "A edit")
        self.ok(self.loome("sync", "--no-push"))  # A commits its side, diverged from the remote
        remote_before = self.g(self.central_remote, "rev-parse", "main").stdout
        res = self.loome("sync", env=dict(self.env, GIT_EDITOR="false"))
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)  # both sides changed: NEEDS YOU
        self.assertIn("loome data conflicts", res.stdout)
        self.assertFalse(sync._busy(self.central))  # the rebase was settled, not left or aborted
        self.assertEqual(self.g(self.central_remote, "rev-parse", "main").stdout, remote_before)
        self.assertEqual(len(self.store("conflicts")["data"]), 1)
        self.store("resolve", rid, "--take", "theirs")
        self.ok(self.loome("sync"))
        self.assertNotEqual(self.g(self.central_remote, "rev-parse", "main").stdout, remote_before)

    def test_a_central_file_is_never_emptied(self):
        self.with_central()
        wrong = self.central / CENTRAL_RECORDS.format("wrong")
        self.export_to(self.tmp / "w.db", wrong, "team-x", "filed under the wrong slug")
        before = wrong.read_text()
        p = self.loome("sync", "--no-push")
        self.assertIn("the store has none of wrong's records", p.stdout)
        self.assertEqual(wrong.read_text(), before)

    def test_unsafe_and_case_clashing_slugs_are_reported_not_written(self):
        self.with_central()
        self.add("decision", "dot", "--project", ".hidden")
        self.add("decision", "upper", "--project", "Team")
        self.add("decision", "lower", "--project", "team")
        self.add("decision", "fine", "--project", "fine-one")
        p = self.ok(self.loome("sync", "--no-push"))
        self.assertIn("not a usable directory name", p.stdout)
        self.assertIn("differ only in case", p.stdout)
        names = sorted(d.name for d in (self.central / ".loome/projects").iterdir())
        self.assertNotIn(".hidden", names)
        self.assertFalse({"Team", "team"} & set(names))
        self.assertIn("fine-one", names)

    def test_records_only_pull_only_merges_the_central_repo_without_writing(self):
        self.with_central()
        other = self.make_central(self.tmp / "central-2")
        self.export_to(self.tmp / "o.db", other / CENTRAL_RECORDS.format("team-x"), "team-x", "remote only")
        self.g(other, "add", "-A")
        self.g(other, "commit", "-qm", "remote")
        self.g(other, "push", "-q")
        head = self.g(self.central, "rev-parse", "HEAD").stdout
        self.ok(self.loome("sync", "--records-only", "--pull-only"))
        titles = {r["title"] for r in self.store("q", "--project", "team-x", "--brief")["data"]}
        self.assertIn("remote only", titles)
        self.assertNotEqual(self.g(self.central, "rev-parse", "HEAD").stdout, head)  # pulled
        self.assertEqual(self.g(self.central, "rev-list", "--count", "@{u}..HEAD").stdout.strip(), "0")
        self.assertEqual(self.g(self.central, "status", "--porcelain").stdout, "")

    def test_a_failing_env_pass_does_not_stop_or_clear_the_central_pass(self):
        self.with_central()
        self.add("decision", "central survives", "--project", "team-x")
        git_dir = Path(self.g(self.env_repo, "rev-parse", "--path-format=absolute", "--git-dir").stdout.strip())
        (git_dir / "MERGE_HEAD").write_text(self.g(self.env_repo, "rev-parse", "HEAD").stdout)
        p = self.loome("sync", "--records-only", "--no-push")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("rebase or merge in progress", p.stdout)
        self.assertIn("central survives", (self.central / CENTRAL_RECORDS.format("team-x")).read_text())
        state = next((self.home / ".loome/local").rglob("records-sync-state.json"))
        self.assertIn("rebase or merge in progress", json.loads(state.read_text())["last_error"])

    def test_the_bot_leaves_the_central_repo_alone(self):
        self.with_central()
        self.add("decision", "owner only", "--project", "team-x")
        env_file = self.home / ".loome/local/environment.json"
        data = json.loads(env_file.read_text())
        data["env"] = "bot"
        env_file.write_text(json.dumps(data))
        self.loome("sync", "--records-only", "--no-push")
        self.loome("sync", "--no-push")
        self.assertFalse((self.central / CENTRAL_RECORDS.format("team-x")).exists())
        self.assertNotIn("central", self.loome("doctor", "--user").stdout)

    def test_central_may_not_overlap_the_env_repo_a_clone_or_a_project(self):
        self.with_central()
        for bad in (self.env_repo, self.target, self.target / "sub", self.code):
            (bad / "x").mkdir(exist_ok=True) if bad != self.code and bad.is_dir() else None
            for args in (("restore", "--env", "local"), ("init", "--to", str(self.target), "--yes")):
                p = self.loome(*args, "--central", str(bad))
                self.assertEqual(p.returncode, 2, (bad, args, p.stdout + p.stderr))
        self.assertEqual(json.loads((self.home / ".loome/local/environment.json").read_text())["central_dir"],
                         str(self.central.resolve()))

    def test_a_failing_project_listing_is_surfaced(self):
        self.with_central()
        orig = sync._store
        fake_store = lambda u, *a, **k: (1, {"ok": False, "error": {"message": "boom"}}) if a[:1] == ("projects",) \
            else orig(u, *a, **k)  # noqa: E731
        # [WI-abba7f7f] Guard against caller LOOME_STATE_ROOT leaking into in-process sync.central_slugs and sync.unsynced.
        sentinel_state = self.tmp / "sentinel-state-root"
        with mock.patch.dict(os.environ, {**os.environ, "LOOME_STATE_ROOT": str(sentinel_state)}, clear=True):
            with mock.patch.dict(os.environ, self.env, clear=True), \
                    mock.patch.object(sync, "_store", fake_store):
                user = common.user_scope()
                self.add("decision", "x", "--project", "team-x")
                slugs, errors = sync.central_slugs(user, self.central)
                self.assertTrue(any("cannot list the store's projects (boom)" in e for e in errors), errors)
                self.assertTrue(any("cannot list the store's projects" in m for m in sync.unsynced(user)))
        self.assertFalse(sentinel_state.exists(), f"in-process central_slugs/unsynced leaked into {sentinel_state}")


class CentralWorktreeTests(SyncTestCase):
    """The central place is a linked worktree of the project repo's remote default branch."""

    def setUp(self):
        super().setUp()
        self.slug = "team-x"

    def central_worktree(self) -> Path:
        self.first_machine()
        p = self.ok(self.loome("sync", "--central-from", str(self.target), "--no-push"))
        self.assertIn("tracking origin/main", p.stdout)
        return self.home / ".loome/local/central" / self.slug

    def add(self, kind: str, title: str, *extra):
        script = self.home / ".loome/core/store/loome_data.py"
        sh(self.target, sys.executable, "-B", str(script), "add", kind, "--title", title, *extra, env=self.env)

    def test_central_from_makes_a_tracking_worktree_and_syncs_main(self):
        wt = self.central_worktree()
        env = json.loads((self.home / ".loome/local/environment.json").read_text())
        self.assertEqual(env["central_dir"], str(wt))
        self.assertEqual(self.g(wt, "rev-parse", "--abbrev-ref", "@{u}").stdout.strip(), "origin/main")
        self.assertEqual(self.g(self.target, "branch", "--show-current").stdout.strip(), "main")  # user's own
        again = self.ok(self.loome("sync", "--central-from", str(self.target), "--no-push"))
        self.assertIn("exists", again.stdout)
        main_before = self.g(self.target, "rev-parse", "HEAD").stdout
        self.add("decision", "one", "--project", self.slug)
        self.add("work_item", "two", "--type", "epic", "--status", "ready", "--project", self.slug)
        self.ok(self.loome("sync"))
        rel = ".loome/projects/team-x/records.loome.jsonl"
        self.assertIn("one", self.g(self.project_remote, "show", f"main:{rel}").stdout)
        self.assertEqual(self.g(self.target, "rev-parse", "HEAD").stdout, main_before)  # their checkout
        subject, body = (self.g(wt, "log", "-1", "--format=%s%n--%n%b").stdout.split("--\n", 1) + [""])[:2]
        self.assertRegex(subject.strip(), r"^loome sync: records \+2 new ~0 updated \(decision 1, work_item 1\)$")
        self.assertLessEqual(len(subject.strip()), 72)
        self.assertIn("decision new: one", body)
        self.assertIn("device dev-", body)
        self.assertIn("main @ 20", body)  # the writer's branch and time
        # Updating one record: counted as updated.
        rid = json.loads(sh(self.target, sys.executable, "-B", str(self.home / ".loome/core/store/loome_data.py"),
                            "q", "--kind", "decision", "--project", self.slug, env=self.env).stdout)["data"][0]["id"]
        sh(self.target, sys.executable, "-B", str(self.home / ".loome/core/store/loome_data.py"), "update", rid,
           "--title", "one again", env=self.env)
        self.ok(self.loome("sync"))
        self.assertIn("+0 new ~1 updated", self.g(wt, "log", "-1", "--format=%s").stdout)
        self.assertEqual(self.g(wt, "rev-list", "--count", "@{u}..HEAD").stdout.strip(), "0")

    def test_the_guard_refuses_record_changes_in_a_checkout_and_settle_branch_fixes_it(self):
        self.central_worktree()
        self.g(self.target, "checkout", "-q", "-b", "feature")
        rel = ".loome/projects/team-x/records.loome.jsonl"
        self.export_branch_file(self.target / rel, "made on the branch")
        (self.target / "notes.md").write_text("work\n")
        self.g(self.target, "add", "notes.md", rel)
        with self.assertRaises(AssertionError) as refused:  # sh() raises on a failing command
            self.g(self.target, "commit", "-qm", "work")
        out = str(refused.exception)
        self.assertIn("commit refused", out)
        self.assertIn("sync --settle-branch", out)
        self.assertIn(f"git rm --cached -- {rel}", out)  # absent on origin/main
        p = self.ok(self.loome("sync", "--settle-branch", "--repo", str(self.target)))
        self.assertIn("restored from origin/main", p.stdout)  # the sync pushed it there first
        titles = {r["title"] for r in json.loads(sh(self.target, sys.executable, "-B", str(
            self.home / ".loome/core/store/loome_data.py"), "q", "--project", "team-x", "--brief",
            env=self.env).stdout)["data"]}
        self.assertIn("made on the branch", titles)
        self.assertIn("made on the branch", self.g(self.project_remote, "show", f"main:{rel}").stdout)
        self.g(self.target, "add", "notes.md")
        ok = self.g(self.target, "commit", "-qm", "work")
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        # Only main's own version of the file rides along; another change to it would be refused again.
        self.assertEqual(self.g(self.target, "show", ":" + rel).stdout,
                         self.g(self.project_remote, "show", f"main:{rel}").stdout)

    def export_branch_file(self, out: Path, title: str):
        db = self.tmp / "branch.db"
        script = self.home / ".loome/core/store/loome_data.py"
        sh(self.tmp, sys.executable, "-B", str(script), "--db", str(db), "init", env=self.env)
        sh(self.tmp, sys.executable, "-B", str(script), "--db", str(db), "add", "decision", "--title", title,
           "--project", "team-x", env=self.env)
        out.parent.mkdir(parents=True, exist_ok=True)
        sh(self.tmp, sys.executable, "-B", str(script), "--db", str(db), "export", "--project", "team-x",
           "--stable", "--out", str(out), env=self.env)

    def test_a_managed_worktree_passes_the_overlap_check_but_a_checkout_does_not(self):
        wt = self.central_worktree()
        self.ok(self.loome("restore", "--env", "local", "--central", str(wt)))
        for bad in (self.target, self.env_repo):
            p = self.loome("restore", "--env", "local", "--central", str(bad))
            self.assertEqual(p.returncode, 2, p.stdout + p.stderr)

    # --- review follow-ups ------------------------------------------------------------------

    REL = ".loome/projects/team-x/records.loome.jsonl"

    def hook_guard(self, repo: Path):
        """What the pre-commit hook asks loome, for the repo's current index."""
        return self.loome("sync", "--hook", "pre-commit", "--repo", str(repo))

    def feature_without_records(self):
        """A feature branch cut before the central file existed; origin/main then holds version 1."""
        wt = self.central_worktree()
        self.add("decision", "first", "--project", self.slug)
        self.ok(self.loome("sync"))
        added = self.g(self.target, "log", "--diff-filter=A", "--format=%H", "origin/main", "--", self.REL)
        base = self.g(self.target, "rev-parse", added.stdout.split()[-1] + "^").stdout.strip()
        self.assertNotIn(self.REL, self.g(self.target, "ls-tree", "-r", "--name-only", base).stdout)
        self.g(self.target, "checkout", "-q", "-b", "feature", base)
        (self.target / "notes.md").write_text("work\n")
        self.g(self.target, "add", "notes.md")
        self.g(self.target, "commit", "-qm", "feature work")
        return wt

    def test_merges_of_main_pass_the_guard_even_when_main_moved_on(self):
        wt = self.feature_without_records()
        # A stale local main (version 1) merged in, after origin/main already moved to version 2.
        self.g(self.target, "branch", "-f", "stale-main", "origin/main")
        self.add("decision", "second", "--project", self.slug)
        self.ok(self.loome("sync"))
        self.assertNotEqual(self.g(wt, "rev-parse", "HEAD").stdout, self.g(self.target, "rev-parse", "stale-main").stdout)
        self.g(self.target, "merge", "-q", "--no-commit", "--no-ff", "stale-main")
        self.assertEqual(self.hook_guard(self.target).returncode, 0)
        self.g(self.target, "merge", "--abort")
        # origin/main merged as it was fetched, then it moves again before the commit.
        self.g(self.target, "merge", "-q", "--no-commit", "--no-ff", "origin/main")
        self.add("decision", "third", "--project", self.slug)
        self.ok(self.loome("sync"))
        self.assertEqual(self.hook_guard(self.target).returncode, 0)
        self.g(self.target, "merge", "--abort")
        # A squash merge stages main's version without a MERGE_HEAD.
        self.g(self.target, "merge", "-q", "--squash", "origin/main")
        self.assertIn(self.REL, self.g(self.target, "diff", "--cached", "--name-only").stdout)
        self.assertEqual(self.hook_guard(self.target).returncode, 0)

    def test_a_hand_edited_record_file_is_still_refused_and_a_legacy_deletion_is_not(self):
        self.central_worktree()
        self.g(self.target, "checkout", "-q", "-b", "feature")
        self.export_branch_file(self.target / self.REL, "hand made")
        self.g(self.target, "add", self.REL)
        refused = self.hook_guard(self.target)
        self.assertEqual(refused.returncode, 4, refused.stdout + refused.stderr)
        self.g(self.target, "reset", "-q", "--", self.REL)
        (self.target / self.REL).unlink()
        legacy = ".loome/records.loome.jsonl"
        self.g(self.target, "rm", "-q", "--", legacy)
        self.assertEqual(self.hook_guard(self.target).returncode, 0)  # deleting the legacy file is fine
        other = self.target / ".loome/projects/team-x/config.json"  # not a records file: not guarded
        other.write_text("{}\n")
        self.g(self.target, "add", "-f", str(other))
        self.assertEqual(self.hook_guard(self.target).returncode, 0)

    def test_a_commit_inside_the_central_worktree_is_left_alone(self):
        wt = self.central_worktree()
        (wt / "scratch.txt").write_text("x\n")
        self.g(wt, "add", "scratch.txt")
        self.g(wt, "commit", "-qm", "by hand")  # the shared hook runs here and must not interfere
        self.assertEqual(self.g(wt, "status", "--porcelain").stdout, "")

    def test_setup_reuses_a_tracking_branch_and_refuses_other_cases(self):
        self.first_machine()
        norepo = self.tmp / "plain"
        norepo.mkdir()
        self.g(norepo, "init", "-q")
        p = self.loome("sync", "--central-from", str(norepo), "--no-push")
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)  # no remote default branch
        self.g(self.target, "branch", "loome-central", "origin/main", "--no-track")
        p = self.loome("sync", "--central-from", str(self.target), "--no-push")
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("does not track origin/main", p.stdout + p.stderr)
        self.g(self.target, "branch", "--set-upstream-to", "origin/main", "loome-central")
        p = self.ok(self.loome("sync", "--central-from", str(self.target), "--no-push"))
        self.assertIn("branch loome-central tracking origin/main", p.stdout)
        # The project repo got loome's hooks, so the guard applies.
        hooks = Path(self.g(self.target, "rev-parse", "--path-format=absolute", "--git-common-dir")
                     .stdout.strip()) / "hooks"
        self.assertIn("-eq 4", (hooks / "pre-commit").read_text())

    def test_a_rebase_conflict_in_the_central_worktree_is_surfaced_not_left_open(self):
        wt = self.central_worktree()
        script = self.home / ".loome/core/store/loome_data.py"
        self.add("decision", "base", "--project", self.slug)
        self.ok(self.loome("sync"))
        other = self.tmp / "other-clone"
        self.g(self.tmp, "clone", "-q", str(self.project_remote), str(other))
        rid = json.loads(sh(self.target, sys.executable, "-B", str(script), "q", "--project", self.slug,
                            env=self.env).stdout)["data"][0]["id"]
        db = self.tmp / "o.db"
        sh(self.tmp, sys.executable, "-B", str(script), "--db", str(db), "init", env=self.env)
        sh(self.tmp, sys.executable, "-B", str(script), "--db", str(db), "merge", str(other / self.REL), env=self.env)
        sh(self.tmp, sys.executable, "-B", str(script), "--db", str(db), "update", rid, "--title", "B edit",
           env=self.env)
        sh(self.tmp, sys.executable, "-B", str(script), "--db", str(db), "export", "--project", self.slug,
           "--stable", "--out", str(other / self.REL), env=self.env)
        self.g(other, "commit", "-qam", "B edit")
        self.g(other, "push", "-q")
        sh(self.target, sys.executable, "-B", str(script), "update", rid, "--title", "A edit", env=self.env)
        self.ok(self.loome("sync", "--no-push"))
        before = self.g(self.project_remote, "rev-parse", "main").stdout
        res = self.loome("sync", env=dict(self.env, GIT_EDITOR="false"))
        self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
        self.assertFalse(sync._busy(wt))
        self.assertEqual(self.g(self.project_remote, "rev-parse", "main").stdout, before)

    def test_settle_branch_restores_nothing_when_nothing_was_pushed(self):
        self.central_worktree()
        self.g(self.target, "checkout", "-q", "-b", "feature")
        self.export_branch_file(self.target / self.REL, "kept for later")
        p = self.loome("sync", "--settle-branch", "--no-push", "--repo", str(self.target))
        self.assertNotEqual(p.returncode, 0, p.stdout)
        self.assertIn("files not restored", p.stdout)
        self.assertIn("kept for later", (self.target / self.REL).read_text())  # the branch's file stands


class SandboxDeferralTests(SyncTestCase):
    """A git hook that cannot write a sync target (a host sandbox around the commit) defers the
    records sync: no PROBLEM, a marker under the state root, one catch-up line; a plain sync
    catches up and clears the marker. Read-only modes stand in for the sandbox's EPERM."""

    WITH_CORE_HOOKS = True
    slug = "team-x"
    REL = CentralWorktreeTests.REL
    central_worktree = CentralWorktreeTests.central_worktree
    add = CentralWorktreeTests.add
    MARKER = ".loome/local/records-sync-deferred.json"
    CATCH_UP = "python3 ~/.loome/install/loome.py sync"

    def read_only(self, path: Path, mode: int) -> None:
        old = path.stat().st_mode & 0o777
        path.chmod(mode)
        self.addCleanup(path.chmod, old)

    def commit_work(self, name: str = "notes.md", check: bool = True):
        (self.target / name).write_text("work\n")
        self.g(self.target, "add", name)
        return sh(self.target, "git", "commit", "-m", "work", env=self.env, check=check)

    def session_notice(self) -> str:
        hook = self.home / ".loome/core/hooks/session_rules.py"
        p = subprocess.run([sys.executable, str(hook)], cwd=self.target, env=self.env, text=True,
                           capture_output=True,
                           input=json.dumps({"hook_event_name": "SessionStart", "cwd": str(self.target)}))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        if not p.stdout.strip():
            return ""
        return json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"]

    def test_sd_1_central_git_dir_read_only_defers_then_sync_catches_up(self):
        wt = self.central_worktree()
        self.add("decision", "made in the sandbox", "--project", self.slug)
        gitdir = Path(self.g(wt, "rev-parse", "--path-format=absolute", "--git-dir").stdout.strip())
        config = Path(self.g(wt, "rev-parse", "--path-format=absolute", "--git-common-dir")
                      .stdout.strip()) / "config"
        self.read_only(gitdir, 0o555)
        self.read_only(config, 0o444)
        c = self.commit_work()
        out = c.stdout + c.stderr
        self.assertIn("loome sync: deferred (pre-commit", out)
        self.assertIn(self.CATCH_UP, out)
        self.assertNotIn("PROBLEM", out)
        self.assertEqual(self.g(self.target, "show", "--name-only", "--format=", "HEAD").stdout.split(),
                         ["notes.md"])  # the user's commit went through
        marker = json.loads((self.home / self.MARKER).read_text())
        self.assertEqual(marker["hook"], "pre-commit")
        self.assertEqual(marker["blocked"], [str(gitdir)])
        self.assertIn(self.CATCH_UP, self.ok(self.loome("status")).stdout)
        notice = self.session_notice()
        self.assertIn(self.CATCH_UP, notice)
        self.assertIn(str(gitdir), notice)
        self.assertNotIn("['", notice)
        # Outside the sandbox: the catch-up sync exports, commits and clears the marker.
        gitdir.chmod(0o755)
        config.chmod(0o644)
        self.ok(self.loome("sync", "--no-push"))
        self.assertFalse((self.home / self.MARKER).exists())
        self.assertIn("made in the sandbox", (wt / self.REL).read_text())
        self.assertEqual(self.g(wt, "status", "--porcelain").stdout, "")
        self.assertNotIn("deferred", self.ok(self.loome("status")).stdout)
        self.assertNotIn("Records sync deferred", self.session_notice())

    def test_sd_2_common_config_read_only_defers(self):
        wt = self.central_worktree()
        config = Path(self.g(wt, "rev-parse", "--path-format=absolute", "--git-common-dir")
                      .stdout.strip()) / "config"
        self.read_only(config, 0o444)
        p = self.ok(self.loome("sync", "--hook", "pre-push", "--repo", str(self.target)))
        self.assertIn("loome sync: deferred (pre-push", p.stdout)
        self.assertNotIn("PROBLEM", p.stdout)
        self.assertEqual(json.loads((self.home / self.MARKER).read_text())["blocked"], [str(config)])

    def test_sd_3_env_repo_read_only_defers_and_a_failing_sync_keeps_the_marker(self):
        self.central_worktree()
        self.add("work_item", "a private request")  # the user part: the env repo must be written
        self.read_only(self.env_repo, 0o555)
        c = self.commit_work()
        self.assertIn("loome sync: deferred (pre-commit", c.stdout + c.stderr)
        self.assertNotIn("PROBLEM", c.stdout + c.stderr)
        self.assertEqual(json.loads((self.home / self.MARKER).read_text())["blocked"],
                         [str(self.env_repo.resolve())])
        p = self.loome("sync", "--no-push")  # still cannot write there: the marker stays
        self.assertIn("not exported", p.stdout)
        self.assertTrue((self.home / self.MARKER).is_file())

    def test_sd_4_unwritable_state_root_defers_and_keeps_branch_guard(self):
        self.central_worktree()
        state_root = self.home / ".loome/local"
        guarded = self.target / self.REL
        guarded.parent.mkdir(parents=True, exist_ok=True)
        guarded.write_text("{\"id\":\"hand-edited\"}\n")
        self.g(self.target, "add", self.REL)
        self.read_only(state_root / "sync.lock", 0o444)
        self.read_only(state_root, 0o555)
        refused = self.commit_work("blocked.md", check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("commit refused", refused.stdout + refused.stderr)
        self.g(self.target, "reset", "-q", "--", self.REL, "blocked.md")
        guarded.unlink()
        (self.target / "blocked.md").unlink()

        c = self.commit_work()
        out = c.stdout + c.stderr
        self.assertEqual(c.returncode, 0, out)
        self.assertIn("loome sync: deferred (pre-commit", out)
        self.assertIn(str(state_root.resolve()), out)
        self.assertNotIn("Traceback", out)
        self.assertNotIn("PROBLEM", out)

        # Even with empty synced repos (bot env), unwritable sync.lock defers instead of running unlocked.
        state_root.chmod(0o755)
        (state_root / "sync.lock").chmod(0o644)
        self.ok(self.loome("restore", "--env", "bot"))
        self.read_only(state_root / "sync.lock", 0o444)
        self.read_only(state_root, 0o555)
        p = self.ok(self.loome("sync", "--hook", "pre-commit", "--repo", str(self.target)))
        self.assertIn("loome sync: deferred (pre-commit", p.stdout)

    def test_sd_5_erofs_and_bot_and_problem_marker_retention_and_notice_fail_open(self):
        wt = self.central_worktree()
        with mock.patch("loome_install.sync.tempfile.mkstemp",
                        side_effect=OSError(errno.EROFS, "Read-only file system")):
            self.assertEqual(sync._unwritable(wt), str(wt))
        config = Path(self.g(wt, "rev-parse", "--path-format=absolute", "--git-common-dir")
                      .stdout.strip()) / "config"
        real_open = os.open

        def erofs_on_config(path, flags, *args, **kwargs):
            if str(path) == str(config):
                raise OSError(errno.EROFS, "Read-only file system")
            return real_open(path, flags, *args, **kwargs)

        with mock.patch("loome_install.sync.os.open", side_effect=erofs_on_config):
            self.assertEqual(sync._unwritable(wt), str(config))

        # Bot run ignores read-only central in hooks (central is outside bot's synced targets).
        self.ok(self.loome("restore", "--env", "bot"))
        gitdir = Path(self.g(wt, "rev-parse", "--path-format=absolute", "--git-dir").stdout.strip())
        self.read_only(gitdir, 0o555)
        p = self.ok(self.loome("sync", "--hook", "pre-commit", "--repo", str(self.target)))
        self.assertNotIn("deferred", p.stdout)
        self.assertFalse((self.home / self.MARKER).exists())
        gitdir.chmod(0o755)

        # Writable targets with EXIT_PROBLEM keeps the deferred marker.
        self.ok(self.loome("restore", "--env", "local"))
        self.read_only(self.env_repo, 0o555)
        self.commit_work("m1.md")
        self.assertTrue((self.home / self.MARKER).is_file())
        self.env_repo.chmod(0o755)
        env_git = Path(self.g(self.env_repo, "rev-parse", "--path-format=absolute", "--git-dir").stdout.strip())
        merge_head = env_git / "MERGE_HEAD"
        merge_head.write_text(self.g(self.env_repo, "rev-parse", "HEAD").stdout)
        self.addCleanup(lambda: merge_head.unlink() if merge_head.exists() else None)
        p = self.loome("sync", "--no-push")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("PROBLEM", p.stdout)
        self.assertTrue((self.home / self.MARKER).is_file())

        # SessionStart hook notice fails open on malformed marker JSON and broken loome.json.
        (self.home / self.MARKER).write_text("[]")
        self.assertNotIn("Records sync deferred", self.session_notice())
        (self.home / ".loome/config").mkdir(parents=True, exist_ok=True)
        (self.home / ".loome/config/loome.json").write_text("{bad")
        sys.path.insert(0, str(REPO / "core/hooks"))
        sentinel_state = self.tmp / "sentinel-state-deferred-notice"
        sentinel_state.mkdir(parents=True, exist_ok=True)
        (sentinel_state / "records-sync-deferred.json").write_text(
            json.dumps({"reasons": ["leaked"], "repos": ["env"]})
        )
        try:
            import session_rules  # noqa: PLC0415
            # [WI-abba7f7f] Hostile LOOME_STATE_ROOT with a valid marker must not bypass broken loome.json.
            with mock.patch.dict(os.environ, {**os.environ, "LOOME_STATE_ROOT": str(sentinel_state)}, clear=True):
                with mock.patch.dict(os.environ, self.env, clear=True):
                    self.assertIsNone(session_rules.deferred_sync_notice(self.home / ".loome/core"))
        finally:
            sys.path.remove(str(REPO / "core/hooks"))


class SandboxExcludedCommandsTests(SyncTestCase):
    """loome never takes a command out of Claude's sandbox: that is the user's choice. The items an
    older loome added are removed and not taken for the user's; the user's own stay."""

    LOOME = sorted(f"python3 ~/.loome/install/loome.py sync{tail}" for tail in ("", " *"))
    PATH = ["sandbox", "excludedCommands"]

    def excluded(self, settings_path: Path | None = None) -> list:
        path = settings_path or self.settings_file
        return sorted(json.loads(path.read_text())["sandbox"].get("excludedCommands", []))

    def captured(self, env_repo: Path | None = None) -> list:
        prof = json.loads(((env_repo or self.env_repo) / "environments/local.json").read_text())
        return sorted(prof["hosts"]["claude-code"]["settings"]["sandbox"].get("excludedCommands", []))

    def start(self, *items: str) -> None:
        settings = json.loads(self.settings_file.read_text())
        settings["sandbox"] = {"enabled": True, "autoAllowBashIfSandboxed": True,
                               **({"excludedCommands": list(items)} if items else {})}
        self.settings_file.write_text(json.dumps(settings))
        self.first_machine()

    def older_loome_wrote_its_items(self) -> None:
        cur = json.loads(self.settings_file.read_text())
        cur["sandbox"].setdefault("excludedCommands", []).extend(self.LOOME)
        self.settings_file.write_text(json.dumps(cur))
        record = self.home / ".loome/permission-rules.json"
        doc = json.loads(record.read_text())
        doc["rules"] += [[".claude/settings.json", self.PATH, c] for c in self.LOOME]
        record.write_text(json.dumps(doc))

    def test_se_1_nothing_is_added_and_the_users_items_stay(self):
        self.start("mine *")
        self.assertEqual(self.excluded(), ["mine *"])
        self.ok(self.loome("sync", "--no-push"))
        self.assertEqual(self.captured(), ["mine *"])
        before = self.settings_file.read_text()
        self.ok(self.loome("restore", "--env", "local"))
        self.assertEqual(self.settings_file.read_text(), before)
        doc = self.ok(self.loome("doctor", "--user"))
        self.assertNotIn("excludedCommands", doc.stdout)
        self.assertNotIn("differ", doc.stdout)
        self.ok(self.loome("uninstall", "--user"))
        self.assertEqual(self.excluded(), ["mine *"])

    def test_se_2_a_second_machine_gets_only_the_users_items(self):
        self.start("mine *")
        home_b, env_b = self.home_env("home-b-excl")
        p = self.loome("init", "--to", str(home_b / "code/project-repo"), "--clone", str(self.project_remote),
                       "--person", f"file://{self.env_remote}", env=env_b)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertEqual(self.excluded(home_b / ".claude/settings.json"), ["mine *"])
        self.ok(self.loome("sync", "--no-push", env=env_b))
        self.assertEqual(self.captured(home_b / "code/env"), ["mine *"])
        self.assertNotIn("differ", self.ok(self.loome("doctor", "--user", env=env_b)).stdout)
        self.ok(self.loome("restore", "--env", "bot", env=env_b))
        self.assertNotIn("mine *", (home_b / ".claude/settings.json").read_text())

    def test_se_3_what_an_older_loome_added_is_not_captured_and_goes_on_install(self):
        self.start("mine *")
        self.older_loome_wrote_its_items()
        self.ok(self.loome("sync", "--no-push"))
        self.assertEqual(self.captured(), ["mine *"])
        self.ok(self.loome("install", "--user"))
        self.assertEqual(self.excluded(), ["mine *"])
        self.ok(self.loome("doctor", "--user"))

    def test_se_3b_uninstall_takes_the_old_items_and_leaves_the_users_sync_command(self):
        self.start("mine *", self.LOOME[0])
        cur = json.loads(self.settings_file.read_text())
        cur["sandbox"]["excludedCommands"].append(self.LOOME[1])
        self.settings_file.write_text(json.dumps(cur))
        record = self.home / ".loome/permission-rules.json"
        doc = json.loads(record.read_text())
        doc["rules"] = [r for r in doc["rules"] if r[1] != self.PATH] + [
            [".claude/settings.json", self.PATH, self.LOOME[1]]]
        record.write_text(json.dumps(doc))
        self.ok(self.loome("uninstall", "--user"))
        self.assertEqual(self.excluded(), sorted(["mine *", self.LOOME[0]]))

    def test_se_3c_the_same_text_elsewhere_in_the_users_settings_is_not_their_choice_here(self):
        self.start("mine *")
        self.older_loome_wrote_its_items()
        record = self.home / ".loome/local/environment.json"
        env = json.loads(record.read_text())
        env.setdefault("hosts", {}).setdefault("claude-code", {})["hooks"] = [
            {"event": "Stop", "group": {"hooks": [{"type": "command", "command": self.LOOME[0]}]}}]
        record.write_text(json.dumps(env))
        self.ok(self.loome("sync", "--no-push"))
        self.assertEqual(self.captured(), ["mine *"])

    def test_se_4_the_users_own_choice_of_the_sync_command_is_kept_everywhere(self):
        self.start("mine *", self.LOOME[0])
        for _ in range(2):
            self.ok(self.loome("sync", "--no-push"))
            self.assertEqual(self.captured(), sorted(["mine *", self.LOOME[0]]))
            self.ok(self.loome("restore", "--env", "local"))
            self.assertEqual(self.excluded(), sorted(["mine *", self.LOOME[0]]))
        home_b, env_b = self.home_env("home-b-own")
        self.g(self.env_repo, "push", "-q")
        p = self.loome("init", "--to", str(home_b / "code/project-repo"), "--clone", str(self.project_remote),
                       "--person", f"file://{self.env_remote}", env=env_b)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        # On this machine restore wrote, and so owns, the item: capture still sees it as the user's.
        self.ok(self.loome("sync", "--no-push", env=env_b))
        self.assertEqual(self.captured(home_b / "code/env"), sorted(["mine *", self.LOOME[0]]))
        self.assertEqual(self.excluded(home_b / ".claude/settings.json"), sorted(["mine *", self.LOOME[0]]))

    def test_se_5_capture_drops_a_list_with_only_old_loome_items_and_keeps_non_strings(self):
        self.start()
        self.older_loome_wrote_its_items()
        out_dir = self.tmp / "migrated"
        for extra, want in ((None, {"autoAllowBashIfSandboxed": True}),
                            ({"cmd": "user-obj"}, {"autoAllowBashIfSandboxed": True,
                                                   "excludedCommands": [{"cmd": "user-obj"}]})):
            if extra:
                cur = json.loads(self.settings_file.read_text())
                cur["sandbox"]["excludedCommands"].append(extra)
                self.settings_file.write_text(json.dumps(cur))
            target = out_dir / str(bool(extra))
            target.mkdir(parents=True)
            p = self.loome("migrate", "user", "--to", str(target))
            self.assertIn(p.returncode, (0, 3), p.stdout + p.stderr)
            migrated = json.loads((target / "environments/local.json").read_text())
            self.assertEqual(migrated["hosts"]["claude-code"]["settings"]["sandbox"], want)

    def test_se_6_a_legacy_whole_list_record_is_upgraded(self):
        self.start("mine *")
        posture_path = self.home / ".loome/posture-values.json"
        doc = json.loads(posture_path.read_text()) if posture_path.is_file() else {"rules": []}
        doc["rules"].append([".claude/settings.json", self.PATH, ["mine *"]])
        posture_path.write_text(json.dumps(doc))
        self.ok(self.loome("restore", "--env", "local"))
        left = json.loads(posture_path.read_text())["rules"] if posture_path.is_file() else []
        self.assertFalse(any(r[1] == self.PATH for r in left))
        self.ok(self.loome("sync", "--no-push"))
        self.assertEqual(self.captured(), ["mine *"])


class GitPathTests(unittest.TestCase):
    def test_git_prepends_python_dir_to_minimal_path(self):
        fake_py = "/opt/test-py/bin/python3"
        py_dir = str(Path(fake_py).parent)
        defpath_parts = [p for p in os.defpath.split(os.pathsep) if p and p != py_dir]
        expected_defpath = os.pathsep.join([py_dir, *defpath_parts])
        minimal = os.pathsep.join(["/usr/bin", "/bin"])
        with mock.patch.object(sync.sys, "executable", fake_py), mock.patch.object(sync.subprocess, "run") as run:
            with mock.patch.dict(os.environ, {"PATH": minimal}, clear=True):
                sync.git(Path("/tmp"), "status")
                self.assertEqual(run.call_args.kwargs["env"]["PATH"], os.pathsep.join([py_dir, "/usr/bin", "/bin"]))
            already = os.pathsep.join([py_dir, "/usr/bin", "/bin"])
            with mock.patch.dict(os.environ, {"PATH": already}, clear=True):
                sync.git(Path("/tmp"), "status")
                self.assertEqual(run.call_args.kwargs["env"]["PATH"], already)
            # Missing, empty, or separator-only PATH falls back to os.defpath after py_dir.
            for env_in in ({}, {"PATH": ""}, {"PATH": os.pathsep}):
                with mock.patch.dict(os.environ, env_in, clear=True):
                    sync.git(Path("/tmp"), "status")
                    self.assertEqual(run.call_args.kwargs["env"]["PATH"], expected_defpath)
            # py_dir at a non-zero index is promoted to index 0 without duplication.
            with mock.patch.dict(os.environ, {"PATH": os.pathsep.join(["/usr/bin", py_dir, "/bin"])}, clear=True):
                sync.git(Path("/tmp"), "status")
                self.assertEqual(run.call_args.kwargs["env"]["PATH"], os.pathsep.join([py_dir, "/usr/bin", "/bin"]))

        # Even when sys.executable is in os.defpath[0], missing/empty PATH must still set env["PATH"].
        defpath_first = next(p for p in os.defpath.split(os.pathsep) if p)
        norm_defpath = os.pathsep.join(p for p in os.defpath.split(os.pathsep) if p)
        with mock.patch.object(sync.sys, "executable", str(Path(defpath_first) / "python3")), \
             mock.patch.object(sync.subprocess, "run") as run:
            for env_in in ({}, {"PATH": ""}):
                with mock.patch.dict(os.environ, env_in, clear=True):
                    sync.git(Path("/tmp"), "status")
                    self.assertEqual(run.call_args.kwargs["env"]["PATH"], norm_defpath)


if __name__ == "__main__":
    unittest.main()
