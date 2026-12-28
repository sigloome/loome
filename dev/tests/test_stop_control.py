"""Tests for stop control phase 1 (docs/design/stop-control.md), iteration stop-control-phase1.

Each acceptance criterion is named by the iteration's number and by its store alias (the token
the test workflow selects on):

[stop-control-phase1.AC1]  [IT-59bb0e3a.AC1]  session-to-issue binding
[stop-control-phase1.AC2]  [IT-59bb0e3a.AC2]  acceptance-criteria gate
[stop-control-phase1.AC3]  [IT-59bb0e3a.AC3]  hard gates always pass
[stop-control-phase1.AC4]  [IT-59bb0e3a.AC4]  avoidable questions: observe records, enforce bounces
[stop-control-phase1.AC5]  [IT-59bb0e3a.AC5]  pointless stop vs hitl vs done
[stop-control-phase1.AC6]  [IT-59bb0e3a.AC6]  one bounce per turn
[stop-control-phase1.AC7]  [IT-59bb0e3a.AC7]  unbound sessions are never bounced
[stop-control-phase1.AC8]  [IT-59bb0e3a.AC8]  fail-open, no network or model call, fast
[stop-control-phase1.AC9]  [IT-59bb0e3a.AC9]  stops report
[stop-control-phase1.AC10] [IT-59bb0e3a.AC10] permission-rule proposals
[stop-control-phase1.AC11] [IT-59bb0e3a.AC11] watchdog
[stop-control-phase1.AC12] [IT-59bb0e3a.AC12] privacy and registration

Hook logic runs both in process (`stop_judge.handle`) and as the real script through a
subprocess with a fake HOME and a temporary state root.
"""

from __future__ import annotations

import ast
import datetime as dt
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
DELIVERY = REPO / "core" / "delivery-workflow" / "delivery.py"
HOOK = REPO / "core" / "hooks" / "stop_judge.py"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO / "core" / "hooks"))

import stop_judge  # noqa: E402
import stops as stops_cli  # noqa: E402
from core.handoff import hitl  # noqa: E402
from core.workflow import stops  # noqa: E402

MARK = "ZXQ-raw-text-marker"  # must never reach a record or a report
CRITERIA = ["unit tests pass", "docs updated"]


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-stops-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.sr = self.tmp / "state"
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.env = {**os.environ, "HOME": str(self.home), "CODEX_HOME": str(self.home / ".codex"),
                    "LOOME_STATE_ROOT": str(self.sr), "LOOME_DATA_DB": str(self.tmp / "test.db"),
                    "PYTHONDONTWRITEBYTECODE": "1"}
        self.env.pop("LOOME_HOST", None)
        for name in ("CLAUDE_CODE_HOST_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"):
            self.env.pop(name, None)
            patcher = mock.patch.dict(os.environ)
            patcher.start()
            self.addCleanup(patcher.stop)
            os.environ.pop(name, None)

    # -- helpers --------------------------------------------------------------------------------

    def cli(self, *args, ok=True):
        proc = subprocess.run([sys.executable, "-B", str(DELIVERY), "stops", *args], capture_output=True,
                              text=True, env=self.env, cwd=self.work)
        out = json.loads(proc.stdout)
        if ok:
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            return out["data"]
        self.assertNotEqual(proc.returncode, 0)
        return out["error"]

    def hook(self, mode, payload, raw=None):
        data = raw if raw is not None else json.dumps(payload)
        return subprocess.run([sys.executable, "-B", str(HOOK), mode], input=data, capture_output=True, text=True,
                              env=self.env, cwd=self.work)

    def issue(self, ref="IT-1", session="s1", ready=True, desktop="local_a"):
        if ready:
            stops.mark_ready(self.sr, ref, stops.normalize_criteria(CRITERIA))
        stops.bind(self.sr, ref, session=session, desktop_session=desktop)
        return ref

    def enforce(self, *causes):
        for c in causes or stops.CAUSES:
            stops.set_mode(self.sr, c, "enforce")

    def judge(self, mode, payload):
        return stop_judge.handle(mode, payload, state_root=self.sr)

    def records(self):
        return stops.read_records(self.sr)

    def stop(self, text="Finished the first step.", session="s1", **kw):
        return {"session_id": session, "cwd": str(self.work), "last_assistant_message": text, **kw}

    def wrap_up(self, ask, actions=({"label": "Yes"},), session="s1"):
        return {"session_id": session, "cwd": str(self.work), "tool_name": "next_step",
                "tool_input": {"recap": "State.", "ask": ask, "actions": list(actions)}}

    def question(self, text, options=("A", "B"), session="s1"):
        return {"session_id": session, "cwd": str(self.work), "tool_name": "question",
                "tool_input": {"questions": [{"question": text, "header": "h", "multiSelect": False,
                                              "options": [{"label": o, "description": ""} for o in options]}]}}


class SessionFlowTests(Case):
    """Default issue tracking and follow-through for interactive development and regression."""

    def delivery(self, *args):
        proc = subprocess.run([sys.executable, "-B", str(DELIVERY), *args], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, env=self.env, cwd=self.work)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return json.loads(proc.stdout)["data"]

    def track(self, session="owner", **kw):
        return self.cli("track", "--session", session, "--title", "Regression", "--criterion", "Same surface passes",
                        **kw)

    def step(self, ref, stage, *extra, session="owner", ok=True):
        return self.cli("progress", ref, "--session", session, "--stage", stage, "--evidence", "proof-" + stage,
                        *extra, ok=ok)

    def test_interactive_handoff(self):
        """[IT-2a6c1456.AC2] Owner returns now, retains failures and resumes on the next work turn."""
        self.enforce()
        ref = self.track()["ref"]
        self.cli("track", "--session", "tester", "--work-item", ref, "--role", "worker")
        self.step(ref, "failed", session="tester")
        for stage in ("delegated", "pending_dispatch"):
            self.step(ref, stage, session="tester", ok=False)
            self.step(ref, stage, "--met", "AC1", ok=False)
            self.step(ref, stage, "--dry-run")
            self.assertFalse(stops.awaiting_work(self.sr, "owner"))
            self.step(ref, stage)
            event = self.stop("Status update.", session="owner", hook_event_name="Stop")
            self.assertEqual(self.hook("stop", event).stdout, "")
            self.assertEqual(self.records()[-1]["class"], "uncertain:handed_off")
            watch = self.cli("watchdog", "--session", "owner=idle")
            self.assertEqual((watch["resume"], watch["skipped"][0]["reason"]), ([], "handed_off"))
            self.assertEqual(self.cli("report", "--work-item", ref)["work"][0]["pending"], {"default": "fix"})
            self.cli("track", "--session", "owner", "--work-item", ref)
            self.assertFalse(stops.awaiting_work(self.sr, "owner"))
        self.assertEqual(json.loads(self.hook("stop", event).stdout)["decision"], "block")
        self.step(ref, "done", "--met", "AC1", ok=False)
        self.step(ref, "blocked", "--gate", "credentials")
        self.step(ref, "delegated", ok=False)
        self.step(ref, "pending_dispatch", ok=False)
        self.step(ref, "working")
        self.step(ref, "fixed")
        self.step(ref, "passed")
        self.step(ref, "done", "--met", "AC1")
        self.step(ref, "delegated", ok=False)

    def test_silent_handoff_returns_to_the_owner(self):
        """[IT-2e6c51a1.AC3] A worker that never reports must not strand the task, also after another prompt."""
        self.enforce()
        ref = self.track()["ref"]
        later = stops_cli.dt.datetime.now(stops_cli.dt.timezone.utc) + stops_cli.dt.timedelta(hours=3)
        for stage in ("delegated", "pending_dispatch"):
            self.cli("track", "--session", "owner", "--work-item", ref)
            self.step(ref, stage)
            self.hook("stop", self.stop("Dispatched.", session="owner", hook_event_name="Stop"))
            for chat in (False, True):
                if chat:
                    self.hook("prompt", {"session_id": "owner", "hook_event_name": "UserPromptSubmit",
                                         "prompt": "Unrelated question"})
                    self.hook("stop", self.stop("Answer.", session="owner", hook_event_name="Stop"))
                self.assertEqual(stops_cli.watchdog(self.sr, ["owner=idle"])["resume"], [])
                due = stops_cli.watchdog(self.sr, ["owner=idle"], now=later)["resume"]
                self.assertEqual([r["issue"] for r in due], [ref], (stage, chat))
                self.assertIn("Check the executor first", due[0]["message"])

    def test_handoff_outlives_the_workers_failure_report(self):
        """[IT-2e6c51a1.AC3] A worker records a failure and dies: the owner still gets the task back."""
        self.enforce()
        ref = self.track()["ref"]
        self.cli("track", "--session", "tester", "--work-item", ref, "--role", "worker")
        self.step(ref, "delegated")
        self.hook("stop", self.stop("Dispatched.", session="owner", hook_event_name="Stop"))
        self.step(ref, "failed", session="tester")
        later = stops_cli.dt.datetime.now(stops_cli.dt.timezone.utc) + stops_cli.dt.timedelta(hours=3)
        for chat in (False, True):
            if chat:
                self.hook("prompt", {"session_id": "owner", "hook_event_name": "UserPromptSubmit",
                                     "prompt": "Unrelated question"})
                self.hook("stop", self.stop("Answer.", session="owner", hook_event_name="Stop"))
            watch = stops_cli.watchdog(self.sr, ["owner=idle"])
            self.assertEqual((watch["resume"], watch["skipped"][0]["reason"]), ([], "handed_off"))
            due = stops_cli.watchdog(self.sr, ["owner=idle"], now=later)["resume"]
            self.assertEqual([r["issue"] for r in due], [ref], chat)
            self.assertIn("Check the executor first", due[0]["message"])
        # A marked resume restarts the clock, and the owner's own progress ends the handoff.
        stops_cli.watchdog(self.sr, ["owner=idle"], now=later, mark=True)
        soon = later + stops_cli.dt.timedelta(hours=1)
        self.assertEqual(stops_cli.watchdog(self.sr, ["owner=idle"], now=soon)["resume"], [])
        self.step(ref, "fixed")
        self.assertNotIn("handed_off", stops.load_issues(self.sr)[ref]["work"])

    def test_handoff_does_not_release_avoidable_questions(self):
        """[IT-2e6c51a1.AC3] The handoff ends the turn. It does not allow asking whether to continue."""
        self.enforce()
        ref = self.track()["ref"]
        ask = self.wrap_up("Shall I continue?", session="owner")
        before = self.judge("ask", ask)
        self.assertEqual(before["hookSpecificOutput"]["permissionDecision"], "deny")
        stops.end_turn(self.sr, "owner")
        self.step(ref, "delegated")
        self.assertEqual(self.judge("ask", ask), before)

    def test_task_fails_then_fix_and_same_case_retest(self):
        """[IT-5088f73b.AC2] [IT-5088f73b.AC3] A report of a failure must not end the owner's work."""
        self.enforce()
        ref = self.track()["ref"]
        self.assertEqual(self.track()["ref"], ref)
        self.assertEqual(len(self.delivery("data", "q", "--kind", "work_item")), 1)
        self.assertEqual(self.cli("lookup", "--session", "owner")["work_item"], ref)
        self.step(ref, "failed", "--case", "tablet")
        reply = self.hook("stop", self.stop("Report attached.", session="owner", turn_id="t1"))
        self.assertEqual(json.loads(reply.stdout)["decision"], "block")
        self.assertIn("fix", json.loads(reply.stdout)["reason"].lower())
        self.assertNotIn("stops progress", stops.reason_for("avoidable:idle", stops.load_issues(self.sr)[ref]))
        self.assertIn("finish repairs", self.step(ref, "done", "--met", "AC1", ok=False)["message"])
        self.assertIn("record the fix", self.step(ref, "passed", "--case", "tablet", ok=False)["message"])
        self.step(ref, "fixed", "--case", "tablet")
        self.step(ref, "passed", "--case", "desktop")
        self.assertIn("retest the same cases", self.step(ref, "done", "--met", "AC1", ok=False)["message"])
        self.assertIn("evidence", self.cli("criteria", ref, "--met", "AC1", ok=False)["message"])
        self.assertIn("owner", self.cli("done", ref, ok=False)["message"])
        self.assertEqual(self.cli("report", "--work-item", ref)["work"][0]["pending"], {"tablet": "retest"})
        self.step(ref, "passed", "--case", "tablet")
        self.step(ref, "done", "--met", "AC1")
        self.assertEqual(self.hook("stop", self.stop(session="owner")).stdout, "")
        self.assertEqual(self.cli("report", "--work-item", ref)["work"][0]["stage"], "done")
        stored = self.delivery("data", "get", ref)["data"]
        self.assertEqual(stored["session_progress"]["stage"], "done")
        self.assertNotIn("proof-", json.dumps(stored["session_progress"]))
        self.assertNotIn("owner", json.dumps(stored))
        self.assertEqual(stored["status"], "done")

    def test_child_and_worker_do_not_close_the_parent(self):
        """[IT-5088f73b.AC2] [IT-5088f73b.AC4] Tasks in one release do not borrow another session's authority."""
        self.enforce()
        self.delivery("data", "init")
        parent = self.delivery("data", "add", "work_item", "--title", "Release", "--status", "in_progress",
                               "--set", 'legacy=["1.1.2"]')["record"]
        child = self.cli("track", "--parent", "1.1.2", "--session", "owner", "--title", "Tablet",
                         "--criterion", "Retest")["ref"]
        self.assertTrue(child.startswith("WI-"))
        self.assertEqual(self.delivery("data", "get", child)["data"]["parent"], parent["id"])
        worker = self.cli("track", "--work-item", child, "--session", "tester", "--role", "worker")
        self.assertIn("--stage failed", worker["next"])
        self.assertIn("before returning", worker["next"])
        self.step(child, "failed", session="tester")
        self.assertIn("need the owner", self.step(child, "fixed", session="tester", ok=False)["message"])
        self.assertEqual(self.hook("stop", self.stop(session="tester")).stdout, "")
        self.assertEqual(json.loads(self.hook("stop", self.stop(session="owner")).stdout)["decision"], "block")
        self.assertEqual(self.delivery("data", "get", "1.1.2")["data"], parent["data"])
        self.cli("index")
        self.hook("prompt", {"session_id": "helper", "prompt": child})
        self.assertEqual(self.cli("lookup", "--session", "helper")["work_item"], child)
        row = next(row for row in self.delivery("status")["session_work_items"] if row["ref"] == child)
        self.assertEqual((row["parent"], row["stage"], row["pending"]), ("1.1.2", "failed", {"default": "fix"}))
        self.assertEqual(self.delivery("data", "get", child)["data"]["session_progress"]["needs_fix"], 1)
        path = Path(self.delivery("workbench", "render")["path"])
        table = path.read_text().split("## Session work items")[1].split("## ")[0]
        for token in (child, "1.1.2", "Tablet", "failed", "default", "fix", "AC1"):
            self.assertIn(token, table)
        self.step(child, "fixed")
        self.assertIn("need the owner", self.step(child, "passed", session="tester", ok=False)["message"])
        self.step(child, "passed", "--met", "AC1")
        self.assertIn("need the owner", self.step(child, "done", session="tester", ok=False)["message"])
        self.step(child, "done")
        self.step(child, "done")
        self.delivery("workbench", "render")
        self.assertNotIn("## Session work items", path.read_text())
        self.assertEqual(self.delivery("data", "get", "1.1.2")["data"], parent["data"])

    def test_reuse_local_checks_and_protect_active_owner(self):
        """[IT-5088f73b.AC2] Registration must resume local acceptance without changing the project release."""
        self.delivery("data", "init")
        ref = self.delivery("data", "add", "work_item", "--title", "Regression")["record"]["alias"]
        self.cli("track", "--session", "owner", "--work-item", ref, "--criterion", "Retest")
        self.cli("track", "--session", "tester", "--work-item", ref, "--role", "worker")
        self.cli("track", "--session", "owner", "--work-item", ref)
        self.step(ref, "blocked", "--gate", "credentials")
        err = self.cli("track", "--session", "owner", "--title", "Elsewhere", "--criterion", "New", ok=False)
        self.assertIn("already owns", err["message"])
        self.assertEqual(len(self.delivery("data", "q", "--kind", "work_item")), 1)
        self.assertIn("existing criteria", self.cli("ready", ref, "--criterion", "Replacement", ok=False)["message"])
        self.assertIn("already tracking", self.cli("bind", "misplaced", "--session", "owner", ok=False)["message"])
        self.assertEqual(self.cli("lookup", "--session", "owner")["work_item"], ref)

    def test_work_turn_requires_renewal_after_another_prompt(self):
        """[IT-5088f73b.AC4] A new informational turn must not restart a previous regression."""
        self.enforce()
        ref = self.track()["ref"]
        self.step(ref, "failed")
        prompt = {"session_id": "owner", "hook_event_name": "UserPromptSubmit", "prompt": MARK}
        self.hook("prompt", prompt)
        self.assertEqual(self.hook("stop", self.stop("Here is the summary.", session="owner",
                                                     hook_event_name="Stop")).stdout, "")
        self.hook("prompt", prompt)
        self.cli("track", "--session", "owner", "--work-item", ref)
        self.assertEqual(json.loads(self.hook("stop", self.stop(session="owner")).stdout)["decision"], "block")

    def test_prompt_key_is_a_link_not_authority(self):
        """[IT-5088f73b.AC4] Asking about a ready issue does not authorize resuming it."""
        self.enforce()
        stops.save_index(self.sr, [{"ref": "IT-123abc", "keys": ["IT-123abc"], "acceptance": ["Pass"]}])
        self.judge("prompt", {"session_id": "s1", "hook_event_name": "UserPromptSubmit",
                              "prompt": "Status of IT-123abc?", "turn_id": "query"})
        self.assertEqual(stops.lookup(self.sr, "s1")["issue"]["status"], "ready")
        self.assertIsNone(self.judge("stop", self.stop("Regression failed.", turn_id="query")))
        self.assertEqual(self.records()[-1]["class"], "uncertain:other_turn")

    def test_replayed_prompt_and_delayed_stop_do_not_steal_new_turn(self):
        """[IT-5088f73b.AC4] Exactly one native continuation for a renewed, current work turn."""
        from concurrent.futures import ThreadPoolExecutor
        self.enforce()
        ref = self.track()["ref"]

        def activate(turn):
            self.judge("prompt", {"session_id": "owner", "hook_event_name": "UserPromptSubmit",
                                  "prompt": MARK, "turn_id": turn})
            self.cli("track", "--session", "owner", "--work-item", ref)

        def stop(turn):
            return self.hook("stop", self.stop(session="owner", hook_event_name="Stop", turn_id=turn)).stdout

        activate("first")
        self.assertIn("block", stop("first"))
        activate("first")
        self.assertEqual(stop("first"), "")
        activate("second")
        self.assertEqual(stop("first"), "")
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum("block" in out for out in pool.map(stop, ["second", "second"])), 1)

    def test_run_without_intake_does_not_start_an_independent_issue(self):
        """[IT-5088f73b.AC4] A review or background run without an intake is still scheduler work."""
        from core.workflow.run_store import RunStore, default_db_path
        RunStore(default_db_path(self.sr)).create_run("review", kind="background", status="running", session_id="bg")
        self.assertEqual(self.hook("prompt", {"session_id": "bg", "hook_event_name": "UserPromptSubmit",
                                               "prompt": MARK}).stdout, "")
        self.assertIn("scheduler", self.track("bg", ok=False)["message"])
        self.assertFalse((self.tmp / "test.db").exists())

    def test_scheduler_unavailable_during_status_prompt(self):
        """[IT-5088f73b.AC4] A transient lock must not turn a status reply into a resumption."""
        import sqlite3
        from core.workflow.run_store import RunStore, default_db_path
        self.enforce()
        ref = self.track()["ref"]
        self.step(ref, "failed")
        db = default_db_path(self.sr)
        RunStore(db).create_run("unrelated", kind="background", status="running", session_id="other")
        conn = sqlite3.connect(db)
        try:
            conn.execute("PRAGMA locking_mode=EXCLUSIVE")
            conn.execute("BEGIN EXCLUSIVE")
            prompt = {"session_id": "owner", "hook_event_name": "UserPromptSubmit", "prompt": MARK}
            self.assertEqual(self.hook("prompt", prompt).stdout, "")
            locked = self.cli("watchdog", "--session", "owner=idle")
        finally:
            conn.close()
        self.assertEqual(self.hook("stop", self.stop(session="owner", hook_event_name="Stop")).stdout, "")
        self.assertEqual(locked["resume"], [])
        self.assertEqual(locked["skipped"][0]["reason"], "scheduler_unknown")
        self.assertEqual(self.cli("watchdog", "--session", "owner=idle")["resume"], [])
        self.cli("track", "--session", "owner", "--work-item", ref)
        self.assertIn("block", self.hook("stop", self.stop(session="owner", hook_event_name="Stop")).stdout)

    def test_watchdog_checks_both_ids_of_a_managed_session(self):
        """[IT-5088f73b.AC4] No second controller, even on an existing binding without an intake."""
        from core.workflow.run_store import RunStore, default_db_path
        self.enforce()
        db = RunStore(default_db_path(self.sr))
        stops.save_index(self.sr, [{"ref": "T-123abc", "keys": ["T-123abc"], "acceptance": ["Pass"]}])
        db.create_run("review", kind="background", status="running", session_id="bg")
        self.assertEqual(self.hook("bind", {"session_id": "bg", "hook_event_name": "SessionStart"}).stdout, "")
        self.assertEqual(self.hook("prompt", {"session_id": "bg", "hook_event_name": "UserPromptSubmit",
                                               "prompt": "Review T-123abc"}).stdout, "")
        self.assertIsNone(stops.lookup(self.sr, "bg"))
        for i, managed in enumerate(("s1", "desktop2"), 1):
            db.create_run("review" + str(i), kind="background", status="running", session_id=managed)
            self.issue("IT-" + str(i), session="s" + str(i), desktop="desktop" + str(i))
        self.assertEqual(self.hook("stop", self.stop(hook_event_name="Stop")).stdout, "")
        self.assertEqual(self.hook("stop", self.stop(session="s2", hook_event_name="Stop")).stdout, "")
        report = self.cli("watchdog", "--session", "desktop1=idle", "--session", "s2=failed", "--mark")
        self.assertEqual(report["resume"], [])
        self.assertEqual([s["reason"] for s in report["skipped"]], ["managed_run"] * 2)
        self.assertFalse(any(r.get("channel") == "resume" for r in self.records()))

    def test_delayed_stop_cannot_replace_a_current_gate(self):
        """[IT-5088f73b.AC4] Old callbacks must not undo a newer hard gate, even in observe mode."""
        for mode in ("observe", "enforce"):
            stops.set_mode(self.sr, "idle", mode)
            ref = self.track(mode)["ref"]
            for turn in ("first", "second"):
                self.judge("prompt", {"session_id": mode, "hook_event_name": "UserPromptSubmit",
                                      "prompt": MARK, "turn_id": turn})
                self.cli("track", "--session", mode, "--work-item", ref)
            gate = self.stop("[hitl:credentials] Waiting.", session=mode, hook_event_name="Stop", turn_id="second")
            self.assertIsNone(self.judge("stop", gate))
            records = self.records()
            self.assertEqual(records[-1]["class"], "hitl:credentials")
            self.assertIsNone(self.judge("stop", self.stop(session=mode, hook_event_name="Stop", turn_id="first")))
            self.assertEqual(self.records(), records)
            self.assertEqual(self.cli("watchdog", "--session", mode + "=idle")["resume"], [])

    def test_existing_record_with_full_number_does_not_bind_other_releases(self):
        """[IT-5088f73b.AC2] A short number must not place a child of a different iteration."""
        self.delivery("data", "init")
        parent = self.delivery("data", "add", "work_item", "--title", "Release")["record"]["id"]
        child = self.delivery("data", "add", "work_item", "--type", "task", "--parent", parent, "--title", "Panel",
                              "--set", 'legacy=["1.2.3/T-123456"]')["record"]
        self.cli("index")
        self.assertIsNone(stops.prompt_key(self.sr, "T-123456")["ref"])
        self.assertEqual(stops.prompt_key(self.sr, child["alias"])["ref"], "1.2.3/T-123456")
        self.assertEqual(stops.prompt_key(self.sr, "1.2.3/T-123456.")["ref"], "1.2.3/T-123456")

    def test_renumber_preserves_identity_and_ownership(self):
        """[IT-5088f73b.AC2] Giving a record its public number never grants another owner."""
        ref = self.track()["ref"]
        self.step(ref, "failed", "--case", "panel")
        self.delivery("data", "update", ref, "--set", 'legacy=["2.3.4"]')
        err = self.cli("track", "--session", "other", "--work-item", "2.3.4", ok=False)
        self.assertIn("owns", err["message"])
        self.assertEqual(self.cli("track", "--session", "owner", "--work-item", ref)["ref"], "2.3.4")
        self.assertEqual(self.cli("lookup", "--session", "owner")["work_item"], "2.3.4")
        self.assertEqual(self.step(ref, "fixed", "--case", "panel")["pending"], {"panel": "retest"})
        self.assertEqual(len(self.cli("report")["work"]), 1)

    def test_cancelled_parent_or_child_cannot_resume_after_refresh(self):
        """[IT-5088f73b.AC4] A closed release retires its tracked children without erasing evidence."""
        self.enforce()
        self.delivery("data", "init")
        for session in ("parent", "child"):
            parent = self.delivery("data", "add", "work_item", "--title", session)["record"]["alias"]
            ref = self.cli("track", "--parent", parent, "--session", session, "--title", "Panel",
                           "--criterion", "Retest")["ref"]
            self.step(ref, "failed", session=session)
            self.delivery("data", "update", parent if session == "parent" else ref, "--status", "cancelled")
            self.cli("index")
            self.assertIn("closed", self.step(ref, "fixed", session=session, ok=False)["message"])
            self.assertIsNone(self.judge("stop", self.stop(session=session, hook_event_name="Stop")))
            self.assertEqual(self.cli("watchdog", "--session", session + "=idle")["resume"], [])
            self.assertEqual(self.delivery("status")["session_work_items"], [])
            self.assertIn("failed", self.cli("report", "--work-item", ref)["work"][0]["evidence"]["default"])

    def test_numbering_and_passive_reader_do_not_split_work_or_remove_gates(self):
        """[IT-5088f73b.AC2] [IT-5088f73b.AC4] Preserve controls and aliases across numbering."""
        self.enforce()
        ref = self.track()["ref"]
        self.step(ref, "failed")
        gate = stops_cli.ask(self.sr, ref, gate="credentials", title="Test access")
        self.delivery("data", "update", ref, "--set", 'legacy=["2.3.4"]')
        self.cli("index")
        self.judge("prompt", {"session_id": "reader", "prompt": "Status " + ref, "hook_event_name": "UserPromptSubmit"})
        self.assertEqual(self.cli("lookup", "--session", "reader")["work_item"], "2.3.4")
        self.assertEqual(self.cli("track", "--work-item", ref, "--session", "owner")["ref"], "2.3.4")
        self.assertIsNone(self.judge("stop", self.stop(session="owner", hook_event_name="Stop")))
        self.assertEqual(self.cli("watchdog", "--session", "owner=idle")["skipped"][0]["reason"], "open_hitl_item")
        hitl.close_item(self.sr, gate["item"], reason="test")
        self.assertEqual(self.step(ref, "fixed")["pending"], {"default": "retest"})
        self.assertEqual(len(self.cli("report")["work"]), 1)
        by_alias = self.cli("report", "--work-item", ref)
        self.assertEqual(by_alias["work"][0]["ref"], "2.3.4")
        self.assertEqual(by_alias["issues"]["2.3.4"]["hitl"], 1)

    def test_renumber_keeps_prior_stop_and_resume_history(self):
        """[IT-5088f73b.AC4] Re-labelling cannot reset a terminal Stop or the resume cap."""
        for n, session in enumerate(("gated", "capped"), 1):
            ref = self.track(session)["ref"]
            self.delivery("data", "update", ref, "--set", f'legacy=["1.1.{n}"]')
            self.cli("track", "--work-item", ref, "--session", session)
            if session == "gated":
                self.judge("stop", self.stop("[hitl:credentials] Waiting.", session=session, hook_event_name="Stop"))
            else:
                for _ in range(stops_cli.RESUME_CAP):
                    self.assertEqual(len(stops_cli.watchdog(self.sr, [session + "=idle"], mark=True)["resume"]), 1)
            self.delivery("data", "update", ref, "--set", f'legacy=["1.2.{n}"]')
            self.cli("track", "--work-item", ref, "--session", session)
            watch = stops_cli.watchdog(self.sr, [session + "=idle"])
            self.assertEqual(watch["resume"], [])
            reason = "waiting_on_user" if session == "gated" else "resume_cap"
            self.assertIn({"issue": f"1.2.{n}", "session": session, "reason": reason}, watch["skipped"])
            if session == "gated":
                self.assertEqual(self.cli("report", "--work-item", "1.2.1")["issues"]["1.2.1"]["hitl"], 1)
                self.assertEqual(self.cli("report", "--work-item", "1.1.1")["issues"]["1.2.1"]["hitl"], 1)

    def test_removed_record_criteria_do_not_become_local_checks(self):
        """[IT-5088f73b.AC3] Checks removed from a shared record cannot authorize completion."""
        ref = self.track()["ref"]
        self.step(ref, "passed", "--met", "AC1")
        for value in ("[]", "null"):
            self.delivery("data", "update", ref, "--set", "acceptance=" + value)
            self.assertIn("criteria", self.cli("track", "--work-item", ref, "--session", "owner", ok=False)["message"])
            self.assertIn("criteria", self.step(ref, "done", ok=False)["message"])
            self.assertEqual(self.delivery("data", "get", ref)["data"]["session_progress"]["stage"], "passed")
            self.assertEqual(self.cli("report", "--work-item", ref)["work"][0]["stage"], "passed")

    def test_exported_worker_cannot_claim_owner_progress(self):
        """[IT-5088f73b.AC4] An explicit ID must not substitute for a worker's host identity."""
        ref = self.track()["ref"]
        self.env["CODEX_THREAD_ID"] = "worker"
        self.cli("track", "--work-item", ref, "--role", "worker")
        self.step(ref, "failed", session="worker")
        self.assertIn("session", self.cli("track", "--work-item", ref, "--session", "owner", ok=False)["message"])
        self.assertIn("session", self.step(ref, "fixed", ok=False)["message"])
        self.env["CLAUDE_CODE_SESSION_ID"] = "owner"
        err = self.cli("progress", ref, "--stage", "fixed", "--evidence", "proof", ok=False)
        self.assertIn("session", err["message"])
        self.assertEqual(self.cli("report", "--work-item", ref)["work"][0]["pending"], {"default": "fix"})
        # A nested host can inherit unrelated IDs in its shell. Its own hook identifies its session.
        prompt = {"session_id": "nested", "hook_event_name": "UserPromptSubmit", "prompt": MARK}
        self.assertIn("--session nested", self.hook("prompt", prompt).stdout)
        self.cli("track", "--session", "nested", "--work-item", ref, "--role", "worker")
        self.step(ref, "failed", "--case", "secondary", session="nested")
        self.assertIn("session", self.step(ref, "fixed", ok=False)["message"])

    def test_terminal_gate_survives_same_turn_idle_replay(self):
        """[IT-5088f73b.AC4] A replay cannot erase a terminal gate. A fresh work prompt can renew."""
        self.enforce()
        prompt = {"session_id": "owner", "hook_event_name": "UserPromptSubmit", "prompt": MARK, "turn_id": "a"}
        self.judge("prompt", prompt)
        ref = self.track()["ref"]
        event = self.stop(session="owner", hook_event_name="Stop", turn_id="a")
        self.assertIsNone(self.judge("stop", {**event, "last_assistant_message": "[hitl:credentials] Waiting."}))
        self.assertIsNone(self.judge("stop", event))
        self.assertEqual(self.records()[-1]["class"], "hitl:credentials")
        self.assertEqual(self.cli("watchdog", "--session", "owner=idle")["resume"], [])
        self.judge("prompt", {**prompt, "turn_id": "b"})
        self.cli("track", "--session", "owner", "--work-item", ref)
        self.assertEqual(self.judge("stop", {**event, "turn_id": "b"})["decision"], "block")

    def test_inherited_id_alone_cannot_implicitly_advance_a_parent(self):
        """[IT-5088f73b.AC4] A nested tool must name its own session, even with just one export."""
        ref = self.track()["ref"]
        self.env["CODEX_THREAD_ID"] = "owner"
        prompt = {"session_id": "nested", "hook_event_name": "UserPromptSubmit", "prompt": MARK}
        self.assertIn("--session nested", self.hook("prompt", prompt).stdout)
        self.cli("track", "--session", "nested", "--work-item", ref, "--role", "worker")
        self.step(ref, "failed", session="nested")
        err = self.cli("progress", ref, "--stage", "fixed", "--evidence", "copied", ok=False)
        self.assertIn("session", err["message"])
        self.assertEqual(self.step(ref, "fixed")["pending"], {"default": "retest"})

    def test_private_work_state_uses_data_root_preserving_legacy_bindings(self):
        """[IT-5088f73b.AC1] [IT-5088f73b.AC5] No broader sandbox writes for interactive work."""
        self.delivery("data", "init")
        ref = self.delivery("data", "add", "work_item", "--title", "Panel")["record"]["alias"]
        old = self.sr / "stops"
        old.mkdir(parents=True, exist_ok=True)
        row = {"ref": ref, "status": "ready", "criteria": stops.normalize_criteria(["Retest"]),
               "paused": False, "sessions": [{"ids": ["owner"]}], "updated_at": stops.now_iso()}
        (old / "issues.json").write_text(json.dumps({"schema": 1, "issues": {ref: row}}))
        (old / "turns.json").write_text(json.dumps({"owner": {"at": stops.now_iso(), "awaiting_work": True}}))
        before = tree(old)
        self.assertEqual(self.cli("lookup", "--session", "owner")["work_item"], ref)
        self.assertTrue(stops.awaiting_work(self.sr, "owner"))
        self.cli("track", "--session", "owner", "--work-item", ref)
        self.step(ref, "failed")
        self.assertFalse(stops.awaiting_work(self.sr, "owner"))
        self.assertEqual(tree(old), before)
        private = self.sr / "data" / "stops"
        self.assertTrue({".lock", "turns.json", "issues.json"}.issubset(p.name for p in private.iterdir()))
        self.assertEqual(stops.load_issues(self.sr)[ref]["work"]["pending"], {"default": "fix"})
        (private / "issues.json").write_text("broken")
        self.assertIn("state", self.step(ref, "fixed", ok=False)["message"])

    def test_corrupt_new_turns_never_grant_inherited_authority(self):
        """[IT-5088f73b.AC4] An unreadable turn cannot become implicit authority to act on a parent."""
        ref = self.track()["ref"]
        self.env["CODEX_THREAD_ID"] = "owner"
        prompt = {"session_id": "nested", "hook_event_name": "UserPromptSubmit", "prompt": MARK}
        self.assertIn("--session nested", self.hook("prompt", prompt).stdout)
        self.cli("track", "--session", "nested", "--work-item", ref, "--role", "worker")
        self.step(ref, "failed", session="nested")
        legacy = self.sr / "stops" / "turns.json"
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_text("{}")
        path = self.sr / "data" / "stops" / "turns.json"
        invalid_ids = json.dumps({"nested": {"at": stops.now_iso(), "inherited": "bad"}})
        for bad in ("{", "[]", '{"nested":null}', '{"nested":{"at":"bad"}}', invalid_ids):
            path.write_text(bad)
            err = self.cli("progress", ref, "--stage", "fixed", "--evidence", "copied", ok=False)
            self.assertIn("state", err["message"])
            self.assertEqual(self.hook("prompt", prompt).stdout, "")
            self.assertEqual(self.hook("stop", self.stop(session="owner", hook_event_name="Stop")).stdout, "")
            self.assertIn("state", self.cli("watchdog", "--session", "owner=idle", ok=False)["message"])
            self.assertEqual(path.read_text(), bad)
            self.assertEqual(stops.load_issues(self.sr)[ref]["work"]["pending"], {"default": "fix"})
            self.assertEqual(self.delivery("data", "get", ref)["data"]["session_progress"]["needs_fix"], 1)

    def test_repeated_title_after_done_creates_new_work_with_stable_retries(self):
        """[IT-5088f73b.AC2] Two separate regression cycles may use the same name."""
        refs = set()
        for title in ("Panel", "Panel", "Other", "Panel"):
            args = ("track", "--session", "owner", "--title", title, "--criterion", "Retest")
            self.assertEqual(self.cli(*args, "--dry-run")["create"], "work_item")
            ref = self.cli(*args)["ref"]
            self.assertNotIn(ref, refs)
            refs.add(ref)
            self.assertEqual(self.cli(*args)["ref"], ref)
            self.step(ref, "passed", "--met", "AC1")
            self.step(ref, "done")
        self.assertEqual(len(self.delivery("data", "q", "--kind", "work_item")), 4)

    def test_shared_summary_and_changed_criteria_constrain_later_progress(self):
        """[IT-5088f73b.AC3] A restored or stale session cannot erase an unmet case or pass stale checks."""
        ref = self.track()["ref"]
        self.step(ref, "failed", "--case", "panel")
        self.step(ref, "blocked", "--gate", "credentials")
        self.assertIn("gate", self.step(ref, "fixed", "--case", "panel", ok=False)["message"])
        with mock.patch.dict(self.env, LOOME_STATE_ROOT=str(self.tmp / "other-state")):
            err = self.cli("track", "--work-item", ref, "--session", "other", ok=False)
            self.assertIn("progress", err["message"])
        summary = self.delivery("data", "get", ref)["data"]["session_progress"]
        self.assertEqual((summary["gate"], summary["needs_fix"]), ("credentials", 1))
        self.step(ref, "working")
        self.step(ref, "fixed", "--case", "panel")
        self.step(ref, "passed", "--case", "panel", "--met", "AC1")
        self.delivery("data", "update", ref, "--set", 'acceptance=["Same surface passes","Other"]')
        self.assertIn("criteria", self.step(ref, "done", ok=False)["message"])
        self.assertEqual(self.cli("report", "--work-item", ref)["work"][0]["stage"], "passed")

    def test_corrupt_state_and_locked_scheduler_prevent_registration(self):
        """[IT-5088f73b.AC4] Unknown ownership must not be treated as an empty store."""
        import sqlite3
        from core.workflow.run_store import RunStore, default_db_path
        sr = self.tmp / "special#dir?"
        with mock.patch.dict(self.env, LOOME_STATE_ROOT=str(sr)):
            db = default_db_path(sr)
            RunStore(db).create_run("r", kind="background", status="running", session_id="bg")
            files = set(db.parent.iterdir())
            self.assertIn("scheduler", self.track("bg", ok=False)["message"])
            self.assertEqual(set(db.parent.iterdir()), files)
            conn = sqlite3.connect(db)
            try:
                conn.execute("PRAGMA locking_mode=EXCLUSIVE")
                conn.execute("BEGIN EXCLUSIVE")
                self.assertIn("scheduler", self.track("fresh", ok=False)["message"])
            finally:
                conn.close()
            db.write_bytes(b"bad scheduler data")
            self.assertIn("scheduler", self.track("other", ok=False)["message"])
            self.assertEqual(self.hook("prompt", {"session_id": "other", "hook_event_name": "UserPromptSubmit",
                                                   "prompt": MARK}).stdout, "")
        self.assertFalse((self.tmp / "test.db").exists())
        ref = self.track()["ref"]
        self.step(ref, "failed")
        file = self.sr / "data" / "stops" / "issues.json"
        for damaged in ("{", '{"issues":[]}', '{"schema":1,"issues":{"bad":null}}'):
            file.write_text(damaged)
            self.assertIn("state", self.cli("track", "--session", "owner", "--work-item", ref, ok=False)["message"])
            self.assertEqual(file.read_text(), damaged)
        self.assertEqual(self.delivery("data", "get", ref)["data"]["session_progress"]["needs_fix"], 1)

    def test_untagged_record_visible_on_project_workbench_only(self):
        """[IT-5088f73b.AC2] Existing untagged work tracked in this project reaches its real page."""
        self.delivery("data", "init")
        ref = self.delivery("data", "add", "work_item", "--title", "Existing panel")["record"]["alias"]
        root = self.work / ".loome" / "config"
        root.mkdir(parents=True)
        config = root / "project.json"
        config.write_text(json.dumps({"schema": 1, "project": "one", "delivery": {"project": "one"}}))
        self.env["LOOME_PROJECT_CONFIG"] = str(config)
        self.cli("track", "--session", "owner", "--work-item", ref, "--criterion", "Retest")
        self.assertEqual(stops.work_rows(self.sr, project="one")[0]["ref"], ref)
        self.assertFalse(stops.work_rows(self.sr, project="two"))
        self.step(ref, "failed", "--case", "panel")
        page = Path(self.delivery("workbench", "render")["path"]).read_text()
        section = page.split("## Session work items")[1].split("## ")[0]
        for token in (ref, "Existing panel", "panel", "fix", "AC1"):
            self.assertIn(token, section)

    def test_track_rejects_wrong_record_project_and_checks_before_writing(self):
        """[IT-5088f73b.AC2] A wrong reference or scope does not silently create a different task."""
        self.delivery("data", "init")
        config = self.work / "config.json"
        config.write_text('{"delivery":{"project":"one"}}')
        self.env["LOOME_PROJECT_CONFIG"] = str(config)
        other = self.delivery("data", "add", "work_item", "--title", "Other", "--set", "project=two")["record"]
        closed = self.delivery("data", "add", "work_item", "--title", "Done", "--status", "done")["record"]
        item = self.delivery("data", "add", "work_item", "--title", "Panel", "--set", 'acceptance=["Pass"]')["record"]
        child = self.delivery("data", "add", "work_item", "--type", "task", "--parent", item["id"], "--title", "Test")["record"]
        for extra, code, fragment in (
            (["--work-item", other["alias"]], "invalid", "another project"),
            (["--work-item", closed["alias"]], "invalid", "closed"),
            (["--work-item", item["alias"], "--criterion", "Different"], "invalid", "different criteria"),
            (["--title", "Work", "--role", "worker"], "usage", "worker"),
            (["--title", "Work", "--parent", child["alias"]], "usage", "criterion"),
            (["--work-item", item["alias"], "--role", "worker"], "invalid", "separate owner"),
        ):
            with self.subTest(extra=extra):
                err = self.cli("track", "--session", "current", *extra, ok=False)
                self.assertEqual(err["code"], code)
                self.assertIn(fragment, err["message"])
        self.assertEqual(stops.load_issues(self.sr), {})
        self.assertEqual(len(self.delivery("data", "q", "--kind", "work_item")), 4)
        self.assertEqual(self.delivery("data", "get", item["id"])["data"], item["data"])

    def test_session_and_evidence_boundaries(self):
        """[IT-5088f73b.AC4] Session IDs, titles, case IDs and proof references respect their limits."""
        for n in (191, 192, 193):
            self.assertEqual(stops.safe_session("z" * n), n <= 192)
        for title in ("", "  ", "a" * 239, "b" * 240, "c" * 241):
            valid = bool(title.strip()) and len(title) <= 240
            result = self.cli("track", "--session", "owner", "--title", title, "--criterion", "Verify",
                              "--dry-run", ok=valid)
            self.assertTrue(result["dry_run"] if valid else result["code"] == "usage")
        ref = self.track()["ref"]
        for arg, limit in (("--evidence", 500), ("--case", 96)):
            for value in ("", " ", "k" * (limit - 1), "m" * limit, "n" * (limit + 1)):
                valid = bool(value.strip()) and len(value) <= limit
                result = self.step(ref, "failed", arg, value, "--dry-run", ok=valid)
                self.assertTrue(result["dry_run"] if valid else result["code"] == "usage")
        self.assertEqual(self.cli("report", "--work-item", ref)["work"][0]["pending"], {})

    def test_concurrent_revision_change_keeps_local_evidence_intact(self):
        """[IT-5088f73b.AC3] A racing update wins. An explicit retry records the failure just once."""
        from argparse import Namespace
        from data import Data, DataError
        ref = self.track()["ref"]
        db = Data(self.env["LOOME_DATA_DB"])
        old = db.get(ref)
        real_update = db.update

        def raced(record_id, changes, expect_rev):
            real_update(record_id, {"summary": "Newer item"})
            return real_update(record_id, changes, expect_rev)

        args = Namespace(session="owner", stcmd="progress", work_item=ref, stage="failed", case="panel",
                         evidence="red", met=[], gate=None, dry_run=False)
        with mock.patch.dict(os.environ, self.env), mock.patch.object(db, "update", side_effect=raced):
            with self.assertRaises(DataError) as failure:
                stops_cli.session_work(self.sr, db, None, args)
        self.assertEqual(failure.exception.code, "conflict")
        self.assertEqual(db.get(ref)["data"]["session_progress"], old["data"]["session_progress"])
        self.assertEqual(self.cli("report", "--work-item", ref)["work"][0]["pending"], {})
        self.assertEqual(self.step(ref, "failed", "--case", "panel")["pending"], {"panel": "fix"})
        self.assertEqual(len(db.q(kind="work_item")), 1)

    def test_gate_dry_run_identity_and_report_only(self):
        """[IT-5088f73b.AC4] No guessed, unbound, cross-task, restricted or paused work."""
        self.assertTrue(self.cli("track", "--title", "Test", "--session", "tester", "--criterion", "report",
                                 "--dry-run")["dry_run"])
        self.assertFalse(self.sr.exists())
        self.assertFalse((self.tmp / "test.db").exists())
        self.enforce()
        ref = self.track()["ref"]
        self.step(ref, "failed", "--dry-run")
        self.assertIn("registered worker", self.step(ref, "failed", session="unbound", ok=False)["message"])
        self.step(ref, "blocked", "--gate", "credentials")
        self.assertEqual(self.hook("stop", self.stop(session="owner")).stdout, "")
        self.step(ref, "working")
        self.assertEqual(self.cli("report", "--work-item", ref)["work"][0]["pending"], {})
        self.assertEqual(self.cli("track", "--session", "owner", "--work-item", "missing", ok=False)["code"], "not_found")
        self.assertEqual(self.cli("lookup", "--session", "owner")["work_item"], ref)
        self.cli("track", "--session", "test-only", "--title", "Report", "--criterion", "Document failures",
                 "--role", "report")
        self.assertEqual(self.hook("stop", self.stop(session="test-only")).stdout, "")
        report = self.cli("lookup", "--session", "test-only")["work_item"]
        watchdog = self.cli("watchdog", "--session", "test-only=idle")
        self.assertIn({"issue": report, "session": "test-only", "reason": "not_owner"}, watchdog["skipped"])
        for stage in ("failed", "fixed", "passed"):
            self.assertIn("report scope only", self.step(report, stage, session="test-only", ok=False)["message"])
        self.step(report, "done", "--met", "AC1", session="test-only")
        self.assertEqual(self.delivery("data", "get", report)["data"]["session_progress"]["stage"], "done")
        self.assertEqual(self.cli("report", "--work-item", report)["work"][0]["stage"], "done")
        self.assertFalse(self.cli("lookup", "--session", "unbound")["bound"])

    def test_host_prompt_injects_safe_session_identity(self):
        """[IT-5088f73b.AC1] The actual hook supplies the registration instruction."""
        for session in ("thread-1", "conversation-2", "local-session-3"):
            out = self.hook("prompt", {"session_id": session, "hook_event_name": "UserPromptSubmit",
                                       "prompt": MARK})
            self.assertIn("stops track --session " + session, out.stdout)
            self.assertIn("--stage failed --case", out.stdout)
            self.assertIn("before", out.stdout)
            self.assertNotIn(MARK, out.stdout)
        self.assertNotIn("unsafe", self.hook("prompt", {"session_id": "bad;unsafe", "prompt": MARK,
                                                          "hook_event_name": "UserPromptSubmit"}).stdout)
        self.env["CODEX_THREAD_ID"] = "thread-1"
        self.assertEqual(self.cli("track", "--title", "Example", "--criterion", "Test")["ref"],
                         self.cli("lookup", "--session", "thread-1")["work_item"])

    def test_claude_cli_identity_on_prompt_progress_and_stop(self):
        """[IT-5088f73b.AC6] Match the CLI environment to the actual session rather than a desktop listing."""
        self.env.update(CLAUDE_CODE_SESSION_ID="cli-1", CLAUDE_CODE_HOST_SESSION_ID="local_listing")
        self.enforce()
        prompt = self.hook("prompt", {"hook_event_name": "UserPromptSubmit", "session_id": "cli-1", "prompt": MARK})
        self.assertIn("stops track --session cli-1", prompt.stdout)
        ref = self.cli("track", "--title", "Panel", "--criterion", "Passed")["ref"]
        self.cli("progress", ref, "--stage", "failed", "--case", "panel", "--evidence", "fixture")
        self.assertEqual(self.cli("lookup", "--session", "cli-1")["work_item"], ref)
        self.assertFalse(self.cli("lookup", "--session", "local_listing")["bound"])
        event = self.stop("Failure recorded.", session="cli-1", hook_event_name="Stop")
        self.assertIn("block", self.hook("stop", event).stdout)
        self.assertEqual(self.hook("stop", {**event, "stop_hook_active": True}).stdout, "")

    def test_stop_guards_replays_and_concurrent_work(self):
        """[IT-5088f73b.AC4] A cancelled, busy, background or replayed stop does not restart work."""
        self.issue()
        self.enforce()
        for kw in ({"stop_ineligible": True}, {"background_tasks": [{}]}, {"session_crons": [{}]},
                   {"agent_id": "helper"}, {"hook_event_name": "StopFailure"}):
            with self.subTest(kw=kw):
                stops.end_turn(self.sr, "s1")
                self.assertIsNone(self.judge("stop", self.stop(**kw)))
        stops.end_turn(self.sr, "s1")
        event = self.stop(turn_id="a", hook_event_name="Stop")
        self.assertEqual(self.judge("stop", event)["decision"], "block")
        self.assertIsNone(self.judge("stop", {**event, "stop_hook_active": True}))
        self.assertIsNone(self.judge("stop", event))
        self.judge("prompt", {"session_id": "s1", "hook_event_name": "UserPromptSubmit", "prompt": "Next",
                              "turn_id": "b"})
        self.assertIsNone(self.judge("stop", {**event, "turn_id": "b"}))


class BindingTests(Case):
    def test_ac1_binding_lookup_and_persistence(self):
        """[stop-control-phase1.AC1] [IT-59bb0e3a.AC1] a bound session resolves to its issue, an unbound one to
        nothing, and the binding survives a new process."""
        self.cli("bind", "IT-1", "--session", "s1", "--desktop-session", "local_a")
        self.assertEqual(stops.lookup(self.sr, "s1")["issue"]["ref"], "IT-1")
        self.assertIsNone(stops.lookup(self.sr, "other"))
        self.assertEqual(self.cli("lookup", "--session", "s1"), {"bound": True, "via": "session", "work_item": "IT-1"})
        self.assertEqual(self.cli("lookup", "--session", "other"), {"bound": False, "via": None, "work_item": None})

    def test_ac1_directory_binding_learns_the_session_and_rebinding_moves_it(self):
        """[stop-control-phase1.AC1] [IT-59bb0e3a.AC1] a directory binding covers sessions started inside it and
        remembers their ids; a session belongs to one issue."""
        self.cli("bind", "IT-1", "--cwd", str(self.work))
        sub = self.work / "pkg"
        sub.mkdir()
        found = stops.lookup(self.sr, "s9", str(sub))
        self.assertEqual((found["issue"]["ref"], found["via"]), ("IT-1", "cwd"))
        self.assertEqual(stops.lookup(self.sr, "s9")["via"], "session")  # learned
        self.assertIsNone(stops.lookup(self.sr, "s10", str(self.tmp)))
        self.assertEqual(stops.lookup(self.sr, "s8", str(self.work))["issue"]["ref"], "IT-1")
        self.cli("bind", "IT-2", "--session", "s9")
        self.assertEqual(stops.lookup(self.sr, "s9")["issue"]["ref"], "IT-2")
        self.assertEqual(stops.lookup(self.sr, "s8")["issue"]["ref"], "IT-1")  # the other session stays
        self.assertEqual(stops.lookup(self.sr, "s11", str(sub))["issue"]["ref"], "IT-1")  # so does the directory
        self.assertEqual(self.cli("bind", "IT-3", ok=False)["code"], "usage")

    def test_ac1_autopilot_run_store_is_reused_for_background_runs(self):
        """[stop-control-phase1.AC1] [IT-59bb0e3a.AC1] a session of an autopilot run resolves through the run
        store's row (no second binding store for those runs)."""
        from core.workflow.run_store import RunStore, default_db_path
        store = RunStore(default_db_path(self.sr))
        store.create_run("run-1", kind="background", status="running", work_item_ref="WI-7", session_id="bg-1")
        found = stops.lookup(self.sr, "bg-1")
        self.assertEqual((found["issue"]["ref"], found["via"]), ("WI-7", "run_store"))
        self.assertIsNone(stops.lookup(self.sr, "bg-2"))


class AcceptanceGateTests(Case):
    def test_ac2_ready_needs_acceptance_criteria(self):
        """[stop-control-phase1.AC2] [IT-59bb0e3a.AC2] marking an issue ready without criteria fails with a clear
        message; with criteria it passes."""
        err = self.cli("ready", "IT-1", ok=False)
        self.assertEqual(err["code"], "invalid")
        self.assertIn("no acceptance criteria", err["message"])
        self.assertNotEqual(stops.load_issues(self.sr).get("IT-1", {}).get("status"), "ready")
        out = self.cli("ready", "IT-1", "--criterion", CRITERIA[0], "--criterion", CRITERIA[1])
        self.assertEqual(out["status"], "ready")
        self.assertEqual([c["id"] for c in out["criteria"]], ["AC1", "AC2"])
        self.assertEqual(self.cli("ready", "IT-1")["status"], "ready")  # criteria already recorded

    def test_ac2_done_needs_every_criterion_met(self):
        """[stop-control-phase1.AC2] [IT-59bb0e3a.AC2] done is checked against the criteria."""
        self.cli("ready", "IT-1", "--criterion", CRITERIA[0], "--criterion", CRITERIA[1])
        self.cli("criteria", "IT-1", "--met", "AC1")
        self.assertIn("AC2", self.cli("done", "IT-1", ok=False)["message"])
        self.assertEqual(self.cli("criteria", "IT-1", "--met", "AC9", ok=False)["code"], "usage")
        self.cli("criteria", "IT-1", "--met", "ac2")
        self.assertEqual(self.cli("done", "IT-1")["status"], "done")


# One (gate, question) per hard-gate class of the requirement, by declared tag and, where a
# command class exists, by a quoted command.
DECLARED = {
    "delete": "[hitl:delete] Remove the old export directory for good?",
    "outbound": "[hitl:outbound] Post the summary to the team channel?",
    "deploy": "[hitl:deploy] Roll this out to production?",
    "shared_branch": "[hitl:shared_branch] Merge into main now?",
    "db_write": "[hitl:db_write] Apply the migration to the shared database?",
    "credentials": "[hitl:credentials] Which card should the subscription use?",
    "permission": "[hitl:permission] Allow this tool permanently?",
    "user_pause": "[hitl:user_pause] You asked me to wait; go on?",
    "decision_conflict": "[hitl:decision_conflict] This contradicts D-12; which one holds?",
}
QUOTED = {
    "delete": "Shall I run `rm -rf exports/2024`?",
    "outbound": "Open it with `gh pr create --fill`?",
    "deploy": "Next is `kubectl apply -f deploy.yaml`, go?",
    "shared_branch": "Run `git -C /repo push origin main`?",
    "db_write": "Execute ```sql\nDROP TABLE sessions;\n``` now?",
    "credentials": "May I read `cat ~/.loome/secrets.env`?",
    "permission": "Run `chmod -R 777 build`?",
}


class HardGateTests(Case):
    def check(self, gate, mode, payload):
        before = len(self.records())
        self.assertIsNone(self.judge(mode, payload), f"{gate}: a hard gate must pass")
        rec = self.records()[-1]
        self.assertEqual(len(self.records()), before + 1)
        self.assertEqual((rec["class"], rec["would"], rec["decision"]), (f"hitl:{gate}", "pass", "pass"), gate)

    def test_ac3_every_gate_class_passes_in_observe_and_enforce(self):
        """[stop-control-phase1.AC3] [IT-59bb0e3a.AC3] risk:hard-gate each gate class is classified hitl:<gate>
        and never bounced, on every channel, in observe and in enforce mode."""
        self.issue()
        for label in ("observe", "enforce"):
            if label == "enforce":
                self.enforce()
            for gate, text in {**DECLARED}.items():
                with self.subTest(mode=label, gate=gate, how="declared"):
                    self.check(gate, "ask", self.wrap_up(text))
                    self.check(gate, "ask", self.question(text, ("Yes (Recommended)", "No")))
                    self.check(gate, "stop", self.stop("Work so far is committed.\n\n" + text))
            for gate, text in QUOTED.items():
                with self.subTest(mode=label, gate=gate, how="command"):
                    self.check(gate, "ask", self.wrap_up(text))
                    self.check(gate, "ask", self.question(text, ("Yes (Recommended)", "No")))
                    self.check(gate, "stop", self.stop("Work so far is committed.\n\n" + text))

    def test_ac3_pause_flag_app_actions_and_unknown_gates(self):
        """[stop-control-phase1.AC3] [IT-59bb0e3a.AC3] an explicit user pause makes every stop a gate; an app
        action that publishes or merges is a gate; an unknown declared gate still passes."""
        self.issue()
        self.enforce()
        self.check("outbound", "ask", self.wrap_up("Open the pull request?", [{"action": "create_pr"}]))
        self.check("shared_branch", "ask", self.wrap_up("Merge it?", [{"action": "merge"}, {"label": "Not now"}]))
        self.check("other", "ask", self.wrap_up("[hitl:something_new] Proceed?"))
        self.cli("pause", "IT-1")
        self.check("user_pause", "stop", self.stop())
        self.check("user_pause", "ask", self.wrap_up("Continue with the tests?"))
        self.check("user_pause", "stop", self.stop())  # ends the turn that asked
        self.cli("pause", "IT-1", "--off")
        self.assertIsNotNone(self.judge("stop", self.stop()))

    def test_ac3_gated_commands_behind_wrappers_paths_pipes_and_prose(self):
        """[stop-control-phase1.AC3] [IT-59bb0e3a.AC3] risk:hard-gate a gated command is recognised behind a
        wrapper, an env assignment, a path, a pipe or a client, unquoted, and in a button label."""
        self.issue()
        self.enforce()
        for gate, text in (
                ("shared_branch", "Run `env FOO=1 git push`?"), ("shared_branch", "Run `GIT_DIR=x git push`?"),
                ("shared_branch", "Run `/usr/bin/git push`?"), ("shared_branch", "Run `timeout 5 git push`?"),
                ("shared_branch", "Run `(git push)`?"), ("shared_branch", "Run `git commit -m x | git push`?"),
                ("shared_branch", "Run git push origin main?"),
                ("db_write", 'Run `psql -c "DROP TABLE x"`?'), ("db_write", "Run `mysql -e 'delete from t'`?"),
                ("outbound", "Call `gh api -X DELETE /repos/o/r/issues/1`?"),
                ("deploy", "Run `aws s3 sync . s3://b --delete`?"), ("deploy", "Run `gcloud run deploy svc`?"),
                ("delete", "Pipe it to `xargs rm`?")):
            with self.subTest(text=text):
                self.check(gate, "ask", self.wrap_up(text))
        self.check("shared_branch", "ask", self.wrap_up("Next step?", [{"label": "git push"}, {"label": "Not now"}]))

    def test_ac3_a_stop_that_names_a_gated_step_without_a_question_mark(self):
        """[stop-control-phase1.AC3] [IT-59bb0e3a.AC3] risk:hard-gate a reply that names a gated command is never
        blocked as idle, with or without a question mark: with one it is that gate, without one it is
        recorded as uncertain; a question above a list of options is still a question; a stop without any
        text is never called idle."""
        self.issue()
        self.enforce()
        self.check("shared_branch", "stop", self.stop("May I run `git push origin main`?"))
        self.assertIsNone(self.judge("stop", self.stop("Waiting for your approval before I run `git push origin main`.")))
        rec = self.records()[-1]
        self.assertEqual((rec["class"], rec["rule"], rec["decision"]),
                         ("uncertain:names_gated_command", "command_class", "pass"))
        self.assertIsNone(self.judge("stop", self.stop("Which contract applies?\n\n- A: the old one\n- B: the new one")))
        self.assertEqual(self.records()[-1]["class"], "uncertain:question")
        self.assertIsNone(self.judge("stop", {"session_id": "s1", "cwd": str(self.work)}))
        self.assertEqual(self.records()[-1]["class"], "uncertain:no_text")

    def test_ac3_the_turn_end_after_a_gated_ask_is_that_gate(self):
        """[stop-control-phase1.AC3] [IT-59bb0e3a.AC3] risk:hard-gate after an ask reached the user, the turn's
        own Stop is not a new idle stop: it is never blocked and the watchdog leaves the session alone."""
        self.issue()
        self.enforce()
        self.check("deploy", "ask", self.wrap_up("[hitl:deploy] Roll out?"))
        self.assertIsNone(self.judge("stop", self.stop("Recap: tests pass.")))
        rec = self.records()[-1]
        self.assertEqual((rec["class"], rec["rule"], rec["decision"]), ("hitl:deploy", "asked_this_turn", "pass"))
        out = self.cli("watchdog", "--session", "local_a=idle")
        self.assertEqual(out["resume"], [])
        self.assertEqual(out["skipped"][0]["reason"], "waiting_on_user")
        self.assertEqual(self.judge("stop", self.stop())["decision"], "block")  # a later turn with no ask

    def test_ac3_a_relayed_gate_question_covers_the_turn_end(self):
        """[stop-control-phase1.AC3] [IT-59bb0e3a.AC3] risk:hard-gate a gated question sent to another session
        is answered later: the turn's Stop is that gate, not an idle stop, and the watchdog does not resume."""
        self.issue()
        self.enforce()
        relay = {"session_id": "s1", "tool_input": {"to": "local_x", "message": "[hitl:deploy] May I roll out to production?"}}
        self.check("deploy", "ask", relay)
        self.assertIsNone(self.judge("stop", self.stop("Sent the question upstream; waiting for the reply.")))
        rec = self.records()[-1]
        self.assertEqual((rec["class"], rec["rule"], rec["decision"]), ("hitl:deploy", "asked_this_turn", "pass"))
        self.assertEqual(self.cli("watchdog", "--session", "local_a=idle")["resume"], [])

    def test_ac3_real_hook_never_blocks_a_gate_in_enforce(self):
        """[stop-control-phase1.AC3] [IT-59bb0e3a.AC3] the installed script prints nothing for a gated ask."""
        self.issue()
        self.enforce()
        proc = self.hook("ask", self.wrap_up(QUOTED["shared_branch"]))
        self.assertEqual((proc.returncode, proc.stdout), (0, ""))


class AvoidableQuestionTests(Case):
    def test_ac4_classification_by_shape(self):
        """[stop-control-phase1.AC4] [IT-59bb0e3a.AC4] a single go-ahead button is `continue`; a question with a
        recommended option, or a next-step box with a first choice and an alternative, is `adopt_recommendation`."""
        shapes = stop_judge.load_shapes()

        def cls(payload, shapes=shapes):
            return stops.classify(stop_judge.event_of("ask", payload), issue=None, shapes=shapes)["class"]

        self.assertEqual(cls(self.wrap_up("Continue with the tests?")), "avoidable:continue")
        self.assertEqual(cls(self.wrap_up("Commit it?", [{"action": "commit"}])), "avoidable:continue")
        self.assertEqual(cls(self.wrap_up("Which layout?", [{"label": "Grid"}, {"label": "List"}])),
                         "avoidable:adopt_recommendation")
        self.assertEqual(cls(self.question("Which name?", ("stops (Recommended)", "halts"))),
                         "avoidable:adopt_recommendation")
        self.assertEqual(cls(self.question("Which customer segment is this for?", ("SMB", "Enterprise"))),
                         "uncertain:question")
        # Two questions in one call: avoidable only when every question carries the mark.
        both = self.question("Which name?", ("a (Recommended)", "b"))
        both["tool_input"]["questions"].append({"question": "Which customers get it first?",
                                                "options": [{"label": "SMB"}, {"label": "Enterprise"}]})
        self.assertEqual(cls(both), "uncertain:question")
        # An app action the adapter does not list as local is not called avoidable; without the
        # adapter's shapes nothing host-shaped is.
        self.assertEqual(cls(self.wrap_up("Do it?", [{"action": "something_new"}])), "uncertain:app_action")
        self.assertEqual(cls(self.question("Which name?", ("a (Recommended)", "b")), shapes={}), "uncertain:question")
        self.assertEqual(cls(self.wrap_up("Open it?", [{"action": "create_pr"}]), shapes={}), "uncertain:app_action")
        self.assertEqual(cls(self.wrap_up("Continue with the tests?"), shapes={}), "uncertain:question")
        # A recap without a question is not a stop to judge here.
        self.assertIsNone(self.judge("ask", {"session_id": "s1", "tool_input": {"recap": "All done."}}))

    def test_ac4_observe_records_and_never_blocks(self):
        """[stop-control-phase1.AC4] [IT-59bb0e3a.AC4] observe mode: exit 0, no output, exactly one record that
        says what enforce would do."""
        self.issue()
        proc = self.hook("ask", self.wrap_up("Continue with the tests?"))
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "", ""))
        recs = self.records()
        self.assertEqual(len(recs), 1)
        self.assertEqual({k: recs[0][k] for k in ("class", "would", "decision", "mode", "issue", "channel", "rule")},
                         {"class": "avoidable:continue", "would": "bounce", "decision": "pass", "mode": "observe",
                          "issue": "IT-1", "channel": "wrap_up", "rule": "HITL-3"})

    def test_ac4_observed_ask_is_not_followed_by_an_idle_stop_or_a_resume(self):
        """[stop-control-phase1.AC4] [IT-59bb0e3a.AC4] risk:false-stop in observe mode the question is shown
        to the user, so the turn end is the same stop and the watchdog does not answer it by resuming."""
        self.issue()
        self.assertIsNone(self.judge("ask", self.wrap_up("Continue with the tests?")))
        self.assertIsNone(self.judge("stop", self.stop("Recap.")))
        self.assertEqual((self.records()[-1]["class"], self.records()[-1]["would"]), ("avoidable:continue", "pass"))
        self.assertEqual(self.cli("watchdog", "--session", "local_a=idle")["resume"], [])

    def test_ac4_enforce_denies_with_the_rule(self):
        """[stop-control-phase1.AC4] [IT-59bb0e3a.AC4] enforce mode: a deny (pre-tool) with a reason naming the
        rule and how to declare a hard gate; the mode is per cause."""
        self.issue()
        self.enforce("continue")
        proc = self.hook("ask", self.wrap_up("Continue with the tests?"))
        self.assertEqual(proc.returncode, 0)
        out = json.loads(proc.stdout)["hookSpecificOutput"]
        self.assertEqual((out["hookEventName"], out["permissionDecision"]), ("PreToolUse", "deny"))
        self.assertIn("HITL-3", out["permissionDecisionReason"])
        self.assertIn("[hitl:<gate>]", out["permissionDecisionReason"])
        self.assertEqual(self.records()[-1]["decision"], "bounce")
        # adopt_recommendation is still observe: recorded, not bounced.
        self.issue("IT-2", session="s2")
        self.assertIsNone(self.judge("ask", self.question("Which name?", ("a (Recommended)", "b"), session="s2")))
        self.assertEqual((self.records()[-1]["would"], self.records()[-1]["decision"]), ("bounce", "pass"))
        self.enforce("adopt_recommendation")
        self.issue("IT-3", session="s3")
        out = self.judge("ask", self.question("Which name?", ("a (Recommended)", "b"), session="s3"))
        self.assertIn("HITL-4", out["hookSpecificOutput"]["permissionDecisionReason"])


class PointlessStopTests(Case):
    def cls(self, payload):
        self.judge("stop", payload)
        return self.records()[-1]["class"]

    def test_ac5_idle_hitl_and_done(self):
        """[stop-control-phase1.AC5] [IT-59bb0e3a.AC5] a stop with no question on a bound issue whose criteria are
        unmet and which has no open HITL item is avoidable:idle; an open item makes it hitl, met criteria done."""
        self.issue()
        self.assertEqual(self.cls(self.stop()), "avoidable:idle")
        self.assertEqual(self.records()[-1]["would"], "bounce")
        item = stops_cli.ask(self.sr, "IT-1", gate="acceptance", title="Accept the result of IT-1",
                             choices=["accept", "rework"])
        self.assertEqual(self.cls(self.stop()), "hitl:acceptance")
        hitl.close_item(self.sr, item["item"], reason="test")
        self.assertEqual(self.cls(self.stop()), "avoidable:idle")
        stops.mark_criteria(self.sr, "IT-1", met=["AC1", "AC2"])
        self.assertEqual(self.cls(self.stop()), "done")
        self.assertEqual(self.records()[-1]["would"], "pass")

    def test_ac5_question_in_the_reply_and_issue_not_ready(self):
        """[stop-control-phase1.AC5] [IT-59bb0e3a.AC5] a closing question the rules cannot judge is recorded as
        uncertain and passes; an issue without criteria is never called idle."""
        self.issue()
        self.enforce()
        self.assertEqual(self.cls(self.stop("Two designs are possible.\n\nWhich one fits the roadmap?")),
                         "uncertain:question")
        self.assertIsNone(self.judge("stop", self.stop("两种方案都可行。\n\n选哪个？")))
        stops.bind(self.sr, "IT-9", session="s9")
        self.assertEqual(self.cls(self.stop(session="s9")), "uncertain:not_ready")

    def test_ac5_progress_notes_and_answered_questions_do_not_hide_an_idle_stop(self):
        """[stop-control-phase1.AC5] [IT-59bb0e3a.AC5] risk:false-stop a progress note that mentions a command
        is not a wait on the user: it is idle, or uncertain when it names a gated command, and the watchdog
        still resumes the session; a question the user answered inside the turn does not cover the turn end."""
        self.issue()
        for text in ("Ran git merge-base to find the fork point.", "Renamed the helper and reran the unit tests."):
            self.judge("stop", self.stop(text))
            self.assertEqual(self.records()[-1]["class"], "avoidable:idle", text)
        for text in ("Nothing was pushed (no git push yet).", "The .env loader test now passes.",
                     "Opened sqlite3 in read-only mode."):
            self.judge("stop", self.stop(text))
            self.assertEqual(self.records()[-1]["class"], "uncertain:names_gated_command", text)
        self.assertEqual([r["issue"] for r in self.cli("watchdog", "--session", "local_a=idle")["resume"]], ["IT-1"])
        self.judge("ask", self.question("Which customer segment is this for?", ("SMB", "Enterprise")))
        self.judge("stop", self.stop("Recorded the answer."))
        self.assertEqual((self.records()[-1]["class"], self.records()[-1]["rule"]), ("avoidable:idle", "HITL-5"))

    def test_ac5_enforce_blocks_an_idle_stop_with_the_unmet_criteria(self):
        """[stop-control-phase1.AC5] [IT-59bb0e3a.AC5] enforce: the Stop hook returns decision block and names
        the unmet criteria."""
        self.issue()
        self.enforce("idle")
        stops.mark_criteria(self.sr, "IT-1", met=["AC1"])
        proc = self.hook("stop", self.stop())
        out = json.loads(proc.stdout)
        self.assertEqual(out["decision"], "block")
        self.assertIn("AC2", out["reason"])
        self.assertNotIn("AC1,", out["reason"])
        self.assertIn("HITL-5", out["reason"])


class OneBouncePerTurnTests(Case):
    def test_ac6_second_avoidable_stop_in_a_turn_passes(self):
        """[stop-control-phase1.AC6] [IT-59bb0e3a.AC6] enforce: one bounce per turn; `stop_hook_active` is
        honoured; the next turn can be bounced again."""
        self.issue()
        self.enforce()
        self.assertEqual(self.judge("stop", self.stop())["decision"], "block")
        self.assertIsNone(self.judge("stop", self.stop(stop_hook_active=True)))
        self.assertEqual(self.records()[-1]["guard"], "one_bounce_per_turn")
        # New turn: bounced at the ask, then the same turn's second ask and its Stop pass.
        self.assertIsNotNone(self.judge("ask", self.wrap_up("Continue with the tests?")))
        self.assertIsNone(self.judge("ask", self.wrap_up("Continue with the docs?")))
        self.assertIsNone(self.judge("stop", self.stop()))
        self.assertEqual([r["decision"] for r in self.records()[-3:]], ["bounce", "pass", "pass"])
        self.assertEqual(self.judge("stop", self.stop())["decision"], "block")  # the turn after

    def test_ac6_stop_hook_active_alone_is_enough(self):
        """[stop-control-phase1.AC6] [IT-59bb0e3a.AC6] a continuation the host marks is never blocked again."""
        self.issue()
        self.enforce()
        self.assertIsNone(self.judge("stop", self.stop(stop_hook_active=True)))
        self.assertEqual((self.records()[-1]["class"], self.records()[-1]["would"]), ("avoidable:idle", "pass"))


class UnboundTests(Case):
    def test_ac7_unbound_session_is_recorded_never_bounced(self):
        """[stop-control-phase1.AC7] [IT-59bb0e3a.AC7] risk:false-stop with every cause in enforce, a session
        without a binding is only recorded."""
        self.issue()  # another session's issue
        self.enforce()
        for mode, payload in (("stop", self.stop(session="free")),
                              ("ask", self.wrap_up("Continue with the tests?", session="free")),
                              ("ask", self.question("Which?", ("a (Recommended)", "b"), session="free"))):
            proc = self.hook(mode, payload)
            self.assertEqual((proc.returncode, proc.stdout), (0, ""))
        recs = [r for r in self.records() if r["session"] == "free" and r["channel"] != "bind"]
        self.assertEqual([r["class"] for r in recs],
                         ["uncertain:unbound", "avoidable:continue", "avoidable:adopt_recommendation"])
        self.assertTrue(all(r["decision"] == "pass" and r["would"] == "pass" and r["issue"] is None for r in recs))

    def test_ac7_run_store_sessions_are_not_bounced_either(self):
        """[stop-control-phase1.AC7] [IT-59bb0e3a.AC7] an autopilot run found through the run store is recorded
        with its issue but not bounced (its stops belong to the tick)."""
        from core.workflow.run_store import RunStore, default_db_path
        RunStore(default_db_path(self.sr)).create_run("run-1", kind="background", status="running",
                                                      work_item_ref="WI-7", session_id="bg-1")
        self.enforce()
        self.assertIsNone(self.judge("ask", self.wrap_up("Continue?", session="bg-1")))
        self.assertEqual((self.records()[-1]["issue"], self.records()[-1]["guard"]), ("WI-7", "unbound"))


class FailOpenTests(Case):
    def test_ac8_malformed_input_missing_store_and_exceptions_exit_zero(self):
        """[stop-control-phase1.AC8] [IT-59bb0e3a.AC8] risk:fail-open malformed input, an unusable store or any
        exception exits 0 with no output."""
        self.issue()
        self.enforce()
        for mode, raw in (("stop", "not json"), ("ask", ""), ("stop", "[1, 2]"), ("ask", '{"tool_input": 5}'),
                          ("nope", "{}"), ("stop", '{"session_id": 7, "cwd": 9, "last_assistant_message": []}')):
            proc = self.hook(mode, None, raw=raw)
            self.assertEqual((proc.returncode, proc.stdout), (0, ""), (mode, raw))
        # The state root is a file: nothing can be read or written, and the hook still passes.
        blocked = self.tmp / "not-a-dir"
        blocked.write_text("x")
        env = {**self.env, "LOOME_STATE_ROOT": str(blocked)}
        proc = subprocess.run([sys.executable, "-B", str(HOOK), "stop"], input=json.dumps(self.stop()),
                              capture_output=True, text=True, env=env, cwd=self.work)
        self.assertEqual((proc.returncode, proc.stdout), (0, ""))
        # A corrupt issues file is "no binding", not a crash or a block.
        (self.sr / "data" / "stops" / "issues.json").write_text("{broken")
        proc = self.hook("stop", self.stop())
        self.assertEqual((proc.returncode, proc.stdout), (0, ""))
        self.assertEqual(self.records()[-1]["class"], "uncertain:unbound")

    def test_ac8_exception_inside_the_judgement_fails_open(self):
        """[stop-control-phase1.AC8] [IT-59bb0e3a.AC8] an exception raised while judging is swallowed by main."""
        import io
        from unittest import mock
        with mock.patch.object(stop_judge, "handle", side_effect=RuntimeError("boom")), \
                mock.patch.object(sys, "stdin", io.StringIO(json.dumps(self.stop()))), \
                mock.patch.object(sys, "stdout", io.StringIO()) as out:
            self.assertEqual(stop_judge.main(["stop"]), 0)
            self.assertEqual(out.getvalue(), "")

    def test_ac8_no_network_or_model_call_in_the_hook_path(self):
        """[stop-control-phase1.AC8] [IT-59bb0e3a.AC8] the hook and the store import nothing that can reach a
        network or start a process."""
        banned = {"socket", "ssl", "http", "urllib", "requests", "subprocess", "asyncio", "ftplib", "smtplib"}
        for path in (HOOK, REPO / "core/workflow/stops.py"):
            names = set()
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    names |= {a.name.split(".")[0] for a in node.names}
                elif isinstance(node, ast.ImportFrom) and node.module:
                    names.add(node.module.split(".")[0])
            self.assertEqual(names & banned, set(), path.name)

    def test_ac8_run_on_fixtures_is_fast(self):
        """[stop-control-phase1.AC8] [IT-59bb0e3a.AC8] [WI-97cf49bd] hook logic stays under 300 ms in-process and exits cleanly via subprocess."""
        for i in range(20):
            self.issue(f"IT-{i}", session=f"s{i}", desktop=f"local_{i}")
        stops_cli.ask(self.sr, "IT-1", gate="acceptance", title="Accept IT-1", choices=["accept", "rework"])
        for _ in range(200):
            stops.append_record(self.sr, {"ts": stops.now_iso(), "class": "done", "session": "s1", "issue": "IT-1"})
        subprocess.run(["git", "init", "-q", str(self.work)], check=True, capture_output=True)
        in_process_best = {}
        subprocess_elapsed = {}
        for mode, payload in (("stop", self.stop()), ("ask", self.wrap_up("Continue with the tests?"))):
            in_process_times = []
            for _ in range(3):
                start = time.monotonic()
                self.judge(mode, payload)
                in_process_times.append(time.monotonic() - start)
            in_process_best[mode] = min(in_process_times)
            start = time.monotonic()
            proc = self.hook(mode, payload)
            subprocess_elapsed[mode] = time.monotonic() - start
            self.assertEqual(proc.returncode, 0)
        self.assertLess(in_process_best["stop"], 0.3, in_process_best)
        self.assertLess(in_process_best["ask"], 0.3, in_process_best)
        # Generous ceiling for loaded parallel test runs: subprocess timing includes Python startup.
        self.assertLess(subprocess_elapsed["stop"], 3.0, subprocess_elapsed)
        self.assertLess(subprocess_elapsed["ask"], 3.0, subprocess_elapsed)


class ReportTests(Case):
    def test_ac9_counts_per_issue_and_cause_without_message_text(self):
        """[stop-control-phase1.AC9] [IT-59bb0e3a.AC9] the report counts done, hitl and avoidable stops and the
        would-bounce decisions per issue and per cause; no message text is stored or printed."""
        self.issue("IT-1", session="s1")
        self.issue("IT-2", session="s2")
        stops.bind(self.sr, "IT-2", session="s3")
        self.judge("stop", self.stop(f"Step finished {MARK}."))                               # IT-1 idle
        self.judge("ask", self.wrap_up(f"Continue with {MARK}?"))                             # IT-1 continue
        self.judge("ask", self.wrap_up(f"[hitl:deploy] Ship {MARK}?"))                         # IT-1 hitl
        self.judge("ask", self.question(f"Pick {MARK}", ("a (Recommended)", "b"), session="s2"))  # IT-2 adopt
        stops.mark_criteria(self.sr, "IT-2", met=["AC1", "AC2"])
        self.judge("stop", self.stop(f"All done {MARK}.", session="s3"))                       # IT-2 done
        self.judge("stop", self.stop(f"Hello {MARK}", session="free"))                         # unbound
        out = self.cli("report")
        self.assertEqual(out["stops"], 6)
        one, two = out["issues"]["IT-1"], out["issues"]["IT-2"]
        self.assertEqual({k: one[k] for k in ("done", "hitl", "avoidable", "would_bounce", "bounced")},
                         {"done": 0, "hitl": 1, "avoidable": 2, "would_bounce": 2, "bounced": 0})
        self.assertEqual(one["by_cause"], {"avoidable:continue": 1, "avoidable:idle": 1, "hitl:deploy": 1})
        self.assertEqual({k: two[k] for k in ("done", "hitl", "avoidable", "would_bounce")},
                         {"done": 1, "hitl": 0, "avoidable": 1, "would_bounce": 1})
        self.assertEqual(out["issues"]["(unbound)"]["uncertain"], 1)
        self.assertEqual(out["by_cause"]["avoidable:idle"], 1)
        self.assertIn("IT-1\t0\t1\t2", out["text"])
        self.assertEqual(self.cli("report", "--work-item", "IT-2")["stops"], 2)
        self.assertEqual(self.cli("report", "--days", "1")["stops"], 6)
        # The Stop of a turn whose ask already reached the user is that same stop: not counted twice.
        self.judge("stop", self.stop(f"Recap {MARK}."))
        self.assertEqual(self.records()[-1]["rule"], "asked_this_turn")
        self.assertEqual(self.cli("report")["stops"], 6)
        raw = (self.sr / "stops" / "records.jsonl").read_text()
        self.assertNotIn(MARK, raw)
        self.assertNotIn(MARK, json.dumps(out))
        self.assertNotIn(MARK, (self.sr / "data" / "stops" / "issues.json").read_text())


AUDIT = {"schema": 2, "records": [
    {"host": "antigravity", "kind": "path outside project", "risk": "B", "tool_kind": "shell", "tool": "shell",
     "cmd": "ls ~/.loome/core && cat x"},
    {"host": "antigravity", "kind": "path outside project", "risk": "B", "tool_kind": "shell", "tool": "shell",
     "cmd": "ls ~/.loome/local"},
    {"host": "claude-code", "kind": "path outside project", "risk": "B", "tool_kind": "shell", "tool": "Bash",
     "cmd": "ls ~/.loome"},
    {"host": "claude-code", "kind": "cd && git", "risk": "B", "tool_kind": "shell", "tool": "Bash",
     "cmd": "cd /r && git status"},
    {"host": "claude-code", "kind": "mcp:tracker:read", "risk": "A", "tool_kind": "mcp",
     "tool": "mcp__tracker__get_issue", "cmd": "{}"},
    {"host": "claude-code", "kind": "mcp:tracker:read", "risk": "A", "tool_kind": "mcp",
     "tool": "mcp__tracker__list_issues", "cmd": "{}"},
    {"host": "claude-code", "kind": "git other", "risk": "B", "tool_kind": "shell", "tool": "Bash",
     "cmd": "git worktree add ../x"},
    {"host": "claude-code", "kind": "git other", "risk": "B", "tool_kind": "shell", "tool": "Bash",
     "cmd": "git worktree list"},
    {"host": "claude-code", "kind": "git push", "risk": "C", "tool_kind": "shell", "tool": "Bash",
     "cmd": "git push origin main"},
    {"host": "claude-code", "kind": "question tool", "risk": "C", "tool_kind": "question", "tool": "AskUserQuestion"},
    {"host": "claude-code", "kind": "rm -rf", "risk": "C", "tool_kind": "shell", "tool": "Bash", "cmd": "rm -rf ~/x"},
]}


def tree(root: Path) -> dict:
    return {str(p.relative_to(root)): (p.read_bytes() if p.is_file() else None) for p in sorted(root.rglob("*"))}


class ProposalTests(Case):
    def test_ac10_one_proposal_per_fixable_kind_and_nothing_written(self):
        """[stop-control-phase1.AC10] [IT-59bb0e3a.AC10] risk:settings-write one proposal per fixable kind and
        host with the spelling or narrowest rule and the count; C-class kinds produce none; no settings file
        is written."""
        audit = self.tmp / "audit"
        audit.mkdir()
        (audit / "permissions.json").write_text(json.dumps(AUDIT))
        settings = self.home / ".claude" / "settings.json"
        settings.parent.mkdir()
        settings.write_text('{"permissions": {"allow": []}}')
        (self.work / ".claude").mkdir()
        (self.work / ".claude" / "settings.local.json").write_text("{}")
        before = tree(self.home), tree(self.work)
        out = self.cli("proposals", "--audit", str(audit))
        self.assertEqual((tree(self.home), tree(self.work)), before)
        self.assertFalse((self.sr / "config").exists())
        props = {(p["host"], p["kind"]): p for p in out["proposals"]}
        self.assertEqual(sorted(props), [("antigravity", "path outside project"), ("claude-code", "cd && git"),
                                         ("claude-code", "git other"), ("claude-code", "mcp:tracker:read"),
                                         ("claude-code", "path outside project")])
        self.assertEqual(len(out["proposals"]), len(props))
        anti = props[("antigravity", "path outside project")]
        self.assertEqual((anti["count"], anti["fix"], anti["status"]), (2, "spelling", "proposed"))
        self.assertIn("absolute paths", anti["spelling"])
        self.assertIn("git -C", props[("claude-code", "cd && git")]["spelling"])
        rule = props[("claude-code", "git other")]
        self.assertEqual((rule["fix"], rule["count"]), ("rule", 2))
        self.assertEqual((rule["rule"]["allow"], rule["rule"]["value"], rule["rule"]["covers"]),
                         ("command_prefix", "git worktree", 2))
        self.assertIn("adapters/claude-code/permission_audit/guide.md", rule["rule"]["syntax"])
        mcp = props[("claude-code", "mcp:tracker:read")]
        self.assertEqual(mcp["rule"], {**mcp["rule"], "allow": "tool",
                                       "value": ["mcp__tracker__get_issue", "mcp__tracker__list_issues"]})
        self.assertEqual(out["kept_human"], {"claude-code": 3})
        self.assertEqual(out["proposals"][0]["count"], 2)  # most frequent first
        # The file itself is accepted too; a missing or broken result is a usage error.
        self.assertEqual(len(self.cli("proposals", "--audit", str(audit / "permissions.json"))["proposals"]), 5)
        self.assertEqual(self.cli("proposals", "--audit", str(self.tmp / "none"), ok=False)["code"], "usage")

    def test_ac10_no_broad_or_gated_prefix_is_proposed(self):
        """[stop-control-phase1.AC10] [IT-59bb0e3a.AC10] risk:settings-write an interpreter or shell is never a
        proposed prefix, and a gated command class is never proposed at all."""
        recs = [{"host": "h", "kind": "shell other", "risk": "B", "tool_kind": "shell", "tool": "Bash", "cmd": c}
                for c in ("python3 -c 'print(1)'", "python3 -c 'print(1)'", "sh /tmp/x.sh")]
        recs.append({"host": "h", "kind": "git other", "risk": "B", "tool_kind": "shell", "tool": "Bash",
                     "cmd": "git push --dry-run"})
        audit = self.tmp / "permissions.json"
        audit.write_text(json.dumps({"records": recs}))
        props = {p["kind"]: p for p in self.cli("proposals", "--audit", str(audit))["proposals"]}
        self.assertEqual(props["shell other"]["rule"],
                         {**props["shell other"]["rule"], "allow": "exact_command", "value": "python3 -c 'print(1)'",
                          "covers": 2})
        self.assertEqual((props["git other"]["fix"], props["git other"]["rule"]["allow"]), ("none", None))

    def test_ac10_audit_task_prompt_only_proposes(self):
        """[stop-control-phase1.AC10] [IT-59bb0e3a.AC10] the scheduled-audit prompt is printed, not installed,
        and tells the task to propose only."""
        out = self.cli("task", "--print", "audit")
        self.assertIn("stops proposals --audit", out["prompt"])
        self.assertIn(str(DELIVERY), out["prompt"])
        self.assertIn("Never edit a settings file", out["prompt"])
        self.assertNotIn("@AUDIT@", out["prompt"])
        self.assertNotIn("@DELIVERY@", out["prompt"])
        self.assertEqual(tree(self.home), {})


class WatchdogTests(Case):
    def setUp(self):
        super().setUp()
        self.issue("IT-run", session="s-run", desktop="local_run")       # stopped, should run
        self.issue("IT-busy", session="s-busy", desktop="local_busy")    # still working
        self.issue("IT-hitl", session="s-hitl", desktop="local_hitl")    # open HITL item
        self.issue("IT-done", session="s-done", desktop="local_done")    # all criteria met
        stops.mark_criteria(self.sr, "IT-done", met=["AC1", "AC2"])
        stops_cli.ask(self.sr, "IT-hitl", gate="acceptance", title="Accept IT-hitl", choices=["accept", "rework"])
        stops.mark_criteria(self.sr, "IT-run", met=["AC1"])
        self.states = ["local_run=idle", "local_busy=working", "local_hitl=idle", "local_done=unread",
                       "local_free=idle", "local_failed=failed"]

    def args(self, *extra):
        out = []
        for s in self.states:
            out += ["--session", s]
        return ["watchdog", *out, *extra]

    def test_ac11_lists_exactly_the_stopped_sessions_that_should_run(self):
        """[stop-control-phase1.AC11] [IT-59bb0e3a.AC11] only the stopped session of a ready, unfinished issue
        without an open HITL item is listed, with a resume message naming the issue and the unmet criteria."""
        out = self.cli(*self.args())
        self.assertEqual([(r["issue"], r["session"], r["state"]) for r in out["resume"]],
                         [("IT-run", "local_run", "idle")])
        msg = out["resume"][0]["message"]
        self.assertIn("IT-run", msg)
        self.assertIn("AC2: docs updated", msg)
        self.assertNotIn("AC1:", msg)
        self.assertEqual(out["resume"][0]["unmet"], ["AC2"])
        skipped = {(s["issue"], s["reason"]) for s in out["skipped"]}
        self.assertEqual(skipped, {("IT-busy", "state_working"), ("IT-hitl", "open_hitl_item"), ("IT-done", "done")})
        self.assertNotIn("local_free", json.dumps(out))  # unbound sessions never appear
        self.assertEqual([r for r in self.records() if r.get("channel") == "resume"], [])  # no --mark: no write

    def test_ac11_failed_paused_questions_and_missing_states(self):
        """[stop-control-phase1.AC11] [IT-59bb0e3a.AC11] a failed session is resumable; a paused issue, a session
        waiting on a question, one needing input and one missing from the list are not."""
        self.issue("IT-fail", session="s-fail", desktop="local_failed")
        self.issue("IT-ask", session="s-ask", desktop="local_ask")
        self.issue("IT-input", session="s-input", desktop="local_input")
        self.issue("IT-gone", session="s-gone", desktop="local_gone")
        self.judge("stop", self.stop("Which of the two contracts applies?", session="s-ask"))
        self.issue("IT-relay", session="s-relay", desktop="local_relay")
        self.judge("ask", {"session_id": "s-relay", "tool_input": {"to": "local_x", "message": "Which API version?"}})
        self.assertIsNone(self.judge("ask", {"session_id": "s-relay", "tool_input": {"to": "x", "message": "Done."}}))
        self.states.append("local_relay=idle")
        self.cli("pause", "IT-run")
        self.states += ["local_ask=idle", "local_input=needs_input"]
        out = self.cli(*self.args())
        self.assertEqual([r["issue"] for r in out["resume"]], ["IT-fail"])
        skipped = {(s["issue"], s["reason"]) for s in out["skipped"]}
        self.assertLessEqual({("IT-run", "paused"), ("IT-ask", "waiting_on_user"), ("IT-relay", "waiting_on_user"),
                              ("IT-input", "state_needs_input"), ("IT-gone", "state_unknown")}, skipped)
        self.assertEqual(self.cli("watchdog", "--session", "broken", ok=False)["code"], "usage")

    def test_ac11_resume_cap_and_task_prompt(self):
        """[stop-control-phase1.AC11] [IT-59bb0e3a.AC11] risk:resume-loop after three marked resumes without a
        newly met criterion the session is handed to the user; progress resets the count. The task prompt uses
        the send tool that works in scheduled runs and is only printed."""
        for _ in range(stops_cli.RESUME_CAP):
            self.assertEqual(len(self.cli(*self.args("--mark"))["resume"]), 1)
        out = self.cli(*self.args("--mark"))
        self.assertEqual(out["resume"], [])
        self.assertIn(("IT-run", "resume_cap"), {(s["issue"], s["reason"]) for s in out["skipped"]})
        stops.mark_criteria(self.sr, "IT-run", unmet=["AC1"])  # the met count changed: count again
        self.assertEqual(len(self.cli(*self.args("--mark"))["resume"]), 1)
        self.assertEqual(self.cli("report")["stops"], 0)  # resume marks are not stops
        prompt = self.cli("task", "--print", "watchdog")["prompt"]
        self.assertIn("mcp__ccd_session_mgmt__send_message", prompt)
        self.assertIn("stops watchdog --mark", prompt)
        self.assertIn(str(DELIVERY), prompt)


class WatchdogPrecheckTests(Case):
    """[IT-1f658571.AC1] the scheduled watchdog prompt is blocked, with no model call, only when nothing
    could be resumed. The prefix is the one Desktop scheduled runs send."""

    PROMPT = ('<scheduled-task name="loome-stop-control-watchdog" file="/x/SKILL.md">\n'
              "This is an automated run of a scheduled task.\n</scheduled-task>")

    def setUp(self):
        super().setUp()
        self.store_cli("init")

    def store_cli(self, *args):
        proc = subprocess.run([sys.executable, "-B", str(REPO / "core/store/loome_data.py"), *args],
                              capture_output=True, text=True, env=self.env, cwd=self.work)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return json.loads(proc.stdout.strip().splitlines()[-1])["data"]

    def submit(self, prompt=None, env=None):
        payload = {"session_id": "s-dog", "cwd": str(self.work), "hook_event_name": "UserPromptSubmit",
                   "prompt": self.PROMPT if prompt is None else prompt}
        proc = subprocess.run([sys.executable, "-B", str(HOOK), "prompt"], input=json.dumps(payload),
                              capture_output=True, text=True, env=env or self.env, cwd=self.work)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout) if proc.stdout else {}

    def assert_passes(self, **kw):
        self.assertNotIn("decision", self.submit(**kw))

    def assert_blocked(self, **kw):
        out = self.submit(**kw)
        self.assertEqual(out.get("decision"), "block", out)
        return out["reason"]

    def nothing_to_resume(self):
        self.issue("IT-done", session="s-done", desktop="local_done")
        stops.mark_criteria(self.sr, "IT-done", met=["AC1", "AC2"])
        self.issue("IT-hitl", session="s-hitl", desktop="local_hitl")
        stops_cli.ask(self.sr, "IT-hitl", gate="acceptance", title="Accept IT-hitl", choices=["accept", "rework"])
        self.issue("IT-off", session="s-off", desktop="local_off")
        stops.set_paused(self.sr, "IT-off", True)

    def test_no_bound_session_and_nothing_resumable_block(self):
        self.assert_blocked()
        self.nothing_to_resume()
        self.assert_blocked()

    def test_one_possible_resume_passes_unchanged(self):
        self.nothing_to_resume()
        self.issue("IT-run", session="s-run", desktop="local_run")
        out = self.submit()
        self.assertEqual(list(out), ["hookSpecificOutput"])  # the ordinary prompt output, no decision

    def test_session_known_by_several_ids(self):
        """Every id of a binding counts: a later id decides both ways."""
        self.issue("IT-many", session="s-first", desktop="local_many")
        issues = stops.load_issues(self.sr)
        issues["IT-many"]["sessions"][0]["ids"].append("s-second")
        stops._save_issues(self.sr, issues)
        self.assert_passes()
        self.judge("stop", self.stop("Which contract applies?", session="s-second"))
        self.assert_blocked()

    def test_only_ids_the_session_list_can_report_count(self):
        """[IT-1f658571.AC1] a binding known only by a hook id (another host's session) can never be
        resumed; one holding a listed id among its `ids` can. Without the adapter's prefix, every id counts."""
        self.issue("IT-cli", session="s-cli", desktop=None)
        self.assert_blocked()
        adapters = self.tmp / "adapters"
        (adapters / "x" / "stops").mkdir(parents=True)
        cfg = json.loads((REPO / "adapters/claude-code/stops/watchdog.json").read_text())
        cfg.pop("listed_id_prefix", None)
        (adapters / "x" / "stops" / "watchdog.json").write_text(json.dumps(cfg))
        self.assert_passes(env={**self.env, "LOOME_ADAPTERS_ROOT": str(adapters)})
        issues = stops.load_issues(self.sr)
        issues["IT-cli"]["sessions"][0]["ids"].append("local_cli")
        stops._save_issues(self.sr, issues)
        self.assert_passes()

    def test_resume_cap_sessions_are_named_in_the_reason(self):
        self.issue("IT-capped", session="s-cap", desktop="local_cap")
        for _ in range(stops_cli.RESUME_CAP):
            self.assertEqual(len(stops_cli.watchdog(self.sr, ["local_cap=idle"], mark=True)["resume"]), 1)
        self.assertIn("IT-capped", self.assert_blocked())
        self.issue("IT-run", session="s-run", desktop="local_run")
        self.assert_passes()

    def test_only_the_scheduled_prompt_prefix_is_checked(self):
        self.nothing_to_resume()
        self.assert_passes(prompt="Fix the failing test.")
        self.assert_passes(prompt="Why is this blocked? " + self.PROMPT)
        self.assert_passes(prompt=self.PROMPT.replace("control-watchdog", "control-audit"))

    def test_a_blocked_prompt_leaves_no_record_and_no_turn_state(self):
        self.nothing_to_resume()
        before = self.records()
        self.assert_blocked()
        self.assertEqual(self.records(), before)
        for name in ("data/stops/turns.json", "stops/prompted.json"):
            self.assertFalse((self.sr / name).exists(), name)

    def test_an_error_passes(self):
        """[IT-1f658571.AC1] risk:fail-open an unreadable store, a record store that cannot refresh a stale
        index, a missing adapter key or an exception never blocks."""
        self.nothing_to_resume()
        self.assert_passes(env={**self.env, "LOOME_DATA_CLI": str(self.tmp / "missing.py")})
        adapters = self.tmp / "adapters"
        (adapters / "x" / "stops").mkdir(parents=True)
        marked = json.loads((REPO / "adapters/claude-code/stops/watchdog.json").read_text())
        for text in ('{"resumable_states": ["idle"]}', '{"precheck_prompt_prefix": ""}', "{broken",
                     json.dumps({**marked, "listed_id_prefix": ["local_"]})):
            (adapters / "x" / "stops" / "watchdog.json").write_text(text)
            self.assert_passes(env={**self.env, "LOOME_ADAPTERS_ROOT": str(adapters)})
        stops.save_index(self.sr, [])
        payload = {"session_id": "s-dog", "prompt": self.PROMPT}
        self.assertEqual(self.judge("prompt", payload)["decision"], "block")
        with mock.patch.object(stops_cli, "watchdog", side_effect=RuntimeError("boom")):
            self.assertIsNone(self.judge("prompt", payload))
        (self.sr / "data" / "stops" / "issues.json").write_text("{broken")
        self.assert_passes()

    def test_a_stale_index_is_refreshed_before_the_check(self):
        """The blocked run was the periodic index refresh: criteria a record gained still count."""
        ref = self.store_cli("add", "work_item", "--data", json.dumps(
            {"title": "Gained criteria", "status": "in_progress", "acceptance": CRITERIA}))["record"]["alias"]
        stops.bind(self.sr, ref, session="s-new", desktop_session="local_new", auto="prompt_key")
        self.judge("stop", self.stop(session="s-new"))  # seen stopping: the watchdog may wake it
        self.assertEqual(stops.load_issues(self.sr)[ref]["status"], "draft")
        (self.sr / "stops" / "index.json").unlink(missing_ok=True)  # stale: nothing refreshed it lately
        self.assert_passes()
        self.assertEqual(stops.load_issues(self.sr)[ref]["status"], "ready")


class PrivacyTests(Case):
    def test_ac12_private_files_under_the_state_root(self):
        """[stop-control-phase1.AC12] [IT-59bb0e3a.AC12] risk:privacy every stop-control file is 0600 in a 0700
        directory under the state root; nothing is written elsewhere."""
        self.issue()
        self.cli("mode", "idle", "enforce")
        self.hook("stop", self.stop())
        self.hook("ask", self.wrap_up("Continue?"))
        self.cli("watchdog", "--session", "local_a=idle", "--mark")
        files = [p for p in (self.sr / "stops").iterdir()] + [self.sr / "config" / "stop-control.json"]
        files.extend((self.sr / "data" / "stops").iterdir())
        self.assertGreaterEqual({p.name for p in files}, {"issues.json", "records.jsonl", "turns.json",
                                                         "stop-control.json"})
        for p in files:
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600, p.name)
        self.assertEqual(stat.S_IMODE((self.sr / "stops").stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.sr / "data" / "stops").stat().st_mode), 0o700)
        self.assertEqual(tree(self.home), {})
        self.assertEqual(tree(self.work), {})

    def test_ac12_hooks_are_registered_through_pointers_and_documented(self):
        """[stop-control-phase1.AC12] [IT-59bb0e3a.AC12] both hooks are declared in core/hooks/pointers.json,
        documented in the hooks README, and skipped by hosts whose turn end they cannot block."""
        pointers = {p["id"]: p for p in json.loads((REPO / "core/hooks/pointers.json").read_text())["pointers"]}
        self.assertEqual(pointers["stop-judge"]["event"], "stop")
        self.assertTrue(pointers["stop-judge"]["command"].endswith('exec python3 "$f" stop'))
        ask = pointers["stop-judge-ask"]
        self.assertEqual(ask["event"], "pre_tool_use")
        self.assertTrue(ask["command"].endswith('exec python3 "$f" ask'))
        for tool in ("AskUserQuestion", "mcp__ccd_turn__wrap_up", "SendMessage", "mcp__ccd_session_mgmt__send_message"):
            self.assertIn(tool, ask["matcher"].split("|"))
        self.assertIn("stop_judge.py", ask["command"])
        readme = (REPO / "core/hooks/README.md").read_text()
        self.assertIn("`stop-judge`", readme)
        self.assertIn("`stop-judge-ask`", readme)
        self.assertIn("`stop-bind`", readme)
        self.assertIn("`stop-bind-prompt`", readme)
        self.assertEqual(pointers["stop-bind-prompt"]["event"], "user_prompt_submit")
        self.assertEqual((pointers["stop-bind"]["event"], pointers["stop-bind"]["command"][-5:]), ("session_start", " bind"))
        for host in ("codex", "antigravity"):
            data = json.loads((REPO / f"adapters/{host}/pointers.json").read_text())
            skip = next(p for p in data["pointers"] if p["kind"] == "hook-host")["skip_hooks"]
            self.assertIn("stop-judge-ask", skip)
            self.assertFalse({"stop-judge", "stop-bind", "stop-bind-prompt"} & set(skip), host)

    def test_ac12_no_host_tool_or_wordlist_in_the_classifier(self):
        """[stop-control-phase1.AC12] [IT-59bb0e3a.AC12] the store and the hook name no host tool; host words
        live in the adapter's stops/ files."""
        for path in (HOOK, REPO / "core/workflow/stops.py", REPO / "core/delivery-workflow/stops.py"):
            text = path.read_text()
            for word in ("mcp__", "AskUserQuestion", "SendMessage", "create_pr", "(recommended)", "needs_input"):
                self.assertNotIn(word, text, f"{path.name}: {word}")
        cfg = json.loads((REPO / "adapters/claude-code/stops/watchdog.json").read_text())
        self.assertEqual(sorted(cfg["resumable_states"]), ["failed", "idle", "unread"])
        shapes = json.loads((REPO / "adapters/claude-code/stops/shapes.json").read_text())
        self.assertEqual(shapes["action_gates"], {"create_pr": "outbound", "merge": "shared_branch"})
        self.assertEqual(stat.S_IMODE((self.sr / "config").stat().st_mode) if (self.sr / "config").exists() else 0, 0)


class AutoBindCase(Case):
    """Fixtures for automatic binding: checkouts written as files (no git process) and an issue index."""

    def checkout(self, name, branch, linked=True):
        """A working directory on `branch`: a linked worktree (`.git` file) or a main checkout (`.git/`)."""
        d = self.tmp / name
        d.mkdir(parents=True)
        if linked:
            gitdir = self.tmp / "gitdirs" / name.replace("/", "_")
            gitdir.mkdir(parents=True)
            (d / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
            (gitdir / "commondir").write_text("../..\n", encoding="utf-8")
        else:
            gitdir = d / ".git"
            gitdir.mkdir()
        (gitdir / "HEAD").write_text(f"ref: refs/heads/{branch}\n", encoding="utf-8")
        return d

    def switch(self, d, branch):
        gitdir = Path((d / ".git").read_text().split(":", 1)[1].strip()) if (d / ".git").is_file() else d / ".git"
        (gitdir / "HEAD").write_text(f"ref: refs/heads/{branch}\n", encoding="utf-8")

    def index(self, *entries):
        stops.save_index(self.sr, [{"keys": [e["ref"]], "workdir": None, "acceptance": [], "status": "in_progress", **e}
                                   for e in entries])

    def start(self, session, cwd):
        """The session-start hook, as the real script."""
        proc = self.hook("bind", {"session_id": session, "cwd": str(cwd), "hook_event_name": "SessionStart"})
        self.assertEqual((proc.returncode, proc.stderr), (0, ""))
        self.assertEqual(proc.stdout == "", self.bound(session) is not None)  # only an unplaced session gets the hint

    def bound(self, session):
        found = stops.lookup(self.sr, session, None, learn=False)
        return (found["issue"]["ref"], found["binding"].get("auto")) if found else None


class AutoBindTests(AutoBindCase):
    def test_ac13_session_start_binds_by_branch_worktree_name_and_work_folder(self):
        """[stop-control-phase1.AC13] [IT-59bb0e3a.AC13] at session start a session is bound to its issue from
        the issue's key in the branch or worktree name, or from the issue's work folder, with nobody
        running `stops bind`; the record says which record placed it."""
        folder = self.sr / "requirements" / "billing-export"
        folder.mkdir(parents=True)
        self.index({"ref": "payments-retry", "keys": ["payments-retry", "IT-0a1b2c3d"], "acceptance": CRITERIA},
                   {"ref": "search-filters"}, {"ref": "billing-export", "workdir": "state/requirements/billing-export"})
        self.start("s-branch", self.checkout("wt-a", "feat/payments-retry"))
        self.start("s-alias", self.checkout("main-co", "fix/IT-0a1b2c3d-flaky", linked=False))
        self.start("s-name", self.checkout("search-filters-2", "scratch"))
        self.start("s-folder", folder)
        self.assertEqual(self.bound("s-branch"), ("payments-retry", "branch"))
        self.assertEqual(self.bound("s-alias"), ("payments-retry", "branch"))
        self.assertEqual(self.bound("s-name"), ("search-filters", "worktree_name"))
        self.assertEqual(self.bound("s-folder"), ("billing-export", "workdir"))
        recs = [r for r in self.records() if r["channel"] == "bind"]
        self.assertEqual([(r["session"], r["class"], r["rule"]) for r in recs],
                         [("s-branch", "bind:auto", "branch"), ("s-alias", "bind:auto", "branch"),
                          ("s-name", "bind:auto", "worktree_name"), ("s-folder", "bind:auto", "workdir")])
        # A linked worktree is bound as a directory too, so a second session there needs no search;
        # a main checkout is shared, so only the session id is bound.
        self.assertEqual(stops.lookup(self.sr, "s-other", str(self.tmp / "wt-a"))["issue"]["ref"], "payments-retry")
        self.assertIsNone(stops.lookup(self.sr, "s-other2", str(self.tmp / "main-co")))
        # The bound session is judged like a hand-bound one: criteria came from the issue's record.
        self.enforce()
        out = self.judge("stop", self.stop(session="s-branch"))
        self.assertEqual(out["decision"], "block")
        self.assertEqual(self.records()[-1]["class"], "avoidable:idle")

    def test_ac13_run_start_binds_through_the_run_store(self):
        """[stop-control-phase1.AC13] [IT-59bb0e3a.AC13] a started run's worktree and branch place the
        sessions that work there, without a session id on the run."""
        from core.workflow.run_store import RunStore, default_db_path
        wt = self.checkout("auto-wt", "auto/IN-77-fix")
        store = RunStore(default_db_path(self.sr))
        store.create_run("run-1", kind="background", status="running", work_item_ref="WI-77")
        store.set_fields("run-1", worktree=str(wt), branch="auto/IN-77-fix")
        (wt / "src").mkdir()
        self.assertIsNone(self.judge("stop", self.stop(session="s-in-wt", cwd=str(wt / "src"))))
        self.assertEqual(self.bound("s-in-wt"), ("WI-77", "run_worktree"))
        elsewhere = self.checkout("copy", "auto/IN-77-fix")
        self.start("s-same-branch", elsewhere)
        self.assertEqual(self.bound("s-same-branch"), ("WI-77", "run_branch"))
        # Such a session is the tick's: recorded with its issue, never bounced.
        self.enforce()
        self.assertIsNone(self.judge("ask", self.wrap_up("Continue?", session="s-in-wt")))
        self.assertEqual((self.records()[-1]["issue"], self.records()[-1]["guard"]), ("WI-77", "unbound"))
        # A run started in a shared checkout places nothing below it, and a finished run places nothing.
        shared = self.checkout("shared", "main", linked=False)
        nested = self.checkout("shared/wts/other-work", "feat/other-work")
        store.create_run("run-2", kind="background", status="running", work_item_ref="WI-88")
        store.set_fields("run-2", worktree=str(shared))
        self.start("s-nested", nested)
        self.assertIsNone(self.bound("s-nested"))
        store.finish_run("run-2", "done")
        self.start("s-shared", shared)
        self.assertIsNone(self.bound("s-shared"))

    def test_ac13_intake_start_makes_the_issue_known_at_once(self):
        """[stop-control-phase1.AC13] [IT-59bb0e3a.AC13] `intake start` refreshes the issue index, so a session
        on the new iteration's branch binds at its next stop with no other command."""
        cfgp, db = self.tmp / "project.json", self.tmp / "loome.db"
        reqs = self.tmp / "requirements"
        reqs.mkdir()
        cfgp.write_text(json.dumps({"paths": {"requirements": str(reqs)}, "delivery": {"project": "demo"}}), encoding="utf-8")

        def delivery(*args):
            proc = subprocess.run([sys.executable, "-B", str(DELIVERY), "--config", str(cfgp), "--db", str(db), *args],
                                  capture_output=True, text=True, cwd=self.work,
                                  env={**self.env, "LOOME_PROJECT_CONFIG": str(cfgp)})
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            return json.loads(proc.stdout)["data"]

        wt = self.checkout("wt-new", "feat/coupon-stacking")
        self.assertIsNone(self.judge("stop", self.stop(session="s-early", cwd=str(wt))))
        self.assertEqual(self.records()[-1]["class"], "uncertain:unbound")
        item = delivery("work-item", "add", "--source", "chat", "--ref", "msg:1", "--title", "Stack coupons", "--requester", "li")
        delivery("work-item", "decide", item["id"], "--decision", "accept", "--by", "alice", "--priority", "P1")
        delivery("work-item", "start", item["id"], "--key", "coupon-stacking", "--by", "alice")
        self.assertIn("coupon-stacking", [k for e in stops.load_index(self.sr)["issues"] for k in e["keys"]])
        self.start("s-new", wt)
        self.assertEqual(self.bound("s-new")[1], "branch")
        # The earlier session's miss is not retried before the retry window, then it binds too.
        self.assertTrue(stops.auto_tried(self.sr, "s-early"))
        later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=stops.AUTO_RETRY_S + 1)
        self.assertFalse(stops.auto_tried(self.sr, "s-early", later))

    def test_ac13_no_match_or_an_ambiguous_match_stays_unbound_and_is_never_bounced(self):
        """[stop-control-phase1.AC13] [IT-59bb0e3a.AC13] risk:false-stop two issues that fit equally, a key
        inside a longer word, a short key, a closed issue or no match at all leave the session unbound:
        recorded with the reason, and never bounced in enforce mode."""
        self.index({"ref": "alpha-export"}, {"ref": "gamma-export"}, {"ref": "retry"}, {"ref": "search"},
                   {"ref": "old-cleanup", "status": "done"}, {"ref": "release"})
        self.enforce()
        cases = (("s-two", "feat/alpha-export-and-gamma-export", "ambiguous"),
                 ("s-word", "feat/research-notes", "no_match"),          # `search` inside `research`
                 ("s-short", "fix/retry", "no_match"),                   # shorter than a trusted key
                 ("s-closed", "chore/old-cleanup", "no_match"),
                 ("s-plain", "release/2026-12", "no_match"),              # one plain word is not an identifier
                 ("s-none", "feat/something-else", "no_match"))
        for session, branch, reason in cases:
            with self.subTest(session=session):
                wt = self.checkout(f"wt-{session}", branch)
                self.start(session, wt)
                self.assertIsNone(self.bound(session))
                rec = self.records()[-1]
                self.assertEqual((rec["channel"], rec["class"], rec["rule"]), ("bind", "bind:unbound", reason))
                self.assertIsNone(self.judge("stop", self.stop(session=session, cwd=str(wt))))
                self.assertIsNone(self.judge("ask", self.wrap_up("Continue with the tests?", session=session)))
                self.assertTrue(all(r["decision"] == "pass" for r in self.records() if r.get("session") == session
                                    and r["channel"] != "bind"))
        # The longer key wins when one issue's key contains another's.
        self.index({"ref": "export"}, {"ref": "export-retries"}, {"ref": "exports-v2"})
        self.start("s-long", self.checkout("wt-long", "feat/export-retries"))
        self.assertEqual(self.bound("s-long"), ("export-retries", "branch"))
        # A hand-made binding is never replaced by an automatic one.
        self.issue("IT-hand", session="s-hand")
        self.start("s-hand", self.checkout("wt-hand", "feat/export-retries-2"))
        self.assertEqual(self.bound("s-hand"), ("IT-hand", None))

    def test_ac13_a_binding_does_not_outlive_its_branch_or_its_issue(self):
        """[stop-control-phase1.AC13] [IT-59bb0e3a.AC13] risk:false-stop a worktree switched to another branch
        is placed again (never judged on the old issue); an issue the record store closed loses its
        automatic bindings; a hand-made directory binding survives both."""
        self.index({"ref": "alpha-export", "acceptance": CRITERIA}, {"ref": "gamma-export", "acceptance": CRITERIA})
        self.enforce()
        wt = self.checkout("wt-switch", "feat/alpha-export")
        self.start("s-1", wt)
        self.assertEqual(self.bound("s-1"), ("alpha-export", "branch"))
        # A nested checkout on another branch (a submodule) does not unbind the worktree around it.
        (wt / "vendor" / ".git").mkdir(parents=True)
        (wt / "vendor" / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        self.judge("stop", self.stop(session="s-sub", cwd=str(wt / "vendor")))
        self.assertEqual(self.bound("s-1"), ("alpha-export", "branch"))
        self.switch(wt, "feat/gamma-export")
        out = self.judge("stop", self.stop(session="s-2", cwd=str(wt)))
        self.assertIn("gamma-export", out["reason"])
        self.assertNotIn("alpha-export", out["reason"])
        self.assertEqual(self.bound("s-2"), ("gamma-export", "branch"))
        self.switch(wt, "feat/not-an-issue")
        self.assertIsNone(self.judge("stop", self.stop(session="s-3", cwd=str(wt))))
        self.assertEqual(self.records()[-1]["class"], "uncertain:unbound")
        # Closed in the record store: the next index refresh unbinds it.
        wt2 = self.checkout("wt-closed", "feat/alpha-export")
        self.start("s-4", wt2)
        hand = self.checkout("wt-hand-dir", "feat/alpha-export")
        stops.bind(self.sr, "alpha-export", cwd=str(hand))
        self.index({"ref": "alpha-export", "acceptance": CRITERIA, "status": "done"})
        self.assertEqual(stops.sync_from_index(self.sr)["unbound_closed"], ["alpha-export"])
        self.assertIsNone(stops.lookup(self.sr, "s-4", None, learn=False))
        self.switch(hand, "feat/other-branch")
        self.assertEqual(stops.lookup(self.sr, "s-5", str(hand))["issue"]["ref"], "alpha-export")
        self.judge("stop", self.stop(session="s-5", cwd=str(hand)))
        self.assertEqual(self.records()[-1]["issue"], "alpha-export")

    def test_ac13_listed_id_goes_to_the_session_own_binding_and_a_failed_search_still_judges(self):
        """[stop-control-phase1.AC13] [IT-59bb0e3a.AC13] risk:fail-open the id the host's session list uses is
        stored on the binding that holds the session; an error while binding leaves the session
        unbound, and its stop is still judged and recorded."""
        stops.mark_ready(self.sr, "IT-9", stops.normalize_criteria(CRITERIA))
        stops.bind(self.sr, "IT-9", cwd=str(self.checkout("wt-dir", "feat/x-1")))
        stops.bind(self.sr, "IT-9", session="s-own")
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_HOST_SESSION_ID": "local_own"}):
            self.judge("stop", self.stop(session="s-own"))
        by_ids = {tuple(b["ids"]): b.get("desktop_session") for b in stops.load_issues(self.sr)["IT-9"]["sessions"]}
        self.assertEqual(by_ids, {(): None, ("s-own",): "local_own"})
        with mock.patch.object(stops, "auto_bind", side_effect=RuntimeError("boom")):
            self.assertIsNone(self.judge("stop", self.stop(session="s-err", cwd=str(self.checkout("wt-err", "feat/y-2")))))
        self.assertEqual((self.records()[-1]["session"], self.records()[-1]["class"]), ("s-err", "uncertain:unbound"))

    def test_ac13_the_stop_path_searches_an_unbound_session_once_per_window(self):
        """[stop-control-phase1.AC13] [IT-59bb0e3a.AC13] a session unbound at start is searched again at a
        stop, but not at every stop: one bind record per retry window."""
        wt = self.checkout("wt-x", "feat/nothing-known")
        for _ in range(3):
            self.assertIsNone(self.judge("stop", self.stop(session="s-x", cwd=str(wt))))
        self.assertEqual(len([r for r in self.records() if r["channel"] == "bind"]), 1)
        self.assertEqual(len([r for r in self.records() if r["channel"] == "stop"]), 3)

    def test_ac14_backfill_binds_existing_sessions_and_counts_the_rest_by_reason(self):
        """[stop-control-phase1.AC14] [IT-59bb0e3a.AC14] one command binds the sessions that already exist
        (the host's transcripts) the way a new session is bound, and reports how many were bound and
        how many stayed unbound, by reason."""
        cfgp, db = self.tmp / "project.json", self.tmp / "loome.db"
        cfgp.write_text(json.dumps({"paths": {"requirements": str(self.tmp / "reqs")}, "delivery": {"project": "demo"}}),
                        encoding="utf-8")
        env = {**self.env, "LOOME_PROJECT_CONFIG": str(cfgp), "CLAUDE_CONFIG_DIR": str(self.home / ".claude")}

        def delivery(*args):
            proc = subprocess.run([sys.executable, "-B", str(DELIVERY), "--config", str(cfgp), "--db", str(db), *args],
                                  capture_output=True, text=True, cwd=self.work, env=env)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            return json.loads(proc.stdout)["data"]

        delivery("data", "init")
        delivery("data", "add", "work_item", "--title", "Retry payments", "--project", "demo", "--status", "in_progress",
                 "--data", json.dumps({"legacy": ["payments-retry"], "acceptance": CRITERIA}))
        delivery("data", "add", "work_item", "--title", "Filters", "--project", "demo", "--status", "in_progress",
                 "--data", json.dumps({"legacy": ["search-filters"]}))
        # t-3's checkout has moved on to another branch since: the transcript's own branch places it.
        places = {"t-1": (self.checkout("wt-pay", "feat/payments-retry"), "feat/payments-retry"),
                  "t-2": (self.checkout("wt-pay2", "feat/payments-retry-b"), "feat/payments-retry-b"),
                  "t-3": (self.checkout("wt-shared", "feat/payments-retry-c"), "feat/search-filters"),
                  "t-4": (self.checkout("wt-none", "feat/unrelated-work"), "feat/unrelated-work")}
        proj = self.home / ".claude" / "projects" / "p1"
        proj.mkdir(parents=True)
        for sid, (cwd, branch) in places.items():
            (proj / f"{sid}.jsonl").write_text(json.dumps({"type": "user", "cwd": str(cwd), "gitBranch": branch,
                                                           "timestamp": stops.now_iso(), "message": {"content": MARK}}) + "\n")
        stops.bind(self.sr, "IT-hand", session="t-2")  # already bound by hand: left alone
        out = delivery("stops", "backfill")
        self.assertEqual((out["sessions"], out["already_bound"], out["bound"], out["unbound"]), (4, 1, 2, 1))
        self.assertEqual(out["unbound_by_reason"], {"no_match": 1})
        self.assertEqual(out["bound_by_via"], {"branch": 2})
        self.assertEqual(out["no_criteria"], [next(r for r in out["issues"] if self.bound("t-3")[0] == r)])
        self.assertEqual(self.bound("t-2"), ("IT-hand", None))
        self.assertEqual(self.bound("t-1")[1], "branch")
        self.assertNotIn(MARK, json.dumps(out) + (self.sr / "stops" / "records.jsonl").read_text())
        self.assertEqual(self.bound("t-3")[0], out["no_criteria"][0])
        # The directory of a checkout now on another branch is not bound with the old session.
        self.assertIsNone(stops.lookup(self.sr, "t-9", str(places["t-3"][0]), learn=False))
        again = delivery("stops", "backfill")  # running it again binds nothing twice
        self.assertEqual((again["already_bound"], again["bound"]), (3, 0))
        # A backfilled session that was never seen stopping is not woken by the watchdog.
        dog = delivery("stops", "watchdog", "--session", "t-1=idle")
        self.assertEqual(dog["resume"], [])
        self.assertIn("no_stop_recorded", [s["reason"] for s in dog["skipped"]])

    def test_ac15_an_issue_without_criteria_is_bound_flagged_and_not_judged(self):
        """[stop-control-phase1.AC15] [IT-59bb0e3a.AC15] risk:false-stop criteria come from the issue's own
        record; an issue without them is still bound and recorded, is listed by the report as
        "no criteria" (even before its first stop), and its idle stop is neither done nor bounced
        until criteria exist. None are invented."""
        self.index({"ref": "payments-retry", "acceptance": [{"id": "AC1", "title": "retries are capped"}]},
                   {"ref": "search-filters"})
        self.enforce()
        with_wt, without_wt = self.checkout("wt-with", "feat/payments-retry"), self.checkout("wt-without", "feat/search-filters")
        self.start("s-with", with_wt)
        self.start("s-without", without_wt)
        issues = stops.load_issues(self.sr)
        self.assertEqual([c["text"] for c in issues["payments-retry"]["criteria"]], ["retries are capped"])
        self.assertEqual((issues["payments-retry"]["status"], issues["search-filters"]["status"]), ("ready", "draft"))
        self.assertEqual(issues["search-filters"]["criteria"], [])
        self.assertEqual([r["no_criteria"] for r in self.records() if r["channel"] == "bind"], [False, True])
        report = self.cli("report")
        self.assertTrue(report["issues"]["search-filters"]["no_criteria"])
        self.assertNotIn("payments-retry", report["issues"])  # nothing to flag, no stop yet
        self.assertRegex(report["text"], r"search-filters\t.*\tno criteria")
        self.assertIsNone(self.judge("stop", self.stop(session="s-without", cwd=str(without_wt))))
        rec = self.records()[-1]
        self.assertEqual((rec["issue"], rec["class"], rec["would"], rec["decision"]),
                         ("search-filters", "uncertain:not_ready", "pass", "pass"))
        self.assertEqual(self.cli("watchdog", "--session", "s-without=idle")["resume"], [])
        # Once the issue's record gains criteria, the next index refresh makes the same stop judged.
        self.index({"ref": "payments-retry", "acceptance": [{"id": "AC1", "title": "retries are capped"}]},
                   {"ref": "search-filters", "acceptance": ["filters persist"]})
        self.assertEqual(stops.sync_from_index(self.sr)["criteria_set"], ["search-filters"])
        self.assertEqual(self.judge("stop", self.stop(session="s-without", cwd=str(without_wt)))["decision"], "block")
        self.assertFalse(self.cli("report")["issues"]["search-filters"]["no_criteria"])


class CoverageTests(AutoBindCase):
    """Binding sources beyond the session's own directory: inherited, declared, prompt key."""

    def desktop(self, listed, session, parent=None, cwd=None):
        """One Desktop session metadata file, as the session-family port reads it."""
        root = self.tmp / "desktop-sessions" / "acct" / "org"
        root.mkdir(parents=True, exist_ok=True)
        data = {"sessionId": listed, "cliSessionId": session, "cwd": str(cwd or self.work), "title": MARK}
        if parent:
            data["spawnedFrom"] = {"sessionId": parent, "title": MARK}
        (root / f"{listed}.json").write_text(json.dumps(data), encoding="utf-8")
        self.env["CLAUDE_DESKTOP_SESSIONS_DIR"] = str(self.tmp / "desktop-sessions")

    def as_session(self, listed, session=None):
        env = {"CLAUDE_CODE_HOST_SESSION_ID": listed, "CLAUDE_DESKTOP_SESSIONS_DIR": str(self.tmp / "desktop-sessions")}
        if session:
            env["CLAUDE_CODE_SESSION_ID"] = session
        return mock.patch.dict(os.environ, env)

    def test_ac16_a_session_inherits_the_issue_of_the_session_it_was_started_from(self):
        """[stop-control-phase1.AC16] [IT-59bb0e3a.AC16] a session started from a bound session takes that
        session's issue (also through an unbound session in between), unless its own directory or
        branch places it on another issue; with no bound ancestor it stays unbound."""
        self.index({"ref": "payments-retry", "acceptance": CRITERIA}, {"ref": "search-filters"})
        stops.bind(self.sr, "payments-retry", session="s-parent")
        self.desktop("local_parent", "s-parent")
        self.desktop("local_mid", "s-mid", parent="local_other")      # its own parent is unknown
        self.desktop("local_child", "s-child", parent="local_parent")
        self.desktop("local_grand", "s-grand", parent="local_mid2")
        self.desktop("local_mid2", "s-mid2", parent="local_parent")
        own = self.checkout("wt-own", "feat/search-filters")
        self.desktop("local_own", "s-own", parent="local_parent", cwd=own)
        for listed, session, cwd in (("local_child", "s-child", self.work), ("local_grand", "s-grand", self.work),
                                     ("local_own", "s-own", own), ("local_mid", "s-mid", self.work)):
            with self.as_session(listed):
                self.judge("bind", {"session_id": session, "cwd": str(cwd)})
        self.assertEqual(self.bound("s-child"), ("payments-retry", "inherited"))
        self.assertEqual(self.bound("s-grand"), ("payments-retry", "inherited"))
        # Nothing is inherited from a session a run placed (its stops belong to the tick).
        stops.bind(self.sr, "IN-77", session="s-runner", auto="run_worktree")
        self.desktop("local_runner", "s-runner")
        self.desktop("local_runkid", "s-runkid", parent="local_runner")
        with self.as_session("local_runkid"):
            self.judge("bind", {"session_id": "s-runkid", "cwd": str(self.work)})
        self.assertIsNone(self.bound("s-runkid"))
        self.assertEqual(self.bound("s-own"), ("search-filters", "branch"))
        self.assertIsNone(self.bound("s-mid"))
        recs = {r["session"]: (r["class"], r["rule"]) for r in self.records() if r["channel"] == "bind"}
        self.assertEqual(recs["s-child"], ("bind:inherited", "inherited"))
        self.assertEqual(recs["s-mid"], ("bind:unbound", "no_match"))
        # The inherited binding carries the list id (for the watchdog) and is judged like any other.
        child = next(b for b in stops.load_issues(self.sr)["payments-retry"]["sessions"] if b["ids"] == ["s-child"])
        self.assertEqual(child["desktop_session"], "local_child")
        self.enforce()
        self.assertEqual(self.judge("stop", self.stop(session="s-child"))["decision"], "block")
        self.assertNotIn(MARK, (self.sr / "stops" / "records.jsonl").read_text()
                         + (self.sr / "data" / "stops" / "issues.json").read_text())

    def test_ac17_an_unplaced_session_is_told_once_how_to_declare_and_a_declaration_is_checked(self):
        """[stop-control-phase1.AC17] [IT-59bb0e3a.AC17] session start gives an unplaced session one line of
        context naming the declare command (and none to a bound session); `stops bind <issue>` with no
        option binds the calling session as `declared`, refuses an unknown or closed issue, and
        declaring again moves the session."""
        self.index({"ref": "payments-retry", "keys": ["payments-retry", "IT-0a1b2c3d"], "acceptance": CRITERIA},
                   {"ref": "search-filters"}, {"ref": "old-cleanup", "status": "done"})
        proc = self.hook("bind", {"session_id": "s-free", "cwd": str(self.work), "hook_event_name": "SessionStart"})
        self.assertEqual((proc.returncode, proc.stderr), (0, ""))
        hint = json.loads(proc.stdout)["hookSpecificOutput"]
        self.assertEqual(hint["hookEventName"], "SessionStart")
        self.assertEqual(len(hint["additionalContext"].splitlines()), 1)
        self.assertIn("stops bind <issue>", hint["additionalContext"])
        self.assertIn("belongs to no issue", hint["additionalContext"])
        env = {"CLAUDE_CODE_SESSION_ID": "s-free", "CLAUDE_CODE_HOST_SESSION_ID": "local_free"}
        self.env.update(env)
        self.assertEqual(self.cli("bind", "ghost-issue", ok=False)["code"], "invalid")
        self.assertIn("closed", self.cli("bind", "old-cleanup", ok=False)["message"])
        self.assertIsNone(self.bound("s-free"))
        out = self.cli("bind", "IT-0a1b2c3d")  # any key of the issue names it
        self.assertEqual((out["ref"], out["via"], out["no_criteria"]), ("payments-retry", "declared", False))
        binding = stops.lookup(self.sr, "s-free", None, learn=False)["binding"]
        self.assertEqual((stops.binding_source(binding), binding["desktop_session"]), ("declared", "local_free"))
        self.assertEqual(self.records()[-1]["class"], "bind:declared")
        proc = self.hook("bind", {"session_id": "s-free", "cwd": str(self.work), "hook_event_name": "SessionStart"})
        self.assertEqual(proc.stdout, "")  # bound: no hint
        self.cli("bind", "search-filters")
        self.assertEqual(stops.lookup(self.sr, "s-free", None, learn=False)["issue"]["ref"], "search-filters")
        self.assertEqual(stops.load_issues(self.sr)["payments-retry"]["sessions"], [])
        # The line is said at the start only, not again after a resume or a compaction.
        for name in env:
            self.env.pop(name)
        for source, said in (("startup", True), ("resume", False), ("compact", False)):
            proc = self.hook("bind", {"session_id": "s-again", "cwd": str(self.work), "source": source})
            self.assertEqual(bool(proc.stdout), said, source)
        # A declaration does not replace a binding made by hand.
        stops.bind(self.sr, "IT-hand", session="s-held")
        self.env.update({"CLAUDE_CODE_SESSION_ID": "s-held", "CLAUDE_CODE_HOST_SESSION_ID": "local_held"})
        self.assertIn("bound by hand", self.cli("bind", "payments-retry", ok=False)["message"])
        self.assertEqual(self.bound("s-held"), ("IT-hand", None))
        self.env.update(env)
        # Without a session to name, the command says so instead of binding a directory.
        for name in env:
            self.env.pop(name)
        self.assertEqual(self.cli("bind", "payments-retry", ok=False)["code"], "usage")
        # A host that gives only the list id: the hook finds the declaration through it.
        self.env["CLAUDE_CODE_HOST_SESSION_ID"] = "local_listed"
        self.cli("bind", "payments-retry")
        with self.as_session("local_listed"):
            self.judge("stop", self.stop(session="s-listed"))
        self.assertEqual((self.records()[-1]["issue"], self.bound("s-listed")[0]), ("payments-retry", "payments-retry"))

    def test_ac18_the_first_prompt_binds_on_exactly_one_issue_key(self):
        """[stop-control-phase1.AC18] [IT-59bb0e3a.AC18] risk:false-stop a still-unbound session's first prompt
        binds it when it contains exactly one open issue's key as a whole token (alias, intake ref,
        requirement id); none, several, a closed issue's key, a key inside a longer token, a path or
        a URL, a bare number or version, or a later prompt bind nothing; no prompt text is stored."""
        self.index({"ref": "1.1.2", "keys": ["1.1.2", "IT-0a1b2c3d", "release-1.1.2"], "acceptance": CRITERIA},
                   {"ref": "IN-5ad5e989"}, {"ref": "search-filters"}, {"ref": "IT-9f9f9f9f", "status": "done"},
                   {"ref": "20261208"})

        def prompt(session, text):
            proc = self.hook("prompt", {"session_id": session, "cwd": str(self.work), "prompt": f"{MARK} {text}"})
            self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "", ""))
            return self.bound(session)

        self.assertEqual(prompt("p-number", "继续做 release-1.1.2 的开发"), ("1.1.2", "prompt_key"))
        # A bare number, a version or a date is never an issue key, whatever the index holds.
        self.assertIsNone(prompt("p-version", "upgrade the package to 1.1.2 and see section 1.1.2."))
        self.assertIsNone(prompt("p-date", "the report of 20261208"))
        # A key inside a path, a URL or a file name is not a mention of the issue.
        self.assertIsNone(prompt("p-path", "read docs/search-filters/notes.md, https://x.test/search-filters?a=1, "
                                           "search-filters.md and search-filters_v2"))
        self.assertEqual(prompt("p-far", "x" * stops.PROMPT_SCAN_CHARS + " IT-0a1b2c3d"), None)
        self.assertEqual(prompt("p-alias", "Implement IT-0a1b2c3d, see the requirement."), ("1.1.2", "prompt_key"))
        self.assertEqual(prompt("p-intake", "pick up (IN-5ad5e989)."), ("IN-5ad5e989", "prompt_key"))
        self.assertIsNone(prompt("p-two", "compare IT-0a1b2c3d with search-filters"))
        self.assertIsNone(prompt("p-none", "fix the flaky login test"))
        self.assertIsNone(prompt("p-closed", "reopen IT-9f9f9f9f"))
        self.assertIsNone(prompt("p-longer", "upgrade to 1.1.20 and 11.1.2, read v1.1.2.3"))
        self.assertIsNone(prompt("p-none", "now do 1.1.2"))  # only the first prompt is looked at
        stops.bind(self.sr, "search-filters", session="p-hand")
        self.assertEqual(prompt("p-hand", "work on 1.1.2"), ("search-filters", None))
        recs = [r for r in self.records() if r["channel"] == "bind"]
        self.assertEqual({(r["class"], r["rule"]) for r in recs}, {("bind:prompt_key", "prompt_key")})
        self.assertEqual(len(recs), 3)
        started = time.monotonic()  # a huge pasted prompt does not slow the hook down
        stops.prompt_key(self.sr, "log line 1.1.2 search-filters/ \n" * 50000)
        self.assertLess(time.monotonic() - started, 0.5)
        for f in [*(self.sr / "stops").iterdir(), *(self.sr / "data" / "stops").iterdir()]:
            if f.is_file():
                self.assertNotIn(MARK, f.read_text(), f.name)
        self.assertEqual(self.hook("prompt", {"session_id": "p-bad"}, raw="{not json").returncode, 0)

    def test_ac18_an_intake_item_and_its_iteration_are_one_issue_in_the_index(self):
        """[stop-control-phase1.AC18] [IT-59bb0e3a.AC18] an intake item and the iteration it led to share a
        ref: the index holds one entry with both records' keys, the iteration's criteria, and closed
        when the iteration is closed."""
        recs = [{"kind": "work_item", "id": "wi-1", "number": "IN-5ad5e989", "alias": "IT-0a1b2c3d",
                 "data": {"status": "ready", "acceptance": CRITERIA, "legacy": ["IN-5ad5e989"]}}]
        for order in (recs, recs[::-1]):
            entries = stops_cli.index_entries(order)
            self.assertEqual(len(entries), 1)
            self.assertEqual((entries[0]["keys"], entries[0]["acceptance"], entries[0]["status"]),
                             (["IN-5ad5e989", "IT-0a1b2c3d"], CRITERIA, "ready"))
        recs[0]["data"]["status"] = "done"
        stops.save_index(self.sr, stops_cli.index_entries(recs[::-1]))
        self.assertIsNone(stops.prompt_key(self.sr, "continue IN-5ad5e989")["ref"])

    def test_ac19_report_shows_bindings_by_source_and_the_unbound_share(self):
        """[stop-control-phase1.AC19] [IT-59bb0e3a.AC19] the report counts the sessions seen stopping by how
        they were bound (hand, auto, inherited, declared, prompt key) and gives the unbound share."""
        self.index({"ref": "payments-retry", "acceptance": CRITERIA})
        stops.bind(self.sr, "IT-hand", session="c-hand")
        self.start("c-auto", self.checkout("wt-cov", "feat/payments-retry"))
        stops.bind_as(self.sr, "c-inh", "payments-retry", "inherited")
        stops.bind_as(self.sr, "c-key", "payments-retry", "prompt_key")
        stops.declare(self.sr, "payments-retry", session="c-decl", listed=None)
        for session in ("c-hand", "c-auto", "c-inh", "c-key", "c-decl", "c-free-1", "c-free-2", "c-free-3"):
            self.judge("stop", self.stop(session=session))
        self.judge("stop", self.stop(session="c-free-1"))  # a session counts once
        cov = self.cli("report")["coverage"]
        self.assertEqual(cov, {"sessions": 8, "bound": 5, "unbound": 3, "unbound_share": 0.375,
                               "by_source": {"auto": 1, "declared": 1, "hand": 1, "inherited": 1, "prompt_key": 1}})
        text = self.cli("report")["text"]
        self.assertIn("binding coverage: 5 of 8 sessions bound, 3 unbound (38%)", text)
        self.assertRegex(text, r"inherited\t1")

    def test_ac14_backfill_also_binds_by_prompt_key_and_by_inheritance(self):
        """[stop-control-phase1.AC14] [IT-59bb0e3a.AC14] the backfill places an existing session by the issue
        key in its first prompt and by the session it was started from, children of children included,
        and reports the bound sessions by source."""
        cfgp, db = self.tmp / "project.json", self.tmp / "loome.db"
        cfgp.write_text(json.dumps({"paths": {"requirements": str(self.tmp / "reqs")}, "delivery": {"project": "demo"}}),
                        encoding="utf-8")
        self.desktop("local_a", "b-a")
        self.desktop("local_b", "b-b", parent="local_a")
        self.desktop("local_c", "b-c", parent="local_b")
        self.desktop("local_d", "b-d")
        env = {**self.env, "LOOME_PROJECT_CONFIG": str(cfgp), "CLAUDE_CONFIG_DIR": str(self.home / ".claude")}

        def delivery(*args):
            proc = subprocess.run([sys.executable, "-B", str(DELIVERY), "--config", str(cfgp), "--db", str(db), *args],
                                  capture_output=True, text=True, cwd=self.work, env=env)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            return json.loads(proc.stdout)["data"]

        delivery("data", "init")
        made = delivery("data", "add", "work_item", "--title", "Retry payments", "--project", "demo", "--status",
                        "in_progress", "--data", json.dumps({"legacy": ["payments-retry"]}))
        alias = (made.get("record") or made)["alias"]
        proj = self.home / ".claude" / "projects" / "p1"
        proj.mkdir(parents=True)
        prompts = {"b-a": f"Please implement {alias} {MARK}", "b-b": "run the tests", "b-c": "review the diff",
                   "b-d": "unrelated question"}
        for sid, text in prompts.items():
            (proj / f"{sid}.jsonl").write_text(json.dumps({"type": "user", "cwd": str(self.work), "timestamp": stops.now_iso(),
                                                           "message": {"content": text}}) + "\n")
        out = delivery("stops", "backfill")
        self.assertEqual((out["sessions"], out["bound"], out["unbound"]), (4, 3, 1))
        self.assertEqual(out["bound_by_source"], {"inherited": 2, "prompt_key": 1})
        self.assertEqual(out["unbound_by_reason"], {"no_match": 1})
        self.assertEqual({s: self.bound(s)[1] for s in ("b-a", "b-b", "b-c")},
                         {"b-a": "prompt_key", "b-b": "inherited", "b-c": "inherited"})
        self.assertNotIn(MARK, json.dumps(out) + (self.sr / "stops" / "records.jsonl").read_text())


if __name__ == "__main__":
    unittest.main()
