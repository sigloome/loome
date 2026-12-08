"""End-to-end tests for `loome migrate layout` (backup first, approval required).

Every test runs against a fake HOME and throwaway repos; nothing touches the real home.
"""

from __future__ import annotations

import io
import json
import os
import stat
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "install"))

from loome_install import layout_migrate  # noqa: E402
from loome_install.common import Scope  # noqa: E402
from test_install import LoomeTestCase  # noqa: E402


class LayoutMigrateTests(LoomeTestCase):
    def make_legacy_user_install(self) -> Path:
        """Create a real user install, then downgrade its ledger to the legacy pre-stateless-pointers format."""
        self.ok(self.install_user())
        root = self.home / ".loome"
        led = json.loads((root / "install-ledger.json").read_text(encoding="utf-8"))
        # Legacy 2026-11-27 format carried a `pointers` list and schema 0.
        led["schema"] = 0
        led["pointers"] = [{"kind": "symlink", "path": ".agents/skills/loome-doctor", "written": True}]
        (root / "install-ledger.json").write_text(json.dumps(led, indent=2) + "\n", encoding="utf-8")
        # Plant a user-owned config edit and a 0600 secrets.env to verify neither is harmed or leaked.
        # The edit keeps the installed keys (dropping `agents_md` would turn the written blocks stale).
        cfg_path = root / "config" / "loome.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg_path.write_text(json.dumps({**cfg, "custom": True}) + "\n", encoding="utf-8")
        secrets = root / "secrets.env"
        secrets.write_text("TOP_SECRET=do-not-copy\n", encoding="utf-8")
        os.chmod(secrets, 0o600)
        return root

    def test_current_layout_is_noop_with_no_backup(self):
        self.ok(self.install_user())
        r = self.ok(self.loome("migrate", "layout", "--user", "--json"))
        data = json.loads(r.stdout)
        self.assertEqual(data["status"], "up-to-date")
        self.assertIsNone(data["backup"])
        self.assertFalse((self.home / ".loome" / "local" / "backups").exists())

    def test_missing_ledger_exits_2(self):
        r = self.loome("migrate", "layout", "--user")
        self.assertEqual(r.returncode, 2)
        self.assertIn("no install ledger", r.stderr)

    def test_legacy_ledger_blocks_doctor_with_migration_hint(self):
        self.make_legacy_user_install()
        r = self.loome("doctor", "--user")
        self.assertEqual(r.returncode, 2)
        self.assertIn("unsupported ledger format", r.stderr)
        self.assertIn("loome migrate layout", r.stderr)

    def test_dry_run_shows_plan_and_changes_nothing(self):
        root = self.make_legacy_user_install()
        before = (root / "install-ledger.json").read_bytes()
        r = self.ok(self.loome("migrate", "layout", "--user", "--dry-run"))
        self.assertIn("v1-drop-ledger-pointers", r.stdout)
        self.assertIn("dry run: nothing was backed up or changed", r.stdout)
        self.assertEqual((root / "install-ledger.json").read_bytes(), before)
        self.assertFalse((root / "local" / "backups").exists())
        rj = self.ok(self.loome("migrate", "layout", "--user", "--dry-run", "--json"))
        self.assertIsNone(json.loads(rj.stdout)["backup"])

    def test_non_interactive_without_approve_exits_1_and_changes_nothing(self):
        root = self.make_legacy_user_install()
        before = (root / "install-ledger.json").read_bytes()
        r = self.loome("migrate", "layout", "--user")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("approval required", r.stdout)
        self.assertIn("--approve", r.stdout)
        self.assertEqual((root / "install-ledger.json").read_bytes(), before)
        self.assertFalse((root / "local" / "backups").exists())

    def test_interactive_decline_and_approve(self):
        root = self.make_legacy_user_install()
        before = (root / "install-ledger.json").read_bytes()
        scope = Scope("user", self.home, root)
        buf = io.StringIO()
        rc = layout_migrate.run(scope, dry_run=False, approve=False, backup_dir=None,
                                as_json=False, out=buf, confirm=lambda _msg: False)
        self.assertEqual(rc, 1)
        self.assertIn("cancelled", buf.getvalue())
        self.assertEqual((root / "install-ledger.json").read_bytes(), before)
        self.assertFalse((root / "local" / "backups").exists())

        buf2 = io.StringIO()
        rc2 = layout_migrate.run(scope, dry_run=False, approve=False, backup_dir=None,
                                 as_json=False, out=buf2, confirm=lambda _msg: True)
        self.assertEqual(rc2, 0, buf2.getvalue())
        self.assertIn("migrated to schema 1", buf2.getvalue())
        self.assertTrue((root / "local" / "backups").is_dir())
        after = json.loads((root / "install-ledger.json").read_text(encoding="utf-8"))
        self.assertEqual(after["schema"], 1)
        self.assertNotIn("pointers", after)

    def test_approve_backs_up_first_then_migrates_and_keeps_secrets_safe(self):
        root = self.make_legacy_user_install()
        before_bytes = (root / "install-ledger.json").read_bytes()
        r = self.ok(self.loome("migrate", "layout", "--user", "--approve", "--json"))
        data = json.loads(r.stdout)
        self.assertEqual(data["status"], "applied")
        self.assertEqual(data["applied"], ["v1-drop-ledger-pointers"])
        bdir = Path(data["backup"])
        self.assertTrue(bdir.is_dir())
        self.assertEqual(stat.S_IMODE(bdir.stat().st_mode), 0o700)
        # Backup holds exact pre-migration ledger and skips secrets.env.
        self.assertEqual((bdir / "install" / "install-ledger.json").read_bytes(), before_bytes)
        self.assertFalse((bdir / "install" / "secrets.env").exists())
        manifest = json.loads((bdir / "backup-manifest.json").read_text(encoding="utf-8"))
        self.assertIn("secrets.env", manifest["skipped"])
        self.assertEqual(manifest["from_schema"], 0)
        self.assertEqual(manifest["target_schema"], 1)
        # User files and secrets.env stayed untouched in place.
        self.assertEqual((root / "secrets.env").read_text(encoding="utf-8"), "TOP_SECRET=do-not-copy\n")
        self.assertEqual(stat.S_IMODE((root / "secrets.env").stat().st_mode), 0o600)
        self.assertTrue(json.loads((root / "config" / "loome.json").read_text())["custom"])
        # Migrated ledger is schema 1 without `pointers`, and doctor / install work again.
        after = json.loads((root / "install-ledger.json").read_text(encoding="utf-8"))
        self.assertEqual(after["schema"], 1)
        self.assertNotIn("pointers", after)
        self.ok(self.loome("doctor", "--user"))
        self.ok(self.install_user())
        # Rerunning migrate layout is now a clean no-op.
        r2 = self.ok(self.loome("migrate", "layout", "--user", "--json"))
        self.assertEqual(json.loads(r2.stdout)["status"], "up-to-date")

    def test_dict_files_format_migrates_and_bad_files_fails_in_plan(self):
        root = self.make_legacy_user_install()
        led_path = root / "install-ledger.json"
        led = json.loads(led_path.read_text(encoding="utf-8"))
        led["files"] = {e["path"]: {k: v for k, v in e.items() if k != "path"} for e in led["files"]}
        led_path.write_text(json.dumps(led, indent=2) + "\n", encoding="utf-8")
        self.ok(self.loome("migrate", "layout", "--user", "--approve"))
        self.ok(self.loome("doctor", "--user"))

        # Malformed `files` fails during --dry-run / plan with zero backup written.
        root2 = self.make_legacy_user_install()
        bad = json.loads((root2 / "install-ledger.json").read_text(encoding="utf-8"))
        bad["files"] = "not-a-list"
        (root2 / "install-ledger.json").write_text(json.dumps(bad) + "\n", encoding="utf-8")
        r = self.loome("migrate", "layout", "--user", "--dry-run")
        self.assertEqual(r.returncode, 2)
        self.assertIn("must be a list or mapping", r.stderr)

    def test_backup_dir_safety_checks(self):
        root = self.make_legacy_user_install()
        # 1. Symlink --backup-dir is refused before .resolve().
        real_empty = self.tmp / "real-empty"
        real_empty.mkdir()
        link = self.tmp / "backup-link"
        os.symlink(real_empty, link)
        r_link = self.loome("migrate", "layout", "--user", "--backup-dir", str(link), "--approve")
        self.assertEqual(r_link.returncode, 2)
        self.assertIn("symlink", r_link.stderr)
        # 2. Non-empty directory is refused.
        non_empty = self.tmp / "non-empty"
        non_empty.mkdir()
        (non_empty / "keep.txt").write_text("x\n")
        r_ne = self.loome("migrate", "layout", "--user", "--backup-dir", str(non_empty), "--approve")
        self.assertEqual(r_ne.returncode, 2)
        self.assertIn("not empty", r_ne.stderr)
        # 3. Install root, its parent, or a path inside root outside local/ are refused.
        for bad in (root, self.home, root / "outside-local-backup"):
            r = self.loome("migrate", "layout", "--user", "--backup-dir", str(bad), "--approve")
            self.assertEqual(r.returncode, 2, (bad, r.stdout, r.stderr))
        # 4. Multi-level non-existent path inside a git repo (unignored) is refused.
        nested_in_repo = self.repo / "deep" / "nested" / "backup"
        r_nested = self.loome("migrate", "layout", "--user", "--backup-dir", str(nested_in_repo), "--approve")
        self.assertEqual(r_nested.returncode, 2)
        self.assertIn("not git-ignored", r_nested.stderr)

    def test_repo_scope_and_custom_backup_dir(self):
        self.ok(self.install_repo())
        led_path = self.repo / ".loome" / "install-ledger.json"
        led = json.loads(led_path.read_text(encoding="utf-8"))
        led["pointers"] = []
        led_path.write_text(json.dumps(led, indent=2) + "\n", encoding="utf-8")
        # Backup inside tracked repo directory (both direct and nested) is refused.
        for bad_dir in (self.repo / "unignored-backup", self.repo / "a" / "b" / "unignored-backup"):
            r_bad = self.loome("migrate", "layout", "--repo", str(self.repo),
                               "--backup-dir", str(bad_dir), "--approve")
            self.assertEqual(r_bad.returncode, 2)
            self.assertIn("not git-ignored", r_bad.stderr)
        # Backup outside repo succeeds and migrates cleanly.
        good_dir = self.tmp / "repo-backup"
        self.ok(self.loome("migrate", "layout", "--repo", str(self.repo),
                           "--backup-dir", str(good_dir), "--approve"))
        self.assertTrue((good_dir / "backup-manifest.json").is_file())
        self.assertNotIn("pointers", json.loads(led_path.read_text(encoding="utf-8")))
        self.ok(self.loome("doctor", "--repo", str(self.repo)))

    def test_newer_schema_is_refused_and_doctor_gives_no_migrate_hint(self):
        self.ok(self.install_user())
        led_path = self.home / ".loome" / "install-ledger.json"
        led = json.loads(led_path.read_text(encoding="utf-8"))
        led["schema"] = 99
        led["pointers"] = []
        led_path.write_text(json.dumps(led, indent=2) + "\n", encoding="utf-8")
        r_doc = self.loome("doctor", "--user")
        self.assertEqual(r_doc.returncode, 2)
        self.assertNotIn("loome migrate layout", r_doc.stderr)
        r = self.loome("migrate", "layout", "--user", "--approve")
        self.assertEqual(r.returncode, 2)
        self.assertIn("newer than this loome", r.stderr)

    def test_rejects_unrelated_migrate_flags(self):
        self.ok(self.install_user())
        r = self.loome("migrate", "layout", "--from", str(self.repo))
        self.assertEqual(r.returncode, 2)
        r2 = self.loome("migrate", "config", "--from", str(self.repo), "--approve")
        self.assertEqual(r2.returncode, 2)


if __name__ == "__main__":
    unittest.main()
