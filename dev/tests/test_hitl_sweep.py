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



from _legacy_hitl_helper import open_legacy_hitl as _open_legacy_hitl

class HitlSweepTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.codex_home = self.tmp / "codex"
        self.codex_home.mkdir()
        self.sr = self.tmp / "state"
        self.sr.mkdir()
        self.proj = self.tmp / "proj"
        self.proj.mkdir()
        (self.proj / "loome-project.json").write_text(
            json.dumps({"delivery": {"project": "demo"}}), encoding="utf-8"
        )
        env = mock.patch.dict(
            os.environ,
            {"HOME": str(self.home), "CODEX_HOME": str(self.codex_home), "LOOME_STATE_ROOT": str(self.sr)},
        )
        env.start()
        self.addCleanup(env.stop)

    def _run_cli(self, *args: str) -> tuple[int, dict]:
        proc = subprocess.run(
            [sys.executable, "-B", str(DELIVERY), "--config", str(self.proj / "loome-project.json"), *args],
            capture_output=True, text=True,
            env={
                **os.environ,
                "HOME": str(self.home),
                "CODEX_HOME": str(self.codex_home),
                "LOOME_STATE_ROOT": str(self.sr),
            },
        )
        return proc.returncode, json.loads(proc.stdout)

    def test_empty_origin_noted_item_answers_and_closes_cleanly(self):
        """Reproduces H-047edb6e: empty origin {} with choices=['noted'] answers without crashing."""
        item = _open_legacy_hitl(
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

        for kind in ("notice", "summary", ""):
            it = _open_legacy_hitl(
                self.sr, hitl_type="permission_admin", title=f"info {kind}",
                choices=["noted"], recommended="noted", origin={"kind": kind}, now=NOW - 2 * DAY,
            )
            ans = hitl.answer(self.sr, it["id"], "noted", by="tester")
            self.assertEqual(ans["item"]["status"], "closed")
            self.assertEqual(ans["item"]["close_reason"], "answered")

    def test_sweep_dry_run_and_apply_preserves_hard_gates_and_structured_decisions(self):
        # The CLI subcommand evaluates `--older-than-days` against real wall-clock time.
        cli_now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        old_ts = cli_now - 10 * DAY
        fresh_ts = cli_now - 1 * DAY

        n_old = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="Old daily digest",
            choices=[], origin={"kind": "notice", "record_kind": "feedback"}, now=old_ts,
        )
        n_fresh = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="Fresh daily digest",
            choices=[], origin={"kind": "notice", "record_kind": "feedback"}, now=fresh_ts,
        )
        noted_old = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="2 unclassified denied request(s)",
            choices=["noted"], recommended="noted", origin={}, now=old_ts,
        )
        orphan_h6 = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="Run r-orphan needs a person",
            choices=["save and remove", "keep folder"], recommended="save and remove",
            origin={"kind": "run", "mode": "question", "run_id": "r-orphan"}, gate="H6", now=old_ts,
        )
        store = RunStore(autopilot.default_db_path(self.sr))
        store.create_run(run_id="r-done", kind="background", status="done", worktree=str(self.tmp))
        store.create_run(run_id="r-failed", kind="background", status="failed", worktree=str(self.tmp))
        store.create_run(run_id="r-active", kind="background", status="manual", worktree=str(self.tmp))
        done_h6 = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="Run r-done needs a person",
            choices=["answer and continue", "keep folder"], recommended="keep folder",
            origin={"kind": "run", "mode": "question", "run_id": "r-done"}, gate="H6", now=old_ts,
        )
        failed_blocking_h6 = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="Run r-failed needs a person",
            choices=["save and remove", "keep folder"], recommended="keep folder",
            urgency="blocking",
            origin={"kind": "run", "mode": "question", "run_id": "r-failed"}, gate="H6", now=old_ts,
        )
        structured_h6 = _open_legacy_hitl(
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
        hard = _open_legacy_hitl(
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
            {n_old["id"], noted_old["id"], orphan_h6["id"], done_h6["id"], failed_blocking_h6["id"]},
        )
        self.assertEqual({s["id"] for s in dry_all["data"]["skipped"]}, {structured_h6["id"], hard["id"]})

        # Apply with --notices --stale-runs
        rc, applied = self._run_cli("hitl", "sweep", "--notices", "--stale-runs", "--apply", "--by", "owner")
        self.assertEqual(rc, 0, applied)
        self.assertFalse(applied["data"]["dry_run"])
        self.assertEqual(
            {c["id"] for c in applied["data"]["closed"]},
            {n_old["id"], noted_old["id"], orphan_h6["id"], done_h6["id"], failed_blocking_h6["id"]},
        )

        self.assertEqual(hitl.get(self.sr, n_old["id"])["close_reason"], "expired_notice")
        self.assertEqual(hitl.get(self.sr, noted_old["id"])["close_reason"], "answered")
        self.assertEqual(hitl.get(self.sr, noted_old["id"])["answer"], "noted")
        self.assertEqual(hitl.get(self.sr, orphan_h6["id"])["close_reason"], "swept_stale")
        self.assertIsNone(hitl.get(self.sr, orphan_h6["id"])["answer"])
        self.assertEqual(hitl.get(self.sr, done_h6["id"])["close_reason"], "swept_stale")
        self.assertEqual(hitl.get(self.sr, failed_blocking_h6["id"])["close_reason"], "swept_stale")

        self.assertEqual(hitl.get(self.sr, n_fresh["id"])["status"], "open")
        self.assertEqual(hitl.get(self.sr, structured_h6["id"])["status"], "open")
        self.assertEqual(hitl.get(self.sr, hard["id"])["status"], "open")

        # --older-than-days 0 includes today's notice
        rc, today_dry = self._run_cli("hitl", "sweep", "--older-than-days", "0")
        self.assertEqual(rc, 0, today_dry)
        self.assertEqual([c["id"] for c in today_dry["data"]["candidates"]], [n_fresh["id"]])

    def test_stale_runs_preserves_active_runs_prepare_blockers_and_unverified_db(self):
        old_ts = NOW - 10 * DAY
        # Without runs.db, run items are skipped with unverified_run_state
        unverified_h6 = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="Run r-x needs a person",
            choices=["save and remove", "keep folder"],
            origin={"kind": "run", "mode": "question", "run_id": "r-x"}, gate="H6", now=old_ts,
        )
        rc, res_no_db = self._run_cli("hitl", "sweep", "--stale-runs", "--apply", "--by", "tester")
        self.assertEqual(rc, 0, res_no_db)
        self.assertEqual(res_no_db["data"]["closed"], [])
        self.assertEqual(
            [{"id": unverified_h6["id"], "title": unverified_h6["title"], "reason": "unverified_run_state"}],
            res_no_db["data"]["skipped"],
        )
        self.assertEqual(hitl.get(self.sr, unverified_h6["id"])["status"], "open")

        # Create runs.db with active/live statuses and an orphaned prepare_failed blocker
        store = RunStore(autopilot.default_db_path(self.sr))
        active_ids = []
        for st in ("running", "waiting", "queued", "interrupted", "manual"):
            rid = f"r-{st}"
            store.create_run(run_id=rid, kind="background", status=st, worktree=str(self.tmp))
            it = _open_legacy_hitl(
                self.sr, hitl_type="permission_admin", title=f"Run {rid} needs a person",
                choices=["save and remove", "keep folder"],
                origin={"kind": "run", "mode": "question", "run_id": rid}, gate="H6", now=old_ts,
            )
            active_ids.append(it["id"])
        prep_blocker = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="Item IN-1 cannot be prepared (err)",
            choices=["keep waiting"], recommended="keep waiting",
            origin={"kind": "run", "mode": "question", "run_id": "r-missing"}, gate="H6", now=old_ts,
        )

        out = hitl.sweep(
            self.sr, older_than_days=7, notices=False, stale_runs=True, apply=True, by="tester",
            now=NOW, run_status=lambda rid: (store.get_run(rid) or {}).get("status"),
        )
        # unverified_h6 has run_id="r-x" (status None, choices != ["keep waiting"]) -> swept
        self.assertEqual([c["id"] for c in out["closed"]], [unverified_h6["id"]])
        self.assertEqual(hitl.get(self.sr, unverified_h6["id"])["updated_at"], "2026-12-22T12:00:00Z")
        skipped_reasons = {s["id"]: s["reason"] for s in out["skipped"]}
        for aid in active_ids:
            self.assertEqual(skipped_reasons.get(aid), "active_run")
            self.assertEqual(hitl.get(self.sr, aid)["status"], "open")
        self.assertEqual(skipped_reasons.get(prep_blocker["id"]), "prepare_failed_blocker")
        self.assertEqual(hitl.get(self.sr, prep_blocker["id"])["status"], "open")

    def test_blocking_notices_and_timestamp_edge_cases_and_validation(self):
        old_ts = NOW - 10 * DAY
        blocking_notice = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="Blocking notice",
            choices=[], urgency="blocking", origin={"kind": "notice"}, hard_gate=False, now=old_ts,
        )
        blocking_noted = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="Blocking noted",
            choices=["noted"], urgency="blocking", origin={}, hard_gate=False, now=old_ts,
        )
        future_notice = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="Future notice",
            choices=[], origin={"kind": "notice"}, now=NOW + 1 * DAY,
        )
        # Inject naive and malformed created_at directly via append event
        naive_notice = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="Naive notice",
            choices=[], origin={"kind": "notice"}, now=old_ts,
        )
        hitl._update(self.sr, naive_notice["id"], {"created_at": "2026-12-10T12:00:00"})
        bad_notice = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="Bad ts notice",
            choices=[], origin={"kind": "notice"}, now=old_ts,
        )
        hitl._append_event(self.sr, {
            "ev": "open", "id": bad_notice["id"], "at": "also-bad",
            "set": {**bad_notice, "created_at": "not-a-timestamp", "updated_at": "also-bad"},
        })

        res = hitl.sweep(self.sr, older_than_days=0, notices=True, apply=True, by="tester", now=NOW)
        self.assertEqual([c["id"] for c in res["closed"]], [naive_notice["id"]])
        self.assertEqual(hitl.get(self.sr, naive_notice["id"])["updated_at"], "2026-12-22T12:00:00Z")
        skipped = {s["id"]: s["reason"] for s in res["skipped"]}
        self.assertEqual(skipped[blocking_notice["id"]], "blocking")
        self.assertEqual(skipped[blocking_noted["id"]], "blocking")
        self.assertEqual(hitl.get(self.sr, future_notice["id"])["status"], "open")
        self.assertEqual(hitl.get(self.sr, bad_notice["id"])["status"], "open")

        # NaN / inf / negative validation on CLI and hitl.sweep
        for bad_val in (float("nan"), float("inf"), -1, True):
            with self.assertRaises(hitl.HitlError):
                hitl.sweep(self.sr, older_than_days=bad_val)
        rc, nan_res = self._run_cli("hitl", "sweep", "--older-than-days", "nan")
        self.assertNotEqual(rc, 0)
        self.assertFalse(nan_res["ok"])

    def test_autopilot_tick_ttl_config_variants_and_notice_expiry(self):
        cfg_dir = self.sr / "config"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_file = cfg_dir / "autopilot.json"

        # Invalid TTL values raise AutopilotConfigError
        for bad_ttl in (-1, True, float("nan"), float("inf"), "7"):
            if isinstance(bad_ttl, float):
                # JSON doesn't allow NaN/Inf in strict parsers, test directly or via string if supported
                with mock.patch("json.loads", return_value={"hitl_notice_ttl_days": bad_ttl}):
                    cfg_file.write_text("{}", encoding="utf-8")
                    with self.assertRaises(autopilot_config.AutopilotConfigError):
                        autopilot_config.load(self.sr)
            else:
                cfg_file.write_text(json.dumps({"hitl_notice_ttl_days": bad_ttl}), encoding="utf-8")
                with self.assertRaises(autopilot_config.AutopilotConfigError):
                    autopilot_config.load(self.sr)

        # null disables auto-expiry
        old_notice = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="Old digest",
            choices=[], origin={"kind": "notice"}, now=NOW - 6 * DAY,
        )
        blocking_notice = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="Blocking digest",
            choices=[], urgency="blocking", origin={"kind": "notice"}, now=NOW - 10 * DAY,
        )
        cfg_file.write_text(json.dumps({"enabled": False, "hitl_notice_ttl_days": None}), encoding="utf-8")
        out_null = autopilot.tick(self.sr, now=NOW)
        self.assertEqual(out_null["expired_notices"], [])
        self.assertEqual(hitl.get(self.sr, old_notice["id"])["status"], "open")

        # 5-day TTL expires old_notice, preserves recent_notice and blocking_notice
        recent_notice = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="Recent digest",
            choices=[], origin={"kind": "notice"}, now=NOW - 2 * DAY,
        )
        cfg_file.write_text(json.dumps({"enabled": False, "hitl_notice_ttl_days": 5}), encoding="utf-8")
        out = autopilot.tick(self.sr, now=NOW)
        self.assertEqual([e["id"] for e in out["expired_notices"]], [old_notice["id"]])
        self.assertEqual(hitl.get(self.sr, old_notice["id"])["status"], "closed")
        self.assertEqual(hitl.get(self.sr, old_notice["id"])["close_reason"], "expired_notice")
        self.assertEqual(hitl.get(self.sr, old_notice["id"])["updated_at"], "2026-12-22T12:00:00Z")
        self.assertEqual(hitl.get(self.sr, recent_notice["id"])["status"], "open")
        self.assertEqual(hitl.get(self.sr, blocking_notice["id"])["status"], "open")

        # 0-day TTL expires recent_notice too
        cfg_file.write_text(json.dumps({"enabled": False, "hitl_notice_ttl_days": 0}), encoding="utf-8")
        out_zero = autopilot.tick(self.sr, now=NOW)
        self.assertEqual([e["id"] for e in out_zero["expired_notices"]], [recent_notice["id"]])
        self.assertEqual(hitl.get(self.sr, recent_notice["id"])["status"], "closed")


if __name__ == "__main__":
    unittest.main()
