"""End-to-end retention: doctor and commit gate checks, hook-manager merging, person/machine overrides.

Every test uses a fake HOME (and the restore helpers of test_restore.py); nothing touches the real home.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_install import sh  # noqa: E402
from test_restore import RestoreTestCase  # noqa: E402


class RetentionEnforcementTests(RestoreTestCase):
    WITH_CORE_HOOKS = True

    def plain_clone(self, name="plain") -> Path:
        """A repo without a committed .loome/config/ (uncontrolled: every kind is strip)."""
        clone = self.git_init(self.tmp / name)
        (clone / "README.md").write_text("x\n")
        sh(clone, "git", "add", ".", env=self.env)
        sh(clone, "git", "commit", "-qm", "init", env=self.env)
        return clone

    def restore_ok(self, clone: Path, *extra):
        return self.ok(self.restore("--env", "local", *extra, "--repo", str(clone)))

    def gate(self, command: str, cwd: Path):
        payload = json.dumps({"tool_name": "Bash", "cwd": str(cwd), "tool_input": {"command": command}})
        return subprocess.run([sys.executable, str(self.source / "core/hooks/commit_gate.py")],
                              input=payload, capture_output=True, text=True, env=self.env)

    def git_in(self, clone: Path, *args):
        return sh(clone, "git", *args, env=self.env).stdout

    # --- doctor and commit gate ---------------------------------------------

    def test_doctor_and_commit_gate_flag_a_staged_host_file(self):
        clone = self.plain_clone()
        self.restore_ok(clone)
        self.assertEqual(self.loome("doctor", cwd=clone).returncode, 0)
        (clone / ".mcp.json").write_text("{}\n")
        self.git_in(clone, "add", "-f", ".mcp.json")
        d = self.loome("doctor", cwd=clone)
        self.assertEqual(d.returncode, 1, d.stdout + d.stderr)
        self.assertIn(".mcp.json is staged but its mode is strip", d.stdout + d.stderr)
        g = self.gate("git commit -m x", clone)
        self.assertEqual(g.returncode, 2, g.stderr)
        self.assertIn(".mcp.json", g.stderr)
        self.git_in(clone, "restore", "--staged", ".mcp.json")
        self.assertEqual(self.gate("git commit -m x", clone).returncode, 0)
        self.assertEqual(self.loome("doctor", cwd=clone).returncode, 0)

    def test_unmanaged_repo_is_not_checked(self):
        self.restore_ok(self.plain_clone())
        other = self.plain_clone("other")
        (other / ".mcp.json").write_text("{}\n")
        self.git_in(other, "add", ".mcp.json")
        self.assertEqual(self.loome("doctor", cwd=other).returncode, 0)
        self.assertEqual(self.gate("git commit -m x", other).returncode, 0)

    # --- hook managers --------------------------------------------------------

    def husky_clone(self, body="npm test\n") -> Path:
        clone = self.plain_clone("husky")
        (clone / ".husky/_").mkdir(parents=True)
        (clone / ".husky/pre-commit").write_text(body)
        self.git_in(clone, "add", ".husky/pre-commit")
        self.git_in(clone, "commit", "-qm", "husky")
        self.git_in(clone, "config", "core.hooksPath", ".husky/_")
        return clone

    def test_husky_line_is_merged_by_restore_and_never_committed(self):
        clone = self.husky_clone("#!/bin/sh\nexec npm test\n")
        self.restore_ok(clone)
        self.restore_ok(clone)
        text = (clone / ".husky/pre-commit").read_text()
        self.assertEqual(text.count("# loome"), 1)
        lines = text.splitlines()
        self.assertTrue(lines[1].endswith(" retention check --staged --repo . # loome"), lines)
        self.assertEqual(lines[2], "exec npm test")
        self.assertEqual(self.git_in(clone, "status", "--porcelain"), "")
        (clone / ".husky/pre-commit").write_text(text.replace("npm test", "npm test -- --ci"))
        self.git_in(clone, "commit", "-qa", "-m", "flag")
        self.assertNotIn("loome", self.git_in(clone, "show", "HEAD:.husky/pre-commit"))
        self.assertIn("--ci", self.git_in(clone, "show", "HEAD:.husky/pre-commit"))
        self.assertEqual(self.git_in(clone, "status", "--porcelain"), "")

    def test_hook_line_check_ignores_items_committed_earlier(self):
        clone = self.plain_clone("old")
        self.restore_ok(clone)
        (clone / ".mcp.json").write_text("{}\n")
        self.git_in(clone, "add", "-f", ".mcp.json")
        self.git_in(clone, "commit", "-qm", "old mistake")
        check = ("retention", "check", "--repo", ".")
        self.assertEqual(self.loome(*check, cwd=clone).returncode, 1)  # doctor's to report
        self.ok(self.loome(*check, "--staged", cwd=clone))  # never stalls later commits
        (clone / ".mcp.json").write_text('{"a": 1}\n')
        self.git_in(clone, "add", "-f", ".mcp.json")
        self.assertEqual(self.loome(*check, "--staged", cwd=clone).returncode, 1)

    def test_apply_command_merges_the_line_too(self):
        clone = self.husky_clone()
        self.restore_ok(clone)
        (clone / ".husky/pre-commit").write_text("npm test\n")
        self.git_in(clone, "add", ".husky/pre-commit")
        self.ok(self.loome("retention", "apply", "--repo", str(clone)))
        self.assertEqual((clone / ".husky/pre-commit").read_text().count("# loome"), 1)

    def test_lefthook_and_pre_commit_configs_get_a_note(self):
        clone = self.plain_clone("lh")
        (clone / "lefthook.yml").write_text("pre-commit:\n  commands:\n    t:\n      run: npm test\n")
        (clone / ".pre-commit-config.yaml").write_text("repos: []\n")
        self.git_in(clone, "add", ".")
        self.git_in(clone, "commit", "-qm", "hooks")
        out = self.restore_ok(clone).stdout
        self.assertIn("lefthook.yml is this repo's lefthook config", out)
        self.assertIn(".pre-commit-config.yaml is this repo's pre-commit config", out)
        self.assertEqual((clone / "lefthook.yml").read_text().count("loome"), 0)

    # --- person and machine overrides ----------------------------------------

    def controlled(self, name="ctl", retention=None) -> Path:
        return self.make_clone(self.tmp / name, servers={}, retention=retention)

    def modes(self, clone: Path) -> dict:
        fp = json.loads(self.ok(self.loome("fingerprint", "--repo", str(clone))).stdout)
        return fp["repos"][0]["retention"]

    def test_person_override_lowers_a_controlled_repo(self):
        clone = self.controlled()
        self.assertEqual(self.modes_after(clone)["agents-block"], "commit")
        person = self.make_person(servers={})
        self.write_json(person / "environments/local.json", {"retention": {"agents-block": "strip"}})
        self.restore_ok(clone, "--person", str(person))
        self.assertEqual(self.modes(clone)["agents-block"], "strip")
        self.assertIn("filter: loome", self.git_in(clone, "check-attr", "filter", "--", "AGENTS.md"))

    def modes_after(self, clone: Path) -> dict:
        self.restore_ok(clone)
        return self.modes(clone)

    def test_machine_override_lowers_and_survives_apply_and_check(self):
        clone = self.controlled()
        self.restore_ok(clone)
        self.write_json(self.home / ".loome/config/loome.json", {"retention": {"agents-block": "strip"}})
        self.ok(self.loome("retention", "apply", "--repo", str(clone)))
        self.assertIn("filter: loome", self.git_in(clone, "check-attr", "filter", "--", "AGENTS.md"))
        self.ok(self.loome("retention", "check", "--repo", str(clone)))
        self.assertEqual(self.modes(clone)["agents-block"], "strip")

    def test_override_cannot_raise_retention(self):
        clone = self.controlled(retention={"agents-block": "strip"})
        self.write_json(self.home / ".loome/config/loome.json", {"retention": {"agents-block": "commit"}})
        self.restore_ok(clone)
        self.assertEqual(self.modes(clone)["agents-block"], "strip")

    def test_override_with_a_disallowed_mode_is_refused(self):
        clone = self.controlled()
        self.write_json(self.home / ".loome/config/loome.json", {"retention": {"records": "commit"}})
        r = self.restore("--env", "local", "--repo", str(clone))
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("mode 'commit' not allowed", r.stderr)
