"""loome init: set up or recover a loome environment in one command.

Synthetic workspace, fake HOMEs and temp repos only; secret values are made up.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_install import LoomeTestCase, sh  # noqa: E402

IDENTITY = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
FAKE_TOKEN = "fake-" + "svc-token-0123456789"


class InitTestCase(LoomeTestCase):
    def put(self, rel: str, text: str = "x\n") -> Path:
        p = self.ws / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p

    def link(self, rel: str, target: str) -> None:
        p = self.ws / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, p)

    def setUp(self):
        super().setUp()
        self.env = dict(self.env, **IDENTITY)
        # A business repo the registry names, reachable by a local URL.
        biz = self.git_init(self.tmp / "remote" / "svc_a")
        (biz / "AGENTS.md").write_text("# svc_a rules\n")
        sh(biz, "git", "add", "-A", env=self.env)
        sh(biz, "git", "commit", "-qm", "init", env=self.env)
        self.ws = self.git_init(self.tmp / "ws")
        self.put("AGENTS.md", "# Team rules\n\n- Draft tabs are `[draft-<username>]`.\n"
                              "- See [review](modules/review/README.md).\n")
        self.put(".gitignore", "/local\n.mcp.json\n")
        self.put(".claude/settings.json", json.dumps({"permissions": {"allow": ["Bash(make test *)"]}}))
        self.put(".mcp.json", json.dumps({"mcpServers": {"svc": {
            "command": "npx", "args": ["-y", "svc-mcp"], "env": {"SVC_TOKEN": FAKE_TOKEN}}}}))
        self.put(".githooks/pre-commit", "#!/bin/sh\n")
        sh(self.ws, "git", "config", "core.hooksPath", ".githooks", env=self.env)
        # A module loome replaces whole, a mixed one, a team one, and a sibling with no skills.
        self.put("modules/review/README.md")
        self.put("modules/review/skills/reviewing-changes/SKILL.md", "---\nname: reviewing-changes\n---\n")
        self.put("modules/mixed/README.md")
        self.put("modules/mixed/skills/tracking-deferred-work/SKILL.md", "---\nname: tracking-deferred-work\n---\n")
        self.put("modules/mixed/skills/team-chat/SKILL.md", "---\nname: team-chat\n---\n")
        self.put("modules/team/skills/team-figma/SKILL.md", "---\nname: team-figma\n---\n")
        self.put("modules/notes/README.md")
        for name, mod in (("reviewing-changes", "review"), ("tracking-deferred-work", "mixed"),
                          ("team-chat", "mixed"), ("team-figma", "team")):
            self.link(f".agents/skills/{name}", f"../../modules/{mod}/skills/{name}")
        self.link(".claude/skills", "../.agents/skills")
        self.link("loop/a", "b")
        self.link("loop/b", "a")
        self.put("project/repositories.md",
                 "| 仓库 | 路径 |\n|---|---|\n| workspace | `.` |\n"
                 f"| [svc_a]({biz}) | `../svc_a` |\n")
        self.put("project/delivery/project.json", json.dumps(
            {"schema_version": 1, "project_id": "team-x",
             "entrypoints": {"requirements": {"skill": "requirements-management", "provider": "tapd"}},
             "policies": {"worktree": "same-requirement-id"}}))
        self.put("project/delivery/intake-rules.json", "{}\n")
        self.put("project/delivery/tapd.md", "# tapd\n")
        self.put("project/iterations/9.9.9-demo/index.md", "# 9.9.9 demo\n")
        self.put("project/iterations/9.9.9-demo/decisions/decided-D001-D200.md",
                 "# 已决定\n\n| 编号 | 日期 | 问题 | 决定（原话） | 状态 |\n|---|---|---|---|---|\n"
                 "| D-01 | 2026-01-01 | 问题 | “答” | 已决定 |\n")
        self.put("local/intake/items/IN-20260101-001.json", json.dumps(
            {"id": "IN-20260101-001", "title": "a request", "state": "new", "history": []}))
        sh(self.ws, "git", "add", "-A", env=self.env)
        sh(self.ws, "git", "commit", "-q", "-m", "ws", env=self.env)
        self.put("stray-notes.txt", "untracked\n")
        self.code = self.home / "code"  # ~/code: the env repo's default is ~/code/loome-env
        self.target = self.code / "project-repo"

    def init(self, *extra, env=None, frm=True):
        args = ["init", "--to", str(self.target)] + (["--from", str(self.ws)] if frm else [])
        return self.loome(*args, *extra, env=env)

    def tracked(self, repo: Path | None = None) -> list[str]:
        return sh(repo or self.target, "git", "ls-files", env=self.env).stdout.split()

    def data(self, *args, env=None) -> dict:
        env = env or self.env
        script = Path(env["HOME"]) / ".loome/core/store/loome_data.py"
        p = sh(self.target, sys.executable, "-B", str(script), *args, env=env)
        return json.loads(p.stdout)


class InitTests(InitTestCase):
    def test_init_from_workspace(self):
        p = self.init()
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)  # NEEDS YOU: secrets, review, repo
        files = self.tracked()
        # Harness entry points, git hooks, what loome replaces and untracked files stay behind.
        for gone in ("AGENTS.md", ".claude/settings.json", ".githooks/pre-commit", ".mcp.json",
                     "modules/review/README.md", "modules/review/skills/reviewing-changes/SKILL.md",
                     "modules/mixed/skills/tracking-deferred-work/SKILL.md",
                     ".agents/skills/reviewing-changes", ".agents/skills/tracking-deferred-work",
                     "loop/a", "stray-notes.txt", "local/intake/items/IN-20260101-001.json"):
            self.assertNotIn(gone, files)
        # The rest comes over, with links to copied skills, and the project layer is committed.
        for kept in ("modules/mixed/README.md", "modules/team/skills/team-figma/SKILL.md",
                     ".agents/skills/team-figma", ".agents/skills/team-chat", ".claude/skills",
                     "project/repositories.md", "project/delivery/tapd.md",
                     ".loome/config/rules.md", ".loome/config/permissions.json",
                     ".loome/config/connectors.json", ".loome/config/project.json"):
            self.assertIn(kept, files)
        self.assertTrue((self.target / ".claude/skills/team-figma/SKILL.md").is_file())
        self.assertIn("draft-<username>", (self.target / ".loome/config/rules.md").read_text())
        cfg = json.loads((self.target / ".loome/config/project.json").read_text())
        self.assertEqual(cfg["delivery"]["project"], "team-x")
        self.assertEqual(cfg["delivery"]["policies"], {"worktree": "same-requirement-id"})
        self.assertEqual(cfg["paths"], {"project_rules": ".loome/config/rules.md",
                                        "intake_rules": "project/delivery/intake-rules.json",
                                        "requirements_provider_rules": "project/delivery/tapd.md",
                                        "repositories": "project/repositories.md"})
        self.assertEqual(sh(self.target, "git", "status", "--porcelain", env=self.env).stdout, "")
        # Records come from the workspace, its ignored local/ included, under the user's numbers.
        shared_wi = self.data("q", "--kind", "work_item", "--visibility", "shared", "--brief")["data"]
        self.assertEqual([r["number"] for r in shared_wi], ["9.9.9"])
        private_wi = self.data("q", "--kind", "work_item", "--visibility", "private", "--brief")["data"]
        self.assertEqual([r["number"] for r in private_wi], ["IN-20260101-001"])
        # Review hints, the business repo's clone command, and the summary.
        self.assertIn("REVIEW  modules/mixed", p.stdout)
        self.assertIn("--drop modules/mixed --keep modules/mixed/skills/team-chat;", p.stdout)
        self.assertIn("REVIEW  modules/notes", p.stdout)
        self.assertIn("left out modules/review  (every skill in it is a loome skill)", p.stdout)
        self.assertIn(f"missing svc_a: git clone {self.tmp / 'remote' / 'svc_a'}", p.stdout)
        self.assertIn("NEEDS YOU", p.stdout)
        # Secrets by name only, commented out, in a 0600 file; the value is nowhere.
        sec = self.home / ".loome/secrets.env"
        self.assertIn("# SVC_TOKEN=", sec.read_text())
        self.assertEqual(stat.S_IMODE(sec.stat().st_mode), 0o600)
        for base in (self.home, self.code):
            for f in base.rglob("*"):
                if f.is_file() and not f.is_symlink():
                    self.assertNotIn(FAKE_TOKEN.encode(), f.read_bytes(), f)
        self.ok(self.loome("doctor", "--user"))

    def test_first_machine_creates_a_local_env_repo(self):
        p = self.init()
        env_repo = self.code / "loome-env"
        self.assertTrue((env_repo / ".git").is_dir(), p.stdout)
        self.assertIn("README.md", self.tracked(env_repo))
        self.assertEqual(sh(env_repo, "git", "remote", env=self.env).stdout, "")
        self.assertIn(f"git -C {env_repo} remote add origin", p.stdout)
        # The last restore records it, so a rerun without --person uses it.
        envj = json.loads((self.home / ".loome/local/environment.json").read_text())
        self.assertEqual(envj.get("person_dir"), str(env_repo))

    def test_rerun_changes_nothing(self):
        self.init()
        head = sh(self.target, "git", "rev-parse", "HEAD", env=self.env).stdout
        before = self.snapshot(self.target)
        p = self.init()
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn(" 0 written", p.stdout)
        self.assertIn("0 created, 0 updated", p.stdout)
        self.assertNotIn("KEPT", p.stdout)
        self.assertIn("recorded by the last restore", p.stdout)
        self.assertEqual(sh(self.target, "git", "rev-parse", "HEAD", env=self.env).stdout, head)
        self.assertEqual(self.snapshot(self.target), before)
        self.assertEqual((self.home / ".loome/secrets.env").read_text().count("SVC_TOKEN"), 1)

    def test_rerun_imports_nothing_when_two_decisions_share_a_number(self):
        self.put("project/iterations/9.9.9-demo/decisions/decided-D001-D200.md",
                 "# 已决定\n\n| 编号 | 日期 | 问题 | 决定（原话） | 状态 |\n|---|---|---|---|---|\n"
                 "| D-01 | 2026-01-01 | 问题 | “答” | 已决定 |\n"
                 "| D-01 | 2026-01-02 | 撞号的问题 | “另答” | 已决定 |\n")
        def heads():
            return {r["alias"]: r["head"] for r in self.data("q", "--kind", "decision")["data"]
                    if r.get("number") == "D-01"}
        self.init()
        before = heads()
        self.assertEqual(len(before), 2)
        for _ in range(2):
            p = self.init()
            self.assertIn("0 created, 0 updated", p.stdout, p.stdout + p.stderr)
        self.assertEqual(heads(), before)

    def test_file_changed_in_project_repo_is_kept(self):
        self.init()
        mine = self.target / "project/repositories.md"
        mine.write_text("mine\n")
        sh(self.target, "git", "commit", "-qam", "mine", env=self.env)
        (self.ws / "project/delivery/tapd.md").write_text("# tapd v2\n")
        p = self.init()
        self.assertIn("KEPT    project/repositories.md", p.stdout)
        self.assertEqual(mine.read_text(), "mine\n")
        # A file init wrote and nobody changed follows the workspace.
        self.assertEqual((self.target / "project/delivery/tapd.md").read_text(), "# tapd v2\n")
        self.assertEqual(sh(self.target, "git", "status", "--porcelain", env=self.env).stdout, "")

    def test_drop_keep_and_clone_repos(self):
        p = self.init("--drop", "modules/mixed", "--keep", "modules/mixed/skills/team-chat",
                      "--keep", "modules/notes", "--keep", "stray-notes.txt", "--clone-repos")
        files = self.tracked()
        self.assertNotIn("modules/mixed/README.md", files)
        self.assertIn("modules/notes/README.md", files)
        self.assertIn("stray-notes.txt", files)
        self.assertIn("modules/mixed/skills/team-chat/SKILL.md", files)
        self.assertNotIn("REVIEW", p.stdout)
        self.assertTrue((self.code / "svc_a/AGENTS.md").is_file(), p.stdout)
        self.assertIn("business repos: 1 present", p.stdout)
        # Left for the user: the secret value, and the trust dialog of the cloned business repo.
        self.assertEqual(p.returncode, 3)
        needs = [l for l in p.stdout.splitlines() if l.startswith("  NEEDS YOU")]
        self.assertEqual(len(needs), 2, needs)
        self.assertIn("trust dialog", needs[0])
        self.assertIn("for SVC_TOKEN:", needs[1])

    def test_new_machine_recovers_from_the_repos(self):
        self.init("--drop", "modules/mixed", "--drop", "modules/notes", "--clone-repos")
        env_repo = self.code / "loome-env"
        # Machine B: a new HOME, the project repo cloned by URL, the env repo checked out.
        home_b = self.tmp / "home-b"
        home_b.mkdir()
        env_b = dict(self.env, HOME=str(home_b))
        code_b = self.tmp / "code-b"
        code_b.mkdir()
        sh(code_b, "git", "clone", "-q", str(env_repo), str(code_b / "loome-env"), env=env_b)
        target_b = code_b / "project-repo"
        p = self.loome("init", "--to", str(target_b), "--clone", str(self.target),
                       "--person", str(code_b / "loome-env"), "--clone-repos", env=env_b)
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)  # only the secret value is missing
        self.assertTrue((target_b / ".loome/config/rules.md").is_file())
        self.assertTrue((code_b / "svc_a/AGENTS.md").is_file())
        self.assertTrue((home_b / ".loome/install-ledger.json").is_file())
        self.assertEqual(json.loads((home_b / ".loome/local/environment.json").read_text())["person_dir"],
                         str(code_b / "loome-env"))
        self.ok(self.loome("doctor", "--user", env=env_b))
        self.assertEqual(sh(target_b, "git", "status", "--porcelain", env=env_b).stdout, "")
        # IN-1554f090: first init on a new machine re-exports stable records (no at/device in
        # line 1), so neither the project repo nor the env repo gets a noise commit.
        self.assertEqual(sh(target_b, "git", "rev-parse", "HEAD", env=env_b).stdout,
                         sh(self.target, "git", "rev-parse", "HEAD", env=self.env).stdout)
        proj_recs_b = (target_b / ".loome/records.loome.jsonl").read_text(encoding="utf-8")
        self.assertEqual(proj_recs_b, (self.target / ".loome/records.loome.jsonl").read_text(encoding="utf-8"))
        self.assertEqual(json.loads(proj_recs_b.splitlines()[0]), {"type": "meta", "schema": 1})
        self.assertEqual(sh(code_b / "loome-env", "git", "rev-parse", "HEAD", env=env_b).stdout,
                         sh(env_repo, "git", "rev-parse", "HEAD", env=self.env).stdout)
        env_recs_b = (code_b / "loome-env/records.loome.jsonl").read_text(encoding="utf-8")
        self.assertEqual(env_recs_b, (env_repo / "records.loome.jsonl").read_text(encoding="utf-8"))
        self.assertEqual(json.loads(env_recs_b.splitlines()[0]), {"type": "meta", "schema": 1})

    def test_dry_run_writes_nothing(self):
        p = self.init("--dry-run")
        self.ok(p)
        self.assertFalse(self.target.exists())
        self.assertFalse((self.code / "loome-env").exists())
        self.assertFalse((self.home / ".loome").exists())
        self.assertIn("REVIEW  modules/mixed", p.stdout)

    def test_staged_changes_stop_before_restore(self):
        self.init()
        (self.target / "new.md").write_text("x\n")
        sh(self.target, "git", "add", "new.md", env=self.env)
        p = self.init()
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("staged changes", p.stdout)
        self.assertNotIn("== restore", p.stdout)

    def test_odd_paths_ignored_files_and_link_cycles(self):
        # `[ab].md` is a literal name, not a glob; a file the workspace tracks despite its own
        # ignore rules still comes over; the loop/a <-> loop/b link cycle is left out.
        self.put("docs/[ab].md")
        self.put("docs/a.md")
        self.put("local/forced.md")
        sh(self.ws, "git", "add", "docs", env=self.env)
        sh(self.ws, "git", "add", "-f", "local/forced.md", env=self.env)
        sh(self.ws, "git", "commit", "-qm", "odd", env=self.env)
        p = self.init()
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        files = self.tracked()
        for f in ("docs/[ab].md", "docs/a.md", "local/forced.md"):
            self.assertIn(f, files)
        self.assertNotIn("loop/a", files)

    def test_no_writes_through_a_link_out_of_the_project_repo(self):
        self.init()
        outside = self.tmp / "elsewhere"
        outside.mkdir()
        (self.target / "project").rename(self.tmp / "project-moved")
        os.symlink(outside, self.target / "project")
        p = self.init()
        self.assertIn("leads out of the project repo", p.stdout)
        self.assertEqual(list(outside.iterdir()), [])

    def test_unfinished_env_repo_is_finished_on_rerun(self):
        env_repo = self.code / "loome-env"
        env_repo.mkdir(parents=True)
        sh(env_repo, "git", "init", "-q", "-b", "main", env=self.env)  # as left by a failed commit
        p = self.init()
        self.assertIn("first machine", p.stdout)
        self.assertIn("README.md", self.tracked(env_repo))

    def test_non_repo_env_dir_stops_before_install(self):
        env_dir = self.code / "loome-env"
        env_dir.mkdir(parents=True)
        (env_dir / "notes.txt").write_text("x")
        p = self.init()
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertFalse((self.home / ".loome").exists())

    def test_bad_inputs_change_nothing(self):
        busy = self.tmp / "busy"
        busy.mkdir()
        (busy / "f").write_text("x")
        cases = [["--to", str(self.ws / "sub"), "--from", str(self.ws)],
                 ["--to", str(self.repo / "not-yet" / "x")],  # inside an unrelated repo
                 ["--to", str(busy)],
                 ["--to", str(self.target), "--from", str(self.outside)],
                 ["--to", str(self.target), "--from", str(self.ws), "--drop", "../x"],
                 ["--to", str(self.target), "--from", str(self.ws), "--clone", "x"]]
        for args in cases:
            p = self.loome("init", *args)
            self.assertEqual(p.returncode, 2, (args, p.stdout + p.stderr))
        self.assertFalse((self.home / ".loome").exists())
        self.assertFalse(self.target.exists())

    def test_person_skill_goes_to_the_env_repo(self):
        self.put("project/skills/weekly/SKILL.md", "---\nname: weekly\n---\n# weekly\n")
        secret = self.tmp / "outside-secret"
        secret.write_text(FAKE_TOKEN)
        self.link("project/skills/weekly/leak", str(secret))
        self.link(".agents/skills/weekly", "../../project/skills/weekly")
        sh(self.ws, "git", "add", "-A", "project", ".agents", env=self.env)
        sh(self.ws, "git", "commit", "-qm", "weekly", env=self.env)
        p = self.init("--person-skill", "project/skills/weekly")
        self.assertIn(p.returncode, (0, 3), p.stdout + p.stderr)
        files = self.tracked()
        self.assertNotIn("project/skills/weekly/SKILL.md", files)
        self.assertNotIn(".agents/skills/weekly", files)
        env_repo = self.code / "loome-env"
        self.assertIn("skills/weekly/SKILL.md", self.tracked(env_repo))
        self.assertFalse((env_repo / "skills/weekly/leak").exists())  # links are not followed
        # restore landed it as a user skill
        self.assertTrue((self.home / ".loome/user/skills/weekly/SKILL.md").is_file())
        # Work the user staged in the env repo is not swept into init's commit.
        (env_repo / "mine.md").write_text("x\n")
        sh(env_repo, "git", "add", "mine.md", env=self.env)
        (self.ws / "project/skills/weekly/SKILL.md").write_text("---\nname: weekly\n---\n# v2\n")
        trash_skill = env_repo / "skills/weekly/SKILL.md"
        trash_skill.unlink()  # gone in the env repo: init writes the new version
        self.init("--person-skill", "project/skills/weekly")
        self.assertEqual(sh(env_repo, "git", "diff", "--cached", "--name-only", env=self.env).stdout,
                         "mine.md\n")
        head = sh(env_repo, "git", "show", "--name-only", "--format=", "HEAD", env=self.env).stdout
        self.assertEqual(head, "skills/weekly/SKILL.md\n")
        self.assertEqual(self.loome("init", "--to", str(self.target),
                                    "--person-skill", "project/skills/weekly").returncode, 2)

    def test_first_machine_with_user_mcp_servers_surfaces_notes_and_guides_conflict(self):
        claude_json = self.home / ".claude.json"
        claude_json.write_text(json.dumps({"mcpServers": {
            "my_srv": {"command": "npx", "args": ["-y", "my-srv"],
                       "env": {"MY_TOKEN": FAKE_TOKEN}}}}))
        p = self.init("--drop", "modules/mixed", "--drop", "modules/notes")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        # Step 2 surfaces the migrate user note instead of hiding it, and writes secret names only.
        self.assertIn("note:", p.stdout)
        self.assertIn("remove the migrated servers", p.stdout)
        env_conn = self.code / "loome-env" / "connectors.json"
        self.assertTrue(env_conn.is_file())
        self.assertNotIn(FAKE_TOKEN, env_conn.read_text())
        # Step 9 guides the user clearly on the conflict and points to connectors.json + host file.
        self.assertIn("CONFLICT", p.stdout)
        self.assertIn("mcpServers.my_srv already exists", p.stdout)
        self.assertIn("hint: migrate user captured these connectors", p.stdout)
        hint = p.stdout.split("hint: migrate user captured these connectors", 1)[1]
        self.assertIn("~/.claude.json", hint)
        self.assertNotIn("config.toml", hint)
        self.assertIn("rerun init with --skip-conflicts", p.stdout)
        self.assertIn(str(env_conn), p.stdout)
        # Removing the migrated entry from ~/.claude.json lets rerun init succeed.
        claude_json.write_text("{}\n")
        p2 = self.init("--drop", "modules/mixed", "--drop", "modules/notes")
        self.assertEqual(p2.returncode, 3, p2.stdout + p2.stderr)
        rendered = json.loads(claude_json.read_text())["mcpServers"]["my_srv"]
        self.assertIn("secret-exec", rendered["args"])
        self.assertNotIn(FAKE_TOKEN, claude_json.read_text())
        self.assertIn("# MY_TOKEN=", (self.home / ".loome/secrets.env").read_text())

    def test_first_machine_with_user_mcp_servers_skip_conflicts(self):
        claude_json = self.home / ".claude.json"
        claude_json.write_text(json.dumps({"mcpServers": {
            "my_srv": {"command": "npx", "args": ["-y", "my-srv"],
                       "env": {"MY_TOKEN": FAKE_TOKEN}}}}))
        p = self.init("--drop", "modules/mixed", "--drop", "modules/notes", "--skip-conflicts")
        self.assertIn(p.returncode, (0, 3), p.stdout + p.stderr)
        self.assertIn(FAKE_TOKEN, claude_json.read_text())
        self.assertRegex(p.stdout, r"NOTE\s+skipped, your entry is left in place: .*mcpServers\.my_srv")
        doc = self.loome("doctor", "--user")
        self.assertEqual(doc.returncode, 0, doc.stdout + doc.stderr)
        self.assertRegex(doc.stdout, r"WARN .*pointer skipped.*mcpServers\.my_srv")


class ReposSyncTests(InitTestCase):
    """Sessions in a business repo the project registers get the project's rules (repos sync)."""
    WITH_CORE_HOOKS = True

    def hook(self, cwd: Path, env=None) -> str:
        script = self.home / ".loome/core/hooks/session_rules.py"
        p = subprocess.run([sys.executable, str(script)], cwd=cwd, env=env or self.env, text=True,
                           capture_output=True,
                           input=json.dumps({"hook_event_name": "SessionStart", "cwd": str(cwd)}))
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def test_business_repo_session_gets_project_rules(self):
        p = self.init("--drop", "modules/mixed", "--drop", "modules/notes", "--clone-repos")
        self.assertIn("repos sync", p.stdout)
        biz = self.code / "svc_a"
        mapped = json.loads((self.home / ".loome/local/repos.json").read_text())["projects"]
        self.assertEqual(mapped, {str(self.target.resolve()): [str(biz.resolve())]})
        out = self.hook(biz)
        self.assertLess(len(out), 10000)
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("draft-<username>", ctx)
        self.assertIn("~/code/project-repo/.loome/config/rules.md", ctx)  # home paths as ~/
        # The business repo's tracked files are untouched; the project's connector is rendered
        # clone-locally (git-excluded); the delivery config resolves to the project.
        self.assertEqual(sh(biz, "git", "status", "--porcelain", env=self.env).stdout, "")
        self.assertIn("svc", json.loads((biz / ".mcp.json").read_text())["mcpServers"])
        # Read-only access to the project in the local environment (Claude user settings).
        claude = json.loads((self.home / ".claude/settings.json").read_text())
        self.assertIn(f"Read(/{self.target.resolve()}/**)", claude["permissions"]["allow"])
        # The business repo is not trusted by loome; the user is told to accept the dialog.
        state = json.loads((self.home / ".claude.json").read_text())
        self.assertFalse(((state.get("projects") or {}).get(str(biz.resolve())) or {})
                         .get("hasTrustDialogAccepted"))
        self.assertIn("accept the trust dialog", p.stdout)
        cfg = sh(biz, sys.executable, "-B", str(self.home / ".loome/core/delivery-workflow/delivery.py"),
                 "config", env=self.env)
        self.assertEqual(json.loads(cfg.stdout)["data"]["project"], "team-x")
        self.ok(self.loome("doctor", "--user"))
        # A repo the registry no longer lists: doctor says so; repos sync repairs it.
        reg = self.target / "project/repositories.md"
        reg.write_text("| 仓库 | 路径 |\n|---|---|\n")
        sh(self.target, "git", "commit", "-qam", "drop svc_a", env=self.env)
        d = self.loome("doctor", "--user")
        self.assertEqual(d.returncode, 1)
        self.assertIn("no longer registered", d.stdout + d.stderr)
        s = self.ok(self.loome("repos", "sync", "--project", str(self.target)))
        self.assertIn("install --user", s.stdout)  # read access is rendered by install
        self.ok(self.loome("install", "--user"))
        self.ok(self.loome("doctor", "--user"))
        self.assertNotIn("draft-<username>", self.hook(biz))

    def test_loome_checkout_and_opted_out_rows_are_not_mapped(self):
        lc = self.git_init(self.tmp / "remote" / "loome")
        (lc / "install").mkdir()
        (lc / "install/loome.py").write_text("")
        (lc / "core").mkdir()
        (lc / "core/router.md").write_text("# r\n")
        other = self.git_init(self.tmp / "remote" / "svc_b")
        for r in (lc, other):
            (r / "f").write_text("x")
            sh(r, "git", "add", "-A", env=self.env)
            sh(r, "git", "commit", "-qm", "i", env=self.env)
        reg = self.ws / "project/repositories.md"
        reg.write_text(reg.read_text() + f"| [loome]({lc}) | `../loome` |\n"
                       f"| [svc_b]({other}) | `../svc_b` | loome-rules: off |\n")
        sh(self.ws, "git", "commit", "-qam", "more repos", env=self.env)
        self.init("--drop", "modules/mixed", "--drop", "modules/notes", "--clone-repos")
        self.assertTrue((self.code / "loome/core/router.md").is_file())  # still cloned
        mapped = json.loads((self.home / ".loome/local/repos.json").read_text())["projects"]
        self.assertEqual(mapped[str(self.target.resolve())], [str((self.code / "svc_a").resolve())])
        self.ok(self.loome("doctor", "--user"))

    def test_too_long_rules_get_a_to_do_line(self):
        p = self.init("--drop", "modules/mixed", "--drop", "modules/notes")
        self.assertIn("the project rules reach sessions in full", p.stdout)
        self.put("AGENTS.md", "# 规则\n\n" + "- 很长的规则。\n" * 400)
        sh(self.ws, "git", "commit", "-qam", "long rules", env=self.env)
        p = self.init("--drop", "modules/mixed", "--drop", "modules/notes")
        self.assertIn("TO DO", p.stdout)
        self.assertIn("--rules FILE", p.stdout)

    def test_rules_file_is_kept_by_migrate_and_rerun(self):
        rules = self.tmp / "condensed.md"
        rules.write_text("- Team rule: short and English.\n")
        self.init("--rules", str(rules), "--drop", "modules/mixed", "--drop", "modules/notes")
        dest = self.target / ".loome/config/rules.md"
        self.assertEqual(dest.read_text(), rules.read_text())
        self.assertIn(".loome/config/rules.md", self.tracked())
        head = sh(self.target, "git", "rev-parse", "HEAD", env=self.env).stdout
        p = self.init("--rules", str(rules), "--drop", "modules/mixed", "--drop", "modules/notes")
        self.assertIn("unchanged", p.stdout)
        self.assertEqual(sh(self.target, "git", "rev-parse", "HEAD", env=self.env).stdout, head)
        ctx = json.loads(self.hook(self.target))["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Team rule: short and English.", ctx)
        rules.write_text("- Team rule: v2.\n")  # a newer FILE replaces what init wrote
        self.init("--rules", str(rules), "--drop", "modules/mixed", "--drop", "modules/notes")
        self.assertEqual(dest.read_text(), "- Team rule: v2.\n")
        dest.write_text("mine\n")
        p = self.init("--rules", str(rules), "--drop", "modules/mixed", "--drop", "modules/notes")
        self.assertIn("KEPT    .loome/config/rules.md", p.stdout)
        self.assertEqual(dest.read_text(), "mine\n")

    def test_repo_claimed_by_two_projects_stays_with_the_first(self):
        self.init("--drop", "modules/mixed", "--drop", "modules/notes", "--clone-repos")
        other = self.git_init(self.code / "other-project")
        (other / ".loome/config").mkdir(parents=True)
        (other / ".loome/config/rules.md").write_text("other rules\n")
        (other / "project").mkdir()
        (other / "project/repositories.md").write_text(
            f"| r | p |\n|---|---|\n| [svc_a]({self.tmp / 'remote' / 'svc_a'}) | `../svc_a` |\n")
        p = self.loome("repos", "sync", "--project", str(other))
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("CONFLICT", p.stdout)
        self.assertIn("draft-<username>", self.hook(self.code / "svc_a"))
        self.ok(self.loome("doctor", "--user"))

    def test_answers_file_and_recorded_answers_simplify_reruns(self):
        answers = self.tmp / "init-answers.json"
        answers.write_text(json.dumps({
            "drop": ["modules/mixed"],
            "keep": ["modules/mixed/skills/team-chat", "modules/notes"],
            "clone_repos": True,
        }))
        p = self.init("--answers", str(answers))
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)  # secrets + trust dialog only
        self.assertNotIn("REVIEW", p.stdout)
        self.assertNotIn("modules/mixed/README.md", self.tracked())
        self.assertIn("modules/mixed/skills/team-chat/SKILL.md", self.tracked())
        self.assertIn("modules/notes/README.md", self.tracked())
        self.assertTrue((self.code / "svc_a/AGENTS.md").is_file())
        # A plain rerun without --answers or long flags reuses the recorded answers.
        head = sh(self.target, "git", "rev-parse", "HEAD", env=self.env).stdout
        p2 = self.init()
        self.assertEqual(p2.returncode, 3, p2.stdout + p2.stderr)
        self.assertNotIn("REVIEW", p2.stdout)
        self.assertEqual(sh(self.target, "git", "rev-parse", "HEAD", env=self.env).stdout, head)

    def test_yes_applies_recommended_defaults_for_review_items(self):
        p = self.init("--yes")
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)  # secrets + missing business repo
        self.assertNotIn("REVIEW  ", p.stdout)
        self.assertIn("default modules/mixed: drop module, keep unique skill(s) team-chat", p.stdout)
        self.assertIn("default modules/notes: keep for now", p.stdout)
        files = self.tracked()
        self.assertNotIn("modules/mixed/README.md", files)
        self.assertIn("modules/mixed/skills/team-chat/SKILL.md", files)
        self.assertIn("modules/notes/README.md", files)

    def _run_interactive_init(self, payload: bytes, *, timeout: float = 300.0) -> tuple[int, str]:
        """Run `loome init --to <target> --from <ws>` interactively and return (rc, output).

        Uses a PTY when available; falls back to a pipe-backed subprocess with a
        tty-reporting sys.stdin proxy if the host is out of PTY devices.
        """
        import pty
        import select
        import time

        args = [str(self.source / "install/loome.py"),
                "init", "--to", str(self.target), "--from", str(self.ws)]
        try:
            master, slave = pty.openpty()
        except OSError:
            wrapper = (
                "import runpy, sys\n"
                "class _TtyStdin:\n"
                "    def __init__(self, wrapped): self._w = wrapped\n"
                "    def isatty(self): return True\n"
                "    def readline(self, *a, **kw): return self._w.readline(*a, **kw)\n"
                "    def read(self, *a, **kw): return self._w.read(*a, **kw)\n"
                "    def __iter__(self): return iter(self._w)\n"
                "    def __getattr__(self, name): return getattr(self._w, name)\n"
                "sys.stdin = _TtyStdin(sys.stdin)\n"
                "sys.argv = sys.argv[1:]\n"
                "runpy.run_path(sys.argv[0], run_name='__main__')\n"
            )
            proc = subprocess.run(
                [sys.executable, "-c", wrapper, *args],
                input=payload, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                cwd=self.outside, env=self.env, timeout=timeout,
            )
            return proc.returncode, proc.stdout.decode("utf-8", "replace")

        cmd = [sys.executable, *args]
        proc = None
        out_chunks = []
        try:
            proc = subprocess.Popen(cmd, stdin=slave, stdout=slave, stderr=slave,
                                    cwd=self.outside, env=self.env, close_fds=True)
            os.close(slave)
            slave = -1
            os.write(master, payload)
            deadline = time.time() + timeout
            while time.time() < deadline:
                r, _, _ = select.select([master], [], [], 0.2)
                if r:
                    try:
                        data = os.read(master, 4096)
                    except OSError:
                        break
                    if not data:
                        break
                    out_chunks.append(data)
                elif proc.poll() is not None:
                    break
        finally:
            if slave >= 0:
                os.close(slave)
            os.close(master)
            if proc is not None:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=10)
        return proc.returncode, b"".join(out_chunks).decode("utf-8", "replace")

    def test_interactive_init_accepts_recommended_defaults_on_enter(self):
        # Send enough newlines to accept every default prompt (env repo, 2 REVIEWs, scan skip, clone N).
        rc, text = self._run_interactive_init(b"\n\n\n\n\n\n")
        self.assertEqual(rc, 3, text)
        self.assertIn("Choice [1]:", text)
        files = self.tracked()
        self.assertNotIn("modules/mixed/README.md", files)
        self.assertIn("modules/mixed/skills/team-chat/SKILL.md", files)
        self.assertIn("modules/notes/README.md", files)

    def test_interactive_init_falls_back_when_pty_unavailable(self):
        # [WI-5cd6beb3] Ensure interactive init tests do not crash when host PTYs are exhausted.
        with mock.patch("pty.openpty", side_effect=OSError("out of pty devices")):
            rc, text = self._run_interactive_init(b"\n\n\n\n\n\n")
        self.assertEqual(rc, 3, text)
        self.assertIn("Choice [1]:", text)
        files = self.tracked()
        self.assertNotIn("modules/mixed/README.md", files)
        self.assertIn("modules/mixed/skills/team-chat/SKILL.md", files)
        self.assertIn("modules/notes/README.md", files)

    def test_drop_overrides_saved_keep_and_bad_answers_exit_2(self):
        answers = self.tmp / "init-answers.json"
        answers.write_text(json.dumps({"drop": ["modules/mixed"], "keep": ["modules/notes"]}))
        self.init("--answers", str(answers))
        self.assertIn("modules/notes/README.md", self.tracked())
        # CLI --drop overrides the previously recorded keep for modules/notes: init stops copying
        # updates from modules/notes and records the new choice in init-answers.json.
        (self.ws / "modules/notes/README.md").write_text("v2\n")
        sh(self.ws, "git", "commit", "-qam", "update notes", env=self.env)
        p = self.init("--drop", "modules/notes")
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertNotEqual((self.target / "modules/notes/README.md").read_text(), "v2\n")
        saved = json.loads((self.target / ".git/loome/init-answers.json").read_text())
        self.assertIn("modules/notes", saved["drop"])
        self.assertNotIn("modules/notes", saved["keep"])
        # Malformed --answers exits 2 cleanly.
        bad = self.tmp / "bad-answers.json"
        bad.write_text("{not valid json")
        p_bad = self.loome("init", "--to", str(self.target), "--from", str(self.ws),
                           "--answers", str(bad))
        self.assertEqual(p_bad.returncode, 2, p_bad.stdout + p_bad.stderr)
        # Non-persisted --scan never stalls a subsequent plain rerun.
        extra = self.git_init(self.code / "unregistered-extra")
        (extra / "README.md").write_text("# x\n")
        sh(extra, "git", "add", "-A", env=self.env)
        sh(extra, "git", "commit", "-qm", "i", env=self.env)
        p_scan = self.init("--scan", str(self.code))
        self.assertIn("unregistered repo(s) discovered", p_scan.stdout)
        p_plain = self.init()
        self.assertNotIn("unregistered repo(s) discovered", p_plain.stdout)

    def test_scan_discovers_and_registers_repos_for_agent_and_yes(self):
        # Create two local git repos next to the project repo plus an ssh:// repo and a nested repo.
        for name in ("app-alpha", "app-beta"):
            repo = self.git_init(self.code / name)
            (repo / "README.md").write_text(f"# {name}\n")
            sh(repo, "git", "add", "-A", env=self.env)
            sh(repo, "git", "commit", "-qm", "init", env=self.env)
            sh(repo, "git", "remote", "add", "origin",
               f"https://user:secretpass@git.example.invalid/team/{name}.git", env=self.env)
        ssh_repo = self.git_init(self.code / "app-ssh")
        (ssh_repo / "README.md").write_text("# ssh\n")
        sh(ssh_repo, "git", "add", "-A", env=self.env)
        sh(ssh_repo, "git", "commit", "-qm", "init", env=self.env)
        sh(ssh_repo, "git", "remote", "add", "origin",
           "ssh://git:sshpass@git.example.invalid:2222/team/app-ssh.git", env=self.env)

        # Non-interactive without --yes reports discovered repos for the initializing agent.
        p = self.init("--drop", "modules/mixed", "--drop", "modules/notes", "--scan", str(self.code))
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("DISCOVERED app-alpha", p.stdout)
        self.assertIn("DISCOVERED app-beta", p.stdout)
        self.assertIn("ssh://git@git.example.invalid:2222/team/app-ssh.git", p.stdout)
        self.assertNotIn("secretpass", p.stdout)
        self.assertNotIn("sshpass", p.stdout)
        self.assertIn("unregistered repo(s) discovered", p.stdout)

        # --register-repo picks only app-alpha; URL credentials are stripped.
        p2 = self.init("--scan", str(self.code), "--register-repo", "app-alpha")
        self.assertEqual(p2.returncode, 3, p2.stdout + p2.stderr)
        reg = (self.target / "project/repositories.md").read_text()
        self.assertIn("https://git.example.invalid/team/app-alpha.git", reg)
        self.assertNotIn("secretpass", reg)
        self.assertNotIn("app-beta", reg)
        mapped = json.loads((self.home / ".loome/local/repos.json").read_text())["projects"]
        self.assertIn(str((self.code / "app-alpha").resolve()), mapped[str(self.target.resolve())])

        # --scan with --yes registers the remaining repos too and runs repos sync.
        p3 = self.init("--scan", str(self.code), "--yes")
        self.assertEqual(p3.returncode, 3, p3.stdout + p3.stderr)
        reg2 = (self.target / "project/repositories.md").read_text()
        self.assertIn("app-beta", reg2)
        self.assertIn("ssh://git@git.example.invalid:2222/team/app-ssh.git", reg2)
        mapped2 = json.loads((self.home / ".loome/local/repos.json").read_text())["projects"]
        self.assertIn(str((self.code / "app-beta").resolve()), mapped2[str(self.target.resolve())])
        self.ok(self.loome("doctor", "--user"))

    def test_scan_works_on_a_fresh_project_repo_without_from(self):
        svc = self.git_init(self.code / "svc-new")
        (svc / "README.md").write_text("# svc-new\n")
        sh(svc, "git", "add", "-A", env=self.env)
        sh(svc, "git", "commit", "-qm", "init", env=self.env)
        fresh = self.code / "brand-new-proj"
        p = self.loome("init", "--to", str(fresh), "--scan", str(self.code), "--yes")
        self.assertIn(p.returncode, (0, 3), p.stdout + p.stderr)
        self.assertTrue((fresh / "project/repositories.md").is_file())
        self.assertTrue((fresh / ".loome/config/project.json").is_file())
        mapped = json.loads((self.home / ".loome/local/repos.json").read_text())["projects"]
        self.assertIn(str(svc.resolve()), mapped[str(fresh.resolve())])
        self.ok(self.loome("doctor", "--user"))

    def test_scan_dry_run_and_register_repo_errors(self):
        """[IT-aac37a56] (IN-28d1076d): --dry-run --scan is read-only; --scan/--register-repo validate inputs and unmatched names."""
        repo = self.git_init(self.code / "app-dry")
        (repo / "README.md").write_text("# dry\n")
        sh(repo, "git", "add", "-A", env=self.env)
        sh(repo, "git", "commit", "-qm", "init", env=self.env)

        p_dry = self.init("--dry-run", "--scan", str(self.code))
        self.ok(p_dry)
        self.assertIn("DISCOVERED app-dry", p_dry.stdout)
        self.assertFalse(self.target.exists())

        p_missing_dir = self.init("--scan", str(self.tmp / "no-such-dir"))
        self.assertEqual(p_missing_dir.returncode, 2, p_missing_dir.stdout + p_missing_dir.stderr)
        self.assertIn("not a directory", p_missing_dir.stdout + p_missing_dir.stderr)

        p_no_scan = self.init("--register-repo", "app-dry")
        self.assertEqual(p_no_scan.returncode, 2, p_no_scan.stdout + p_no_scan.stderr)
        self.assertIn("--register-repo needs --scan DIR", p_no_scan.stdout + p_no_scan.stderr)

        p_unmatched = self.init("--drop", "modules/mixed", "--drop", "modules/notes",
                                "--scan", str(self.code), "--register-repo", "no-such-repo")
        self.assertEqual(p_unmatched.returncode, 3, p_unmatched.stdout + p_unmatched.stderr)
        self.assertIn("--register-repo matched no unregistered repo: no-such-repo", p_unmatched.stdout)
        self.assertNotIn("app-dry", (self.target / "project/repositories.md").read_text())
        repos_map = self.home / ".loome/local/repos.json"
        if repos_map.is_file():
            mapped = json.loads(repos_map.read_text()).get("projects", {}).get(str(self.target.resolve()), [])
            self.assertNotIn(str(repo.resolve()), mapped)

    def test_interactive_scan_choose_registers_restores_and_flags_trust(self):
        """[IT-aac37a56] (IN-28d1076d): interactive init prompts for a scan folder, lets the user pick per repo,
        registers and syncs selected repos, renders connectors clone-locally, and flags trust."""
        # Baseline init settles REVIEW items and creates the env repo so the interactive run
        # only asks the scan prompt, per-repo choices, and the missing business-repo clone prompt.
        self.init("--drop", "modules/mixed", "--drop", "modules/notes")
        for name in ("pick-one", "skip-two"):
            repo = self.git_init(self.code / name)
            (repo / "README.md").write_text(f"# {name}\n")
            sh(repo, "git", "add", "-A", env=self.env)
            sh(repo, "git", "commit", "-qm", "init", env=self.env)

        # 1: scan folder path, 2: [c]hoose per repo, 3: y (pick-one), 4: n (skip-two), 5: n (clone svc_a)
        rc, text = self._run_interactive_init(f"{self.code}\nc\ny\nn\nn\n".encode("utf-8"))
        self.assertEqual(rc, 3, text)
        self.assertIn("Scan a folder for git repos to register?", text)
        self.assertIn("Register pick-one", text)
        reg = (self.target / "project/repositories.md").read_text()
        self.assertIn("pick-one", reg)
        self.assertNotIn("skip-two", reg)
        picked = self.code / "pick-one"
        mapped = json.loads((self.home / ".loome/local/repos.json").read_text())["projects"]
        self.assertIn(str(picked.resolve()), mapped[str(self.target.resolve())])
        self.assertNotIn(str((self.code / "skip-two").resolve()), mapped[str(self.target.resolve())])
        # Restored clone-locally: project connector rendered, repo stays clean, trust dialog flagged.
        self.assertIn("svc", json.loads((picked / ".mcp.json").read_text())["mcpServers"])
        self.assertEqual(sh(picked, "git", "status", "--porcelain", env=self.env).stdout, "")
        self.assertIn("accept the trust dialog", text)
        self.ok(self.loome("doctor", "--user"))

    def test_docker_feedback_reruns_idempotency_and_registry_filters(self):
        # Set up remote project and env repos for --clone / --person URL reruns (#1, #8).
        proj_remote = self.git_init(self.tmp / "remote" / "proj-clone")
        (proj_remote / ".loome/config").mkdir(parents=True)
        (proj_remote / ".loome/config/project.json").write_text(json.dumps({"project": "team-x"}))
        (proj_remote / "project").mkdir()
        # Registry with real repo, third-party section, dependency section, .gitmodules prose,
        # and loome-clone: off (#4).
        (proj_remote / "project/repositories.md").write_text(
            "## 业务仓库\n\n"
            "| 仓库 | 路径 | 说明 |\n|---|---|---|\n"
            f"| [svc_a]({self.tmp / 'remote' / 'svc_a'}) | `../svc_a` | service |\n"
            "| [optout](https://git.example.invalid/optout.git) | `../optout` | loome-clone: off |\n\n"
            "## 第三方仓库\n\n"
            "| 仓库 | 路径 | 说明 |\n|---|---|---|\n"
            "| [third](https://git.example.invalid/third.git) | `../third` | vendor |\n\n"
            "## 依赖仓库\n\n"
            "| 仓库 | 路径 | 说明 |\n|---|---|---|\n"
            "| [infra_config](https://git.example.invalid/deploy.git) | `../deploy` | "
            "note: `.gitmodules` points to `../infra_config.git` |\n",
            encoding="utf-8",
        )
        sh(proj_remote, "git", "add", "-A", env=self.env)
        sh(proj_remote, "git", "commit", "-qm", "init", env=self.env)

        env_remote = self.git_init(self.tmp / "remote" / "env-clone")
        (env_remote / "environments").mkdir()
        (env_remote / "environments/local.json").write_text(json.dumps({
            "hosts": {"claude-code": {
                "hooks": [{"event": "SessionStart", "group": {
                    "matcher": "startup",
                    "hooks": [{"type": "command", "command": "missing-tool-xyz --check"}],
                }}],
                "settings": {"sandbox": {"filesystem": {"allowWrite": ["/private/tmp", "/private/var/folders"]}}},
            }},
        }))
        sh(env_remote, "git", "add", "-A", env=self.env)
        sh(env_remote, "git", "commit", "-qm", "init", env=self.env)

        cloned_target = self.code / "proj-clone"
        env_url = f"file://{env_remote}"
        p1 = self.loome("init", "--clone", str(proj_remote), "--to", str(cloned_target),
                        "--person", env_url, "--clone-repos", "--yes")
        self.assertIn(p1.returncode, (0, 3), p1.stdout + p1.stderr)
        self.assertIn(f"{self.code / 'env-clone'}: cloned", p1.stdout)
        # Loome's own built-in hooks must not be captured into the user's env repo.
        env_local = (self.code / "env-clone/environments/local.json").read_text()
        self.assertNotIn("secret_guard.py", env_local)
        self.assertNotIn("commit_gate.py", env_local)
        # #4: only svc_a was cloned (not third-party, dependency, prose .gitmodules, or loome-clone: off).
        self.assertTrue((self.code / "svc_a/AGENTS.md").is_file())
        self.assertFalse((self.code / "optout").exists())
        self.assertFalse((self.code / "third").exists())
        self.assertFalse((self.code / "deploy").exists())
        self.assertFalse((self.code / "infra_config.git").exists())
        # #5: no premature "the mapped projects changed: run install --user" during init.
        self.assertNotIn("the mapped projects changed: run install --user", p1.stdout)
        # #2: missing hook executable is surfaced in NEEDS YOU and doctor WARN.
        self.assertIn("missing-tool-xyz", p1.stdout)
        # #3: missing host CLI on PATH surfaces as doctor WARN and init NOTE (not NEEDS YOU).
        empty_path_env = dict(self.env, PATH="/usr/bin:/bin")
        d_cli = self.loome("doctor", "--user", env=empty_path_env)
        self.assertEqual(d_cli.returncode, 0, d_cli.stdout + d_cli.stderr)
        self.assertIn("host CLI not found on PATH: claude", d_cli.stdout)
        self.assertIn("host CLI not found on PATH: codex", d_cli.stdout)
        # Capture settings.json bytes and merge-reports count after first run (#6, #7).
        settings_path = self.home / ".claude/settings.json"
        settings_before = settings_path.read_bytes()
        reports_dir = cloned_target / "local/merge-reports"
        reports_before = sorted(reports_dir.glob("*")) if reports_dir.is_dir() else []

        # #1 & #8: rerun with same --clone URL and --person URL succeeds and prints "exists".
        p2 = self.loome("init", "--clone", str(proj_remote), "--to", str(cloned_target),
                        "--person", env_url, "--clone-repos", "--yes")
        self.assertIn(p2.returncode, (0, 3), p2.stdout + p2.stderr)
        self.assertIn(f"{self.code / 'env-clone'}: exists", p2.stdout)
        self.assertNotIn(f"{self.code / 'env-clone'}: cloned", p2.stdout)
        # #6: settings.json is byte-identical on rerun (no key pruning/reordering).
        self.assertEqual(settings_path.read_bytes(), settings_before)
        # #7: rerun writes no empty merge report.
        reports_after = sorted(reports_dir.glob("*")) if reports_dir.is_dir() else []
        self.assertEqual(reports_after, reports_before)

        # #1 negative case: --clone with a DIFFERENT remote into existing target fails with exit 2.
        other_remote = self.git_init(self.tmp / "remote" / "other-proj")
        (other_remote / "README.md").write_text("# other\n")
        sh(other_remote, "git", "add", "-A", env=self.env)
        sh(other_remote, "git", "commit", "-qm", "i", env=self.env)
        p_diff = self.loome("init", "--clone", str(other_remote), "--to", str(cloned_target))
        self.assertEqual(p_diff.returncode, 2, p_diff.stdout + p_diff.stderr)

    def test_claude_sandbox_paths_normalize_on_non_macos(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "claude_adapter_linux_test",
            str(self.source / "adapters/claude-code/adapter.py"),
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        host = {"settings": {"sandbox": {"filesystem": {
            "allowWrite": ["/private/tmp", "/private/no-such-var-folders", "/tmp/work"],
            "allowRead": ["/private/tmp", "/private/no-such-dir-loome"],
        }}}}
        with mock.patch.object(mod.sys, "platform", "linux"), \
                mock.patch.object(mod.tempfile, "gettempdir", return_value="/tmp"):
            rendered = dict((tuple(p), v) for kind, p, v in mod.render_host(host, {}) if kind == "member")
        self.assertEqual(rendered[("sandbox", "filesystem", "allowWrite")], ["/tmp", "/tmp/work"])
        self.assertEqual(rendered[("sandbox", "filesystem", "allowRead")], ["/tmp"])


MINE_TABLE = ('[mcp_servers.mine]\ncommand = "/opt/mine/bin/mine"\nargs = ["--serve"]\n'
              '[mcp_servers.mine.env]\nMINE_FLAG = "fake-value"\n')


class InitSkipConflictsTests(InitTestCase):
    """A user-owned Codex [mcp_servers.X] that the person layer also declares."""

    def setUp(self):
        super().setUp()
        self.env["CODEX_HOME"] = str(self.home / ".codex")
        self.env_repo = self.git_init(self.code / "loome-env")
        (self.env_repo / "connectors.json").write_text(json.dumps(
            {"servers": {"mine": {"command": "/opt/mine/bin/mine", "args": ["--serve"],
                                  "env": {"MINE_FLAG": {"value": "fake-value"}}}}}))
        sh(self.env_repo, "git", "add", "-A", env=self.env)
        sh(self.env_repo, "git", "commit", "-qm", "person", env=self.env)
        self.cfg = self.home / ".codex/config.toml"
        self.cfg.parent.mkdir(parents=True)
        self.cfg.write_text("model = \"x\"\n\n" + MINE_TABLE)

    def user_init(self, *extra):
        return self.init("--person", str(self.env_repo), *extra)

    def test_init_without_the_flag_is_blocked_and_names_it(self):
        p = self.user_init()
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("[mcp_servers.mine] already exists", p.stdout)
        self.assertIn("rerun init with --skip-conflicts", p.stdout)
        # User's own server stays untouched and restore wrote no MCP server after blocking.
        text = self.cfg.read_text()
        self.assertIn(MINE_TABLE, text)
        self.assertNotIn("secret-exec", text)

    def test_init_skip_conflicts_leaves_the_users_table_and_doctor_warns(self):
        p = self.user_init("--skip-conflicts")
        self.assertIn(p.returncode, (0, 3), p.stdout + p.stderr)
        self.assertNotIn("restore exited", p.stdout)
        self.assertRegex(p.stdout, r"NOTE\s+skipped, your entry is left in place: .*\[mcp_servers\.mine\]")
        self.assertIn(MINE_TABLE, self.cfg.read_text())
        d = self.loome("doctor", "--user")
        self.assertEqual(d.returncode, 0, d.stdout + d.stderr)
        self.assertRegex(d.stdout, r"WARN .*pointer skipped.*mcp_servers\.mine")
        self.assertNotIn("PROBLEM", d.stdout)

    def test_rerun_is_a_no_op(self):
        self.assertIn(self.user_init("--skip-conflicts").returncode, (0, 3))
        host = self.home / ".loome/local/skipped-pointers.json"
        snap = {f: f.read_bytes() for f in (self.cfg, host)}
        p = self.user_init("--skip-conflicts")
        self.assertIn(p.returncode, (0, 3), p.stdout + p.stderr)
        self.assertEqual({f: f.read_bytes() for f in snap}, snap)
        self.assertEqual(self.loome("doctor", "--user").returncode, 0)

    def test_doctor_reports_a_problem_again_once_the_users_table_is_gone(self):
        p = self.user_init("--skip-conflicts")
        self.assertNotIn("fake-value", p.stdout)
        self.cfg.write_text("model = \"x\"\n")
        d = self.loome("doctor", "--user")
        self.assertEqual(d.returncode, 1, d.stdout)
        self.assertIn("pointer missing", d.stdout)
        # Uninstalling removes the record.
        self.ok(self.loome("uninstall", "--user"))
        self.assertFalse((self.home / ".loome/local/skipped-pointers.json").exists())

    def test_restore_skip_conflicts_exits_zero_and_install_cleans_the_record_when_resolved(self):
        p = self.loome("restore", "--env", "local", "--person", str(self.env_repo))
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("--skip-conflicts", p.stdout)
        p = self.loome("restore", "--env", "local", "--person", str(self.env_repo), "--skip-conflicts")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn(MINE_TABLE, self.cfg.read_text())
        # The user removes their table: the next install writes loome's, and the warning goes.
        self.cfg.write_text("model = \"x\"\n")
        self.ok(self.loome("install", "--user"))
        self.assertFalse((self.home / ".loome/local/skipped-pointers.json").exists())
        self.assertIn("mine", self.config_toml())

    def config_toml(self) -> dict:
        import tomllib
        return tomllib.loads(self.cfg.read_text())["mcp_servers"]


if __name__ == "__main__":
    unittest.main()
