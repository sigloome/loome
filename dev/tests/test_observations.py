"""Tests for machine-local observations staging queue (`observations.py` + `delivery.py observe`).

Every test runs in an isolated temporary directory with a fake HOME and LOOME_STATE_ROOT.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
DELIVERY_DIR = REPO_ROOT / "core" / "delivery-workflow"
DELIVERY_CLI = DELIVERY_DIR / "delivery.py"

if str(DELIVERY_DIR) not in sys.path:
    sys.path.insert(0, str(DELIVERY_DIR))

import observations as obs_mod  # noqa: E402


class ObservationsTestCase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.state_root = self.tmp / "state-root"
        self.state_root.mkdir()
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "LOOME_STATE_ROOT": str(self.state_root),
        }

    def tearDown(self):
        self._td.cleanup()

    def cli(self, *args: str, expect: int = 0) -> dict:
        proc = subprocess.run(
            [sys.executable, "-B", str(DELIVERY_CLI), "observe", *args],
            capture_output=True, text=True, env=self.env, cwd=self.tmp,
        )
        self.assertEqual(proc.returncode, expect, f"{args}: stdout={proc.stdout!r}\nstderr={proc.stderr!r}")
        return json.loads(proc.stdout)

    def test_add_schema_permissions_and_redaction(self):
        sha = "0123456789abcdef0123456789abcdef01234567"
        res = self.cli(
            "add",
            "--kind", "pitfall",
            "--source", "observation",
            "--owner", "project",
            "--severity", "high",
            "--repo", "backend",
            "--repo", "frontend",
            "--scope", "backend:src/auth/**",
            "--evidence", f"commit {sha} in {self.home}/secret/file.py",
            "--summary", (
                f"Build failed for alice@example.com phone 13812345678 in {self.home}/proj and /Users/bob/app "
                "Authorization: Bearer supersecret999 token=topsecretvalue "
                "with ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 "
                "-----BEGIN RSA PRIVATE KEY-----\nMIIEFAKEKEY\n-----END RSA PRIVATE KEY-----"
            ),
        )
        self.assertTrue(res["ok"])
        data = res["data"]
        self.assertTrue(data["created"])
        self.assertFalse(data["deduplicated"])
        self.assertFalse(data["suppressed"])

        rec = data["record"]
        self.assertTrue(rec["id"].startswith("obs-"))
        self.assertEqual(rec["source"], "observation")
        self.assertEqual(rec["kind"], "pitfall")
        self.assertEqual(rec["suggested_owner"], "project")
        self.assertEqual(rec["severity"], "high")
        self.assertEqual(rec["status"], "pending")
        self.assertEqual(rec["count"], 1)
        self.assertEqual(rec["repos"], ["backend", "frontend"])
        self.assertEqual(rec["scopes"], ["backend:src/auth/**"])
        self.assertEqual(len(rec["fingerprint"]), 12)
        self.assertEqual(rec["at"], rec["created_at"])
        self.assertEqual(rec["at"], rec["last_seen"])

        # PV-2: secrets/PII/home paths redacted, 40-char git SHA preserved in evidence_ref.
        serialized = json.dumps(rec)
        for forbidden in (
            "alice@example.com", "13812345678", str(self.home), "/Users/bob",
            "supersecret999", "topsecretvalue", "ghp_ABCDEF", "MIIEFAKEKEY", "BEGIN RSA PRIVATE KEY",
        ):
            self.assertNotIn(forbidden, serialized)
        self.assertIn(sha, rec["evidence_ref"])

        # PV-1: private permissions (0700 dir, 0600 file).
        qpath = obs_mod.queue_path(self.state_root)
        self.assertTrue(qpath.is_file())
        self.assertEqual(stat.S_IMODE(qpath.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(qpath.stat().st_mode), 0o600)

    def test_deterministic_fingerprint_dedup_and_severity_escalation(self):
        t1 = "2026-12-01T10:00:00Z"
        t2 = "2026-12-01T11:30:00Z"
        first = self.cli(
            "add", "--kind", "doc_gap", "--summary", "  Missing   local-dev port docs  ",
            "--owner", "project", "--severity", "low", "--repo", "api", "--at", t1,
        )["data"]
        self.assertTrue(first["created"])
        self.assertEqual(first["record"]["count"], 1)

        # Same structural finding with different casing/whitespace/evidence deduplicates in place.
        second = self.cli(
            "add", "--kind", "doc_gap", "--summary", "missing local-dev port docs",
            "--owner", "project", "--severity", "high", "--repo", "api",
            "--evidence", "session:s-2", "--at", t2,
        )["data"]
        self.assertFalse(second["created"])
        self.assertTrue(second["deduplicated"])
        self.assertEqual(second["record"]["id"], first["record"]["id"])
        self.assertEqual(second["record"]["fingerprint"], first["record"]["fingerprint"])
        self.assertEqual(second["record"]["count"], 2)
        self.assertEqual(second["record"]["last_seen"], t2)
        self.assertEqual(second["record"]["severity"], "high")
        self.assertEqual(second["record"]["evidence_ref"], "session:s-2")

        # Only one record exists in queue.jsonl.
        listed = self.cli("list")["data"]
        self.assertEqual(listed["count"], 1)

        # Once promoted, a new observation with the same fingerprint creates a fresh pending item.
        self.cli("promote", first["record"]["id"], "--to", "D-42", "--reason", "Recorded as decision")
        third = self.cli(
            "add", "--kind", "doc_gap", "--summary", "missing local-dev port docs",
            "--owner", "project", "--severity", "medium", "--repo", "api",
        )["data"]
        self.assertTrue(third["created"])
        self.assertNotEqual(third["record"]["id"], first["record"]["id"])

    def test_list_filters_and_severity_ordering(self):
        self.cli("add", "--kind", "pitfall", "--owner", "project", "--severity", "low",
                 "--repo", "r1", "--summary", "Low pitfall", "--at", "2026-12-01T08:00:00Z")
        r_med = self.cli("add", "--kind", "config_rule", "--owner", "personal", "--severity", "medium",
                         "--repo", "r2", "--summary", "Personal rule", "--at", "2026-12-01T09:00:00Z")["data"]["record"]
        self.cli("add", "--kind", "upstream_bug", "--owner", "external", "--severity", "high",
                 "--repo", "r1", "--summary", "High upstream bug", "--at", "2026-12-01T07:00:00Z")
        self.cli("add", "--kind", "blocker", "--owner", "framework", "--severity", "blocker",
                 "--repo", "loome", "--summary", "Blocker issue", "--at", "2026-12-01T06:00:00Z")

        self.cli("update-status", r_med["id"], "--status", "batched", "--reason", "Queued in weekly digest")

        all_items = self.cli("list")["data"]["items"]
        self.assertEqual([i["severity"] for i in all_items], ["blocker", "high", "medium", "low"])

        only_batched = self.cli("list", "--status", "batched")["data"]
        self.assertEqual(only_batched["count"], 1)
        self.assertEqual(only_batched["items"][0]["id"], r_med["id"])

        only_r1_high = self.cli("list", "--repo", "r1", "--kind", "upstream_bug", "--owner", "external")["data"]
        self.assertEqual(only_r1_high["count"], 1)
        self.assertEqual(only_r1_high["items"][0]["summary"], "High upstream bug")

        limited = self.cli("list", "--limit", "2")["data"]
        self.assertEqual(limited["count"], 2)
        self.assertEqual(limited["total"], 4)

    def test_drop_with_suppression_cooldown_and_force_override(self):
        now = dt.datetime(2026, 12, 1, 12, 0, tzinfo=dt.timezone.utc)
        added = obs_mod.add_observation(
            self.state_root,
            kind="config_rule",
            summary="Always run make lint before push",
            suggested_owner="personal",
            now_dt=now,
        )["record"]

        dropped = obs_mod.update_status(
            self.state_root,
            added["id"],
            "dropped",
            reason="Not needed for alice@example.com",
            suppress=True,
            cooldown_days=30,
            now_dt=now,
        )
        self.assertTrue(dropped["suppressed"])
        self.assertEqual(dropped["record"]["status"], "dropped")
        self.assertNotIn("alice@example.com", dropped["record"]["status_reason"])
        spath = obs_mod.suppression_path(self.state_root)
        self.assertEqual(stat.S_IMODE(spath.stat().st_mode), 0o600)

        # Re-adding within 30 days is suppressed.
        blocked = obs_mod.add_observation(
            self.state_root,
            kind="config_rule",
            summary="Always run make lint before push",
            suggested_owner="personal",
            now_dt=now + dt.timedelta(days=10),
        )
        self.assertTrue(blocked["suppressed"])
        self.assertFalse(blocked["created"])
        self.assertIsNone(blocked["record"])

        # Explicit force bypasses suppression.
        forced = obs_mod.add_observation(
            self.state_root,
            kind="config_rule",
            summary="Always run make lint before push",
            suggested_owner="personal",
            force=True,
            now_dt=now + dt.timedelta(days=11),
        )
        self.assertTrue(forced["created"])
        self.assertFalse(forced["suppressed"])

        # After cooldown expires (day 31), new observation is allowed without force.
        obs_mod.update_status(self.state_root, forced["record"]["id"], "dropped", now_dt=now + dt.timedelta(days=12))
        after = obs_mod.add_observation(
            self.state_root,
            kind="config_rule",
            summary="Always run make lint before push",
            suggested_owner="personal",
            now_dt=now + dt.timedelta(days=31),
        )
        self.assertTrue(after["created"])
        self.assertFalse(after["suppressed"])

    def test_update_status_by_fingerprint_not_found_and_conflict(self):
        r1 = self.cli("add", "--kind", "work_item", "--summary", "Clean cache")["data"]["record"]
        # Update via unique fingerprint works.
        upd = self.cli("drop", r1["fingerprint"], "--reason", "Duplicate of existing issue")["data"]
        self.assertEqual(upd["record"]["id"], r1["id"])
        self.assertEqual(upd["record"]["status"], "dropped")

        # Unknown ref returns not_found (exit 1).
        missing = self.cli("drop", "obs-does-not-exist", expect=1)
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["error"]["code"], "not_found")

        # Two records with same fingerprint (both inactive) -> conflict (exit 3).
        r2 = self.cli("add", "--kind", "work_item", "--summary", "Clean cache")["data"]["record"]
        self.cli("drop", r2["id"])
        conflict = self.cli("promote", r1["fingerprint"], expect=3)
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["error"]["code"], "conflict")

    def test_retention_pruning_90_days_and_custom_days(self):
        now = dt.datetime(2026, 12, 1, 12, 0, tzinfo=dt.timezone.utc)
        old_ts = (now - dt.timedelta(days=95)).strftime("%Y-%m-%dT%H:%M:%SZ")
        mid_ts = (now - dt.timedelta(days=45)).strftime("%Y-%m-%dT%H:%M:%SZ")
        fresh_ts = (now - dt.timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")

        # Seed queue directly with an expired (>90d), mid (45d), and fresh (2d) record.
        obs_mod.add_observation(
            self.state_root, kind="pitfall", summary="Old pitfall", at=old_ts,
            retention_days=0, now_dt=now,
        )
        obs_mod.add_observation(
            self.state_root, kind="pitfall", summary="Mid pitfall", at=mid_ts,
            retention_days=0, now_dt=now,
        )
        obs_mod.add_observation(
            self.state_root, kind="pitfall", summary="Fresh pitfall", at=fresh_ts,
            retention_days=90, now_dt=now,
        )

        # Adding with default 90-day retention automatically pruned the 95-day-old item.
        after_auto = obs_mod.list_observations(self.state_root)["items"]
        self.assertEqual({r["summary"] for r in after_auto}, {"Mid pitfall", "Fresh pitfall"})

        # Explicit prune with --days 30 removes the 45-day-old item too.
        pruned = obs_mod.prune_observations(self.state_root, retention_days=30, now_dt=now)
        self.assertEqual(pruned["removed"], 1)
        self.assertEqual(pruned["kept"], 1)
        after_30 = obs_mod.list_observations(self.state_root)["items"]
        self.assertEqual([r["summary"] for r in after_30], ["Fresh pitfall"])

        # CLI prune works and validates --days > 0.
        cli_prune = self.cli("prune", "--days", "90")
        self.assertTrue(cli_prune["ok"])
        bad_prune = self.cli("prune", "--days", "0", expect=2)
        self.assertEqual(bad_prune["error"]["code"], "usage")

    def test_symlink_rejection_on_dir_and_files(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (self.state_root / "observations").symlink_to(outside)
        with self.assertRaises(obs_mod.ObservationError) as ctx:
            obs_mod.add_observation(self.state_root, kind="pitfall", summary="Should fail on symlink dir")
        self.assertEqual(ctx.exception.code, "security")

        # Remove dir symlink and test symlinked queue.jsonl.
        (self.state_root / "observations").unlink()
        (self.state_root / "observations").mkdir(mode=0o700)
        target_file = outside / "target.jsonl"
        target_file.write_text("", encoding="utf-8")
        (self.state_root / "observations" / "queue.jsonl").symlink_to(target_file)
        with self.assertRaises(obs_mod.ObservationError) as ctx2:
            obs_mod.add_observation(self.state_root, kind="pitfall", summary="Should fail on symlink file")
        self.assertEqual(ctx2.exception.code, "security")

    def test_invalid_inputs_rejected_cleanly(self):
        # Empty summary rejected.
        empty = self.cli("add", "--kind", "pitfall", "--summary", "   ", expect=1)
        self.assertFalse(empty["ok"])
        self.assertEqual(empty["error"]["code"], "invalid")

        # Invalid kind rejected by argparse (exit 2).
        bad_kind = self.cli("add", "--kind", "not_a_kind", "--summary", "hello", expect=2)
        self.assertFalse(bad_kind["ok"])
        self.assertEqual(bad_kind["error"]["code"], "usage")

        # Invalid fingerprint rejected.
        bad_fp = self.cli("add", "--kind", "pitfall", "--summary", "hello", "--fingerprint", "bad fp!", expect=1)
        self.assertFalse(bad_fp["ok"])
        self.assertEqual(bad_fp["error"]["code"], "invalid")

        # Missing state root fails with usage error cleanly.
        env_no_sr = {k: v for k, v in self.env.items() if k != "LOOME_STATE_ROOT"}
        with mock.patch.dict(os.environ, env_no_sr, clear=True):
            proc = subprocess.run(
                [sys.executable, "-B", str(DELIVERY_CLI), "observe", "list"],
                capture_output=True, text=True, env=env_no_sr, cwd=self.tmp,
            )
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(json.loads(proc.stdout)["error"]["code"], "usage")


if __name__ == "__main__":
    unittest.main()
