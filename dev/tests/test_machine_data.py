"""doctor flags machine-only data: not recoverable when only here, an error when git tracks it
where it would be committed or synced (fake HOME and CODEX_HOME)."""

from __future__ import annotations

import os
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_install import LoomeTestCase, sh  # noqa: E402


class MachineDataTests(LoomeTestCase):
    def setUp(self):
        super().setUp()
        self.env["CODEX_HOME"] = str(self.home / ".codex")

    def test_a_store_only_on_this_machine_is_flagged_until_exported(self):
        self.ok(self.install_user())
        self.assertNotIn("cannot be recovered", self.ok(self.loome("doctor")).stdout)
        db = self.home / ".loome/local/data/loome.db"
        db.parent.mkdir(parents=True)
        db.write_bytes(b"SQLite format 3\0" + b"x" * 100)
        proc = self.ok(self.loome("doctor"))  # a warning, not a problem
        self.assertIn("exists only on this machine and cannot be recovered", proc.stdout)
        self.assertIn("data export --include-private", proc.stdout)
        export = db.parent / "loome.jsonl"
        export.write_text("{}\n")
        later = time.time() + 5
        os.utime(export, (later, later))
        self.assertNotIn("cannot be recovered", self.ok(self.loome("doctor")).stdout)
        wal = db.with_name("loome.db-wal")  # newer writes still in the log: flagged again
        wal.write_bytes(b"x")
        os.utime(wal, (later + 5, later + 5))
        self.assertIn("cannot be recovered", self.ok(self.loome("doctor")).stdout)

    def test_tracked_local_data_in_a_repo_install_is_a_problem(self):
        self.ok(self.install_repo())
        local = self.repo / ".loome/local/data/loome.db"
        local.parent.mkdir(parents=True)
        local.write_bytes(b"x")
        self.git("add", "-f", ".loome/local/data/loome.db")
        proc = self.loome("doctor", "--repo", str(self.repo))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("machine-only data is tracked by git and would be committed: "
                      ".loome/local/data/loome.db", proc.stdout)

    def test_machine_only_files_in_the_env_repo_are_a_problem(self):
        self.ok(self.install_user())
        person = self.git_init(self.tmp / "env")
        (person / "skills").mkdir()
        self.ok(self.loome("restore", "--env", "local", "--person", str(person)))
        self.ok(self.loome("doctor"))
        (person / "skills/cache.db").write_bytes(b"x")
        sh(person, "git", "add", "skills/cache.db", env=self.env)
        proc = self.loome("doctor")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("tracks machine-only data, which syncing would copy", proc.stdout)
        self.assertIn("skills/cache.db", proc.stdout)


if __name__ == "__main__":
    unittest.main()
