"""The AGENTS.md block: on in a new install's config, switchable off, stateless, idempotent.

Every test runs the real command line against a fake HOME and throwaway git
repositories (see test_install.LoomeTestCase).
"""

from __future__ import annotations

import json
import os
import unittest
from pathlib import Path

from test_install import LoomeTestCase

REPO_BLOCK = ("<!-- loome -->\nThis environment uses loome. Before starting a task, read "
              "`.loome/core/router.md` and follow it: it holds the always-on rules and says "
              "which skill to use for what (to read or control flows with the CLI, use the "
              "`controlling-flows` skill).\n<!-- /loome -->\n")
USER_BLOCK = REPO_BLOCK.replace("`.loome/core/router.md`", "`~/.loome/core/router.md`")


class AgentsMdTests(LoomeTestCase):
    def start_off(self, install):
        """A first install (block on from the template), then switched off and reinstalled."""
        self.ok(install())
        root = (self.repo / ".loome") if install == self.install_repo else (self.home / ".loome")
        self.enable(root, on=False)
        self.ok(install())

    def enable(self, root: Path, on=True):
        cfg = root / "config/loome.json"
        data = json.loads(cfg.read_text())
        data["agents_md"] = on
        cfg.write_text(json.dumps(data) + "\n")

    def test_on_in_the_template_and_written_by_a_fresh_install(self):
        template = json.loads((Path(__file__).resolve().parents[2] / "install/templates/config/loome.json").read_text())
        self.assertIs(template["agents_md"], True)
        (self.repo / "AGENTS.md").write_text("# Rules\n")
        self.ok(self.install_repo())
        self.assertEqual((self.repo / "AGENTS.md").read_text(), "# Rules\n\n" + REPO_BLOCK)
        self.assertIn("controlling-flows", REPO_BLOCK)
        self.ok(self.install_user())
        self.assertEqual((self.home / ".claude/CLAUDE.md").read_text(), USER_BLOCK)
        self.assertEqual((self.home / ".codex/AGENTS.md").read_text(), USER_BLOCK)

    def test_existing_config_without_the_key_stays_off(self):
        (self.repo / "AGENTS.md").write_text("# Rules\n")
        self.start_off(self.install_repo)
        cfg = self.repo / ".loome/config/loome.json"
        cfg.write_text('{"schema": 1, "state_root": null}\n')
        self.ok(self.install_repo())
        self.assertEqual((self.repo / "AGENTS.md").read_text(), "# Rules\n")
        self.start_off(self.install_user)
        (self.home / ".loome/config/loome.json").write_text('{"schema": 1, "state_root": null}\n')
        self.ok(self.install_user())
        self.assertFalse((self.home / ".codex/AGENTS.md").exists())

    def test_repo_block_added_kept_and_removed(self):
        (self.repo / "AGENTS.md").write_text("# Rules\n\nKeep me.\n")
        self.start_off(self.install_repo)
        self.enable(self.repo / ".loome")
        r = self.ok(self.install_repo())
        self.assertIn("AGENTS.md: <!-- loome --> block", r.stdout)
        self.assertEqual((self.repo / "AGENTS.md").read_text(),
                         "# Rules\n\nKeep me.\n\n" + REPO_BLOCK)
        # The router the block links to is installed.
        self.assertTrue((self.repo / ".loome/core/router.md").is_file())
        before = self.snapshot(self.repo)
        self.assertIn("0 change(s)", self.ok(self.install_repo()).stdout)
        self.assertEqual(before, self.snapshot(self.repo))
        self.ok(self.loome("doctor", cwd=self.repo))
        # Turning it off removes exactly the block.
        self.enable(self.repo / ".loome", on=False)
        self.ok(self.install_repo())
        self.assertEqual((self.repo / "AGENTS.md").read_text(), "# Rules\n\nKeep me.\n")

    def test_block_in_place_survives_user_edits_after_it(self):
        (self.repo / "AGENTS.md").write_text("# Rules\n")
        self.ok(self.install_repo())
        self.enable(self.repo / ".loome")
        self.ok(self.install_repo())
        path = self.repo / "AGENTS.md"
        path.write_text(path.read_text() + "\nMore rules.\n")
        before = path.read_text()
        self.ok(self.install_repo())
        self.assertEqual(path.read_text(), before)
        self.ok(self.loome("uninstall", "--repo", str(self.repo)))
        self.assertEqual(path.read_text(), "# Rules\n\nMore rules.\n")

    def test_deleted_block_is_regenerated_and_doctor_reports_it(self):
        (self.repo / "AGENTS.md").write_text("# Rules\n")
        self.ok(self.install_repo())
        self.enable(self.repo / ".loome")
        self.ok(self.install_repo())
        (self.repo / "AGENTS.md").write_text("# Rules\n")
        d = self.loome("doctor", cwd=self.repo)
        self.assertEqual(d.returncode, 1)
        self.assertIn("pointer missing: AGENTS.md: <!-- loome --> block", d.stdout)
        self.ok(self.install_repo())
        self.assertEqual((self.repo / "AGENTS.md").read_text(), "# Rules\n\n" + REPO_BLOCK)

    def test_edited_block_is_replaced(self):
        self.ok(self.install_repo())
        self.enable(self.repo / ".loome")
        self.ok(self.install_repo())
        path = self.repo / "AGENTS.md"
        self.assertEqual(path.read_text(), REPO_BLOCK)  # created when missing
        path.write_text("<!-- loome -->\nold text\n<!-- /loome -->\n# Mine\n")
        d = self.loome("doctor", cwd=self.repo)
        self.assertEqual(d.returncode, 1)
        self.assertIn("pointer stale", d.stdout)
        self.ok(self.install_repo())
        self.assertEqual(path.read_text(), "# Mine\n\n" + REPO_BLOCK)
        # Uninstall removes a file that held nothing but the block.
        path.write_text(REPO_BLOCK)
        self.ok(self.loome("uninstall", "--repo", str(self.repo)))
        self.assertFalse(path.exists())

    def test_claude_md_only_when_separate(self):
        self.ok(self.install_repo())
        self.enable(self.repo / ".loome")
        # No CLAUDE.md: never created (the host reads AGENTS.md instead).
        self.ok(self.install_repo())
        self.assertFalse((self.repo / "CLAUDE.md").exists())
        # A CLAUDE.md that imports AGENTS.md already gets the block from there.
        (self.repo / "CLAUDE.md").write_text("@AGENTS.md\n")
        self.ok(self.install_repo())
        self.assertEqual((self.repo / "CLAUDE.md").read_text(), "@AGENTS.md\n")
        # A separate CLAUDE.md gets its own block.
        (self.repo / "CLAUDE.md").write_text("# Claude rules\n")
        self.ok(self.install_repo())
        self.assertEqual((self.repo / "CLAUDE.md").read_text(), "# Claude rules\n\n" + REPO_BLOCK)
        # A CLAUDE.md symlinked to AGENTS.md is left alone; AGENTS.md has the block.
        (self.repo / "CLAUDE.md").unlink()
        os.symlink("AGENTS.md", self.repo / "CLAUDE.md")
        self.ok(self.install_repo())
        self.assertEqual((self.repo / "AGENTS.md").read_text(), REPO_BLOCK)
        self.ok(self.loome("doctor", cwd=self.repo))

    def test_symlinked_agents_md_blocks(self):
        (self.repo / "RULES.md").write_text("# Rules\n")
        self.start_off(self.install_repo)
        os.symlink("RULES.md", self.repo / "AGENTS.md")
        self.enable(self.repo / ".loome")
        r = self.install_repo()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("AGENTS.md: is a symlink", r.stdout + r.stderr)
        self.assertEqual((self.repo / "RULES.md").read_text(), "# Rules\n")

    def test_unmatched_marker_blocks(self):
        self.start_off(self.install_repo)
        (self.repo / "AGENTS.md").write_text("# Rules\n<!-- loome -->\nhalf\n")
        self.enable(self.repo / ".loome")
        r = self.install_repo()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("unmatched", r.stdout + r.stderr)

    def test_user_scope_writes_host_rules_files(self):
        codex_home = self.tmp / "codex-home"
        env = dict(self.env, CODEX_HOME=str(codex_home))
        self.ok(self.loome("install", env=env))
        (self.home / ".claude").mkdir(exist_ok=True)
        (self.home / ".claude/CLAUDE.md").write_text("# Personal\n")
        self.enable(self.home / ".loome")
        self.ok(self.loome("install", env=env))
        self.assertEqual((self.home / ".claude/CLAUDE.md").read_text(),
                         "# Personal\n\n" + USER_BLOCK)
        self.assertEqual((codex_home / "AGENTS.md").read_text(), USER_BLOCK)
        self.assertFalse((self.home / ".codex/AGENTS.md").exists())
        before = self.snapshot(self.home), self.snapshot(codex_home)
        self.ok(self.loome("install", env=env))
        self.assertEqual(before, (self.snapshot(self.home), self.snapshot(codex_home)))
        self.ok(self.loome("uninstall", env=env))
        self.assertEqual((self.home / ".claude/CLAUDE.md").read_text(), "# Personal\n")
        self.assertFalse((codex_home / "AGENTS.md").exists())

    def test_uninstall_then_install_is_byte_identical(self):
        (self.repo / "AGENTS.md").write_text("# Rules\n")
        self.ok(self.install_repo())
        self.enable(self.repo / ".loome")
        self.ok(self.install_repo())
        before = (self.repo / "AGENTS.md").read_bytes()
        self.ok(self.loome("uninstall", "--repo", str(self.repo)))
        self.assertEqual((self.repo / "AGENTS.md").read_text(), "# Rules\n")
        self.ok(self.install_repo())  # config/ was kept, so the block comes back
        self.assertEqual((self.repo / "AGENTS.md").read_bytes(), before)

    def test_stale_block_next_to_current_one(self):
        self.ok(self.install_repo())
        self.enable(self.repo / ".loome")
        path = self.repo / "AGENTS.md"
        path.write_text("# R\n\n<!-- loome -->\nold\n<!-- /loome -->\n\n" + REPO_BLOCK)
        self.ok(self.install_repo())
        self.assertEqual(path.read_text(), "# R\n\n" + REPO_BLOCK)
        before = path.read_bytes()
        self.ok(self.install_repo())
        self.assertEqual(path.read_bytes(), before)
        self.ok(self.loome("doctor", cwd=self.repo))

    def test_duplicate_blocks_are_reported_and_merged(self):
        self.ok(self.install_repo())
        self.enable(self.repo / ".loome")
        path = self.repo / "AGENTS.md"
        path.write_text(REPO_BLOCK + "\nx\n\n" + REPO_BLOCK)
        d = self.loome("doctor", cwd=self.repo)
        self.assertEqual(d.returncode, 1, d.stdout)
        self.ok(self.install_repo())
        self.assertEqual(path.read_text(), "\nx\n\n" + REPO_BLOCK)

    def test_crlf_file_keeps_its_line_endings(self):
        path = self.repo / "AGENTS.md"
        path.write_bytes(b"# R\r\nline\r\n")
        self.ok(self.install_repo())
        self.enable(self.repo / ".loome")
        self.ok(self.install_repo())
        data = path.read_bytes()
        self.assertEqual(data, b"# R\r\nline\r\n\r\n" + REPO_BLOCK.replace("\n", "\r\n").encode())
        self.assertIn("0 change(s)", self.ok(self.install_repo()).stdout)
        self.ok(self.loome("doctor", cwd=self.repo))
        self.ok(self.loome("uninstall", "--repo", str(self.repo)))
        self.assertEqual(path.read_bytes(), b"# R\r\nline\r\n")

    def test_non_utf8_rules_file(self):
        self.start_off(self.install_user)
        gbk = b"# \xc4\xe3\xba\xc3\n"
        (self.home / ".claude/CLAUDE.md").write_bytes(gbk)
        self.ok(self.install_user())  # off: the file is never read
        self.enable(self.home / ".loome")
        r = self.install_user()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("is not UTF-8", r.stdout + r.stderr)
        self.assertEqual((self.home / ".claude/CLAUDE.md").read_bytes(), gbk)

    def test_inline_marker_mention_is_not_a_conflict(self):
        path = self.repo / "AGENTS.md"
        path.write_text("Markers are `<!-- loome -->` and `<!-- /loome -->`.\n")
        self.ok(self.install_repo())
        self.enable(self.repo / ".loome")
        self.ok(self.install_repo())
        self.assertTrue(path.read_text().endswith(REPO_BLOCK))

    def test_bad_config_value_stops(self):
        self.ok(self.install_repo())
        (self.repo / ".loome/config/loome.json").write_text('{"schema": 1, "agents_md": "yes"}\n')
        r = self.install_repo()
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("agents_md must be true or false", r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
