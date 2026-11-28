"""The recorded install source: only commits to installed groups change it.

Fake HOME; the source is a git checkout of the test's private source copy.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_install import LoomeTestCase, sh  # noqa: E402


class SourceInfoTests(LoomeTestCase):
    def setUp(self):
        super().setUp()
        sh(self.source, "git", "init", "-q", env=self.env)
        sh(self.source, "git", "config", "user.email", "test@example.invalid", env=self.env)
        sh(self.source, "git", "config", "user.name", "loome test", env=self.env)
        self.commit("init")

    def commit(self, message: str, path: str | None = None) -> str:
        if path:
            target = self.source / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"{message}\n")
        sh(self.source, "git", "add", "-A", env=self.env)
        sh(self.source, "git", "commit", "-q", "--allow-empty", "-m", message, env=self.env)
        return sh(self.source, "git", "rev-parse", "HEAD", env=self.env).stdout.strip()

    def installed(self) -> tuple[dict, str]:
        """(ledger source, fingerprint digest) after a fresh user install."""
        self.ok(self.install_user())
        source = self.ledger(self.home / ".loome")["source"]
        fp = self.ok(self.loome("fingerprint", script=self.home / ".loome/install/loome.py"))
        return source, json.loads(fp.stdout)["digest"]

    def test_dev_only_commits_keep_the_source_and_fingerprint(self):
        base = sh(self.source, "git", "rev-parse", "HEAD", env=self.env).stdout.strip()
        source, digest = self.installed()
        self.assertEqual(source, {"commit": base, "dirty": False})
        self.commit("dev one", "dev/notes.md")
        self.commit("dev two", "docs/notes.md")
        self.assertEqual(self.installed(), (source, digest))

    def test_a_commit_to_installed_source_changes_them(self):
        source, digest = self.installed()
        new = self.commit("core change", "core/notes.md")
        source2, digest2 = self.installed()
        self.assertEqual(source2, {"commit": new, "dirty": False})
        self.assertNotEqual(digest2, digest)

    def test_uncommitted_installed_change_is_dirty(self):
        base = sh(self.source, "git", "rev-parse", "HEAD", env=self.env).stdout.strip()
        (self.source / "core/notes.md").write_text("draft\n")
        self.ok(self.install_user())
        self.assertEqual(self.ledger(self.home / ".loome")["source"], {"commit": base, "dirty": True})

    def test_files_install_never_copies_do_not_make_it_dirty(self):
        (self.source / "core/.DS_Store").write_text("x\n")
        self.ok(self.install_user())
        self.assertFalse(self.ledger(self.home / ".loome")["source"]["dirty"])


class SourceInfoEdgeTests(LoomeTestCase):
    def info(self, path: Path) -> dict:
        sys.path.insert(0, str(self.source / "install"))
        self.addCleanup(sys.path.remove, str(self.source / "install"))
        from loome_install.installer import source_info
        return source_info(path)

    def test_not_a_git_checkout(self):
        self.assertEqual(self.info(self.outside), {"commit": None, "dirty": False})

    def test_head_is_the_fallback_when_no_commit_touches_the_groups(self):
        repo = self.git_init(self.tmp / "bare-history")
        (repo / "README.md").write_text("x\n")
        sh(repo, "git", "add", "-A", env=self.env)
        sh(repo, "git", "commit", "-qm", "only a readme", env=self.env)
        head = sh(repo, "git", "rev-parse", "HEAD", env=self.env).stdout.strip()
        self.assertEqual(self.info(repo), {"commit": head, "dirty": False})


if __name__ == "__main__":
    unittest.main()
