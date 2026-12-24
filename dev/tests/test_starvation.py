"""Queue starvation monitor tests.

Tagged with [WI-55bbcdff] (decision D-25562c02). Uses temp dirs only.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from core.workflow import starvation  # noqa: E402


class StarvationMonitorTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_fires_after_threshold_and_respects_cooldown(self):
        """[WI-55bbcdff] emits once after >= 30 min starved, deduplicates within cooldown, re-emits after."""
        t0 = 1_000_000.0
        # T=0: starts tracking, not yet fired.
        self.assertIsNone(starvation.check(
            self.root, ready_auto_start=2, admit=True, running=0,
            active_maintenance=0, blocked_by_manual=1,
            skipped_reasons={"slot_busy": 1}, now=t0,
        ))
        # T=29 min: still under threshold.
        self.assertIsNone(starvation.check(
            self.root, ready_auto_start=2, admit=True, running=0,
            active_maintenance=0, blocked_by_manual=1,
            skipped_reasons={"slot_busy": 1}, now=t0 + 29 * 60,
        ))
        # T=30 min: fires diagnostic event.
        evt = starvation.check(
            self.root, ready_auto_start=2, admit=True, running=0,
            active_maintenance=0, blocked_by_manual=1,
            skipped_reasons={"slot_busy": 1}, now=t0 + 30 * 60,
        )
        self.assertIsNotNone(evt)
        self.assertEqual(evt["event"], "queue_starvation")
        self.assertEqual(evt["ready_count"], 2)
        self.assertEqual(evt["blocked_by_manual"], 1)
        self.assertEqual(evt["skipped_reasons"], {"slot_busy": 1})
        self.assertAlmostEqual(evt["duration_min"], 30.0)

        # State file is private (0600).
        st = starvation.state_path(self.root)
        self.assertEqual(st.stat().st_mode & 0o777, 0o600)

        # T=45 min: within 60-min cooldown -> suppressed.
        self.assertIsNone(starvation.check(
            self.root, ready_auto_start=2, admit=True, running=0,
            active_maintenance=0, now=t0 + 45 * 60,
        ))
        # T=90 min: cooldown elapsed (60 min after emission) -> fires again.
        evt2 = starvation.check(
            self.root, ready_auto_start=2, admit=True, running=0,
            active_maintenance=0, now=t0 + 90 * 60,
        )
        self.assertIsNotNone(evt2)
        self.assertAlmostEqual(evt2["duration_min"], 90.0)

    def test_resets_when_run_starts_or_queue_empty_or_blocked(self):
        """[WI-55bbcdff] timer resets immediately on running>0, ready==0, admit=False, or maintenance>0."""
        for label, reset_kw in (
            ("running", {"ready_auto_start": 2, "admit": True, "running": 1, "active_maintenance": 0}),
            ("empty", {"ready_auto_start": 0, "admit": True, "running": 0, "active_maintenance": 0}),
            ("paused", {"ready_auto_start": 2, "admit": False, "running": 0, "active_maintenance": 0}),
            ("maint", {"ready_auto_start": 2, "admit": True, "running": 0, "active_maintenance": 1}),
        ):
            with self.subTest(case=label):
                sr = Path(tempfile.mkdtemp(dir=self.root))
                t0 = 1_000_000.0
                self.assertIsNone(starvation.check(
                    sr, ready_auto_start=2, admit=True, running=0, active_maintenance=0, now=t0,
                ))
                # Condition broken at T=25 min -> resets timer.
                self.assertIsNone(starvation.check(sr, now=t0 + 25 * 60, **reset_kw))
                # Resumes at T=26 min -> only 4 min elapsed at T=30 min, must NOT fire.
                self.assertIsNone(starvation.check(
                    sr, ready_auto_start=2, admit=True, running=0, active_maintenance=0, now=t0 + 26 * 60,
                ))
                self.assertIsNone(starvation.check(
                    sr, ready_auto_start=2, admit=True, running=0, active_maintenance=0, now=t0 + 30 * 60,
                ))
                # Fires at T=56 min (30 min after restart).
                evt = starvation.check(
                    sr, ready_auto_start=2, admit=True, running=0, active_maintenance=0, now=t0 + 56 * 60,
                )
                self.assertIsNotNone(evt)
                self.assertAlmostEqual(evt["duration_min"], 30.0)

    def test_symlink_refused_and_disabled_threshold(self):
        """[WI-55bbcdff] refuses symlinked state file/dir and skips when threshold is None or 0."""
        target = self.root / "elsewhere.json"
        target.write_text(json.dumps({"since_t": 1.0, "last_emitted_t": None}))
        st = starvation.state_path(self.root)
        st.parent.mkdir(parents=True)
        st.symlink_to(target)

        self.assertIsNone(starvation.check(
            self.root, ready_auto_start=1, admit=True, running=0, now=1_000_000.0,
        ))
        self.assertEqual(json.loads(target.read_text())["since_t"], 1.0)

        fresh = Path(tempfile.mkdtemp(dir=self.root))
        for off in (None, 0):
            self.assertIsNone(starvation.check(
                fresh, ready_auto_start=1, admit=True, running=0, threshold_min=off, now=1_000_000.0,
            ))
        self.assertEqual(list(fresh.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
