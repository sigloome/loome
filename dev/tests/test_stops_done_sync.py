"""Regression tests for syncing stops completion with work_item status [WI-4a945910]."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
DELIVERY = REPO / "core" / "delivery-workflow" / "delivery.py"
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))

import data as data_mod  # noqa: E402
import stops as stops_mod  # noqa: E402


class StopsDoneSyncTests(unittest.TestCase):
    """[WI-4a945910] Keep work_item status in sync with stops progress --stage done and stops done."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-stops-sync-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.sr = self.tmp / "state"
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "CODEX_HOME": str(self.home / ".codex"),
            "LOOME_STATE_ROOT": str(self.sr),
            "LOOME_DATA_DB": str(self.tmp / "test.db"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        self.env.pop("LOOME_HOST", None)
        for name in ("CLAUDE_CODE_HOST_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"):
            self.env.pop(name, None)
            patcher = mock.patch.dict(os.environ)
            patcher.start()
            self.addCleanup(patcher.stop)
            os.environ.pop(name, None)

    def delivery(self, *args, ok=True):
        proc = subprocess.run(
            [sys.executable, "-B", str(DELIVERY), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=self.env,
            cwd=self.work,
        )
        out = json.loads(proc.stdout)
        if ok:
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            return out["data"]
        self.assertNotEqual(proc.returncode, 0)
        return out["error"]

    def stops(self, *args, ok=True):
        return self.delivery("stops", *args, ok=ok)

    def _track_and_pass(self, *, wi_type: str | None = None, session: str = "owner") -> str:
        if wi_type:
            self.delivery("data", "init")
            rec = self.delivery(
                "data", "add", "work_item",
                "--title", "Tracked work",
                "--status", "in_progress",
                "--set", f"type={json.dumps(wi_type)}",
                "--set", f"acceptance={json.dumps(['Check passes'])}",
            )["record"]
            ref = rec["alias"]
            self.stops("track", "--session", session, "--work-item", ref)
        else:
            ref = self.stops(
                "track", "--session", session, "--title", "Tracked work", "--criterion", "Check passes",
            )["ref"]
        self.stops("progress", ref, "--session", session, "--stage", "passed", "--evidence", "proof-passed")
        return ref

    def test_progress_done_marks_work_item_done_with_history(self):
        """[WI-4a945910] stops progress --stage done updates status, done_at, and history."""
        ref = self._track_and_pass()
        self.stops("progress", ref, "--session", "owner", "--stage", "done", "--met", "AC1", "--evidence", "all green")

        stored = self.delivery("data", "get", ref)["data"]
        self.assertEqual(stored["status"], "done")
        self.assertTrue(stored.get("done_at"))
        history = stored.get("history") or []
        self.assertTrue(history)
        self.assertEqual(history[-1]["by"], "stops")
        self.assertEqual(history[-1]["state"], "done")
        self.assertEqual(history[-1]["reason"], "completed via stops progress --stage done")
        self.assertNotIn("all green", json.dumps(stored))
        self.assertNotIn("proof-passed", json.dumps(stored))

    def test_progress_done_dry_run_leaves_work_item_in_progress(self):
        """[WI-4a945910] stops progress --stage done --dry-run does not mutate loome.db."""
        ref = self._track_and_pass()
        self.stops(
            "progress", ref, "--session", "owner", "--stage", "done",
            "--met", "AC1", "--evidence", "preview", "--dry-run",
        )

        stored = self.delivery("data", "get", ref)["data"]
        self.assertEqual(stored["status"], "in_progress")
        self.assertIsNone(stored.get("done_at"))

    def test_progress_done_does_not_close_epic(self):
        """[WI-4a945910] stops progress --stage done keeps type=epic work items in_progress."""
        ref = self._track_and_pass(wi_type="epic")
        self.stops("progress", ref, "--session", "owner", "--stage", "done", "--met", "AC1", "--evidence", "slice done")

        stored = self.delivery("data", "get", ref)["data"]
        self.assertEqual(stored["type"], "epic")
        self.assertEqual(stored["status"], "in_progress")

    def test_progress_done_after_work_item_complete_succeeds(self):
        """[WI-4a945910] stops progress --stage done succeeds even if work-item complete ran first."""
        ref = self._track_and_pass()
        self.delivery("work-item", "complete", ref, "--by", "owner", "--result", "merged")
        self.assertEqual(self.delivery("data", "get", ref)["data"]["status"], "done")

        res = self.stops(
            "progress", ref, "--session", "owner", "--stage", "done", "--met", "AC1", "--evidence", "verified",
        )
        self.assertEqual(res["stage"], "done")
        self.assertEqual(res["remaining"], [])
        report = self.stops("report", "--work-item", ref)["work"][0]
        self.assertEqual(report["stage"], "done")
        self.assertEqual(report["remaining"], [])

    def test_progress_working_on_already_done_work_item_fails(self):
        """[WI-4a945910] Non-done progress stages still reject already-done work items."""
        ref = self._track_and_pass()
        self.delivery("work-item", "complete", ref, "--by", "owner", "--result", "merged")

        err = self.stops(
            "progress", ref, "--session", "owner", "--stage", "working", "--evidence", "more edits", ok=False,
        )
        self.assertIn("is closed or in conflict", err["message"])

    def test_stops_done_syncs_open_work_item_skips_epic_and_noops_missing(self):
        """[WI-4a945910] delivery.py stops done syncs open non-epics, skips epics, and no-ops when missing."""
        self.delivery("data", "init")
        feature = self.delivery(
            "data", "add", "work_item",
            "--title", "Feature",
            "--status", "in_progress",
            "--set", f"type={json.dumps('feature')}",
        )["record"]["alias"]
        self.stops("ready", feature, "--criterion", "Check passes")
        self.stops("criteria", feature, "--met", "AC1")
        out_feature = self.stops("done", feature)
        self.assertEqual(out_feature["status"], "done")
        stored_feature = self.delivery("data", "get", feature)["data"]
        self.assertEqual(stored_feature["status"], "done")
        self.assertTrue(stored_feature.get("done_at"))
        self.assertEqual(stored_feature["history"][-1]["by"], "stops")

        epic = self.delivery(
            "data", "add", "work_item",
            "--title", "Epic",
            "--status", "in_progress",
            "--set", f"type={json.dumps('epic')}",
        )["record"]["alias"]
        self.stops("ready", epic, "--criterion", "Check passes")
        self.stops("criteria", epic, "--met", "AC1")
        out_epic = self.stops("done", epic)
        self.assertEqual(out_epic["status"], "done")
        self.assertEqual(self.delivery("data", "get", epic)["data"]["status"], "in_progress")

        self.stops("ready", "WI-missing", "--criterion", "Check passes")
        self.stops("criteria", "WI-missing", "--met", "AC1")
        out_missing = self.stops("done", "WI-missing")
        self.assertEqual(out_missing["status"], "done")

    def test_sync_done_status_retries_on_conflict_and_sets_updated_at(self):
        """[WI-4a945910] sync_done_status retries on DataError('conflict') and sets status, done_at, updated_at."""
        self.delivery("data", "init")
        rec = self.delivery(
            "data", "add", "work_item",
            "--title", "Concurrent item",
            "--status", "in_progress",
            "--set", f"type={json.dumps('feature')}",
        )["record"]
        ref = rec["alias"]
        db = data_mod.Data(self.tmp / "test.db")
        orig_update = db.update
        bumped = False

        def race_once(target_ref, changes, **kwargs):
            nonlocal bumped
            if not bumped:
                bumped = True
                orig_update(target_ref, {"title": "Bumped concurrently"})
            return orig_update(target_ref, changes, **kwargs)

        with mock.patch.object(db, "update", side_effect=race_once):
            ok = stops_mod.sync_done_status(db, ref)
        self.assertTrue(ok)
        stored = db.get(ref)["data"]
        self.assertEqual(stored["status"], "done")
        self.assertTrue(stored.get("done_at"))
        self.assertTrue(stored.get("updated_at"))

    def test_sync_done_status_returns_false_on_non_conflict_error(self):
        """[WI-4a945910] sync_done_status catches non-conflict DataError and OSError and returns False."""
        self.delivery("data", "init")
        ref = self.delivery(
            "data", "add", "work_item",
            "--title", "Error item",
            "--status", "in_progress",
            "--set", f"type={json.dumps('feature')}",
        )["record"]["alias"]
        db = data_mod.Data(self.tmp / "test.db")
        for exc in (data_mod.DataError("validation", "bad", 2), OSError("disk full")):
            with self.subTest(exc=type(exc).__name__):
                with mock.patch.object(db, "update", side_effect=exc):
                    self.assertFalse(stops_mod.sync_done_status(db, ref))
        self.assertEqual(db.get(ref)["data"]["status"], "in_progress")

    def test_sync_done_status_skips_cross_project_work_item(self):
        """[WI-4a945910] sync_done_status skips work items belonging to a different project."""
        self.delivery("data", "init")
        ref = self.delivery(
            "data", "add", "work_item",
            "--title", "Other project item",
            "--status", "in_progress",
            "--set", f"type={json.dumps('feature')}",
            "--set", f"project={json.dumps('other-proj')}",
        )["record"]["alias"]
        db = data_mod.Data(self.tmp / "test.db")
        self.assertFalse(stops_mod.sync_done_status(db, ref, project="my-proj"))
        self.assertEqual(db.get(ref)["data"]["status"], "in_progress")


if __name__ == "__main__":
    unittest.main()
