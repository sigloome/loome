"""loome init: set up or recover a loome environment in one command.

Synthetic workspace, fake HOMEs and temp repos only; secret values are made up.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import unittest
from pathlib import Path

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
        self.code = self.tmp / "code"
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
        self.assertEqual(cfg["paths"], {"intake_rules": "project/delivery/intake-rules.json",
                                        "requirements_provider_rules": "project/delivery/tapd.md",
                                        "repositories": "project/repositories.md"})
        self.assertEqual(sh(self.target, "git", "status", "--porcelain", env=self.env).stdout, "")
        # Records come from the workspace, its ignored local/ included, under the user's numbers.
        it = self.data("q", "--kind", "iteration", "--brief")["data"]
        self.assertEqual([r["number"] for r in it], ["9.9.9"])
        intake = self.data("q", "--kind", "intake", "--brief")["data"]
        self.assertEqual([r["number"] for r in intake], ["IN-20260101-001"])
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
        # Only the secret value is left for the user.
        self.assertEqual(p.returncode, 3)
        needs = [l for l in p.stdout.splitlines() if l.startswith("  NEEDS YOU")]
        self.assertEqual(len(needs), 1, needs)
        self.assertIn("SVC_TOKEN", needs[0])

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


if __name__ == "__main__":
    unittest.main()
