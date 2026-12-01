"""End-to-end retention: doctor and commit gate checks, hook-manager merging, person/machine overrides.

Every test uses a fake HOME (and the restore helpers of test_restore.py); nothing touches the real home.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_install import REPO, sh  # noqa: E402
from test_restore import RestoreTestCase  # noqa: E402

if str(REPO / "install") not in sys.path:
    sys.path.insert(0, str(REPO / "install"))
from loome_install import retention  # noqa: E402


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

    def test_lefthook_is_merged_by_restore_and_never_committed(self):
        clone = self.plain_clone("lh")
        (clone / "lefthook.yml").write_text("pre-commit:\n  commands:\n    t:\n      run: npm test\n")
        self.git_in(clone, "add", ".")
        self.git_in(clone, "commit", "-qm", "lefthook")
        out = self.restore_ok(clone).stdout
        self.assertNotIn("could not be merged", out)
        # Idempotent on rerun.
        self.restore_ok(clone)
        text = (clone / "lefthook.yml").read_text()
        self.assertEqual(text.count("loome: # loome"), 1)
        self.assertIn("retention check --staged --repo .", text)
        self.assertEqual(self.git_in(clone, "status", "--porcelain"), "")
        self.ok(self.loome("retention", "check", "--repo", str(clone)))
        # User edits commit cleanly while loome's lines stay stripped from HEAD.
        (clone / "lefthook.yml").write_text(text.replace("npm test", "npm test -- --ci"))
        self.git_in(clone, "commit", "-qa", "-m", "ci flag")
        committed = self.git_in(clone, "show", "HEAD:lefthook.yml")
        self.assertNotIn("loome", committed)
        self.assertIn("--ci", committed)
        self.assertEqual(self.git_in(clone, "status", "--porcelain"), "")
        # Uninstall removes the loome lines and leaves the file identical to HEAD.
        self.ok(self.loome("uninstall"))
        self.assertEqual((clone / "lefthook.yml").read_text(), committed)
        self.assertEqual(self.git_in(clone, "status", "--porcelain"), "")

    def test_lefthook_variants_jobs_and_missing_pre_commit(self):
        # pre-commit with jobs: list
        clone_jobs = self.plain_clone("lh-jobs")
        (clone_jobs / "lefthook.yaml").write_text("pre-commit:\n  jobs:\n    - run: npm run lint\n")
        self.git_in(clone_jobs, "add", ".")
        self.git_in(clone_jobs, "commit", "-qm", "jobs")
        self.restore_ok(clone_jobs)
        text = (clone_jobs / "lefthook.yaml").read_text()
        self.assertIn("    - name: loome # loome\n", text)
        self.assertEqual(self.git_in(clone_jobs, "status", "--porcelain"), "")
        # lefthook without a pre-commit section yet (and without trailing newline)
        clone_add = self.plain_clone("lh-add")
        (clone_add / ".lefthook.yml").write_text("pre-push:\n  commands:\n    t:\n      run: npm test")
        self.git_in(clone_add, "add", ".")
        self.git_in(clone_add, "commit", "-qm", "pre-push")
        self.restore_ok(clone_add)
        text = (clone_add / ".lefthook.yml").read_text()
        self.assertIn("pre-commit: # loome\n", text)
        self.assertEqual(self.git_in(clone_add, "status", "--porcelain"), "")

    def test_pre_commit_is_merged_and_never_committed(self):
        for name, indent in (("pc-indented", "  "), ("pc-zero", "")):
            with self.subTest(name=name):
                clone = self.plain_clone(name)
                original = (
                    "repos:\n"
                    f"{indent}- repo: https://github.com/pre-commit/pre-commit-hooks\n"
                    f"{indent}  rev: v4.5.0\n"
                    f"{indent}  hooks:\n"
                    f"{indent}    - id: trailing-whitespace\n"
                )
                (clone / ".pre-commit-config.yaml").write_text(original)
                self.git_in(clone, "add", ".")
                self.git_in(clone, "commit", "-qm", "pre-commit")
                out = self.restore_ok(clone).stdout
                self.assertNotIn("could not be merged", out)
                self.restore_ok(clone)  # idempotent
                text = (clone / ".pre-commit-config.yaml").read_text()
                self.assertEqual(text.count("- id: loome-retention # loome"), 1)
                self.assertIn(f"{indent}- repo: local # loome\n", text)
                self.assertIn("pass_filenames: false # loome", text)
                self.assertIn("always_run: true # loome", text)
                self.assertEqual(self.git_in(clone, "status", "--porcelain"), "")
                self.ok(self.loome("retention", "check", "--repo", str(clone)))
                # Edit the user's hook and commit: loome's block stays out of HEAD.
                (clone / ".pre-commit-config.yaml").write_text(text.replace("v4.5.0", "v4.6.0"))
                self.git_in(clone, "commit", "-qa", "-m", "bump rev")
                committed = self.git_in(clone, "show", "HEAD:.pre-commit-config.yaml")
                self.assertNotIn("loome", committed)
                self.assertIn("v4.6.0", committed)
                self.assertEqual(self.git_in(clone, "status", "--porcelain"), "")
                self.ok(self.loome("uninstall"))
                self.assertEqual((clone / ".pre-commit-config.yaml").read_text(), committed)

    def test_unsupported_yaml_hook_configs_fall_back_to_note(self):
        clone = self.plain_clone("lh-flow")
        (clone / "lefthook.yml").write_text("pre-commit:\n  commands: {}\n")
        (clone / ".pre-commit-config.yaml").write_text("repos: []\n")
        self.git_in(clone, "add", ".")
        self.git_in(clone, "commit", "-qm", "flow hooks")
        out = self.restore_ok(clone).stdout
        self.assertIn("lefthook.yml is this repo's lefthook config; loome's check could not be merged", out)
        self.assertIn(".pre-commit-config.yaml is this repo's pre-commit config; loome's check could not be merged", out)
        self.assertEqual((clone / "lefthook.yml").read_text(), "pre-commit:\n  commands: {}\n")
        self.assertEqual((clone / ".pre-commit-config.yaml").read_text(), "repos: []\n")
        self.ok(self.loome("retention", "check", "--repo", str(clone)))

    def test_yaml_edge_cases_and_fallback_strips_stale_lines(self):
        # 1. CRLF round-trip and pre-commit without commands/jobs (only parallel: true)
        clone_crlf = self.plain_clone("lh-crlf")
        orig_crlf = "pre-commit:\r\n  parallel: true\r\n"
        (clone_crlf / "lefthook.yml").write_bytes(orig_crlf.encode("utf-8"))
        self.git_in(clone_crlf, "add", ".")
        self.git_in(clone_crlf, "commit", "-qm", "crlf")
        self.restore_ok(clone_crlf)
        merged_bytes = (clone_crlf / "lefthook.yml").read_bytes()
        self.assertIn(b"commands: # loome\r\n", merged_bytes)
        self.assertEqual(self.git_in(clone_crlf, "status", "--porcelain"), "")
        self.ok(self.loome("uninstall"))
        self.assertEqual((clone_crlf / "lefthook.yml").read_bytes(), orig_crlf.encode("utf-8"))

        # 2. .pre-commit-config.yaml without repos: key (after leading --- # comment)
        clone_no_repos = self.plain_clone("pc-norepos")
        orig_pc = "--- # config\ndefault_stages: [pre-commit]\n"
        (clone_no_repos / ".pre-commit-config.yaml").write_text(orig_pc)
        self.git_in(clone_no_repos, "add", ".")
        self.git_in(clone_no_repos, "commit", "-qm", "no repos")
        self.restore_ok(clone_no_repos)
        pc_text = (clone_no_repos / ".pre-commit-config.yaml").read_text()
        self.assertTrue(pc_text.startswith("--- # config\nrepos: # loome\n"), pc_text)
        self.assertEqual(self.git_in(clone_no_repos, "status", "--porcelain"), "")

        # 3. Stale # loome lines stripped when a previously-merged config becomes unmergeable
        clone_stale = self.plain_clone("lh-stale")
        (clone_stale / "lefthook.yml").write_text("pre-commit:\n  commands:\n    t:\n      run: npm test\n")
        self.git_in(clone_stale, "add", ".")
        self.git_in(clone_stale, "commit", "-qm", "init lh")
        self.restore_ok(clone_stale)
        self.assertIn("# loome", (clone_stale / "lefthook.yml").read_text())
        # User adds their own `loome:` command alongside existing `# loome` lines on disk.
        current = (clone_stale / "lefthook.yml").read_text()
        (clone_stale / "lefthook.yml").write_text(current + "    loome:\n      run: echo custom\n")
        out = self.ok(self.loome("retention", "apply", "--repo", str(clone_stale))).stdout
        self.assertIn("could not be merged", out)
        # Old # loome lines were stripped so they cannot leak into commits.
        self.assertNotIn("# loome", (clone_stale / "lefthook.yml").read_text())

        # 4. Unsafe YAML shapes (next-line flow, merge key <<:, tabs, multi-doc, existing id)
        for manager, sample in (
            ("lefthook", "pre-commit:\n  commands:\n    { lint: { run: npm test } }\n"),
            ("lefthook", "pre-commit:\n  <<: *base\n  parallel: true\n"),
            ("lefthook", "pre-commit:\n\tcommands:\n\t\tt:\n\t\t\trun: npm test\n"),
            ("lefthook", "---\npre-commit:\n  commands:\n    a:\n      run: x\n---\nother: 1\n"),
            ("lefthook", "null\n"),
            ("pre-commit", "repos:\n  - repo: local\n    hooks:\n      - id: loome-retention\n"),
        ):
            with self.subTest(manager=manager, sample=sample[:30]):
                merged, reason = retention.merge_yaml_text(sample, manager, "echo check")
                self.assertIsNone(merged)
                self.assertTrue(reason)

        # 5. Commit gate blocks if someone bypasses filter and stages a # loome line in YAML config
        clone_gate = self.plain_clone("pc-gate")
        (clone_gate / ".pre-commit-config.yaml").write_text(
            "repos:\n  - repo: https://example.invalid/hooks\n    rev: v1\n    hooks:\n      - id: x\n"
        )
        self.git_in(clone_gate, "add", ".")
        self.git_in(clone_gate, "commit", "-qm", "pc")
        self.restore_ok(clone_gate)
        # Force a raw blob with `# loome` into the index (bypassing the clean filter).
        raw_blob = (clone_gate / ".pre-commit-config.yaml").read_text()
        oid = subprocess.run(
            ["git", "-C", str(clone_gate), "hash-object", "-w", "--stdin"],
            input=raw_blob, capture_output=True, text=True, env=self.env, check=True,
        ).stdout.strip()
        self.git_in(clone_gate, "update-index", "--cacheinfo", f"100644,{oid},.pre-commit-config.yaml")
        g = self.gate("git commit -m leak", clone_gate)
        self.assertEqual(g.returncode, 2, g.stderr)
        self.assertIn(".pre-commit-config.yaml", g.stderr)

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
