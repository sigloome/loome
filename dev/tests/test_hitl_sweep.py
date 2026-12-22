"""Tests for empty-origin HITL answer, `delivery.py hitl sweep`, and autopilot notice expiry."""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
DELIVERY = REPO / "core" / "delivery-workflow" / "delivery.py"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))

import autopilot  # noqa: E402
from core.handoff import hitl  # noqa: E402
from core.workflow import autopilot_config  # noqa: E402
from core.workflow.run_store import RunStore  # noqa: E402

NOW = dt.datetime(2026, 12, 22, 12, 0, tzinfo=dt.timezone.utc)
DAY = dt.timedelta(days=1)


class HitlSweepTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.sr = self.tmp / "state"
        self.sr.mkdir()
        self.proj = self.tmp / "proj"
        self.proj.mkdir()
        (self.proj / "loome-project.json").write_text(
            json.dumps({"delivery": {"project": "demo"}}), encoding="utf-8"
        )
        env = mock.patch.dict(os.environ, {"HOME": str(self.home), "LOOME_STATE_ROOT": str(self.sr)})
        env.start()
        self.addCleanup(env.stop)

    def _run_cli(self, *args: str) -> tuple[int, dict]:
        proc = subprocess.run(
            [sys.executable, "-B", str(DELIVERY), "--config", str(self.proj / "loome-project.json"), *args],
            capture_output=True, text=True,
            env={**os.environ, "HOME": str(self.home), "LOOME_STATE_ROOT": str(self.sr)},
        )
        return proc.returncode, json.loads(proc.stdout)

    def test_empty_origin_noted_item_answers_and_closes_cleanly(self):
        """Reproduces H-047edb6e: empty origin {} with choices=['noted'] answers without crashing."""
        item = hitl.open_item(
            self.sr,
            hitl_type="permission_admin",
            title="2 unclassified denied request(s) on 2026-12-10",
            body="summary",
            choices=["noted"],
            recommended="noted",
            urgency="normal",
            origin={},
            gate="GATE",
            hard_gate=False,
            now=NOW - 12 * DAY,
        )
        rc, res = self._run_cli("hitl", "answer", item["id"], "noted", "--by", "owner")
        self.assertEqual(rc, 0, res)
        self.assertTrue(res["ok"])
        self.assertEqual(res["data"]["item"]["status"], "closed")
        self.assertEqual(res["data"]["item"]["close_reason"], "answered")
        self.assertEqual(res["data"]["item"]["answer"], "noted")
        self.assertEqual(res["data"]["dispatch"], {"kind": "none"})

        # Notice/summary origin kinds also close cleanly
        for kind in ("notice", "summary", ""):
            it = hitl.open_item(
                self.sr, hitl_type="permission_admin", title=f"info {kind}",
                choices=["noted"], recommended="noted", origin={"kind": kind}, now=NOW - 2 * DAY,
            )
            ans = hitl.answer(self.sr, it["id"], "noted", by="tester")
            self.assertEqual(ans["item"]["status"], "closed")
            self.assertEqual(ans["item"]["close_reason"], "answered")

    def test_sweep_dry_run_and_apply_preserves_hard_gates_and_structured_decisions(self):
        old_ts = NOW - 10 * DAY
        fresh_ts = NOW - 1 * DAY

        # 1. Old zero-choice notice -> candidate under --notices
        n_old = hitl.open_item(
            self.sr, hitl_type="permission_admin", title="Old daily digest",
            choices=[], origin={"kind": "notice", "record_kind": "feedback"}, now=old_ts,
        )
        # 2. Fresh zero-choice notice -> not candidate when older_than_days=7
        n_fresh = hitl.open_item(
            self.sr, hitl_type="permission_admin", title="Fresh daily digest",
            choices=[], origin={"kind": "notice", "record_kind": "feedback"}, now=fresh_ts,
        )
        # 3. Old empty-origin noted notice -> candidate under --notices
        noted_old = hitl.open_item(
            self.sr, hitl_type="permission_admin", title="2 unclassified denied request(s)",
            choices=["noted"], recommended="noted", origin={}, now=old_ts,
        )
        # 4. Old legacy manual H6 item without "answer and continue" -> candidate under --stale-runs
        legacy_h6 = hitl.open_item(
            self.sr, hitl_type="permission_admin", title="Run r-legacy needs a person",
            choices=["save and remove", "keep folder"], recommended="save and remove",
            origin={"kind": "run", "mode": "question", "run_id": "r-legacy"}, gate="H6", now=old_ts,
        )
        # 5. Old H6 item whose run is already done -> candidate under --stale-runs
        store = RunStore(autopilot.default_db_path(self.sr))
        store.create_run(run_id="r-done", kind="background", status="done", worktree=str(self.tmp))
        store.create_run(run_id="r-active", kind="background", status="manual", worktree=str(self.tmp))
        done_h6 = hitl.open_item(
            self.sr, hitl_type="permission_admin", title="Run r-done needs a person",
            choices=["answer and continue", "keep folder"], recommended="keep folder",
            origin={"kind": "run", "mode": "question", "run_id": "r-done"}, gate="H6", now=old_ts,
        )
        # 6. Active multi-question decision with outcome.needs (H-894a8934 shape) -> NEVER touched
        structured_h6 = hitl.open_item(
            self.sr, hitl_type="permission_admin", title="Run r-active waits for your answer: 1 question(s)",
            choices=["answer and continue", "save and remove", "keep folder"],
            recommended="answer and continue",
            origin={"kind": "run", "mode": "question", "run_id": "r-active"},
            gate="H6",
            outcome={"outcome": "needs_decision", "needs": [
                {"id": "q1", "kind": "decision", "question": "Which option?", "options": ["A", "B"], "recommended": "A"}
            ]},
            now=old_ts,
        )
        # 7. Hard gate item -> NEVER touched
        hard = hitl.open_item(
            self.sr, hitl_type="acceptance_release", title="Merge main?",
            choices=["merge", "do not"], recommended="do not",
            origin={"kind": "notice"}, hard_gate=True, now=old_ts,
        )

        # Dry-run default (--notices only)
        rc, dry = self._run_cli("hitl", "sweep")
        self.assertEqual(rc, 0, dry)
        self.assertTrue(dry["data"]["dry_run"])
        self.assertEqual({c["id"] for c in dry["data"]["candidates"]}, {n_old["id"], noted_old["id"]})
        self.assertEqual(dry["data"]["closed"], [])
        self.assertEqual(hitl.get(self.sr, n_old["id"])["status"], "open")

        # --apply without --by fails
        rc_err, err = self._run_cli("hitl", "sweep", "--apply")
        self.assertNotEqual(rc_err, 0)
        self.assertFalse(err["ok"])

        # Dry-run with --notices --stale-runs
        rc, dry_all = self._run_cli("hitl", "sweep", "--notices", "--stale-runs")
        self.assertEqual(rc, 0, dry_all)
        self.assertEqual(
            {c["id"] for c in dry_all["data"]["candidates"]},
            {n_old["id"], noted_old["id"], legacy_h6["id"], done_h6["id"]},
        )
        self.assertEqual({s["id"] for s in dry_all["data"]["skipped"]}, {structured_h6["id"], hard["id"]})

        # Apply with --notices --stale-runs
        rc, applied = self._run_cli("hitl", "sweep", "--notices", "--stale-runs", "--apply", "--by", "owner")
        self.assertEqual(rc, 0, applied)
        self.assertFalse(applied["data"]["dry_run"])
        self.assertEqual(
            {c["id"] for c in applied["data"]["closed"]},
            {n_old["id"], noted_old["id"], legacy_h6["id"], done_h6["id"]},
        )

        self.assertEqual(hitl.get(self.sr, n_old["id"])["close_reason"], "expired_notice")
        self.assertEqual(hitl.get(self.sr, noted_old["id"])["close_reason"], "answered")
        self.assertEqual(hitl.get(self.sr, noted_old["id"])["answer"], "noted")
        self.assertEqual(hitl.get(self.sr, legacy_h6["id"])["close_reason"], "swept_stale")
        self.assertIsNone(hitl.get(self.sr, legacy_h6["id"])["answer"])  # non-destructive
        self.assertEqual(hitl.get(self.sr, done_h6["id"])["close_reason"], "swept_stale")

        # Preserved items remain open
        self.assertEqual(hitl.get(self.sr, n_fresh["id"])["status"], "open")
        self.assertEqual(hitl.get(self.sr, structured_h6["id"])["status"], "open")
        self.assertEqual(hitl.get(self.sr, hard["id"])["status"], "open")

        # --older-than-days 0 includes today's notice
        rc, today_dry = self._run_cli("hitl", "sweep", "--older-than-days", "0")
        self.assertEqual(rc, 0, today_dry)
        self.assertEqual([c["id"] for c in today_dry["data"]["candidates"]], [n_fresh["id"]])

    def test_autopilot_tick_auto_expires_old_zero_choice_notices(self):
        (self.sr / "config").mkdir(parents=True, exist_ok=True)
        (self.sr / "config" / "autopilot.json").write_text(
            json.dumps({"enabled": False, "hitl_notice_ttl_days": 5}), encoding="utf-8"
        )
        cfg = autopilot_config.load(self.sr)
        self.assertEqual(cfg["hitl_notice_ttl_days"], 5)

        old_notice = hitl.open_item(
            self.sr, hitl_type="permission_admin", title="Old digest",
            choices=[], origin={"kind": "notice"}, now=NOW - 6 * DAY,
        )
        recent_notice = hitl.open_item(
            self.sr, hitl_type="permission_admin", title="Recent digest",
            choices=[], origin={"kind": "notice"}, now=NOW - 2 * DAY,
        )
        blocking_q = hitl.open_item(
            self.sr, hitl_type="acceptance_release", title="Need decision",
            choices=["yes", "no"], urgency="blocking",
            origin={"kind": "run", "mode": "question", "run_id": "r1"},
            hard_gate=True, now=NOW - 10 * DAY,
        )

        out = autopilot.tick(self.sr, now=NOW)
        self.assertEqual([e["id"] for e in out["expired_notices"]], [old_notice["id"]])
        self.assertEqual(hitl.get(self.sr, old_notice["id"])["status"], "closed")
        self.assertEqual(hitl.get(self.sr, old_notice["id"])["close_reason"], "expired_notice")
        self.assertEqual(hitl.get(self.sr, recent_notice["id"])["status"], "open")
        self.assertEqual(hitl.get(self.sr, blocking_q["id"])["status"], "open")


if __name__ == "__main__":
    unittest.main()
