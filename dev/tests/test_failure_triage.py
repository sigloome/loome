"""Tests for PR 3: Universal work-item failure guarantee, failure_triage state machine,
AI diagnostician/replanner, Option A cannot_reproduce, persistent stop telemetry, and CLI.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
DELIVERY = REPO / "core" / "delivery-workflow" / "delivery.py"
HOOK = REPO / "core" / "hooks" / "stop_judge.py"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO / "core" / "hooks"))

import autopilot  # noqa: E402
import data as data_mod  # noqa: E402
import stop_judge  # noqa: E402
import stops as stops_cli  # noqa: E402
import work_items  # noqa: E402
from core.handoff import hitl  # noqa: E402
from core.workflow import autopilot_config, failure_triage, stops, wake  # noqa: E402
from core.workflow.run_store import RunStore, default_db_path  # noqa: E402

GIB = 1024 ** 3
NOW = dt.datetime(2026, 12, 23, 18, 0, tzinfo=dt.timezone.utc)
SCHED = {
    "auto_continue": {"enabled": True, "max_attempts": 3},
    "kind_task_type": {"feature": "implement", "bug": "implement"},
    "task_types": {"implement": ["p1"], "repro": ["p1"], "research": ["p1"]},
    "pools": {"p1": {"host": "antigravity", "enabled": True}},
}


class StubReader:
    def __init__(self, pressure="normal"):
        self.pressure = pressure
        self.boot = "boot-1"

    def read(self):
        return {
            "disk_free": 500 * GIB,
            "disk_total": 1000 * GIB,
            "compressed": 0,
            "ram": 32 * GIB,
            "swap_used": 0,
            "pressure": self.pressure,
        }

    def boot_time(self):
        return self.boot


class FailureTriageBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-ft-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.sr = self.tmp / "state"
        self.sr.mkdir()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.db_path = self.tmp / "data.db"
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "CODEX_HOME": str(self.home / ".codex"),
            "LOOME_STATE_ROOT": str(self.sr),
            "LOOME_DATA_DB": str(self.db_path),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        for k in ("CLAUDE_CODE_HOST_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"):
            self.env.pop(k, None)
        self._env_patch = mock.patch.dict(os.environ, self.env, clear=True)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        self.set_ap_config(enabled=True)
        self.reader = StubReader()
        self.launched: list[tuple[list[str], str]] = []

    def set_ap_config(self, **cfg):
        d = self.sr / "config"
        d.mkdir(parents=True, exist_ok=True)
        (d / "autopilot.json").write_text(json.dumps(cfg), encoding="utf-8")

    def launcher(self, args, name):
        self.launched.append((args, name))
        return os.getpid()

    def store(self) -> RunStore:
        return RunStore(default_db_path(self.sr))

    def tick(self, **kw):
        kw.setdefault("reader", self.reader)
        kw.setdefault("launcher", self.launcher)
        kw.setdefault("sched_cfg", SCHED)
        kw.setdefault("now", NOW)
        return autopilot.tick(self.sr, **kw)

    def cli(self, *args: str, ok: bool = True):
        proc = subprocess.run(
            [sys.executable, "-B", str(DELIVERY), *args],
            capture_output=True, text=True, env=self.env, cwd=self.work,
        )
        out = json.loads(proc.stdout)
        if ok:
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            return out["data"]
        self.assertNotEqual(proc.returncode, 0)
        return out["error"]


class PersistentStopTelemetryTests(FailureTriageBase):
    def enable_persistent(self, **overrides):
        cfg = stops.config_path(self.sr)
        cfg.parent.mkdir(parents=True, exist_ok=True)
        persistent = {
            "enabled": True,
            "max_reminders": 10,
            "no_progress_limit": 2,
            "max_total_reminders_per_issue": 30,
            "max_replans": 2,
            **overrides,
        }
        cfg.write_text(
            json.dumps({"modes": {c: "enforce" for c in stops.CAUSES}, "persistent": persistent}, indent=2),
            encoding="utf-8",
        )

    def test_record_judgement_telemetry_and_report_aggregation(self):
        self.enable_persistent(max_reminders=4, no_progress_limit=2, max_total_reminders_per_issue=12)
        ref = "WI-TEL-1"
        stops.mark_ready(self.sr, ref, stops.normalize_criteria(["tests pass"]))
        stops.bind(self.sr, ref, session="s1")

        # Turn 1: 3 bounces on same fingerprint -> no_progress_cap escalation on 4th stop
        for i in range(4):
            payload = {
                "session_id": "s1",
                "cwd": str(self.work),
                "hook_event_name": "Stop",
                "turn_id": "t1",
                "last_assistant_message": f"step {i}",
            }
            stop_judge.handle("stop", payload, state_root=self.sr)

        # Turn 2 on another issue: host_limit_hit
        ref2 = "WI-TEL-2"
        stops.mark_ready(self.sr, ref2, stops.normalize_criteria(["docs pass"]))
        stops.bind(self.sr, ref2, session="s2")
        stop_judge.handle("stop", {
            "session_id": "s2",
            "cwd": str(self.work),
            "hook_event_name": "Stop",
            "turn_id": "t2",
            "host_limit_hit": True,
            "last_assistant_message": "stopped",
        }, state_root=self.sr)

        recs = stops.read_records(self.sr)
        stop_recs = [r for r in recs if r.get("issue") == ref and r.get("class") != "escalated:stalled"]
        self.assertEqual(len(stop_recs), 4)
        self.assertEqual([r["reminder_num"] for r in stop_recs], [1, 2, 3, 3])
        self.assertEqual([r["max_reminders"] for r in stop_recs], [4, 4, 4, 4])
        self.assertEqual([r["no_progress_limit"] for r in stop_recs], [2, 2, 2, 2])
        self.assertEqual([r["no_progress_streak"] for r in stop_recs], [0, 1, 2, 3])
        self.assertEqual([r["total_reminders"] for r in stop_recs], [1, 2, 3, 3])
        self.assertEqual([r["max_total_reminders"] for r in stop_recs], [12, 12, 12, 12])
        self.assertEqual([r["checkpoint_only"] for r in stop_recs], [False, False, True, False])
        self.assertNotIn("stall_reason", stop_recs[0])
        self.assertEqual(stop_recs[3]["stall_reason"], "no_progress_cap")
        self.assertFalse(stop_recs[0]["host_limit_hit"])

        s2_rec = next(r for r in recs if r.get("issue") == ref2 and r.get("class") != "escalated:stalled")
        self.assertTrue(s2_rec["host_limit_hit"])
        self.assertEqual(s2_rec["stall_reason"], "host_limit_hit")

        # stops report aggregation (filtered and unfiltered)
        rep1 = stops_cli.report(self.sr, issue=ref)
        pt1 = rep1["persistent_telemetry"]
        self.assertEqual(pt1["persistent_stops"], 4)
        self.assertEqual(pt1["reminders_issued"], 3)
        self.assertEqual(pt1["checkpoint_only_reminders"], 1)
        self.assertEqual(pt1["stalls_total"], 1)  # deduplicated against escalated:stalled
        self.assertEqual(pt1["stalls_by_reason"], {"no_progress_cap": 1})
        self.assertEqual(pt1["reminder_count_stats"], {
            "min": 1, "avg": 2.0, "p95": 3, "max": 3, "histogram": {"1": 1, "2": 1, "3": 1},
        })
        self.assertEqual(pt1["no_progress_stats"], {
            "hits": 3, "max_streak": 3, "configured_limits_seen": [2],
        })
        self.assertEqual(pt1["configured_max_reminders_seen"], [4])
        self.assertIn("persistent stops: 4, reminders: 3", rep1["text"])

        rep_all = stops_cli.report(self.sr)
        self.assertEqual(rep_all["persistent_telemetry"]["stalls_total"], 2)
        self.assertEqual(rep_all["persistent_telemetry"]["stalls_by_reason"], {
            "host_limit_hit": 1, "no_progress_cap": 1,
        })


class FailureTriageStateMachineAndRailsTests(FailureTriageBase):
    def test_deterministic_keys_perms_g1_redaction_and_symlinks(self):
        for src in failure_triage.SOURCES:
            k1 = failure_triage.build_failure_key(src, "id-1", episode="ep-1", code="err")
            k2 = failure_triage.build_failure_key(src, "id-1", episode="ep-1", code="err")
            k3 = failure_triage.build_failure_key(src, "id-1", episode="ep-2", code="err")
            self.assertEqual(k1, k2)
            self.assertNotEqual(k1, k3)

        tok = "ghp_" + "B" * 36
        rec = failure_triage.upsert_failure(
            self.sr,
            source="run_failed",
            primary_id="run-1",
            episode="n1",
            code="runner",
            work_item="WI-1",
            run_id="run-1",
            error_code="runner",
            error_detail=f"Failed with {tok} in {self.home}/proj",
            failure_trace=[f"trace token={tok}"],
        )
        fpath = failure_triage.failure_path(self.sr, rec["failure_key"])
        self.assertEqual(stat.S_IMODE(fpath.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(fpath.parent.stat().st_mode), 0o700)
        raw = fpath.read_text(encoding="utf-8")
        self.assertNotIn(tok, raw)
        self.assertNotIn(str(self.home), raw)

        # Upserting same key is idempotent (preserves state & counts)
        failure_triage.update_failure(self.sr, rec["failure_key"], state="diagnosing", diagnose_attempts=1)
        again = failure_triage.upsert_failure(
            self.sr,
            source="run_failed",
            primary_id="run-1",
            episode="n1",
            code="runner",
            work_item="WI-1",
            run_id="run-1",
            failure_trace=["second line"],
        )
        self.assertEqual(again["state"], "diagnosing")
        self.assertEqual(again["diagnose_attempts"], 1)
        self.assertEqual(len(again["failure_trace"]), 2)

        # Symlink refusal on failures dir
        sym_key = failure_triage.build_failure_key("run_failed", "sym", code="err")
        sym_path = failure_triage.failure_path(self.sr, sym_key)
        target = self.tmp / "outside.json"
        target.write_text("{}", encoding="utf-8")
        os.symlink(target, sym_path)
        with self.assertRaises(stops.StopsError):
            failure_triage.load_failure(self.sr, sym_key)

    def test_diagnosis_safety_rails_and_open_items_for(self):
        rec = failure_triage.upsert_failure(
            self.sr, source="stop_stall", primary_id="WI-R1", work_item="WI-R1",
            checkpoint_ref="WI-R1", max_replans=2,
        )
        # 1. Valid replan passes when under cap
        ok_replan = failure_triage.apply_diagnosis_rails(rec, {
            "action": "replan",
            "root_cause": "Missing fixture setup",
            "confidence": "medium",
            "plan_adjustment": {"new_approach": "Use test fixture", "revised_steps": ["Step 1"], "avoid": ["Old step"]},
        })
        self.assertEqual((ok_replan["action"], ok_replan["downgraded"]), ("replan", False))

        # 2. Cap reached -> downgrade to hitl
        capped = {**rec, "replan_count": 2, "max_replans": 2}
        r_cap = failure_triage.apply_diagnosis_rails(capped, {
            "action": "replan", "root_cause": "Still broken", "confidence": "high",
        })
        self.assertEqual((r_cap["action"], r_cap["downgraded"], r_cap["rail_reason"]), ("hitl", True, "replan_cap"))

        # 3. Malformed / missing root_cause / invalid action / low confidence -> hitl
        for bad, expected_reason in (
            (None, "malformed_payload"),
            ({"action": "replan", "confidence": "high"}, "missing_root_cause"),
            ({"action": "fly", "root_cause": "x", "confidence": "high"}, "invalid_action"),
            ({"action": "replan", "root_cause": "x", "confidence": "low"}, "low_confidence"),
        ):
            res = failure_triage.apply_diagnosis_rails(rec, bad)
            self.assertEqual((res["action"], res["rail_reason"]), ("hitl", expected_reason))

        # 4. Hard gates bypass auto-replan -> hitl
        for kw in ({"paused": True}, {"open_hitl": True}, {"hard_gate": True}):
            res = failure_triage.apply_diagnosis_rails(rec, {
                "action": "replan", "root_cause": "x", "confidence": "high",
            }, **kw)
            self.assertEqual((res["action"], res["downgraded"]), ("hitl", True))

        for code in ("save_failed", "safety_path_requires_human", "unverifiable_liveness", "run_store"):
            res = failure_triage.apply_diagnosis_rails({**rec, "error_code": code}, {
                "action": "replan", "root_cause": "x", "confidence": "high",
            })
            self.assertEqual((res["action"], res["rail_reason"]), ("hitl", "hard_gate"))

        res_pm = failure_triage.apply_diagnosis_rails({**rec, "meta": {"post_merge_sha": "deadbeef"}}, {
            "action": "replan", "root_cause": "x", "confidence": "high",
        })
        self.assertEqual((res_pm["action"], res_pm["rail_reason"]), ("hitl", "post_merge_sha"))

        # 5. Split caps subtasks at 5 and rejects empty
        many_subs = [{"title": f"Task {i}", "type": "task"} for i in range(8)]
        r_split = failure_triage.apply_diagnosis_rails(rec, {
            "action": "split", "root_cause": "Too large", "confidence": "high", "subtasks": many_subs,
        })
        self.assertEqual(r_split["action"], "split")
        self.assertEqual(len(r_split["diagnosis"]["subtasks"]), 5)
        r_empty_split = failure_triage.apply_diagnosis_rails(rec, {
            "action": "split", "root_cause": "Too large", "confidence": "high", "subtasks": [{"title": "  "}],
        })
        self.assertEqual((r_empty_split["action"], r_empty_split["rail_reason"]), ("hitl", "empty_subtasks"))

        # 6. repro_not_reproduced requires evidence + high/medium confidence for confirm_cannot_reproduce
        repro_rec = failure_triage.upsert_failure(
            self.sr, source="repro_not_reproduced", primary_id="b-1", episode="r-1", work_item="b-1",
        )
        ok_conf = failure_triage.apply_diagnosis_rails(repro_rec, {
            "action": "confirm_cannot_reproduce",
            "root_cause": "Fault did not occur in matching env",
            "evidence": ["pytest passed"],
            "confidence": "medium",
        })
        self.assertEqual(ok_conf["action"], "confirm_cannot_reproduce")
        bad_conf = failure_triage.apply_diagnosis_rails(repro_rec, {
            "action": "confirm_cannot_reproduce",
            "root_cause": "Guess",
            "evidence": [],
            "confidence": "high",
        })
        self.assertEqual((bad_conf["action"], bad_conf["rail_reason"]), ("hitl", "missing_evidence"))

        # 7. open_escalation_hitl is idempotent and recognized by stops.open_items_for()
        tok = "ghp_" + "B" * 36
        item1 = failure_triage.open_escalation_hitl(self.sr, rec, reason=f"secret {tok}", question="How to proceed?")
        item2 = failure_triage.open_escalation_hitl(self.sr, rec, reason="second call", question="How to proceed?")
        self.assertEqual(item1["id"], item2["id"])
        self.assertNotIn(tok, item1["body"])
        self.assertEqual(item1["origin"]["purpose"], "failure_escalation")
        stops.mark_ready(self.sr, "WI-R1", stops.normalize_criteria(["AC1"]))
        found_items = stops.open_items_for(self.sr, "WI-R1")
        self.assertEqual([i["id"] for i in found_items], [item1["id"]])

    def test_remove_stall_rejects_symlink_and_meta_worktree_redacted_and_split_buckets(self):
        # Must-Fix #9: remove_stall refuses symlink chain under stalls/
        outside = self.tmp / "outside.json"
        outside.write_text('{"ref":"WI-SYM"}', encoding="utf-8")
        st_dir = stops.stalls_dir(self.sr)
        st_dir.mkdir(parents=True, exist_ok=True)
        sym = st_dir / "WI-SYM.json"
        os.symlink(outside, sym)
        with self.assertRaises(stops.StopsError):
            stops.remove_stall(self.sr, "WI-SYM")
        self.assertTrue(outside.exists())

        # Polish #4: $HOME in meta["worktree"] is redacted to ~ on disk
        wt_under_home = str(self.home / "proj" / "wt1")
        rec = failure_triage.upsert_failure(
            self.sr, source="run_failed", primary_id="r-home", episode="e1",
            work_item="WI-HOME", run_id="r-home", meta={"worktree": wt_under_home},
        )
        self.assertNotIn(str(self.home), rec["meta"]["worktree"])
        self.assertTrue(rec["meta"]["worktree"].startswith("~/"))

        # Polish #3: split_children keeps unique refs across splits, preserves suggestion bucket, keeps bugs in intake
        db = data_mod.Data(self.db_path)
        db.ensure()
        q = work_items.WorkItems(db, "demo", None)
        sug = db.add("work_item", {
            "title": "Idea", "type": "feature", "bucket": "suggestion", "status": "intake",
            "auto_start": False, "visibility": "shared", "repos": ["loome"],
        })["record"]
        c1 = q.split_children(sug["id"], [
            {"title": "Bug part", "type": "bug", "acceptance": ["repro first"]},
            {"title": "Task part", "type": "task", "acceptance": ["done"]},
        ])
        c2 = q.split_children(sug["id"], [{"title": "Another bug", "type": "bug"}])
        self.assertEqual(len(c1), 2)
        self.assertEqual(len(c2), 1)
        self.assertNotEqual(c1[0]["id"], c2[0]["id"])
        self.assertNotEqual(q.load(c1[0]["id"])[0]["ref"], q.load(c2[0]["id"])[0]["ref"])
        for child in c1 + c2:
            self.assertEqual(child["bucket"], "suggestion")
            self.assertEqual(child["status"], "intake")
            self.assertFalse(child["auto_start"])


class MetaFailureAndSweepIntegrationTests(FailureTriageBase):
    def test_meta_failure_guarantee_on_diagnostician_crash_timeout_config_and_no_recursion(self):
        # Create a failed work_item run -> Tick 1 sweeps & launches diagnostician
        self.store().create_run(
            "run-f1", kind="background", status="failed", work_item_ref="WI-M1",
            error_code="runner", error_detail="boom",
            start_args={"cwd": str(self.work), "autopilot": {"item": {"id": "WI-M1", "title": "t"}, "nonce": "n1"}},
        )
        out1 = self.tick()
        self.assertEqual(len(out1["diagnose_started"]), 1)
        diag_run_id = out1["diagnose_started"][0]["run_id"]
        fkey = out1["diagnose_started"][0]["failure_key"]

        # Diagnostician itself fails with timeout (`manual`, error_code="timeout") -> NEVER self-diagnosed, routed to ops_recovery
        self.store().transition(diag_run_id, ["running"], "manual", error_code="timeout", error_detail="timed out")
        out2 = self.tick()
        self.assertEqual(out2["diagnose_started"], [])
        self.assertEqual(len(out2["ops_recovery_opened"]), 1)
        self.assertTrue(out2["ops_recovery_opened"][0].startswith("OR-"))
        rec = failure_triage.load_failure(self.sr, fkey)
        self.assertEqual(rec["state"], "resolved")
        ops_recs = hitl.list_ops_recovery(self.sr, status="open")
        self.assertEqual(len(ops_recs), 1)
        self.assertIn("timeout", ops_recs[0]["detail"])
        self.assertIn("boom", ops_recs[0]["detail"])
        self.assertEqual(hitl.list_items(self.sr), [])

        # Next 3 ticks remain idempotent (no new diag runs, no duplicate HITL)
        self.launched.clear()
        for _ in range(3):
            self.tick()
        self.assertEqual(self.launched, [])
        self.assertEqual(hitl.list_items(self.sr), [])

    def test_meta_failure_missing_pool_and_wait_cap_and_run_store_error(self):
        # 1. Missing/disabled pool -> immediate HITL fallback
        self.store().create_run(
            "run-nopool", kind="background", status="failed", work_item_ref="WI-NP",
            error_code="runner", error_detail="orig fail",
            start_args={"cwd": str(self.work), "autopilot": {"item": {"id": "WI-NP"}, "nonce": "n1"}},
        )
        bad_sched = {
            "auto_continue": {"enabled": True, "max_attempts": 3},
            "task_types": {"research": ["p1"]},
            "pools": {"p1": {"host": "antigravity", "enabled": False}},
        }
        out = self.tick(sched_cfg=bad_sched)
        self.assertEqual(self.launched, [])
        self.assertEqual(len(out["ops_recovery_opened"]), 1)

        # 2. Closed admission wait_cap escalation (diagnose_wait_cap_ticks=2)
        self.set_ap_config(enabled=True, diagnose_wait_cap_ticks=2)
        self.reader.pressure = "critical"  # closes admission
        self.store().create_run(
            "run-closed-adm", kind="background", status="failed", work_item_ref="WI-WC",
            error_code="runner", error_detail="failed under pressure",
            start_args={"cwd": str(self.work), "autopilot": {"item": {"id": "WI-WC"}, "nonce": "n2"}},
        )
        out_a = self.tick()  # wait_ticks=1
        self.assertEqual(out_a["admission"]["admit"], False)
        self.assertEqual(len(out_a["failures_swept"]), 1)
        self.assertEqual(out_a["failure_hitl_opened"], [])
        out_b = self.tick()  # wait_ticks=2 -> cap hit -> immediate ops_recovery!
        self.assertEqual(len(out_b["ops_recovery_opened"]), 1)

        # 3. RunStore open failure -> direct JSONL blocking HITL
        with mock.patch.object(autopilot, "RunStore", side_effect=RuntimeError("sqlite locked")):
            out_rs = self.tick()
        self.assertEqual(len(out_rs["failure_hitl_opened"]), 1)
        rs_item = hitl.get(self.sr, out_rs["failure_hitl_opened"][0])
        self.assertEqual(rs_item["urgency"], "blocking")
        self.assertIn("run_store", rs_item["body"])

    def test_prune_preserves_failed_inbox_and_obsolete_sweep_never_close_escalation_hitl(self):
        self.store().create_run(
            "run-msg", kind="background", status="failed", work_item_ref="WI-MSG",
            error_code="runner", error_detail="crashed",
            start_args={"cwd": str(self.work), "autopilot": {"item": {"id": "WI-MSG"}, "nonce": "n1"}},
        )
        inbox = wake.inbox_dir(self.sr, "run-msg")
        inbox.mkdir(parents=True, exist_ok=True)
        msg = inbox / "u1.msg"
        msg.write_text("important follow-up", encoding="utf-8")

        # Tick 1: sweeps run-msg -> diagnose running; _prune MUST keep msg!
        self.tick()
        self.assertTrue(msg.exists())

        # Escalate diag run to ops_recovery
        drow = next(r for r in self.store().list_runs(kind="background")
                    if (r.get("start_args") or {}).get("autopilot", {}).get("diagnose"))
        self.store().transition(drow["run_id"], ["running"], "manual", error_code="runner")
        self.tick()
        ops_recs = hitl.list_ops_recovery(self.sr, status="open")
        self.assertEqual(len(ops_recs), 1)
        self.assertTrue(msg.exists())

        # Backdate created_at > 30 days and run hitl.sweep + autopilot._close_obsolete
        res_sweep = hitl.sweep(
            self.sr, older_than_days=0, notices=True, noted_notices=True, stale_runs=True,
            apply=True, by="tester", now=NOW + dt.timedelta(days=30),
            run_status=lambda _rid: "failed",
        )
        self.assertEqual(res_sweep["closed"], [])
        self.assertEqual(len(hitl.list_ops_recovery(self.sr, status="open")), 1)

        # Resolve ops_recovery -> next tick _prune deletes msg cleanly
        hitl.resolve_ops_recovery(self.sr, ops_recs[0]["id"], reason="answered", by="owner")
        self.tick()
        self.assertFalse(msg.exists())

    def test_sweep_catches_interactive_stall_replan_and_split_and_config_error_without_pool_card(self):
        # 1. Interactive stall -> diagnose -> replan updates checkpoint
        ref = "WI-STALL-1"
        stops.mark_ready(self.sr, ref, stops.normalize_criteria(["AC1"]))
        stops.bind(self.sr, ref, session="s-stall")
        stops.write_stall_escalation(
            self.sr, ref, session="s-stall", host="cli", stall_reason="reminder_cap",
            mode="enforce", git_state=None, fingerprint="fp-1", reminder_count=4, no_progress_streak=2,
        )
        out1 = self.tick()
        self.assertEqual(len(out1["diagnose_started"]), 1)
        drow = next(r for r in self.store().list_runs(kind="background")
                    if (r.get("start_args") or {}).get("autopilot", {}).get("diagnose"))
        dsa = dict(drow["start_args"])
        dsa["last_result"] = {"text": "```json\n" + json.dumps({
            "action": "replan",
            "root_cause": "Wrong import path",
            "evidence": ["ImportError in foo.py"],
            "confidence": "high",
            "plan_adjustment": {
                "new_approach": "Import from core.workflow instead",
                "revised_steps": ["Update import", "Re-run pytest"],
                "avoid": ["Old relative import"],
            },
        }) + "\n```"}
        self.store().set_fields(drow["run_id"], start_args=dsa)
        self.store().transition(drow["run_id"], ["running"], "ready")
        out2 = self.tick()
        self.assertEqual(out2["diagnose_finished"][0]["action"], "replan")
        cp = stops.read_checkpoint(self.sr, ref)
        self.assertEqual(cp["state"], "replanning")
        self.assertEqual(cp["replan_count"], 1)
        self.assertEqual(cp["diagnosis"]["plan_adjustment"]["new_approach"], "Import from core.workflow instead")
        self.assertEqual(stops.list_stalls(self.sr), [])

        # 2. Split creates child work items inheriting auto_start only if parent auto_start=True
        db = data_mod.Data(self.db_path)
        db.ensure()
        q = work_items.WorkItems(db, "demo", None)
        p_rec = db.add("work_item", {
            "title": "Big feature", "type": "feature", "status": "ready",
            "auto_start": True, "priority": "P1", "visibility": "shared", "repos": ["loome"],
        })["record"]
        parent_id = p_rec["id"]
        stops.write_stall_escalation(
            self.sr, p_rec["alias"], session="s-split", host="cli", stall_reason="reminder_cap",
            mode="enforce", git_state=None, fingerprint="fp-2", reminder_count=4, no_progress_streak=2,
        )
        out_s1 = self.tick()
        drow2 = next(r for r in self.store().list_runs(kind="background")
                     if (r.get("start_args") or {}).get("autopilot", {}).get("diagnose") and r["run_id"] != drow["run_id"])
        dsa2 = dict(drow2["start_args"])
        dsa2["last_result"] = {"text": json.dumps({
            "action": "split",
            "root_cause": "Task spans 2 independent modules",
            "confidence": "high",
            "subtasks": [
                {"title": "Part A", "type": "task", "acceptance": ["A passes"]},
                {"title": "Part B", "type": "task", "acceptance": ["B passes"], "depends_on_prev": True},
            ],
        })}
        self.store().set_fields(drow2["run_id"], start_args=dsa2)
        self.store().transition(drow2["run_id"], ["running"], "ready")
        out_s2 = self.tick(intake_split=lambda pref, subs: q.split_children(pref, subs))
        self.assertEqual(out_s2["diagnose_finished"][0]["action"], "split")
        self.assertEqual(out_s2["diagnose_finished"][0]["children"], 2)
        children = [r for r in db.q(kind="work_item") if r["data"].get("parent") == parent_id]
        self.assertEqual(len(children), 2)
        self.assertTrue(all(c["data"]["auto_start"] is True for c in children))

        # 3. Manual CONFIG_ERRORS row whose pool card is absent/removed gets swept
        self.store().create_run(
            "run-cfg-orphan", kind="background", status="manual", work_item_ref="WI-CFG",
            pool="removed-pool", error_code="billing_error", error_detail="billing_error",
            start_args={"cwd": str(self.work), "autopilot": {"item": {"id": "WI-CFG"}, "processed": "manual"}},
        )
        out_cfg = self.tick(sched_cfg=None)
        self.assertTrue(any(f["work_item"] == "WI-CFG" for f in out_cfg["failures_swept"]))

    def test_manual_owner_stopped_cleaned_keep_chosen_and_closed_h6_never_swept(self):
        """Must-Fix #3: owner-stopped/cleaned/keep_chosen/closed-H6 manual runs are never swept."""
        self.store().create_run(
            "run-stopped", kind="background", status="manual", work_item_ref="WI-STOP",
            error_code="stopped", start_args={"cwd": str(self.work), "autopilot": {"custody": "stopped", "processed": "manual"}},
        )
        self.store().create_run(
            "run-cleaned", kind="background", status="manual", work_item_ref="WI-CLN",
            error_code="runner", start_args={"cwd": str(self.work), "autopilot": {"cleaned": True, "processed": "manual"}},
        )
        self.store().create_run(
            "run-kept", kind="background", status="manual", work_item_ref="WI-KEPT",
            error_code="runner", start_args={"cwd": str(self.work), "autopilot": {"save": {"reason": "keep_chosen"}, "processed": "manual"}},
        )
        self.store().create_run(
            "run-h6-closed", kind="background", status="manual", work_item_ref="WI-H6C",
            error_code="runner", start_args={"cwd": str(self.work), "autopilot": {"processed": "manual"}},
        )
        h6_ok = hitl.open_item(
            self.sr, hitl_type="triage_decision", title="Manual run", body="b", choices=["discard"],
            admission_class="human_reply", work_item_id="WI-H6C", questions=[{"question": "Discard?"}],
            origin={"kind": "run", "run_id": "run-h6-closed", "mode": "question"}, gate="H6",
        )
        hitl.close_item(self.sr, h6_ok["id"], reason="answered", answer="discard", by="owner")

        # save_failed WITH closed H6 must STILL be swept & escalated!
        self.store().create_run(
            "run-save-fail", kind="background", status="manual", work_item_ref="WI-SF",
            error_code="runner", start_args={"cwd": str(self.work), "autopilot": {"save": {"reason": "save_failed"}, "processed": "manual"}},
        )
        h6_sf = hitl.open_item(
            self.sr, hitl_type="triage_decision", title="Save failed", body="b", choices=["keep"],
            admission_class="human_reply", work_item_id="WI-SF", questions=[{"question": "Keep?"}],
            origin={"kind": "run", "run_id": "run-save-fail", "mode": "question"}, gate="H6",
        )
        hitl.close_item(self.sr, h6_sf["id"], reason="answered", answer="keep", by="owner")

        out = self.tick()
        swept_wis = {f["work_item"] for f in out["failures_swept"]}
        self.assertNotIn("WI-STOP", swept_wis)
        self.assertNotIn("WI-CLN", swept_wis)
        self.assertNotIn("WI-KEPT", swept_wis)
        self.assertNotIn("WI-H6C", swept_wis)
        self.assertIn("WI-SF", swept_wis)
        self.assertTrue(out["failure_hitl_opened"] or out["ops_recovery_opened"])

    def test_cumulative_max_replans_across_nonces_and_recurring_replanning_escalates(self):
        """Must-Fix #4: cumulative replan_count survives new nonces & recurring same-key replanning re-enters triage."""
        # (a) Same work_item + run_id failing across 3 nonces hits max_replans=2 -> HITL
        prompt = self.sr / "orig-task.txt"
        prompt.write_text("Original task prompt body", encoding="utf-8")
        wt_cum = self.tmp / "wt-cum"
        wt_cum.mkdir()
        self.store().create_run(
            "run-cum-1", kind="background", status="failed", work_item_ref="WI-CUM",
            worktree=str(wt_cum), error_code="runner", error_detail="boom-1",
            start_args={"cwd": str(wt_cum), "directory_id": autopilot._directory_id(wt_cum),
                        "plain_directory": True, "prompt_file": str(prompt),
                        "autopilot": {"item": {"id": "WI-CUM"}, "nonce": "n1"}},
        )
        for idx, nonce in enumerate(("n1", "n2", "n3"), start=1):
            out = self.tick()
            if idx <= 2:
                self.assertEqual(len(out["diagnose_started"]), 1, idx)
                drow = self.store().get_run(out["diagnose_started"][0]["run_id"])
                dsa = dict(drow["start_args"])
                dsa["last_result"] = {"text": json.dumps({
                    "action": "replan", "root_cause": f"cause {idx}", "confidence": "high",
                    "plan_adjustment": {"new_approach": f"try {idx}"},
                })}
                self.store().set_fields(drow["run_id"], start_args=dsa)
                self.store().transition(drow["run_id"], ["running"], "ready")
                out_f = self.tick()
                self.assertEqual(out_f["diagnose_finished"][0]["action"], "replan")
                # Simulate the replanned run running and failing again with a new nonce
                cur = self.store().get_run("run-cum-1")
                csa = dict(cur["start_args"])
                csa["autopilot"]["nonce"] = f"n{idx + 1}"
                self.store().transition("run-cum-1", ["queued"], "failed", error_code="runner", start_args=csa)
            else:
                # 3rd failure carries cumulative replan_count=2 -> bypassed directly to ops_recovery!
                self.assertEqual(out["diagnose_started"], [])
                self.assertTrue(out["ops_recovery_opened"])

        # (b) Recurring stop_stall under SAME failure_key while in state='replanning' re-enters triage & escalates when capped
        ref = "WI-REC-STALL"
        stops.mark_ready(self.sr, ref, stops.normalize_criteria(["AC"]))
        stops.bind(self.sr, ref, session="s-rec")
        stops.write_stall_escalation(
            self.sr, ref, session="s-rec", host="cli", stall_reason="no_progress_cap",
            mode="enforce", git_state=None, fingerprint="same-fp", reminder_count=3, no_progress_streak=2,
        )
        # Replan once
        o1 = self.tick()
        dr1 = self.store().get_run(o1["diagnose_started"][0]["run_id"])
        s1 = dict(dr1["start_args"])
        s1["last_result"] = {"text": json.dumps({
            "action": "replan", "root_cause": "r1", "confidence": "high",
            "plan_adjustment": {"new_approach": "a1"},
        })}
        self.store().set_fields(dr1["run_id"], start_args=s1)
        self.store().transition(dr1["run_id"], ["running"], "ready")
        self.tick()
        # Re-emit identical stall while triage record is 'replanning' -> replan 2 -> then emit 3rd -> HITL!
        for step in (2, 3):
            stops.write_stall_escalation(
                self.sr, ref, session="s-rec", host="cli", stall_reason="no_progress_cap",
                mode="enforce", git_state=None, fingerprint="same-fp", reminder_count=3, no_progress_streak=2,
            )
            os_tick = self.tick()
            if step == 2:
                self.assertEqual(len(os_tick["diagnose_started"]), 1)
                dr2 = self.store().get_run(os_tick["diagnose_started"][0]["run_id"])
                s2 = dict(dr2["start_args"])
                s2["last_result"] = {"text": json.dumps({
                    "action": "replan", "root_cause": "r2", "confidence": "high",
                    "plan_adjustment": {"new_approach": "a2"},
                })}
                self.store().set_fields(dr2["run_id"], start_args=s2)
                self.store().transition(dr2["run_id"], ["running"], "ready")
                self.tick()
            else:
                self.assertEqual(os_tick["diagnose_started"], [])
                self.assertTrue(os_tick["ops_recovery_opened"])

    def test_restart_replan_preserves_task_prompt_and_refuses_live_or_abandoned_and_temp_dir_cleanup(self):
        """Must-Fix #5 & #7 + Polish #1: restart keeps prompt_file, refuses live/abandoned, cleans temp diagnose dir."""
        orig_prompt = self.sr / "task-prompt.md"
        orig_prompt.write_text("Implement widget X cleanly", encoding="utf-8")
        # 1a. Sessionless failed run with valid plain workspace -> restart preserves original task prompt
        wt_rst = self.tmp / "wt-rst"
        wt_rst.mkdir()
        self.store().create_run(
            "run-rst-1", kind="background", status="failed", work_item_ref="WI-RST",
            worktree=str(wt_rst), error_code="runner", error_detail="boom",
            start_args={"cwd": str(wt_rst), "directory_id": autopilot._directory_id(wt_rst),
                        "plain_directory": True, "prompt_file": str(orig_prompt),
                        "autopilot": {"item": {"id": "WI-RST"}, "nonce": "r1"}},
        )
        o1 = self.tick()
        drow = self.store().get_run(o1["diagnose_started"][0]["run_id"])
        dsa = dict(drow["start_args"])
        dsa["last_result"] = {"text": json.dumps({
            "action": "replan", "root_cause": "bad flag", "confidence": "high",
            "plan_adjustment": {"new_approach": "Pass --safe flag"},
        })}
        self.store().set_fields(drow["run_id"], start_args=dsa)
        self.store().transition(drow["run_id"], ["running"], "ready")
        o2 = self.tick()
        self.assertEqual(o2["diagnose_finished"][0]["action"], "replan")
        queued_src = self.store().get_run("run-rst-1")
        self.assertEqual(queued_src["status"], "queued")
        res = queued_src["start_args"]["autopilot"]["resume"]
        self.assertEqual(res["reason"], "restart")
        rtxt = Path(res["prompt_file"]).read_text(encoding="utf-8")
        self.assertIn("Implement widget X cleanly", rtxt)
        self.assertIn("Pass --safe flag", rtxt)
        self.store().transition("run-rst-1", ["queued"], "done")

        # 1b. Must-Fix #7: No worktree & no single repo -> creates temp autopilot/diagnose/<key> and cleans it up!
        stops.mark_ready(self.sr, "WI-DIAG-TMP", stops.normalize_criteria(["AC1"]))
        stops.bind(self.sr, "WI-DIAG-TMP", session="s-tmp")
        stops.write_stall_escalation(
            self.sr, "WI-DIAG-TMP", session="s-tmp", host="cli", stall_reason="reminder_cap",
            mode="enforce", git_state=None, fingerprint="fp-tmp", reminder_count=3, no_progress_streak=2,
        )
        ot1 = self.tick()
        dt_row = self.store().get_run(ot1["diagnose_started"][0]["run_id"])
        diag_wt = Path(dt_row["worktree"])
        self.assertTrue(autopilot._inside_diagnose_dir(self.sr, str(diag_wt)))
        self.assertTrue(diag_wt.is_dir())
        dt_sa = dict(dt_row["start_args"])
        dt_sa["last_result"] = {"text": json.dumps({
            "action": "replan", "root_cause": "bad step", "confidence": "high",
            "plan_adjustment": {"new_approach": "Try step 2"},
        })}
        self.store().set_fields(dt_row["run_id"], start_args=dt_sa)
        self.store().transition(dt_row["run_id"], ["running"], "ready")
        ot2 = self.tick()
        self.assertEqual(ot2["diagnose_finished"][0]["action"], "replan")
        self.assertFalse(diag_wt.exists())  # Must-Fix #7 cleanup!

        # 2. Live process or abandoned custody -> refuses auto-replan and escalates to HITL
        wt_live = self.tmp / "wt-live"
        wt_live.mkdir()
        self.store().create_run(
            "run-live", kind="background", status="failed", work_item_ref="WI-LIVE",
            worktree=str(wt_live), pid=os.getpid(), error_code="runner",
            start_args={"cwd": str(wt_live), "directory_id": autopilot._directory_id(wt_live),
                        "plain_directory": True, "prompt_file": str(orig_prompt),
                        "autopilot": {"item": {"id": "WI-LIVE"}, "nonce": "lv1"}},
        )
        ol1 = self.tick()
        d_live = self.store().get_run(ol1["diagnose_started"][0]["run_id"])
        dl_sa = dict(d_live["start_args"])
        dl_sa["last_result"] = {"text": json.dumps({
            "action": "replan", "root_cause": "x", "confidence": "high",
            "plan_adjustment": {"new_approach": "y"},
        })}
        self.store().set_fields(d_live["run_id"], start_args=dl_sa)
        self.store().transition(d_live["run_id"], ["running"], "ready")
        with mock.patch.object(autopilot, "_effective_liveness", return_value="live"):
            ol2 = self.tick()
        self.assertEqual(ol2["diagnose_finished"][0]["action"], "hitl")
        self.assertEqual(self.store().get_run("run-live")["status"], "failed")
        self.store().transition("run-live", ["failed"], "done")

        # 2b. Sessionless restart with missing prompt_file refuses auto-replan -> HITL
        wt_nopr = self.tmp / "wt-nopr"
        wt_nopr.mkdir()
        self.store().create_run(
            "run-nopr", kind="background", status="failed", work_item_ref="WI-NOPR",
            worktree=str(wt_nopr), error_code="runner",
            start_args={"cwd": str(wt_nopr), "directory_id": autopilot._directory_id(wt_nopr),
                        "plain_directory": True, "prompt_file": str(self.sr / "missing-prompt.md"),
                        "autopilot": {"item": {"id": "WI-NOPR"}, "nonce": "np1"}},
        )
        onp1 = self.tick()
        d_np = self.store().get_run(onp1["diagnose_started"][0]["run_id"])
        dnp_sa = dict(d_np["start_args"])
        dnp_sa["last_result"] = {"text": json.dumps({
            "action": "replan", "root_cause": "x", "confidence": "high",
            "plan_adjustment": {"new_approach": "y"},
        })}
        self.store().set_fields(d_np["run_id"], start_args=dnp_sa)
        self.store().transition(d_np["run_id"], ["running"], "ready")
        onp2 = self.tick()
        self.assertEqual(onp2["diagnose_finished"][0]["action"], "hitl")
        self.assertEqual(self.store().get_run("run-nopr")["status"], "failed")

        # 3. Polish #1: _diagnose_cwd prefers existing meta["worktree"] (even ~/ redacted) over resolve_repo
        real_wt = self.home / "wt-prefer"
        real_wt.mkdir()
        repo_dir = self.tmp / "repo-fallback"
        repo_dir.mkdir()
        c_dummy = autopilot._Ctx(self.sr, self.store(), {}, None, {}, self.launcher, None,
                                 lambda _n: repo_dir, None, SCHED, NOW, {})
        rec_wt = {"failure_key": "k-wt", "meta": {"worktree": "~/wt-prefer", "repos": ["svc"]}}
        chosen, cleanup = autopilot._diagnose_cwd(c_dummy, rec_wt)
        self.assertEqual((chosen.resolve(), cleanup), (real_wt.resolve(), False))

    def test_handle_phase_errors_transient_streak_one_clears_and_two_escalates(self):
        """Polish #2: single transient phase error does NOT immediately escalate on streak=1."""
        out1 = {"errors": [{"phase": "branch_sync", "error": "transient network glitch"}], "failure_hitl_opened": []}
        autopilot._handle_phase_errors(self.sr, out1, NOW)
        self.assertEqual(out1["failure_hitl_opened"], [])
        self.assertEqual(failure_triage.list_failures(self.sr, include_resolved=True), [])
        # Clean tick clears the streak
        autopilot._handle_phase_errors(self.sr, {"errors": [], "failure_hitl_opened": []}, NOW + dt.timedelta(minutes=5))
        # Two consecutive ticks with same phase error DO escalate
        out2 = {"errors": [{"phase": "branch_sync", "error": "still broken"}], "failure_hitl_opened": []}
        autopilot._handle_phase_errors(self.sr, out2, NOW + dt.timedelta(minutes=10))
        self.assertEqual(out2["failure_hitl_opened"], [])
        out3 = {"errors": [{"phase": "branch_sync", "error": "still broken"}], "failure_hitl_opened": []}
        autopilot._handle_phase_errors(self.sr, out3, NOW + dt.timedelta(minutes=15))
        self.assertEqual(len(out3["failure_hitl_opened"]), 1)


class OptionACannotReproduceTests(FailureTriageBase):
    def _repro_run(self, run_id: str, item_id: str, result: dict):
        wt = self.sr / "autopilot" / "worktrees" / f"repro-{run_id}"
        wt.mkdir(parents=True, exist_ok=True)
        (wt / autopilot.REPRO_RESULT).write_text(json.dumps(result), encoding="utf-8")
        self.store().create_run(
            run_id, kind="background", status="ready", work_item_ref=item_id,
            worktree=str(wt), task_type="repro",
            start_args={"autopilot": {"repro": {"id": item_id, "alias": "IN-BUG1", "title": "bug", "basis": "b1"}}},
        )

    def test_option_a_confirm_cannot_reproduce_and_replan(self):
        db = data_mod.Data(self.db_path)
        db.ensure()
        q = work_items.WorkItems(db, "demo", None)
        from types import SimpleNamespace
        added = q.add(SimpleNamespace(
            source="bot", ref="bug-1", title="crash on save", summary="s", requester="bob",
            assignee=None, type="bug", kind=None, repo=["svc"], priority=None, link=[],
            received_at=None, due=None, trigger=None, by="bob",
        ))
        bug_id = added["id"]
        basis = work_items.repro_basis(q.load(bug_id)[0])
        self._repro_run("r-nr-1", bug_id, {
            "outcome": "not_reproduced", "evidence": "ran test_save, passed", "environment": "py3.13",
        })

        def rec_repro(iid, res):
            return q.repro_result(iid, {**res, "basis": basis}, by="autopilot")

        # Tick 1: does NOT blindly decline; routes to Option A AI diagnostician
        out1 = self.tick(intake_repro=rec_repro)
        self.assertEqual(out1["auto_declined"], [])
        self.assertEqual(q.load(bug_id)[0]["status"], "intake")
        self.assertEqual(len(out1["diagnose_started"]), 1)

        # Case 1: Diagnostician returns `confirm_cannot_reproduce` -> declines + standalone traceable HITL notice
        drow = next(r for r in self.store().list_runs(kind="background")
                    if (r.get("start_args") or {}).get("autopilot", {}).get("diagnose"))
        dsa = dict(drow["start_args"])
        dsa["last_result"] = {"text": json.dumps({
            "action": "confirm_cannot_reproduce",
            "root_cause": "Confirmed test_save executed exact reported scenario and passed.",
            "evidence": ["ran test_save, passed"],
            "confidence": "high",
        })}
        self.store().set_fields(drow["run_id"], start_args=dsa)
        self.store().transition(drow["run_id"], ["running"], "ready")
        out2 = self.tick(intake_repro=rec_repro)
        self.assertEqual(len(out2["auto_declined"]), 1)
        self.assertEqual(q.load(bug_id)[0]["status"], "declined")
        self.assertEqual(q.load(bug_id)[0]["reason_code"], "cannot_reproduce")
        notice_id = out2["diagnose_finished"][0]["notice_id"]
        notice = hitl.get(self.sr, notice_id)
        self.assertEqual(notice["origin"]["purpose"], "cannot_reproduce_notice")
        self.assertEqual(notice["origin"]["work_item"], bug_id)

        # Case 2: Replan on insufficient evidence clears repro-attempts and injects guidance
        bug2 = q.add(SimpleNamespace(
            source="bot", ref="bug-2", title="flaky race", summary="s", requester="bob",
            assignee=None, type="bug", kind=None, repo=["svc"], priority=None, link=[],
            received_at=None, due=None, trigger=None, by="bob",
        ))["id"]
        self._repro_run("r-nr-2", bug2, {
            "outcome": "not_reproduced", "evidence": "ran once without concurrency", "environment": "py3.13",
        })
        out3 = self.tick(intake_repro=rec_repro)
        drow2 = next(r for r in self.store().list_runs(kind="background")
                     if (r.get("start_args") or {}).get("autopilot", {}).get("diagnose") and r["run_id"] != drow["run_id"])
        dsa2 = dict(drow2["start_args"])
        dsa2["last_result"] = {"text": json.dumps({
            "action": "replan",
            "root_cause": "Single-threaded run cannot trigger race condition",
            "evidence": ["ran once without concurrency"],
            "confidence": "high",
            "plan_adjustment": {"new_approach": "Run with 8 concurrent threads for 50 iterations"},
        })}
        self.store().set_fields(drow2["run_id"], start_args=dsa2)
        self.store().transition(drow2["run_id"], ["running"], "ready")
        out4 = self.tick(intake_repro=rec_repro)
        self.assertEqual(out4["diagnose_finished"][0]["action"], "replan")
        self.assertEqual(q.load(bug2)[0]["status"], "intake")
        guidance = autopilot._pop_repro_guidance(self.sr, bug2)
        self.assertIn("8 concurrent threads", guidance)

    def test_option_a_replan_launches_fresh_repro_and_hitl_never_auto_declines(self):
        """Must-Fix #2 & #8: Option A replan launches fresh repro next tick; Option A hitl never auto-declines;
        blocked+asks_owner does NOT route to repro_failed while failed+asks_owner DOES."""
        db = data_mod.Data(self.db_path)
        db.ensure()
        q = work_items.WorkItems(db, "demo", None)
        from types import SimpleNamespace

        def make_bug(ref: str) -> str:
            return q.add(SimpleNamespace(
                source="bot", ref=ref, title=ref, summary="s", requester="bob",
                assignee=None, type="bug", kind=None, repo=["svc"], priority=None, link=[],
                received_at=None, due=None, trigger=None, by="bob",
            ))["id"]

        self.set_ap_config(enabled=True, slots={"background": 5})
        b_rep = make_bug("bug-replan")
        b_hitl = make_bug("bug-hitl")
        b_blk = make_bug("bug-blocked")
        repo = self.tmp / "svc"
        repo.mkdir(exist_ok=True)
        subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.st"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
        (repo / "a.txt").write_text("x\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
        origin = self.tmp / "svc-origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(origin)], check=True)
        subprocess.run(["git", "-C", str(repo), "push", "-q", "-u", "origin", "main"], check=True)

        # Case 1: Option A replan -> next tick launches a fresh repro run for b_rep
        self._repro_run("r-opt-rep", b_rep, {"outcome": "not_reproduced", "evidence": "ran once", "environment": "py3.13"})
        pending_ids = {b_rep}
        def pending_list():
            out_p = []
            for iid in sorted(pending_ids):
                it = q.load(iid)[0]
                out_p.append({**work_items.ident(it), "repos": list(it.get("repos") or []), "basis": "b1"})
            return out_p
        self.tick(
            intake_repro=lambda iid, res: {"asks_owner": False, "status": "intake"},
            intake_repro_pending=pending_list,
            resolve_repo=lambda _n: repo,
        )
        dr = next(r for r in self.store().list_runs(kind="background")
                  if (r.get("start_args") or {}).get("autopilot", {}).get("diagnose"))
        dsa = dict(dr["start_args"])
        dsa["last_result"] = {"text": json.dumps({
            "action": "replan", "root_cause": "missing seed", "confidence": "high",
            "plan_adjustment": {"new_approach": "Seed DB first"},
        })}
        self.store().set_fields(dr["run_id"], start_args=dsa)
        self.store().transition(dr["run_id"], ["running"], "ready")
        self.launched.clear()
        self.tick(
            intake_repro=lambda iid, res: {"asks_owner": False, "status": "intake"},
            intake_repro_pending=pending_list,
            resolve_repo=lambda _n: repo,
        )
        # Repro run was superseded -> next tick launches a fresh repro run!
        out_fresh = self.tick(
            intake_repro=lambda iid, res: {"asks_owner": False, "status": "intake"},
            intake_repro_pending=pending_list,
            resolve_repo=lambda _n: repo,
        )
        fresh_repro = [r for r in self.store().list_runs(kind="background")
                       if (r.get("start_args") or {}).get("autopilot", {}).get("repro") and r["run_id"] != "r-opt-rep"]
        self.assertEqual(len(fresh_repro), 1)
        self.assertIn("Seed DB first", Path(fresh_repro[0]["start_args"]["prompt_file"]).read_text(encoding="utf-8"))
        self.assertEqual(out_fresh["auto_declined"], [])

        # Case 2: Option A hitl -> _settle_repro never auto-declines on subsequent ticks
        pending_ids.clear()
        pending_ids.add(b_hitl)
        self._repro_run("r-opt-hitl", b_hitl, {"outcome": "not_reproduced", "evidence": "maybe", "environment": "py3.13"})
        self.tick(
            intake_repro=lambda iid, res: {"asks_owner": True, "status": "declined"},
            intake_repro_pending=pending_list,
        )
        dr_h = next(r for r in self.store().list_runs(kind="background")
                    if (r.get("start_args") or {}).get("autopilot", {}).get("diagnose")
                    and r.get("work_item_ref") == b_hitl)
        dh_sa = dict(dr_h["start_args"])
        dh_sa["last_result"] = {"text": json.dumps({
            "action": "hitl", "root_cause": "Needs owner check", "confidence": "high",
        })}
        self.store().set_fields(dr_h["run_id"], start_args=dh_sa)
        self.store().transition(dr_h["run_id"], ["running"], "ready")
        declines: list[str] = []
        o_h1 = self.tick(
            intake_repro=lambda iid, res: declines.append(iid) or {"asks_owner": True, "status": "declined"},
            intake_repro_pending=pending_list,
        )
        o_h2 = self.tick(
            intake_repro=lambda iid, res: declines.append(iid) or {"asks_owner": True, "status": "declined"},
            intake_repro_pending=pending_list,
        )
        self.assertEqual(declines, [])
        self.assertEqual(o_h1["auto_declined"], [])
        self.assertEqual(o_h2["auto_declined"], [])

        # Case 3: Must-Fix #8 — blocked+asks_owner=True is NOT routed to repro_failed; failed+asks_owner=True IS
        self._repro_run("r-blk-ok", b_blk, {"outcome": "blocked", "needs": "DEV DB", "evidence": "no db"})
        o_blk = self.tick(intake_repro=lambda iid, res: {"asks_owner": True, "status": "needs_info"})
        self.assertFalse(any(d.get("work_item") == b_blk for d in o_blk["diagnose_started"]))
        self.assertEqual([f for f in failure_triage.list_failures(self.sr, work_item=b_blk)], [])

        b_fail = make_bug("bug-fail-ao")
        self._repro_run("r-fail-ao", b_fail, {"outcome": "failed", "code": "crash", "evidence": "segfault"})
        o_fail = self.tick(intake_repro=lambda iid, res: {"asks_owner": True, "status": "intake"})
        self.assertTrue(any(d.get("work_item") == b_fail for d in o_fail["diagnose_started"]))


class StopsDiagnoseAndResumePromptCLITests(FailureTriageBase):
    def test_cli_diagnose_list_trigger_and_resume_prompt_redacted(self):
        tok = "ghp_" + "C" * 36
        ref = "WI-CLI-1"
        stops.mark_ready(self.sr, ref, stops.normalize_criteria(["Unit tests pass"]))
        stops.bind(self.sr, ref, session="s-cli")
        stops.write_checkpoint(
            self.sr, ref, session="s-cli", state="stalled", incomplete=True, needs_replan=True,
            summary=f"Failed using token {tok} at {self.home}/repo",
            remaining=[{"id": "R1", "action": f"Fix parser in {self.home}/repo/p.py"}],
            diagnosis={
                "action": "replan",
                "root_cause": "Off-by-one quote index",
                "plan_adjustment": {
                    "new_approach": "Track escape state explicitly",
                    "revised_steps": ["Update loop", "Run test suite"],
                    "avoid": ["String split shortcut"],
                },
            },
            next_command_or_prompt="pytest tests/test_parser.py",
        )

        # stops diagnose <ref> queues triage + drops wake
        queued = self.cli("stops", "diagnose", ref)
        self.assertTrue(queued["queued"])
        fkey = queued["failure"]["failure_key"]
        self.assertTrue(wake.pending_wake_names(self.sr))

        # stops diagnose --list & --status
        listed = self.cli("stops", "diagnose", "--list")
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["failures"][0]["failure_key"], fkey)
        status_out = self.cli("stops", "diagnose", "--status")
        self.assertEqual(status_out["by_state"], {"pending": 1})

        # stops resume-prompt <ref> returns redacted, deterministic prompt
        rp = self.cli("stops", "resume-prompt", ref)
        self.assertEqual(rp["ref"], ref)
        prompt = rp["prompt"]
        self.assertNotIn(tok, prompt)
        self.assertNotIn(str(self.home), prompt)
        self.assertIn("Track escape state explicitly", prompt)
        self.assertIn("Fix parser", prompt)
        self.assertIn("Unit tests pass", prompt)
        self.assertIn("pytest tests/test_parser.py", prompt)

    def test_cli_checkpoint_summary_resolve_and_diagnose_requeues_escalated(self):
        """Must-Fix #1 & #6: checkpoint --summary/--resolve reachable, and diagnose re-queues escalated_hitl."""
        ref = "WI-CHK-RE"
        stops.mark_ready(self.sr, ref, stops.normalize_criteria(["AC1"]))
        stops.bind(self.sr, ref, session="s-chk")
        w = self.cli("stops", "checkpoint", "--work-item", ref, "--summary", "progress checkpoint")
        self.assertEqual(w["checkpoint"]["state"], "active")
        r = self.cli("stops", "checkpoint", "--work-item", ref, "--resolve")
        self.assertTrue(r["resolved"])
        self.assertEqual(r["checkpoint"]["state"], "resolved")

        # Must-Fix #6: escalated_hitl with prior diagnose_attempts=1 & open HITL re-queues and launches on tick
        rec = failure_triage.upsert_failure(
            self.sr, source="stop_stall", primary_id=ref, episode="ep1", code="stall",
            work_item=ref, checkpoint_ref=ref, error_detail="stalled earlier",
        )
        hitl_item = failure_triage.open_escalation_hitl(self.sr, rec, reason="earlier escalation", question="Resume or cancel?")
        failure_triage.update_failure(self.sr, rec["failure_key"], diagnose_attempts=1, wait_ticks=3)

        q_out = self.cli("stops", "diagnose", ref)
        self.assertTrue(q_out["queued"])
        f_after = q_out["failure"]
        self.assertEqual(f_after["state"], "pending")
        self.assertEqual(f_after["diagnose_attempts"], 0)
        self.assertEqual(f_after["wait_ticks"], 0)
        self.assertIsNone(f_after["hitl_id"])
        self.assertEqual(hitl.get(self.sr, hitl_item["id"])["status"], "closed")

        t_out = self.tick()
        self.assertEqual(len(t_out["diagnose_started"]), 1)
        self.assertEqual(t_out["diagnose_started"][0]["failure_key"], rec["failure_key"])

        # Nit #3: diagnose_cmd also resets 'replanning' state back to 'pending'
        failure_triage.update_failure(self.sr, rec["failure_key"], state="replanning", diagnose_attempts=1)
        rq = self.cli("stops", "diagnose", ref)
        self.assertEqual(rq["failure"]["state"], "pending")
        self.assertEqual(rq["failure"]["diagnose_attempts"], 0)

    def test_failed_repro_and_prep_no_duplicate_triage_and_prep_superseded(self):
        """PR3-FT-PRO1 #1: failed repro/prep runs yield exactly 1 triage record, 1 diag run, 1 HITL;
        prep_superseded prevents re-sweep after replan."""
        self.set_ap_config(enabled=True, slots={"background": 5}, diagnose_max_concurrent=5)
        # 1. Failed repro run -> only repro_failed (NOT duplicate run_failed)
        self.store().create_run(
            "run-repro-f1", kind="background", status="failed", work_item_ref="WI-RF1",
            error_code="crash", error_detail="segfault",
            start_args={"cwd": str(self.work), "autopilot": {"repro": {"id": "WI-RF1", "alias": "IN-RF1"}}},
        )
        # 2. Failed prep run -> only prep_failed (NOT duplicate run_failed)
        self.store().create_run(
            "run-prep-f1", kind="background", status="failed", work_item_ref="WI-PF1",
            error_code="crash", error_detail="oom",
            start_args={"cwd": str(self.work), "autopilot": {"prep": {"id": "WI-PF1", "basis": "b1"}}},
        )
        autopilot._write_private(autopilot._prep_attempts_path(self.sr), json.dumps({
            "WI-PF1": {"run_id": "run-prep-f1", "basis": "b1", "at": "2026-12-23T18:00:00Z"},
        }))
        out1 = self.tick()
        rf_recs = failure_triage.list_failures(self.sr, work_item="WI-RF1", include_resolved=True)
        pf_recs = failure_triage.list_failures(self.sr, work_item="WI-PF1", include_resolved=True)
        self.assertEqual([r["source"] for r in rf_recs], ["repro_failed"])
        self.assertEqual([r["source"] for r in pf_recs], ["prep_failed"])
        self.assertEqual(len([d for d in out1["diagnose_started"] if d["work_item"] == "WI-RF1"]), 1)
        self.assertEqual(len([d for d in out1["diagnose_started"] if d["work_item"] == "WI-PF1"]), 1)

        # Finish repro diagnostician with hitl -> exactly 1 HITL item
        dr_rf = next(r for r in self.store().list_runs(kind="background")
                     if (r.get("start_args") or {}).get("autopilot", {}).get("diagnose", {}).get("work_item") == "WI-RF1")
        sa_rf = dict(dr_rf["start_args"])
        sa_rf["last_result"] = {"text": json.dumps({"action": "hitl", "root_cause": "bad env", "confidence": "high"})}
        self.store().set_fields(dr_rf["run_id"], start_args=sa_rf)
        self.store().transition(dr_rf["run_id"], ["running"], "ready")

        # Finish prep diagnostician with replan -> prep_superseded=True & never re-swept even if prep-attempts still exists
        dr_pf = next(r for r in self.store().list_runs(kind="background")
                     if (r.get("start_args") or {}).get("autopilot", {}).get("diagnose", {}).get("work_item") == "WI-PF1")
        sa_pf = dict(dr_pf["start_args"])
        sa_pf["last_result"] = {"text": json.dumps({
            "action": "replan", "root_cause": "narrow files", "confidence": "high",
            "plan_adjustment": {"new_approach": "Inspect smaller dir"},
        })}
        self.store().set_fields(dr_pf["run_id"], start_args=sa_pf)
        self.store().transition(dr_pf["run_id"], ["running"], "ready")
        out2 = self.tick()
        self.assertEqual(len(out2["ops_recovery_opened"]), 1)
        self.assertTrue(self.store().get_run("run-prep-f1")["start_args"]["autopilot"].get("prep_superseded"))
        # Re-insert old prep-attempts entry pointing to superseded run -> Section 3 must NOT re-sweep it!
        autopilot._write_private(autopilot._prep_attempts_path(self.sr), json.dumps({
            "WI-PF1": {"run_id": "run-prep-f1", "basis": "b1", "at": "2026-12-23T18:00:00Z"},
        }))
        out3 = self.tick()
        self.assertFalse(any(f["work_item"] == "WI-PF1" for f in out3["failures_swept"]))
        self.assertEqual(failure_triage.list_failures(self.sr, work_item="WI-PF1", include_resolved=True)[0]["state"], "replanning")

    def test_open_items_for_ignores_notices_but_matches_failure_escalation(self):
        """PR3-FT-PRO1 #2: stops.open_items_for ignores zero-choice notices while matching failure_escalation."""
        wi = "WI-NOT-1"
        stops.mark_ready(self.sr, wi, stops.normalize_criteria(["AC1"]))
        notice = hitl.open_item(
            self.sr,
            hitl_type="triage_decision",
            title="Bug declined notice",
            body="cannot_reproduce notice",
            choices=[],
            admission_class="notice",
            origin={
                "kind": hitl.ORIGIN_NOTICE,
                "record_kind": "failure_triage",
                "ref": "ft-notice-1",
                "work_item": wi,
                "purpose": "cannot_reproduce_notice",
            },
        )
        self.assertTrue(hitl.is_notice(notice))
        self.assertEqual(stops.open_items_for(self.sr, wi), [])

        rec = failure_triage.upsert_failure(
            self.sr, source="run_failed", primary_id="r-not", episode="e1", work_item=wi, run_id="r-not",
        )
        esc = failure_triage.open_escalation_hitl(self.sr, rec, reason="needs human", question="How to proceed?")
        self.assertEqual([i["id"] for i in stops.open_items_for(self.sr, wi)], [esc["id"]])


if __name__ == "__main__":
    unittest.main()
