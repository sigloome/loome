"""Tests for the run-store v2 migration, quota snapshot, quota runs and auto-continue.

Work item: IN-3fbe9580 (multi-subscription quota balancing), subtask S6.
Fake HOME, temporary state root and fake adapters; no real agent or quota source is touched.
"""

from __future__ import annotations

import copy
import datetime
import json
import os
import plistlib
import random
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO))

import quota_runs  # noqa: E402
import scheduling  # noqa: E402
from core.runner.port import RunnerRequest, RunnerResult  # noqa: E402
from core.workflow.run_store import SCHEMA_VERSION, RunStore  # noqa: E402

UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
DELIVERY = REPO / "core" / "delivery-workflow" / "delivery.py"

V1_DDL = """
CREATE TABLE runs (
    run_id TEXT PRIMARY KEY, channel TEXT NOT NULL, conversation_id TEXT NOT NULL,
    actor_id TEXT NOT NULL, mode TEXT, projects_json TEXT NOT NULL DEFAULT '[]', model TEXT,
    status TEXT NOT NULL, current_step TEXT, session_id TEXT, transcript_path TEXT, cost_usd REAL,
    retryable INTEGER NOT NULL DEFAULT 0, error_code TEXT, error_detail TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE run_steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL REFERENCES runs(run_id),
    step TEXT NOT NULL, status TEXT NOT NULL, detail TEXT, started_at TEXT NOT NULL, finished_at TEXT);
CREATE INDEX idx_runs_status ON runs(status, updated_at);
"""

FAKE_RUNNER_INIT = '''
import json, sys
from pathlib import Path
from core.runner.port import RunnerResult

CLI = str(Path(__file__).with_name("cli.py"))


class _Base:
    def build_argv(self, request, binary=None):
        import os
        return [sys.executable, CLI, os.environ["FAKE_PLAN"], os.environ["FAKE_LOG"], self.host,
                request.model or "-", request.resume_session_id or "-", request.prompt]

    def parse_output(self, stdout, exit_code=0):
        d = json.loads(stdout)
        return RunnerResult(text=d.get("text", ""), session_id=d.get("session_id"), exit_code=exit_code,
                            status=d.get("status", "done"), resume_after=d.get("resume_after"),
                            quota_window=d.get("window"), quota_windows=tuple(d.get("windows") or ()), is_error=d.get("status") == "failed")


class FakeA(_Base):
    host = "hosta"
    assigns_session_id = True


class FakeB(_Base):
    host = "hostb"


__all__ = ["FakeA", "FakeB"]
'''

FAKE_CLI = '''
import fcntl, json, sys, time
plan, log, host, model, resume, prompt = sys.argv[1:7]
with open(plan + ".lock", "a") as lk:
    fcntl.flock(lk, fcntl.LOCK_EX)
    entries = json.load(open(plan))
    entry = entries.pop(0) if entries else {"out": {"text": "ok"}}
    json.dump(entries, open(plan, "w"))
    with open(log, "a") as fh:
        fh.write(json.dumps({"host": host, "model": model, "resume": resume, "prompt": prompt}) + "\\n")
time.sleep(entry.get("sleep", 0))
print(json.dumps(entry["out"]))
'''

HOSTC_QUOTA_INIT = '''
from core.runner.quota import QuotaBucket


class HostC:
    host = "hostc"
    pools = ("hostc",)

    def read(self, env=None, pools=None):
        return [QuotaBucket(p, "weekly", 0.5, None, "fake", "2026-12-02T12:00:00Z") for p in (pools or self.pools)]


READER = HostC()
'''

BROKEN_QUOTA_INIT = "raise RuntimeError('adapter broke')\n"

FAKE_QUOTA_INIT = '''
import json
from core.runner.quota import QuotaBucket


class FakeReader:
    pools = ("pa", "pb")

    def read(self, env=None):
        with open(env["FAKE_QUOTA_FILE"]) as fh:
            data = json.load(fh)
        if isinstance(data, dict) and data.get("fail"):
            raise RuntimeError("boom")
        return [QuotaBucket(**b) for b in data]


READER = FakeReader()
'''


def iso(d):
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


def bucket(pool, window, rem, reset_in, read_at=NOW, base=NOW):
    return {"pool": pool, "window": window, "remaining_fraction": rem,
            "reset_at": iso(base + reset_in), "source": "fake", "read_at": iso(read_at)}


HEALTHY = [
    bucket("pa", "weekly", 0.9, datetime.timedelta(days=3)),
    bucket("pb", "weekly", 0.5, datetime.timedelta(days=3)),
]


def sched_config():
    return {
        "balancing": {"enabled": True},
        "pools": {"pa": {"host": "hosta", "primary": True, "reserve_weekly": 0.1, "model": "m-a"},
                  "pb": {"host": "hostb", "model": "m-b"}},
        "task_types": {"implement": ["pa", "pb"], "review": ["pa", "pb"], "chore": ["pb"]},
        "kind_task_type": {"feature": "implement"},
        "cross_host_review": True,
        "auto_continue": {"enabled": True, "jitter_min": [0, 0], "max_attempts": 3},
        "stale_after_min": 30,
        "preflight": {"enabled": False},  # test_preflight.py covers it; real adapters must not run CLIs here
    }


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.state = self.tmp / "state"
        self.state.mkdir()
        self.adapters = self.tmp / "adapters"
        for rel, text in {"fake/runner/__init__.py": FAKE_RUNNER_INIT, "fake/runner/cli.py": FAKE_CLI,
                          "fake/quota/__init__.py": FAKE_QUOTA_INIT}.items():
            p = self.adapters / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        self.plan, self.log, self.quota_file = self.tmp / "plan.json", self.tmp / "calls.jsonl", self.tmp / "quota.json"
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.prompt = self.tmp / "prompt.md"
        self.prompt.write_text("do the thing")
        self.cfg = sched_config()
        self.set_plan([])
        self.set_quota(HEALTHY)
        env = mock.patch.dict(os.environ, {"FAKE_PLAN": str(self.plan), "FAKE_LOG": str(self.log),
                                           "FAKE_QUOTA_FILE": str(self.quota_file), "HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)

    def set_plan(self, entries):
        self.plan.write_text(json.dumps(entries))

    def set_quota(self, buckets):
        self.quota_file.write_text(json.dumps(buckets))

    def calls(self):
        return [json.loads(x) for x in self.log.read_text().splitlines()] if self.log.exists() else []

    def init_timer_repo(self):
        subprocess.run(["git", "init", "-q", "-b", "timer", str(self.work)], check=True)

    def start(self, **kw):
        kw.setdefault("task_type", "implement")
        return quota_runs.start_run(self.state, self.cfg, cwd=str(self.work), prompt_file=str(self.prompt),
                                    now=NOW, rng=random.Random(1), root=self.adapters, **kw)

    def resume(self, at, **kw):
        return quota_runs.resume_due(self.state, self.cfg, now=at, rng=random.Random(1),
                                     root=self.adapters, **kw)

    def store(self):
        return RunStore(quota_runs.db_path(self.state))

    def stop_for_quota(self, hours=2, session="sess-1"):
        self.set_plan([{"out": {"status": "quota", "session_id": session, "text": "limit",
                                "resume_after": iso(NOW + datetime.timedelta(hours=hours)), "window": "5h"}}])
        return self.start()


class MidRunSwitch(Base):
    """IT-5c37d79f: continue a quota stop on a different eligible local pool."""

    def stopped(self, **kw):
        outcome = RunnerResult(status="quota", text="checked part one", session_id="old-id",
                               tool_calls=("read",), resume_after=iso(NOW + datetime.timedelta(hours=2)), **kw)
        with mock.patch.object(quota_runs, "_execute", return_value=outcome):
            return self.start()["run"]["run_id"]

    def test_multi_value_headers_stay_out_of_quota_storage_and_handoff(self):
        report = ('Cookie: theme=light\r\n ; session=PrivateFolded\n'
                  'Authorization:\r\n \r\n Digest username="PrivateUser", response="PrivateCode"\n'
                  'Cookie:\r\n theme=light; session=PrivateCookie\n'
                  'Authorization:\n Digest username="PrivateUser", response="PrivateCode"\n'
                  'progress done\nCookie: theme=light; session=PrivateValue\n'
                  'Authorization: Digest username="PrivateName", realm="demo", response="PrivateDigest"\n'
                  'next step')
        result = RunnerResult(status="quota", text=report, session_id="before",
                              resume_after=iso(NOW + datetime.timedelta(hours=2)))
        with mock.patch.object(quota_runs, "_execute", return_value=result):
            rid = self.start()["run"]["run_id"]
        stored = self.store().get_run(rid)["start_args"]["quota_progress"]
        self.resume(NOW)
        call, = self.calls()
        for output in (stored, call["prompt"]):
            with self.subTest(output=output):
                self.assertIn("next step", output)
                self.assertNotIn("Private", output)

    def test_stored_progress_is_redacted_again_before_handoff(self):
        rid = self.stopped()
        args = self.store().get_run(rid)["start_args"]
        args["quota_progress"] = "checked item, password=syntheticValue"
        self.store().set_fields(rid, start_args=args)
        self.resume(NOW)
        call, = self.calls()
        self.assertIn("checked item", call["prompt"])
        self.assertNotIn("syntheticValue", call["prompt"])

    def test_switch_uses_same_row_and_worktree_without_foreign_session(self):
        rid = self.stopped()
        self.assertEqual(self.resume(NOW, dry_run=True)["due"], [rid])
        self.assertEqual(self.store().get_run(rid)["attempts"], 0)
        self.set_plan([{"out": {"text": "done", "session_id": "new-id"}}])
        self.assertTrue(self.resume(NOW)["resumed"]["started"])
        call, = self.calls()
        self.assertEqual((call["host"], call["model"], call["resume"]), ("hostb", "m-b", "-"))
        for text in ("git status", "do the thing", "checked part one"):
            self.assertIn(text, call["prompt"])
        row = self.store().get_run(rid)
        self.assertEqual((row["session_id"], row["pool"], row["status"], row["attempts"]),
                         ("new-id", "pb", "ready", 1))
        self.assertEqual(row["worktree"], str(self.work.resolve()))
        self.assertNotIn("do the thing", json.dumps(row))
        self.assertIsNone(self.resume(NOW)["resumed"])

    def _check_rejected_switch(self, rejection, code):
        rid = self.stopped()
        before = self.store().get_run(rid)
        with mock.patch.object(quota_runs, "_execute", side_effect=[rejection]) as attempt:
            result = self.resume(NOW)["resumed"]
            self.assertIsNone(self.resume(NOW)["resumed"])
            self.assertEqual(attempt.call_count, 1)
        after = self.store().get_run(rid)
        for key in ("status", "host", "pool", "model", "session_id", "wait_reason", "resume_after", "attempts"):
            self.assertEqual(after[key], before[key], key)
        for key in ("quota_progress", "session_id", "prompt_file", "quota_tried"):
            self.assertEqual(after["start_args"].get(key), before["start_args"].get(key), key)
        self.assertEqual(after["start_args"]["startup_failures"][-1], {"pool": "pb", "error": code})
        self.assertFalse(result["started"])
        self.resume(NOW + datetime.timedelta(hours=2))
        call, = self.calls()
        self.assertEqual((call["host"], call["resume"]), ("hosta", "old-id"))
        self.assertNotIn(self.prompt.read_text(), call["prompt"])

    def _check_tool_constraint(self, early):
        # IT-5c37d79f: the CLI tool list remains mandatory on fallback and mid-run handoff.
        runners = quota_runs.discover_runners(REPO / "adapters")
        self.cfg["pools"]["pa"]["host"] = "claude-code"
        self.cfg["pools"]["pb"]["host"] = "codex"
        first = (RunnerResult("", status="failed", error_code="billing_error") if early else
                 RunnerResult("partial", status="quota", session_id="s1",
                              resume_after=iso(NOW + datetime.timedelta(hours=1))))
        with mock.patch.object(quota_runs, "discover_runners", return_value=runners), \
                mock.patch.object(quota_runs, "_execute", side_effect=[first, RunnerResult("done")]) as run:
            rid = self.start(tools=("Read",), write_access=early)["run"]["run_id"]
            if not early:
                self.resume(NOW)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0].host, "claude-code")
        row = self.store().get_run(rid)
        if early:
            self.assertEqual((row["status"], row["error_code"]), ("manual", "unsupported_request"))
        else:
            self.assertEqual((row["status"], row["pool"], row["session_id"]), ("waiting", "pa", "s1"))

    def test_initial_switch_cannot_drop_explicit_tools(self):
        self._check_tool_constraint(True)

    def test_midrun_switch_cannot_drop_explicit_tools(self):
        self._check_tool_constraint(False)

    def test_existing_session_needs_no_copy_of_a_deleted_start_prompt(self):
        rid = self.stop_for_quota()["run"]["run_id"]
        self.cfg["pools"]["pb"]["enabled"] = False
        self.prompt.unlink()
        self.resume(NOW + datetime.timedelta(hours=3))
        row = self.store().get_run(rid)
        self.assertEqual(row["status"], "ready")
        self.assertEqual(self.calls()[-1]["resume"], "sess-1")

    def test_handoff_unsupported_request_preserves_old_session(self):
        self._check_rejected_switch(quota_runs.ExecFailure("unsupported_request"), "unsupported_request")

    def test_handoff_spawn_failure_restores_old_session(self):
        self._check_rejected_switch(quota_runs.ExecFailure("spawn_failed"), "spawn_failed")

    def test_handoff_unavailable_before_work_restores_old_session(self):
        self._check_rejected_switch(RunnerResult("", status="failed", is_error=True,
                                                 error_code="service_unavailable"), "service_unavailable")

    def test_handoff_quota_before_work_restores_old_session(self):
        self._check_rejected_switch(RunnerResult("", status="quota"), "quota")

    def test_handoff_with_tool_evidence_cannot_restore_old_session(self):
        rid = self.stopped()
        result = RunnerResult("", status="failed", is_error=True, error_code="service_unavailable",
                              tool_calls=("write",))
        with mock.patch.object(quota_runs, "_execute", return_value=result):
            self.resume(NOW)
        row = self.store().get_run(rid)
        self.assertEqual((row["host"], row["status"], row["attempts"]), ("hostb", "manual", 1))

    def test_superseded_handoff_cannot_restore_old_session(self):
        rid = self.stopped()
        store = self.store()

        def supersede(*_):
            current = store.get_run(rid)
            args = current["start_args"]
            args["autopilot"]["nonce"] = "new-owner"
            store.set_fields(rid, start_args=args, session_id="replacement")
            raise quota_runs.ExecFailure("spawn_failed")

        with mock.patch.object(quota_runs, "_execute", side_effect=supersede):
            self.resume(NOW)
        row = store.get_run(rid)
        self.assertEqual((row["host"], row["status"], row["session_id"]), ("hostb", "running", "replacement"))

    def test_retry_recovered_candidate_only_after_reset(self):
        rid = self.stopped()
        with mock.patch.object(quota_runs, "_execute", side_effect=quota_runs.ExecFailure("spawn_failed")):
            self.resume(NOW)
        self.cfg["pools"]["pa"]["enabled"] = False
        with mock.patch.object(quota_runs, "_execute", return_value=RunnerResult("done", session_id="new")) as run:
            self.assertIsNone(self.resume(NOW + datetime.timedelta(hours=1))["resumed"])
            for hours in range(2, 20, 2):
                self.resume(NOW + datetime.timedelta(hours=hours))
            self.assertEqual(run.call_count, 1)
            runner, request, _ = run.call_args.args
            self.assertEqual(runner.host, "hostb")
            self.assertIn("checked part one", request.prompt)
            self.assertIsNone(request.resume_session_id)
        row = self.store().get_run(rid)
        self.assertEqual((row["status"], row["session_id"], row["attempts"]), ("ready", "new", 1))

    def test_retry_repeated_candidate_failures_are_bounded(self):
        rid = self.stopped()
        self.cfg["pools"]["pa"]["enabled"] = False
        self.cfg["auto_continue"]["max_attempts"] = 2
        with mock.patch.object(quota_runs, "_execute", side_effect=quota_runs.ExecFailure("spawn_failed")) as run:
            for hours in (0, 0, 2, 2, 4, 6, 8):
                self.resume(NOW + datetime.timedelta(hours=hours))
            self.assertEqual(run.call_count, 2)
        row = self.store().get_run(rid)
        self.assertEqual((row["session_id"], row["host"], row["attempts"]), ("old-id", "hosta", 0))
        self.assertEqual(row["start_args"]["quota_progress"], "checked part one")
        self.cfg["pools"]["pa"]["enabled"] = True
        self.resume(NOW + datetime.timedelta(hours=10))
        self.assertEqual(self.calls()[-1]["resume"], "old-id")

    def _check_reset_wait(self, *, failed_probe=False, pinned=False):
        if pinned:
            self.set_plan([{"out": {"status": "quota", "session_id": "old-id", "text": "partial",
                                    "resume_after": iso(NOW + datetime.timedelta(hours=2))}}])
            rid = self.start(pool="pa")["run"]["run_id"]
        else:
            rid = self.stopped()
            self.cfg["pools"]["pb"]["enabled"] = False
        before = self.store().get_run(rid)
        later = NOW + datetime.timedelta(hours=2)
        # The pinned pool's weekly reserve is itself a hard cap, even if another pool is healthy.
        window, left = ("weekly", 0.1) if pinned else ("5h", 0)
        self.set_quota({"fail": True} if failed_probe else [
            bucket("pa", window, left, datetime.timedelta(hours=5), read_at=later, base=later)])
        with mock.patch.object(quota_runs, "_execute", return_value=RunnerResult("done")) as run:
            self.resume(later)
            self.resume(later)
            run.assert_not_called()
        row = self.store().get_run(rid)
        for key in ("pool", "host", "session_id", "status", "wait_reason", "attempts"):
            self.assertEqual(row[key], before[key], key)
        self.assertEqual(row["start_args"].get("quota_progress"), before["start_args"].get("quota_progress"))
        delay = datetime.timedelta(minutes=30) if failed_probe else datetime.timedelta(hours=5)
        self.assertEqual(row["resume_after"], iso(later + delay))
        self.set_quota(HEALTHY)
        self.resume(later + delay + datetime.timedelta(minutes=1))
        self.assertEqual(self.calls()[-1]["resume"], "old-id")

    def test_reset_still_exhausted_waits_for_new_reset(self):
        self._check_reset_wait()

    def test_reset_probe_failure_preserves_session(self):
        self._check_reset_wait(failed_probe=True)

    def test_reset_pinned_exhausted_never_uses_other_pool(self):
        self._check_reset_wait(pinned=True)

    def test_reset_capped_original_can_handoff(self):
        rid = self.stopped()
        later = NOW + datetime.timedelta(hours=2)
        self.set_quota([bucket("pa", "weekly", 0.05, datetime.timedelta(days=2), read_at=later, base=later),
                        bucket("pb", "weekly", 0.9, datetime.timedelta(days=2), read_at=later, base=later)])
        self.resume(later)
        call, = self.calls()
        self.assertEqual((call["host"], call["resume"]), ("hostb", "-"))
        self.assertIn("checked part one", call["prompt"])
        self.assertEqual(self.store().get_run(rid)["attempts"], 1)

    def test_second_quota_does_not_bounce_to_previous_pool(self):
        rid = self.stopped()
        self.set_plan([{"out": {"status": "quota", "text": "partial", "session_id": "new-id",
                                "resume_after": iso(NOW + datetime.timedelta(hours=1))}}])
        self.resume(NOW)
        self.assertIsNone(self.resume(NOW)["resumed"])
        row = self.store().get_run(rid)
        self.assertEqual((row["attempts"], row["pool"], row["status"]), (1, "pb", "waiting"))
        self.resume(NOW + datetime.timedelta(hours=1))
        self.assertEqual(self.calls()[-1]["resume"], "new-id")

    def test_restricted_to_one_pool_preserves_wait_and_attempts(self):
        self.cfg["pools"]["pb"]["enabled"] = False
        rid = self.stopped()
        before = self.store().get_run(rid)
        self.assertIsNone(self.resume(NOW)["resumed"])
        self.assertEqual(self.store().get_run(rid), before)
        self.resume(NOW + datetime.timedelta(hours=2))
        self.assertEqual(self.calls()[-1]["resume"], "old-id")

    def test_pool_disabled_after_stop_is_not_started_again(self):
        rid = self.stopped()
        self.cfg["pools"]["pa"]["enabled"] = False
        self.resume(NOW + datetime.timedelta(hours=2))
        self.assertEqual(self.store().get_run(rid)["pool"], "pb")
        self.assertEqual([c["host"] for c in self.calls()], ["hostb"])

    def test_hard_gate_never_runs_on_another_pool(self):
        rid = self.stopped(denials=({"source": "user", "class": "SKIP"},))
        self.assertEqual(self.store().get_run(rid)["status"], "manual")
        self.assertIsNone(self.resume(NOW + datetime.timedelta(hours=3))["resumed"])
        self.assertFalse(self.calls())

    def test_result_file_is_not_replayed_or_lost(self):
        rid = self.stopped()
        result = self.work / ".loome-result.json"
        result.write_text('{"outcome":"needs_decision","summary":"pending"}')
        self.resume(NOW)
        self.assertEqual(self.store().get_run(rid)["status"], "manual")
        self.assertTrue(result.is_file())
        self.assertFalse(self.calls())

    def test_switch_cannot_resume_a_moved_branch(self):
        rid = self.stopped()
        self.store().set_fields(rid, branch="original")
        with mock.patch("autopilot._git_branch", return_value="different"):
            self.resume(NOW)
        self.assertEqual(self.store().get_run(rid)["error_code"], "head_moved")
        self.assertFalse(self.calls())

    def test_no_slot_keeps_original_session_and_attempt_budget(self):
        rid = self.stopped()
        with mock.patch.object(quota_runs.slots, "claim", return_value=False):
            self.assertTrue(self.resume(NOW)["no_slot"])
        row = self.store().get_run(rid)
        self.assertEqual((row["session_id"], row["attempts"], row["pool"]), ("old-id", 0, "pa"))

    def test_missing_runner_keeps_original_wait(self):
        rid = self.stopped()
        before = self.store().get_run(rid)
        with mock.patch.object(quota_runs, "discover_runners", return_value={}):
            self.resume(NOW)
        after = self.store().get_run(rid)
        for key in ("pool", "host", "session_id", "attempts", "status", "resume_after"):
            self.assertEqual(after[key], before[key], key)
        self.assertFalse(self.calls())

    def test_missing_runner_does_not_starve_the_next_quota_waiter(self):
        first, second = self.stopped(), self.stopped()
        store = self.store()
        store.set_fields(first, resume_after=iso(NOW + datetime.timedelta(hours=1)))
        store.set_fields(second, pool="pb", host="hostb", resume_after=iso(NOW + datetime.timedelta(hours=2)))
        before = store.get_run(first)
        with mock.patch.object(quota_runs, "discover_runners", return_value={"hosta": object()}), \
             mock.patch.object(quota_runs, "_execute", return_value=RunnerResult("ok")) as launch:
            planned = self.resume(NOW, dry_run=True)
            actual = self.resume(NOW)
            self.assertEqual((planned["due"], actual["due"]), ([second], [second]))
            self.assertEqual(launch.call_count, 1)
            self.assertEqual(store.get_run(first), before)
            self.assertEqual(store.get_run(second)["status"], "ready")

    def test_followup_prompts_survive_pruning_in_order_once(self):
        import autopilot
        rid = self.stopped()
        store = self.store()
        notes = ["owner answer one", "owner answer two"]
        for note in notes:
            path = autopilot._prompt_file(self.state, f"{rid}-answer", note)
            row = store.get_run(rid)
            self.assertTrue(store.claim_resume(rid))
            store.set_fields(rid, pid=None)
            result = RunnerResult("busy", status="quota", session_id="old-id",
                                  resume_after=iso(NOW + datetime.timedelta(hours=1)))
            with mock.patch.object(quota_runs, "_execute", return_value=result):
                quota_runs.resume_run(self.state, self.cfg, rid, path, root=self.adapters, now=NOW,
                                      nonce=quota_runs._nonce_of(row))
            os.utime(path, (1, 1))
            self.assertEqual(Path(path).stat().st_mode & 0o777, 0o600)
        stored = store.get_run(rid)
        for note in notes:
            self.assertNotIn(note, json.dumps(stored))
        autopilot._prune(self.state, store, NOW)
        with mock.patch.object(quota_runs, "_execute", return_value=RunnerResult("done")) as launch:
            self.resume(NOW)
            self.assertEqual(launch.call_count, 1)
            text = launch.call_args.args[1].prompt
            self.assertEqual([text.count(n) for n in notes], [1, 1])
            self.assertLess(text.index(notes[0]), text.index(notes[1]))
        store.set_fields(rid, status="done")
        autopilot._prune(self.state, store, NOW)
        self.assertFalse(any(Path(x).exists() for x in stored["start_args"]["continuation_prompts"]))

    def test_repeated_message_names_do_not_overwrite_an_earlier_brief(self):
        import autopilot
        first = Path(autopilot._prompt_file(self.state, "same-run-message", "initial note"))
        second = Path(autopilot._prompt_file(self.state, "same-run-message", "next note"))
        self.assertNotEqual(first, second)
        self.assertEqual((first.read_text(), second.read_text()), ("initial note", "next note"))

    def test_last_owner_answer_travels_with_the_original_brief(self):
        rid = self.stopped()
        store = self.store()
        row = store.get_run(rid)
        self.assertTrue(store.claim_resume(rid))
        store.set_fields(rid, pid=None)
        reply = self.tmp / "reply.md"
        reply.write_text("only validate the existing changes")
        result = RunnerResult(status="quota", text="checked part two", session_id="old-id",
                              resume_after=iso(NOW + datetime.timedelta(hours=2)))
        with mock.patch.object(quota_runs, "_execute", return_value=result):
            quota_runs.resume_run(self.state, self.cfg, rid, str(reply), root=self.adapters,
                                  now=NOW, nonce=quota_runs._nonce_of(row))
        self.resume(NOW)
        call, = self.calls()
        self.assertIn("do the thing", call["prompt"])
        self.assertIn(reply.read_text(), call["prompt"])
        self.assertNotIn(reply.read_text(), json.dumps(store.get_run(rid)))

    def test_no_handoff_to_a_task_directory_that_changed(self):
        rid = self.stopped()
        self.store().set_fields(rid, worktree=str(self.tmp))
        self.resume(NOW)
        self.assertEqual(self.store().get_run(rid)["status"], "manual")
        self.assertFalse(self.calls())

    def test_snapshot_changed_between_plan_and_launch_restores_wait(self):
        rid = self.stopped()
        before = self.store().get_run(rid)
        with mock.patch.object(quota_runs, "ensure_snapshot", return_value={"errors": {"pb": "probe failed"}}):
            self.resume(NOW)
        after = self.store().get_run(rid)
        for key in ("pool", "host", "session_id", "attempts", "status", "resume_after"):
            self.assertEqual(after[key], before[key], key)
        self.assertFalse(self.calls())

    def test_simultaneous_ticks_claim_one_switch(self):
        self.stopped()
        self.set_plan([{"sleep": 0.25, "out": {"text": "done"}}])
        results = []
        workers = [threading.Thread(target=lambda: results.append(self.resume(NOW))) for _ in range(2)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        self.assertEqual(len(results), 2)
        self.assertEqual(len(self.calls()), 1)


class MigrationTest(Base):
    def make_v1(self):
        path = self.state / "workflow" / "runs.db"
        path.parent.mkdir(parents=True)
        conn = sqlite3.connect(path)
        conn.executescript(V1_DDL)
        for rid, status in (("r1", "done"), ("r2", "failed")):
            conn.execute("INSERT INTO runs (run_id, channel, conversation_id, actor_id, status, model, session_id,"
                         " created_at, updated_at) VALUES (?, 'dingtalk', 'c1', 'u1', ?, 'sonnet', 's', 't', 't')",
                         (rid, status))
        conn.execute("INSERT INTO run_steps (run_id, step, status, started_at) VALUES ('r1', 'receive', 'done', 't')")
        conn.commit()
        conn.close()
        return path

    def test_v1_rows_survive_and_columns_are_added(self):
        path = self.make_v1()
        store = RunStore(path)
        r1 = store.get_run("r1")
        self.assertEqual((r1["channel"], r1["conversation_id"], r1["session_id"]), ("dingtalk", "c1", "s"))
        self.assertEqual((r1["kind"], r1["attempts"], r1["wait_reason"]), ("chat", 0, None))
        self.assertEqual(len(r1["steps"]), 1)
        self.assertEqual(len(store.list_runs()), 2)
        conn = sqlite3.connect(path)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        conn.close()

    def test_migration_is_idempotent_and_chat_api_still_works(self):
        path = self.make_v1()
        RunStore(path)
        store = RunStore(path)
        self.assertEqual(len(store.list_runs()), 2)
        store.open_run("r3", "dingtalk", "c2", "u2")
        self.assertEqual(store.get_run("r3")["status"], "running")

    def test_channel_columns_nullable_for_scheduled_runs(self):
        store = RunStore(self.state / "workflow" / "runs.db")
        store.open_background("b1", "implement")
        row = store.get_run("b1")
        self.assertEqual((row["channel"], row["conversation_id"], row["kind"]), ("scheduler", None, "background"))


class SnapshotTest(Base):
    def test_refresh_writes_snapshot_and_skips_disabled_pool(self):
        self.cfg["pools"]["pb"]["enabled"] = False
        snap = quota_runs.refresh_quota(self.state, self.cfg, root=self.adapters, now=NOW)
        stored = json.loads(quota_runs.snapshot_path(self.state).read_text())
        self.assertEqual(stored, snap)
        self.assertEqual({b["pool"] for b in snap["buckets"]}, {"pa"})
        self.assertEqual(snap["refreshed_at"], iso(NOW))

    def test_reader_failure_is_recorded_not_raised(self):
        self.quota_file.write_text(json.dumps({"fail": True}))
        snap = quota_runs.refresh_quota(self.state, self.cfg, root=self.adapters, now=NOW)
        self.assertEqual(snap["buckets"], [])
        self.assertIn("boom", snap["errors"]["pa"])
        self.assertIn("pb", snap["errors"])


class SnapshotRobustnessTest(Base):
    def add(self, name, text):
        p = self.adapters / name / "quota" / "__init__.py"
        p.parent.mkdir(parents=True)
        p.write_text(text)

    def test_broken_adapter_is_recorded_per_pool_and_others_still_run(self):
        self.add("hostb", BROKEN_QUOTA_INIT)
        snap = quota_runs.refresh_quota(self.state, self.cfg, root=self.adapters, now=NOW)
        self.assertIn("adapter broke", snap["errors"]["pb"])
        self.assertEqual({b["pool"] for b in snap["buckets"]}, {"pa", "pb"})  # the fake reader still ran

    def test_readers_receive_their_pool_config_so_renamed_pools_work(self):
        self.add("hostc", HOSTC_QUOTA_INIT)
        self.cfg["pools"]["my-c"] = {"host": "hostc"}
        self.cfg["pools"]["my-c2"] = {"host": "hostc", "enabled": False}
        snap = quota_runs.refresh_quota(self.state, self.cfg, root=self.adapters, now=NOW)
        self.assertEqual({b["pool"] for b in snap["buckets"] if b["source"] == "fake"
                          and b["pool"].startswith("my")}, {"my-c"})

    def test_agy_failure_is_recorded_in_snapshot_errors(self):
        bad = self.tmp / "agy"
        bad.write_text("#!/bin/sh\necho 'keychain locked' >&2\nexit 3\n")
        bad.chmod(0o755)
        cfg = {"pools": {"agy-x": {"host": "antigravity", "group": "Gemini Models"}}}
        snap = quota_runs.refresh_quota(self.state, cfg, root=REPO / "adapters", now=NOW,
                                        env={"LOOME_AGY_BIN": str(bad)})
        self.assertEqual(snap["buckets"], [])
        self.assertIn("exited 3", snap["errors"]["agy-x"])
        self.assertIn("keychain locked", snap["errors"]["agy-x"])

    def test_errored_snapshot_uses_short_retry_ttl(self):
        err_snap = {"schema": 1, "refreshed_at": iso(NOW), "buckets": [], "errors": {"pa": "boom"}}
        ok_snap = {"schema": 1, "refreshed_at": iso(NOW), "buckets": HEALTHY, "errors": {}}
        self.assertFalse(quota_runs.snapshot_is_stale(err_snap, self.cfg, NOW + datetime.timedelta(minutes=1)))
        self.assertTrue(quota_runs.snapshot_is_stale(
            err_snap, self.cfg, NOW + datetime.timedelta(minutes=quota_runs.ERROR_RETRY_MIN, seconds=1),
        ))
        self.assertFalse(quota_runs.snapshot_is_stale(ok_snap, self.cfg, NOW + datetime.timedelta(minutes=10)))
        short_cfg = {**self.cfg, "stale_after_min": 1}
        self.assertFalse(quota_runs.snapshot_is_stale(err_snap, short_cfg, NOW + datetime.timedelta(seconds=30)))
        self.assertTrue(quota_runs.snapshot_is_stale(err_snap, short_cfg, NOW + datetime.timedelta(minutes=1, seconds=1)))
        quota_runs.sched_dir(self.state).mkdir(parents=True, exist_ok=True)
        quota_runs.snapshot_path(self.state).write_text(json.dumps(err_snap), encoding="utf-8")
        refreshed = quota_runs.ensure_snapshot(
            self.state, self.cfg, NOW + datetime.timedelta(minutes=quota_runs.ERROR_RETRY_MIN, seconds=1),
            refresh=True, root=self.adapters,
        )
        self.assertEqual(refreshed["errors"], {})
        self.assertTrue(refreshed["buckets"])

    def test_refresh_and_execute_scrub_acp_env_vars(self):
        dump = self.tmp / "scrubbed.json"
        fake_agy = self.tmp / "agy"
        fake_agy.write_text(
            f"#!{sys.executable}\n"
            "import json, os\n"
            "keys = ('AGY_CLI_FORCE_FILE_TOKEN_STORAGE', 'AGY_ACP_FORCE_FILE_TOKEN_STORAGE', "
            "'ANTIGRAVITY_APP_DATA_DIR', 'GEMINI_HOME', 'GEMINI_DIR')\n"
            f"open({str(dump)!r}, 'w').write(json.dumps({{k: os.environ.get(k) for k in keys}}))\n"
            "print(json.dumps({'status': 'SUCCESS', 'response': 'ok', 'command': {'data': {'groups': []}}}))\n",
            encoding="utf-8",
        )
        fake_agy.chmod(0o755)
        leaked = {
            "LOOME_AGY_BIN": str(fake_agy),
            "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "1",
            "AGY_ACP_FORCE_FILE_TOKEN_STORAGE": "1",
            "ANTIGRAVITY_APP_DATA_DIR": "/tmp/acp",
            "GEMINI_HOME": "/tmp/gem",
            "GEMINI_DIR": "/tmp/gemd",
        }
        cfg = {"pools": {"agy-gemini": {"host": "antigravity", "group": "Gemini Models"}}}
        with mock.patch.dict(os.environ, leaked):
            snap = quota_runs.refresh_quota(self.state, cfg, root=REPO / "adapters", now=NOW)
            self.assertEqual(snap["errors"], {})
            seen_quota = json.loads(dump.read_text(encoding="utf-8"))
            self.assertTrue(all(v is None for v in seen_quota.values()), seen_quota)

            agy_runner = quota_runs.discover_runners(REPO / "adapters")["antigravity"]
            req = RunnerRequest(prompt="hi", cwd=self.work, extra_env={"GEMINI_HOME": "explicit-gem"})
            res = quota_runs._execute(agy_runner, req, lambda _pid: None)
            self.assertFalse(res.is_error)
            seen_exec = json.loads(dump.read_text(encoding="utf-8"))
            self.assertIsNone(seen_exec["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"])
            self.assertIsNone(seen_exec["ANTIGRAVITY_APP_DATA_DIR"])
            self.assertEqual(seen_exec["GEMINI_HOME"], "explicit-gem")

    def test_naive_now_is_accepted(self):
        naive = NOW.replace(tzinfo=None)
        out = quota_runs.start_run(self.state, self.cfg, task_type="implement", cwd=str(self.work),
                                   prompt_file=str(self.prompt), now=naive, root=self.adapters, dry_run=True)
        self.assertEqual(out["pool"], "pa")
        self.stop_for_quota(hours=1)
        res = quota_runs.resume_due(self.state, self.cfg, now=naive + datetime.timedelta(hours=2),
                                    root=self.adapters, dry_run=True)
        self.assertEqual(len(res["due"]), 1)


    def test_out_file_gets_agent_text_and_run_table_does_not(self):
        # [IN-3fbe9580] off-host review (RH-1) reads the reviewer's text back from --out
        self.set_plan([{"out": {"status": "done", "session_id": "s-out", "text": "finding: x"}}])
        out_file = self.work / "review.out"
        self.start(task_type="review", out=str(out_file))
        self.assertEqual(out_file.read_text(encoding="utf-8"), "finding: x")
        self.assertNotIn("finding: x", json.dumps(quota_runs.list_runs(self.state, None, 10)))

    def test_out_file_absent_when_run_did_not_finish(self):
        out_file = self.work / "review.out"
        out_file.write_text("stale", encoding="utf-8")
        self.set_plan([{"out": {"status": "quota", "session_id": "s-q", "text": "partial",
                                "resume_after": iso(NOW + datetime.timedelta(hours=1)), "window": "5h"}}])
        self.start(task_type="review", out=str(out_file))
        self.assertFalse(out_file.exists())


class RunRobustnessTest(Base):
    def test_start_exception_after_claim_leaves_manual_not_running(self):
        with mock.patch.object(quota_runs, "_execute", side_effect=RuntimeError("SECRET detail")):
            out = self.start()
        row = self.store().get_run(out["run"]["run_id"])
        self.assertEqual((row["status"], row["error_code"], row["error_detail"]),
                         ("manual", "start_failed", "start_failed"))
        self.assertFalse(out["started"])

    def test_resume_exception_after_claim_leaves_manual_not_running(self):
        rid = self.stop_for_quota(hours=1)["run"]["run_id"]
        with mock.patch.object(quota_runs, "_execute", side_effect=RuntimeError("SECRET detail")):
            out = self.resume(NOW + datetime.timedelta(hours=2))
        row = self.store().get_run(rid)
        self.assertEqual((row["status"], row["error_code"], row["error_detail"]),
                         ("manual", "resume_failed", "resume_failed"))
        self.assertEqual(out["resumed"]["error"], "resume_failed")

    def test_error_detail_is_a_code_not_agent_output(self):
        self.set_plan([{"out": {"status": "failed", "text": "SECRET agent output"}}])
        row = self.start()["run"]
        self.assertEqual(row["error_detail"], "exit_0")
        self.assertNotIn("SECRET", json.dumps(row))

    def test_session_id_is_recorded_before_launch_and_used_when_result_has_none(self):
        self.set_plan([{"out": {"status": "quota", "text": "limit",
                                "resume_after": iso(NOW + datetime.timedelta(hours=1)), "window": "5h"}}])
        out = self.start()
        row = self.store().get_run(out["run"]["run_id"])
        pre = row["start_args"]["session_id"]
        self.assertTrue(pre)
        self.assertEqual(row["session_id"], pre)
        self.set_plan([{"out": {"text": "ok"}}])
        self.resume(NOW + datetime.timedelta(hours=2))
        self.assertEqual(self.calls()[-1]["resume"], pre)

    def test_session_recorded_before_the_agent_runs(self):
        seen = {}

        def fake_execute(runner, request, on_pid):
            seen["session"] = self.store().list_runs()[0]["session_id"]
            return RunnerResult(text="ok")
        with mock.patch.object(quota_runs, "_execute", side_effect=fake_execute):
            self.start()
        self.assertTrue(seen["session"])

    def test_resume_without_any_session_goes_manual(self):
        self.set_plan([{"out": {"status": "quota", "text": "limit",
                                "resume_after": iso(NOW + datetime.timedelta(hours=1)), "window": "5h"}}])
        out = self.start(pool="pb")  # host cannot pre-assign and the result carried no session
        rid = out["run"]["run_id"]
        n = len(self.calls())
        self.resume(NOW + datetime.timedelta(hours=2))
        row = self.store().get_run(rid)
        self.assertEqual((row["status"], row["error_code"]), ("manual", "no_session"))
        self.assertEqual(len(self.calls()), n)

    def test_timeout_kills_the_whole_process_group(self):
        marker = self.tmp / "child-survived"

        class Runner:
            def build_argv(self, request, binary=None):
                return ["sh", "-c", f"(sleep 2; touch {marker}) & sleep 30"]

        request = RunnerRequest(prompt="p", cwd=self.work, timeout=1)
        with self.assertRaises(quota_runs.ExecFailure) as ctx:
            quota_runs._execute(Runner(), request, lambda pid: None)
        self.assertEqual(ctx.exception.code, "timeout")
        time.sleep(2.6)
        self.assertFalse(marker.exists())

    def test_spawn_failure_is_a_structural_code(self):
        class Runner:
            def build_argv(self, request, binary=None):
                return [str(self.__class__) + "/no-such-binary"]
        with self.assertRaises(quota_runs.ExecFailure) as ctx:
            quota_runs._execute(Runner(), RunnerRequest(prompt="p", cwd=self.work), lambda pid: None)
        self.assertEqual(ctx.exception.code, "spawn_failed")

    def test_write_access_derives_from_task_type_or_flag_not_tools(self):
        def args(**kw):
            self.set_plan([])
            return self.store().get_run(self.start(**kw)["run"]["run_id"])["start_args"]["write_access"]
        self.assertTrue(args(task_type="implement"))  # empty tools
        self.assertFalse(args(task_type="review"))
        self.assertFalse(args(task_type="implement", write_access=False))
        self.assertTrue(args(task_type="review", write_access=True))

    def test_impl_host_reaches_the_selector(self):
        out = self.start(task_type="review", impl_host="hosta", dry_run=True)
        self.assertEqual(out["host"], "hostb")


class RunWindowsMergeTest(Base):
    def test_run_windows_are_merged_into_the_snapshot_without_refreshing_it(self):
        quota_runs.refresh_quota(self.state, self.cfg, root=self.adapters, now=NOW)
        windows = [{"window": "5h", "remaining_fraction": 0.4, "reset_at": iso(NOW + datetime.timedelta(hours=2)),
                    "status": "allowed"}]
        self.set_plan([{"out": {"status": "done", "session_id": "s", "text": "ok", "windows": windows}}])
        self.start(pool="pa")
        snap = quota_runs.load_snapshot(self.state)
        got = [b for b in snap["buckets"] if b["pool"] == "pa" and b["window"] == "5h"]
        self.assertEqual([(b["remaining_fraction"], b["source"]) for b in got], [(0.4, "run-event")])
        self.assertEqual(snap["refreshed_at"], iso(NOW))
        self.assertTrue(any(b["pool"] == "pa" and b["window"] == "weekly" for b in snap["buckets"]))

    def test_no_windows_leaves_the_snapshot_alone(self):
        quota_runs.refresh_quota(self.state, self.cfg, root=self.adapters, now=NOW)
        before = quota_runs.load_snapshot(self.state)
        self.set_plan([{"out": {"status": "done", "session_id": "s", "text": "ok"}}])
        self.start(pool="pa")
        self.assertEqual(quota_runs.load_snapshot(self.state), before)


class MergeStampTest(Base):
    def merge(self, at, frac, **kw):
        w = [{"window": "5h", "remaining_fraction": frac, "reset_at": iso(NOW + datetime.timedelta(hours=2)), **kw}]
        return quota_runs.merge_run_windows(self.state, "pa", w, at)

    def bucket(self):
        snap = quota_runs.load_snapshot(self.state)
        return [b for b in snap["buckets"] if b["pool"] == "pa" and b["window"] == "5h"]

    def test_older_read_at_never_overwrites_a_newer_bucket(self):
        quota_runs.refresh_quota(self.state, self.cfg, root=self.adapters, now=NOW)
        self.merge(NOW + datetime.timedelta(minutes=10), 0.3)
        self.merge(NOW + datetime.timedelta(minutes=5), 0.9)
        self.assertEqual([(b["remaining_fraction"], b["read_at"]) for b in self.bucket()],
                         [(0.3, iso(NOW + datetime.timedelta(minutes=10)))])

    def test_exact_key_beats_model_specific_key_in_a_merge(self):
        quota_runs.refresh_quota(self.state, self.cfg, root=self.adapters, now=NOW)
        w = [{"window": "weekly", "remaining_fraction": 0.8, "reset_at": None, "key": "seven_day"},
             {"window": "weekly", "remaining_fraction": 0.1, "reset_at": None, "key": "seven_day_opus"}]
        quota_runs.merge_run_windows(self.state, "pa", w, NOW)
        got = [b for b in quota_runs.load_snapshot(self.state)["buckets"]
               if b["pool"] == "pa" and b["window"] == "weekly"]
        self.assertEqual([b["remaining_fraction"] for b in got], [0.8])

    def test_run_merge_is_stamped_with_the_clock_at_merge_time(self):
        quota_runs.refresh_quota(self.state, self.cfg, root=self.adapters, now=NOW)
        late = NOW + datetime.timedelta(hours=1)
        windows = [{"window": "5h", "remaining_fraction": 0.4, "reset_at": None, "status": "allowed"}]
        self.set_plan([{"out": {"status": "done", "session_id": "s", "text": "ok", "windows": windows}}])
        with mock.patch.object(quota_runs, "utcnow", return_value=late):
            self.start(pool="pa")
        self.assertEqual(self.bucket()[0]["read_at"], iso(late))


class BalancingOffSnapshotTest(Base):
    def test_start_and_resume_do_not_refresh_when_balancing_is_off(self):
        self.cfg["balancing"] = {"enabled": False}
        with mock.patch.object(quota_runs, "refresh_quota") as refresh:
            self.stop_for_quota()
            self.set_plan([{"out": {"status": "done", "session_id": "sess-1", "text": "ok"}}])
            self.resume(NOW + datetime.timedelta(hours=3))
        refresh.assert_not_called()
        self.assertFalse(quota_runs.snapshot_path(self.state).exists())

    def test_balancing_on_still_refreshes(self):
        self.cfg["balancing"] = {"enabled": True}
        self.start(dry_run=False)
        self.assertTrue(quota_runs.snapshot_path(self.state).exists())


class BalancingDisabledRunTest(Base):
    def test_disabled_balancing_starts_on_the_primary_pool_whatever_the_scores(self):
        self.cfg["balancing"] = {"enabled": False}
        self.set_quota([bucket("pa", "weekly", 0.2, datetime.timedelta(days=6)),
                        bucket("pb", "weekly", 0.9, datetime.timedelta(days=1))])
        out = self.start(dry_run=True)
        self.assertEqual((out["pool"], out["reason"]), ("pa", "balancing disabled"))

    def test_auto_continue_still_resumes_when_balancing_is_disabled(self):
        self.cfg["balancing"] = {"enabled": False}
        out = self.stop_for_quota()
        self.assertEqual(out["run"]["status"], "waiting")
        self.set_plan([{"out": {"status": "done", "session_id": "sess-1", "text": "ok"}}])
        res = self.resume(NOW + datetime.timedelta(hours=3))
        self.assertEqual(res["resumed"]["run"]["status"], "ready")


class RunTest(Base):
    def test_quota_stop_becomes_waiting_with_resume_after(self):
        out = self.stop_for_quota(hours=2)
        row = self.store().get_run(out["run"]["run_id"])
        self.assertEqual((row["status"], row["wait_reason"]), ("waiting", "quota"))
        self.assertEqual(row["resume_after"], iso(NOW + datetime.timedelta(hours=2)))
        self.assertEqual((row["pool"], row["host"], row["model"], row["session_id"]),
                         ("pa", "hosta", "m-a", "sess-1"))
        self.assertEqual(row["start_args"]["prompt_file"], str(self.prompt.resolve()))
        self.assertNotIn("do the thing", json.dumps(row["start_args"]))
        self.assertEqual(self.calls(), [{"host": "hosta", "model": "m-a", "resume": "-", "prompt": "do the thing"}])

    def test_jitter_is_added_inside_configured_minutes(self):
        self.cfg["auto_continue"]["jitter_min"] = [1, 5]
        out = self.stop_for_quota(hours=1)
        delta = quota_runs.scheduling._parse(out["run"]["resume_after"]) - (NOW + datetime.timedelta(hours=1))
        self.assertTrue(datetime.timedelta(minutes=1) <= delta <= datetime.timedelta(minutes=5))

    def test_resume_due_resumes_once_with_pinned_args_and_session(self):
        self.set_plan([{"out": {"status": "quota", "session_id": "sess-1", "text": "partial",
                                "resume_after": iso(NOW + datetime.timedelta(hours=2))}}])
        out = self.start(pool="pa")
        rid = out["run"]["run_id"]
        self.assertIsNone(self.resume(NOW + datetime.timedelta(hours=1))["resumed"])  # not due yet
        self.set_quota([bucket("pa", "weekly", 0.2, datetime.timedelta(days=6)),  # eligible but pb scores higher
                        bucket("pb", "weekly", 0.99, datetime.timedelta(days=1))])
        self.set_plan([{"out": {"text": "finished", "session_id": "sess-1"}}])
        res = self.resume(NOW + datetime.timedelta(hours=3))
        self.assertEqual(res["resumed"]["run"]["run_id"], rid)
        call = self.calls()[-1]
        self.assertEqual((call["host"], call["model"], call["resume"]), ("hosta", "m-a", "sess-1"))
        self.assertIn("git status", call["prompt"])
        row = self.store().get_run(rid)
        self.assertEqual((row["status"], row["attempts"], row["pool"]), ("ready", 1, "pa"))
        self.assertIsNone(self.resume(NOW + datetime.timedelta(hours=4))["resumed"])
        self.assertEqual(len(self.calls()), 2)

    def test_two_concurrent_resume_due_claim_once(self):
        self.stop_for_quota(hours=1)
        self.set_plan([{"sleep": 0.8, "out": {"text": "done", "session_id": "sess-1"}}])
        results = []
        at = NOW + datetime.timedelta(hours=2)
        threads = [threading.Thread(target=lambda: results.append(self.resume(at))) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(1 for r in results if r["resumed"]), 1)
        self.assertEqual(len([c for c in self.calls() if c["resume"] == "sess-1"]), 1)

    def test_attempts_cap_moves_run_to_human(self):
        self.cfg["auto_continue"]["max_attempts"] = 2
        rid = self.stop_for_quota(hours=1)["run"]["run_id"]
        at = NOW
        for _ in range(2):
            at += datetime.timedelta(hours=2)
            self.set_plan([{"out": {"status": "quota", "session_id": "sess-1",
                                    "resume_after": iso(at + datetime.timedelta(hours=1))}}])
            self.resume(at)
        row = self.store().get_run(rid)
        self.assertEqual((row["status"], row["wait_reason"], row["attempts"]), ("manual", None, 2))
        self.assertEqual((row["error_code"], row["error_detail"]), ("quota_attempts", "quota_attempts"))
        n = len(self.calls())
        self.assertIsNone(self.resume(at + datetime.timedelta(days=1))["resumed"])
        self.assertEqual(len(self.calls()), n)

    def test_due_row_over_cap_is_escalated_without_running(self):
        rid = self.stop_for_quota(hours=1)["run"]["run_id"]
        self.store().set_fields(rid, attempts=3)
        out = self.resume(NOW + datetime.timedelta(hours=2))
        self.assertEqual(out["escalated"], [rid])
        self.assertEqual(self.store().get_run(rid)["status"], "manual")
        self.assertEqual(len(self.calls()), 1)

    def test_quota_stop_with_auto_continue_off_goes_manual_not_orphan_waiting(self):
        self.cfg["auto_continue"]["enabled"] = False
        out = self.stop_for_quota()
        row = self.store().get_run(out["run"]["run_id"])
        self.assertEqual((row["status"], row["wait_reason"], row["resume_after"]), ("manual", None, None))
        self.assertEqual((row["error_code"], row["error_detail"]),
                         ("quota_auto_continue_off", "quota_auto_continue_off"))

    def test_auto_continue_disabled_resumes_nothing(self):
        self.stop_for_quota(hours=1)
        self.cfg["auto_continue"]["enabled"] = False
        self.assertFalse(self.resume(NOW + datetime.timedelta(hours=2))["enabled"])
        self.assertEqual(len(self.calls()), 1)

    def test_no_eligible_pool_waits_without_starting_then_selects_at_reset(self):
        self.set_quota([bucket("pa", "5h", 0.0, datetime.timedelta(hours=1)),
                        bucket("pb", "5h", 0.0, datetime.timedelta(hours=2))])
        out = self.start()
        self.assertFalse(out["started"])
        row = self.store().get_run(out["run"]["run_id"])
        self.assertEqual((row["status"], row["wait_reason"], row["host"]), ("waiting", "quota", None))
        self.assertEqual(row["resume_after"], iso(NOW + datetime.timedelta(hours=1)))
        self.assertEqual(self.calls(), [])
        self.set_quota(HEALTHY)
        self.set_plan([{"out": {"text": "ok", "session_id": "fresh"}}])
        later = NOW + datetime.timedelta(hours=2)
        # the stored snapshot is stale by now; resume-due refreshes it, with readers reading the file
        self.set_quota([dict(b, read_at=iso(later)) for b in HEALTHY])
        self.resume(later)
        call = self.calls()[0]
        self.assertEqual((call["host"], call["resume"]), ("hosta", "-"))
        self.assertEqual(self.store().get_run(row["run_id"])["status"], "ready")

    def test_dry_run_executes_and_writes_nothing(self):
        out = self.start(dry_run=True)
        self.assertTrue(out["dry_run"])
        self.assertEqual(out["pool"], "pa")
        self.assertEqual(self.calls(), [])
        self.assertFalse(quota_runs.db_path(self.state).exists())
        self.assertFalse(quota_runs.snapshot_path(self.state).exists())
        self.stop_for_quota(hours=1)
        n = len(self.calls())
        out = self.resume(NOW + datetime.timedelta(hours=2), dry_run=True)
        self.assertEqual(len(out["due"]), 1)
        self.assertIsNone(out["resumed"])
        self.assertEqual(len(self.calls()), n)

    def test_pool_override_and_failed_run(self):
        self.set_plan([{"out": {"status": "failed", "text": "bad"}}])
        out = self.start(pool="pb")
        self.assertEqual(self.calls()[0]["host"], "hostb")
        self.assertEqual((out["run"]["status"], out["run"]["error_detail"]), ("manual", "exit_0"))


class DeferredLaunchTest(Base):
    """IT-5c37d79f.AC4 The first execution after waiting is a launch, not a retry."""

    def wait_for_pool(self, **kw):
        self.set_quota([bucket(p, "5h", 0, datetime.timedelta(hours=1)) for p in ("pa", "pb")])
        return self.start(**kw)["run"]["run_id"]

    def test_deferred_first_launch_uses_same_startup_fallback(self):
        rid = self.wait_for_pool()
        self.set_quota(HEALTHY)
        with mock.patch.object(quota_runs, "_execute", side_effect=[
                RunnerResult("", status="failed", error_code="billing_error", is_error=True),
                RunnerResult("done", session_id="second")]) as run:
            result = self.resume(NOW + datetime.timedelta(hours=2))
        self.assertEqual([c.args[0].host for c in run.call_args_list], ["hosta", "hostb"])
        self.assertEqual([c.args[1].prompt for c in run.call_args_list], ["do the thing"] * 2)
        row = self.store().get_run(rid)
        self.assertEqual((row["status"], row["pool"], row["session_id"], row["attempts"]),
                         ("ready", "pb", "second", 0))
        self.assertEqual(result["resumed"]["run"]["run_id"], rid)
        self.assertEqual(len(self.store().list_runs()), 1)

    def test_empty_refreshes_do_not_consume_attempts_or_prevent_later_launch(self):
        self.init_timer_repo()
        rid = self.wait_for_pool(scheduled=True, task_type="chore")
        with mock.patch.object(quota_runs, "_execute", return_value=RunnerResult("done")) as run:
            for hour in (2, 4, 6, 8):
                self.set_quota([bucket("pb", "5h", 0, datetime.timedelta(hours=hour+1))])
                self.resume(NOW + datetime.timedelta(hours=hour))
            row = self.store().get_run(rid)
            self.assertEqual((run.call_count, row["attempts"], row["status"]), (0, 0, "waiting"))
            self.set_quota(HEALTHY)
            self.resume(NOW + datetime.timedelta(hours=10))
            self.assertEqual(run.call_count, 1)
        self.assertEqual(self.store().get_run(rid)["status"], "ready")


class StartupRoutingTest(Base):
    """IT-5c37d79f.AC2 Only a rejection before work may move this launch to another pool."""

    def test_runner_without_required_boundary_cannot_run_or_weaken_it(self):
        runners = quota_runs.discover_runners(self.adapters)
        seen = []

        def locked(request):
            seen.append(request)
            from core.runner.port import UnsupportedRequest
            raise UnsupportedRequest("cannot enforce required access")

        with mock.patch.object(runners["hosta"], "build_argv", side_effect=locked), \
                mock.patch.object(runners["hostb"], "build_argv", wraps=runners["hostb"].build_argv) as target, \
                mock.patch.object(quota_runs, "discover_runners", return_value=runners):
            result = self.start(write_access=False)
            pinned = self.start(write_access=False, pool="pa")
        self.assertEqual([r.write_access for r in seen], [False, False])
        target.assert_called_once()
        target_request = target.call_args.args[0]
        self.assertIs(target_request.write_access, False)
        self.assertEqual(target_request.tools, seen[0].tools)
        self.assertEqual([x["host"] for x in self.calls()], ["hostb"])
        self.assertEqual(result["run"]["pool"], "pb")
        self.assertEqual(pinned["error"], "unsupported_request")
        self.assertEqual(pinned["run"]["status"], "manual")

    def test_read_only_request_cannot_add_write_tools(self):
        runners = quota_runs.discover_runners(REPO / "adapters")
        self.cfg["pools"]["pa"]["host"] = "claude-code"
        with mock.patch.object(quota_runs, "discover_runners", return_value=runners), \
                mock.patch.object(quota_runs, "_execute") as launch:
            result = self.start(pool="pa", write_access=False, tools=("Edit",))
            launch.assert_not_called()
        self.assertEqual(result["error"], "unsupported_request")
        self.assertEqual(result["run"]["status"], "manual")

    def test_require_tools_allows_read_only_across_all_three_runners(self):
        runners = quota_runs.discover_runners(REPO / "adapters")
        claude = runners["claude-code"]
        agy = runners["antigravity"]
        codex = runners["codex"]
        # Read-only runs succeed across all three adapters.
        quota_runs._require_tools(claude, {"write_access": False, "tools": list(claude.read_only_tools)})
        quota_runs._require_tools(agy, {"write_access": False, "tools": list(agy.read_only_tools)})
        quota_runs._require_tools(codex, {"write_access": False, "tools": []})
        # Write tools, foreign tool lists, or explicit supports_read_only=False reject.
        disabled_ro = type("DisabledRO", (), {"host": "x", "supports_read_only": False, "read_only_tools": ("Look",)})()
        for runner, args in (
            (agy, {"write_access": False, "tools": ["Read"]}),
            (agy, {"write_access": False, "tools": ["Edit"]}),
            (agy, {"write_access": True, "tools": list(agy.read_only_tools)}),
            (codex, {"write_access": False, "tools": ["Read"]}),
            (codex, {"write_access": True, "tools": ["Edit"]}),
            (claude, {"write_access": False, "tools": ["Edit"]}),
            (disabled_ro, {"write_access": False, "tools": ["Look"]}),
        ):
            with self.subTest(host=runner.host, args=args), self.assertRaises(quota_runs.ExecFailure) as ctx:
                quota_runs._require_tools(runner, args)
            self.assertEqual(ctx.exception.code, "unsupported_request")

    def test_invalid_output_cannot_strand_a_claimed_slot(self):
        result = self.start(out=str(self.work))
        self.assertEqual(self.calls(), [])
        self.assertEqual(result["run"]["status"], "manual")
        self.assertEqual(result["error"], "start_failed")

    def test_probe_error_is_excluded_in_pick_and_launch(self):
        with mock.patch.object(quota_runs, "_call_read", side_effect=RuntimeError("offline")):
            quota_runs.refresh_quota(self.state, self.cfg, root=self.adapters, now=NOW)
        self.assertIsNone(quota_runs.quota_pick(self.state, self.cfg, "implement", now=NOW)["pool"])
        self.assertFalse(self.start()["started"])
        self.assertEqual(self.calls(), [])

    def test_first_rejection_switches_once_on_same_row_without_reusing_session(self):
        self.set_plan([{"out": {"status": "quota"}}, {"out": {"text": "done"}}])
        result = self.start()
        self.assertEqual([x["host"] for x in self.calls()], ["hosta", "hostb"])
        self.assertEqual(len(self.store().list_runs()), 1)
        row = self.store().get_run(result["run"]["run_id"])
        self.assertEqual((row["status"], row["pool"], row["model"]), ("ready", "pb", "m-b"))
        self.assertIsNone(row["session_id"])
        self.assertEqual(result["pool"], "pb")
        self.assertEqual(row["start_args"]["startup_failures"], [{"pool": "pa", "error": "quota"}])

    def test_codex_structured_rejection_switches_only_before_tool_activity(self):
        """[IT-5c37d79f] Exercise real JSONL parsing and dispatch with an offline subprocess."""
        runners = quota_runs.discover_runners(self.adapters)
        codex = quota_runs.discover_runners(REPO / "adapters")["codex"]
        self.cfg["pools"]["pa"]["host"] = "codex"
        runners["codex"] = codex
        event = {"type": "item.started", "item": {"type": "command_execution", "id": "tool-1"}}
        for error in ("service_unavailable", "insufficient_quota"):
            for active in (False, True):
                with self.subTest(error=error, active=active):
                    events = ([event] if active else []) + [{"type": "turn.failed", "error": {"code": error}}]
                    stdout = "\n".join(json.dumps(e) for e in events)
                    argv = [sys.executable, "-c", "import sys; print(sys.argv[1]); sys.exit(1)", stdout]
                    before = len(self.calls())
                    with mock.patch.object(quota_runs, "discover_runners", return_value=runners), \
                            mock.patch.object(codex, "build_argv", return_value=argv):
                        row = self.start()["run"]
                    self.assertEqual((row["pool"], row["status"]), ("pa", "manual") if active else ("pb", "ready"))
                    self.assertEqual([c["host"] for c in self.calls()[before:]], [] if active else ["hostb"])

    def test_billing_and_unavailable_switch_but_never_cycle(self):
        with mock.patch.object(quota_runs, "_execute", side_effect=[
                RunnerResult("", status="failed", error_code="billing_error"),
                RunnerResult("", status="quota")]) as run:
            result = self.start()
        self.assertEqual(run.call_count, 2)
        self.assertEqual(result["run"]["status"], "waiting")
        with mock.patch.object(quota_runs, "_execute", side_effect=[
                quota_runs.ExecFailure("spawn_failed"), RunnerResult("ok")]) as run:
            self.assertEqual(self.start()["run"]["pool"], "pb")
            self.assertEqual(run.call_count, 2)

    def test_no_replay_after_work_or_other_errors(self):
        for res in (RunnerResult("partial", status="quota"), RunnerResult("", status="quota", tool_calls=("Read",)),
                    RunnerResult("", status="quota", session_id="session-with-unknown-progress"),
                    RunnerResult("", status="quota", usage={"output_tokens": 23}),
                    RunnerResult("", status="quota", cost_usd=0.001),
                    RunnerResult("", status="quota", denials=({"tool": "write"},)),
                    RunnerResult("", status="failed", error_message="billing_error"),
                    RunnerResult("", status="failed", error_code="model_not_found")):
            with mock.patch.object(quota_runs, "_execute", return_value=res) as run:
                self.start()
                self.assertEqual(run.call_count, 1)

    def test_repro_result_blocks_automatic_replay(self):
        """[IT-5c37d79f] Even an empty quota response can accompany a finished repro."""
        def finish(*_):
            (self.work / ".loome-repro.json").write_text("{}")
            return RunnerResult("", status="quota")

        with mock.patch.object(quota_runs, "_execute", side_effect=finish) as run:
            out = self.start()
        self.assertEqual(run.call_count, 1)
        self.assertEqual(out["run"]["status"], "manual")
        self.assertEqual(out["run"]["error_detail"], "quota_gate")

    def test_no_fallback_when_pinned_or_disabled(self):
        for kw in ({"pool": "pa"}, {}):
            if not kw:
                self.cfg["balancing"]["enabled"] = False
            with mock.patch.object(quota_runs, "_execute", return_value=RunnerResult("", status="quota")) as run:
                self.start(**kw)
                self.assertEqual(run.call_count, 1)


class PickAndStatusTest(Base):
    def test_cross_host_review_and_reserve(self):
        quota_runs.refresh_quota(self.state, self.cfg, root=self.adapters, now=NOW)
        pick = quota_runs.quota_pick(self.state, self.cfg, "review", impl_host="hosta", now=NOW)
        self.assertEqual(pick["pool"], "pb")
        self.set_quota([bucket("pa", "weekly", 0.05, datetime.timedelta(days=3)),
                        bucket("pb", "weekly", 0.5, datetime.timedelta(days=3))])
        quota_runs.refresh_quota(self.state, self.cfg, root=self.adapters, now=NOW)
        pick = quota_runs.quota_pick(self.state, self.cfg, "implement", now=NOW)
        self.assertEqual(pick["pool"], "pb")
        self.assertEqual(pick["rejected"][0]["pool"], "pa")

    def test_status_view_has_surplus_reserve_and_stale(self):
        quota_runs.refresh_quota(self.state, self.cfg, root=self.adapters, now=NOW)
        st = quota_runs.quota_status(self.state, self.cfg, now=NOW)
        self.assertFalse(st["refreshed"])
        self.assertEqual(st["pools"]["pa"]["reserve_weekly"], 0.1)
        self.assertAlmostEqual(st["pools"]["pa"]["pace_surplus"], 0.9 - 0.1 - 3 / 7, places=4)
        self.assertFalse(st["pools"]["pa"]["stale"])
        late = quota_runs.quota_status(self.state, self.cfg, now=NOW + datetime.timedelta(hours=2))
        self.assertTrue(late["pools"]["pa"]["stale"] and late["snapshot_stale"])
        # stale but the reset is still ahead: the reading is an upper bound and keeps scoring
        self.assertAlmostEqual(late["pools"]["pa"]["pace_surplus"], 0.9 - 0.1 - (3 - 2 / 24) / 7, places=4)

    def test_status_exposes_circuit_breaker_from_env_health(self):
        import env_health

        cfg = copy.deepcopy(self.cfg)
        cfg["preflight"] = {"enabled": True, "backoff_min": [5, 60], "owner_after_min": 60}
        quota_runs.refresh_quota(self.state, cfg, root=self.adapters, now=NOW)
        healthy = quota_runs.quota_status(self.state, cfg, now=NOW)
        self.assertIsNone(healthy["pools"]["pa"]["circuit_breaker"])
        self.assertIsNone(healthy["pools"]["pb"]["circuit_breaker"])

        env_health.report(self.state, "pool:pa", "config", "billing_error", "run", NOW, cfg)
        tripped = quota_runs.quota_status(self.state, cfg, now=NOW + datetime.timedelta(minutes=2))
        cb = tripped["pools"]["pa"]["circuit_breaker"]
        self.assertIsInstance(cb, dict)
        self.assertTrue(cb["open"])
        self.assertEqual((cb["kind"], cb["cause"], cb["source"], cb["failures"]), ("config", "billing_error", "run", 1))
        self.assertEqual(cb["until"], iso(NOW + datetime.timedelta(minutes=5)))
        self.assertIsNone(tripped["pools"]["pb"]["circuit_breaker"])

        # Expired backoff clears circuit_breaker back to None.
        expired = quota_runs.quota_status(self.state, cfg, now=NOW + datetime.timedelta(minutes=6))
        self.assertIsNone(expired["pools"]["pa"]["circuit_breaker"])

        # Disabled preflight reports None even while record is on disk.
        disabled_cfg = {**cfg, "preflight": {"enabled": False}}
        disabled = quota_runs.quota_status(self.state, disabled_cfg, now=NOW + datetime.timedelta(minutes=2))
        self.assertIsNone(disabled["pools"]["pa"]["circuit_breaker"])


class CliTest(Base):
    def setUp(self):
        super().setUp()
        profile = self.home / ".loome" / "local" / "environment.json"
        profile.parent.mkdir(parents=True)
        sched = copy.deepcopy(self.cfg)
        profile.write_text(json.dumps({"env": "t", "delivery": {"scheduling": sched}}))
        # The CLI runs in a subprocess on the real clock, so its fixture must be dated relative to now,
        # not to the fixed NOW (otherwise the weekly windows reset and the pick depends on the date).
        now = datetime.datetime.now(UTC).replace(microsecond=0)
        self.set_quota([bucket("pa", "weekly", 0.9, datetime.timedelta(days=3), read_at=now, base=now),
                        bucket("pb", "weekly", 0.5, datetime.timedelta(days=3), read_at=now, base=now)])
        self.env = {**os.environ, "LOOME_STATE_ROOT": str(self.state), "LOOME_ADAPTERS_ROOT": str(self.adapters)}

    def cli(self, *args):
        proc = subprocess.run([sys.executable, "-B", str(DELIVERY), *args], capture_output=True, text=True,
                              env=self.env, cwd=self.tmp)
        return proc.returncode, json.loads(proc.stdout)

    def tree(self):
        return sorted((str(p), p.stat().st_mtime_ns) for p in self.state.rglob("*"))

    def test_quota_status_without_refresh_writes_nothing(self):
        before = self.tree()
        code, env = self.cli("quota", "status")
        self.assertEqual(code, 0, env)
        self.assertTrue(env["data"]["snapshot_stale"])
        self.assertEqual(self.tree(), before)
        code, env = self.cli("quota", "status", "--refresh")
        self.assertEqual(code, 0, env)
        self.assertTrue(quota_runs.snapshot_path(self.state).exists())
        before = self.tree()
        self.cli("quota", "status")
        self.cli("quota", "pick", "--task-type", "review", "--impl-host", "hosta")
        self.assertEqual(self.tree(), before)

    def test_read_only_commands_do_not_migrate_or_create_files(self):
        path = self.state / "workflow" / "runs.db"
        path.parent.mkdir(parents=True)
        conn = sqlite3.connect(path)
        conn.executescript(V1_DDL)
        conn.commit()
        conn.close()
        before = self.tree()
        for argv in (("run", "list"), ("run", "resume-due", "--dry-run"), ("quota", "status"),
                     ("quota", "pick", "--task-type", "implement")):
            code, env = self.cli(*argv)
            self.assertEqual(code, 0, (argv, env))
        self.assertEqual(self.tree(), before)
        self.assertFalse((self.state / "scheduling").exists())
        conn = sqlite3.connect(path)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 0)  # still unmigrated
        conn.close()

    def test_timer_template_round_trip(self):
        """[IT-5c37d79f] Only an explicit model task is dispatched from the two OS templates."""
        self.init_timer_repo()
        doc = (Path(__file__).resolve().parents[2] / "core/delivery-workflow/README.md").read_text()
        doc = doc.split("## Scheduled model tasks", 1)[1]
        job = plistlib.loads(doc.split("```xml\n", 1)[1].split("```")[0].encode())
        cron = shlex.split(doc.split("```cron\n", 1)[1].split("```")[0].split(" ", 5)[5])
        self.assertEqual(cron[:3], ["cd", job["WorkingDirectory"], "&&"])
        self.assertEqual(job["ProgramArguments"], cron[3:])
        paths = {"/path/to/python3": sys.executable, "/path/to/delivery.py": str(DELIVERY),
                 "/path/to/project": str(self.work), "/path/to/prompt.txt": str(self.prompt)}
        args = [paths.get(a, a) for a in cron[3:]]
        self.assertEqual(args[:5], [sys.executable, "-B", str(DELIVERY), "run", "start"])
        proc = subprocess.run(args, capture_output=True, text=True, env=self.env, cwd=self.work)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(self.calls()[0]["prompt"], self.prompt.read_text())
        self.assertEqual(self.calls()[0]["host"], "hostb")
        timer = self.store().get_run(json.loads(proc.stdout)["data"]["run"]["run_id"])
        self.assertEqual(timer["kind"], "scheduled")

    def test_timer_results_are_private_bounded_and_visible_from_run_list(self):
        self.init_timer_repo()
        text = "Tests did not run. mail a@example.invalid token=bogus-secret /Users/fixture/a " + "abc " * 2000
        self.set_plan([{"out": {"text": text}}])
        args = ("run", "start", "--scheduled", "--task-type", "chore", "--cwd", str(self.work),
                "--prompt-file", str(self.prompt))
        code, result = self.cli(*args)
        self.assertEqual(code, 0, result)
        summary = result["data"]["run"]["last_result"]["text"]
        self.assertIn("Tests did not run", summary)
        self.assertLessEqual(len(summary), 4000)
        saved = self.store().get_run(result["data"]["run"]["run_id"])
        self.assertEqual(saved["branch"], "timer")
        self.assertEqual(self.cli("run", "list")[1]["data"]["runs"][0]["last_result"]["text"], summary)
        for private in ("a@example.invalid", "bogus-secret", "/Users/fixture"):
            self.assertNotIn(private, json.dumps(saved))
        output = self.work / "results"
        output.write_text("original")
        self.assertNotEqual(self.cli(*args, "--out", str(output))[0], 0)
        self.assertEqual(output.read_text(), "original")
        self.assertEqual(len(self.calls()), 1)

    def test_timer_cli_uses_the_chore_pool_and_an_independent_slot(self):
        self.init_timer_repo()
        self.store().open_background("busy", "implement")
        args = ("run", "start", "--scheduled", "--task-type", "chore", "--cwd", str(self.work),
                "--prompt-file", str(self.prompt))
        before = self.tree()
        code, reply = self.cli(*args, "--dry-run")
        self.assertEqual(code, 0, reply)
        self.assertEqual(self.tree(), before)
        self.assertEqual(reply["data"]["pool"], "pb")
        code, reply = self.cli(*args)
        self.assertEqual(code, 0, reply)
        self.assertTrue(reply["data"]["started"])
        row = self.store().get_run(reply["data"]["run"]["run_id"])
        self.assertEqual((row["kind"], row["status"]), ("scheduled", "ready"))
        self.assertEqual(self.store().count("background"), 1)
        self.assertTrue(row["start_args"]["dev_run"])
        self.assertEqual(len(self.calls()), 1)
        for conflict in (("--task-type", "implement"), ("--work-item", "WI-fixture")):
            self.assertNotEqual(self.cli(*args, *conflict)[0], 0)
        self.assertEqual(len(self.calls()), 1)

    def test_run_start_accepts_impl_host_and_write_flags(self):
        code, env = self.cli("run", "start", "--task-type", "review", "--impl-host", "hosta", "--cwd",
                             str(self.work), "--prompt-file", str(self.prompt), "--dry-run")
        self.assertEqual((code, env["data"]["host"]), (0, "hostb"))
        code, env = self.cli("run", "start", "--task-type", "review", "--cwd", str(self.work),
                             "--prompt-file", str(self.prompt), "--write", "--no-write", "--dry-run")
        self.assertEqual(code, 0)

    def test_pick_run_start_dry_run_and_list(self):
        self.cli("quota", "refresh")
        code, env = self.cli("quota", "pick", "--kind", "feature")
        self.assertEqual((code, env["data"]["pool"]), (0, "pa"))
        code, env = self.cli("run", "start", "--kind", "feature", "--cwd", str(self.work),
                             "--prompt-file", str(self.prompt), "--dry-run")
        self.assertEqual((code, env["data"]["dry_run"], env["data"]["host"]), (0, True, "hosta"))
        self.assertEqual(self.calls(), [])
        code, env = self.cli("run", "resume-due", "--dry-run")
        self.assertEqual((code, env["data"]["due"]), (0, []))
        self.assertEqual(self.cli("run", "list")[1]["data"], {"runs": []})
        code, env = self.cli("run", "start", "--cwd", str(self.work), "--prompt-file", str(self.prompt))
        self.assertEqual((code, env["error"]["code"]), (2, "usage"))

    def test_run_start_and_list_through_cli(self):
        self.set_plan([{"out": {"status": "quota", "session_id": "s9",
                                "resume_after": iso(datetime.datetime.now(UTC) + datetime.timedelta(hours=2))}}])
        code, env = self.cli("run", "start", "--task-type", "implement", "--cwd", str(self.work),
                             "--prompt-file", str(self.prompt))
        self.assertEqual(code, 0, env)
        code, env = self.cli("run", "list", "--status", "waiting")
        self.assertEqual([r["wait_reason"] for r in env["data"]["runs"]], ["quota"])


class SlotLimitTest(Base):
    """[AP-TICK.AC20-23] `run start` and `resume-due` hold the background slot limit (default 1)."""

    def occupy(self):
        self.store().open_background("busy", "implement", status="running")

    def test_timer_wrong_directory_or_changed_branch_refuses_to_launch(self):
        with self.assertRaises(quota_runs.QuotaRunsError):
            self.start(task_type="chore", scheduled=True)
        self.init_timer_repo()
        self.set_quota([bucket("pb", "5h", 0.0, datetime.timedelta(hours=1))])
        rid = self.start(task_type="chore", scheduled=True)["run"]["run_id"]
        subprocess.run(["git", "symbolic-ref", "HEAD", "refs/heads/other"], cwd=self.work, check=True)
        self.set_quota(HEALTHY)
        self.resume(NOW + datetime.timedelta(hours=2))
        self.assertEqual(self.store().get_run(rid)["error_code"], "head_moved")
        self.assertEqual(self.calls(), [])

    def test_timer_replaced_directory_same_branch_refuses_to_resume(self):
        self.init_timer_repo()
        self.set_plan([{"out": {"status": "quota", "session_id": "fake", "text": "limit",
                                "resume_after": iso(NOW + datetime.timedelta(hours=1))}}])
        rid = self.start(task_type="chore", scheduled=True)["run"]["run_id"]
        self.work.rename(self.tmp / "old")
        self.init_timer_repo()
        self.resume(NOW + datetime.timedelta(hours=2))
        self.assertEqual(self.store().get_run(rid)["status"], "manual")
        self.assertEqual(len(self.calls()), 1)

    def test_timer_resume_keeps_only_the_final_report(self):
        self.init_timer_repo()
        self.set_plan([{"out": {"status": "quota", "session_id": "fake", "text": "partial",
                                "resume_after": iso(NOW + datetime.timedelta(hours=1))}},
                       {"out": {"text": "Tests failed"}}])
        self.start(task_type="chore", scheduled=True)
        self.resume(NOW + datetime.timedelta(hours=2))
        row = quota_runs.list_runs(self.state)["runs"][0]
        self.assertEqual(row["last_result"]["text"], "Tests failed")
        self.assertEqual(row["status"], "ready")

    def test_timer_quota_resume_skips_a_blocked_development_queue(self):
        self.init_timer_repo()
        self.set_quota([bucket(pool, "5h", 0.0, datetime.timedelta(hours=1)) for pool in ("pa", "pb")])
        development = self.start()["run"]["run_id"]
        timer = self.start(task_type="chore", scheduled=True)["run"]["run_id"]
        self.occupy()
        self.set_quota(HEALTHY)
        self.resume(NOW + datetime.timedelta(hours=2))
        self.assertEqual(self.store().get_run(development)["status"], "waiting")
        self.assertEqual(self.store().get_run(timer)["status"], "ready")
        self.assertEqual(len(self.calls()), 1)

    def test_timer_slots_are_bounded_and_do_not_block_development(self):
        self.init_timer_repo()
        self.store().open_background("other", "chore", scheduled=True)
        timer = self.start(task_type="chore", scheduled=True)
        self.assertEqual(timer["queue_reason"], "no_slot")
        self.assertEqual(self.store().get_run(timer["run"]["run_id"])["kind"], "scheduled")
        self.assertTrue(self.start()["started"])
        self.assertEqual(len(self.calls()), 1)

    def test_ap_tick_ac20_run_start_stays_queued_without_a_free_slot(self):
        """[AP-TICK.AC20] no free slot: the row stays queued, nothing runs, then it starts once freed."""
        self.occupy()
        out = self.start()
        self.assertFalse(out["started"])
        self.assertEqual(out["queue_reason"], "no_slot")
        row = self.store().get_run(out["run"]["run_id"])
        self.assertEqual(row["status"], "queued")
        self.assertEqual(self.calls(), [])
        self.store().set_fields("busy", status="ready")
        self.assertTrue(self.start()["started"])

    def test_ap_tick_ac20_concurrent_starts_never_exceed_the_limit(self):
        """[AP-TICK.AC20] two simultaneous starts with one slot: one runs, one stays queued."""
        self.set_plan([{"sleep": 0.8, "out": {"text": "a"}}, {"sleep": 0.8, "out": {"text": "b"}}])
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.start())) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(r["started"] for r in results), [False, True])
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(sorted(r["status"] for r in self.store().list_runs()), ["queued", "ready"])

    def test_ap_tick_ac21_resume_due_without_a_slot_keeps_waiting_and_attempts(self):
        """[AP-TICK.AC21] a missing slot is not a failed resume."""
        rid = self.stop_for_quota(hours=1)["run"]["run_id"]
        before = self.store().get_run(rid)["attempts"]
        self.occupy()
        n = len(self.calls())
        out = self.resume(NOW + datetime.timedelta(hours=2))
        self.assertIsNone(out["resumed"])
        self.assertTrue(out["no_slot"])
        row = self.store().get_run(rid)
        self.assertEqual((row["status"], row["wait_reason"], row["attempts"]), ("waiting", "quota", before))
        self.assertEqual(len(self.calls()), n)
        self.store().set_fields("busy", status="ready")
        self.set_plan([{"out": {"text": "ok", "session_id": "sess-1"}}])
        self.assertIsNotNone(self.resume(NOW + datetime.timedelta(hours=2))["resumed"])
        self.assertEqual(self.store().get_run(rid)["attempts"], before + 1)

    def test_ap_tick_ac22_no_eligible_pool_waits_without_taking_a_slot(self):
        """[AP-TICK.AC22] waiting/quota with the earliest reset, even when every slot is taken."""
        self.occupy()
        self.set_quota([bucket("pa", "5h", 0.0, datetime.timedelta(hours=1)),
                        bucket("pb", "5h", 0.0, datetime.timedelta(hours=2))])
        out = self.start()
        row = self.store().get_run(out["run"]["run_id"])
        self.assertEqual((row["status"], row["wait_reason"]), ("waiting", "quota"))
        self.assertEqual(row["resume_after"], iso(NOW + datetime.timedelta(hours=1)))
        self.assertNotIn("queue_reason", out)

    def test_ap_tick_ac23_agent_pid_identity_and_dev_run_are_recorded(self):
        """[AP-TICK.AC23] [IT-0390db24.AC1] the row records pid_started_at and boot_time; background write run defaults sandbox=False and honours opt-in."""
        out = self.start(write_access=True)
        row = self.store().get_run(out["run"]["run_id"])
        self.assertTrue(row["pid"])
        self.assertTrue(row["start_args"]["dev_run"])
        self.assertFalse(row["start_args"]["sandbox"])
        req = quota_runs._start_request(row["start_args"], "p", None)
        self.assertTrue(req.restricted)
        self.assertFalse(req.sandbox)
        self.assertTrue(req.write_access)
        self.assertEqual(tuple(req.tools or ()), ())  # the adapter names the tools, not the core
        chat = quota_runs._start_request({"cwd": "/x", "dev_run": False, "sandbox": True}, "p", None)
        self.assertTrue(chat.restricted)
        self.assertFalse(chat.sandbox)

        # Pre-upgrade dev_run=True rows without `"sandbox"` keep sandbox=True so in-flight sessions do not downgrade.
        legacy = quota_runs._start_request({"cwd": "/x", "dev_run": True, "write_access": True}, "p", None)
        self.assertTrue(legacy.write_access and legacy.sandbox)

        # Non-dev write_access=True callers stay sandboxed unless explicitly opted out.
        non_dev_write = quota_runs._start_request({"cwd": "/x", "dev_run": False, "write_access": True}, "p", None)
        self.assertTrue(non_dev_write.write_access and non_dev_write.sandbox)
        non_dev_opt_out = quota_runs._start_request(
            {"cwd": "/x", "dev_run": False, "write_access": True, "sandbox": False}, "p", None)
        self.assertTrue(non_dev_opt_out.write_access and not non_dev_opt_out.sandbox)

        # Explicit opt-in via autopilot.json enables sandbox for dev runs, never for read-only runs.
        (self.state / "config").mkdir(exist_ok=True)
        (self.state / "config" / "autopilot.json").write_text(json.dumps({"sandbox": True}))
        out_sbx = self.start(write_access=True)
        row_sbx = self.store().get_run(out_sbx["run"]["run_id"])
        self.assertTrue(row_sbx["start_args"]["sandbox"])
        req_sbx = quota_runs._start_request(row_sbx["start_args"], "p", None)
        self.assertTrue(req_sbx.sandbox and req_sbx.write_access)

        out_ro = self.start(task_type="review", write_access=False)
        row_ro = self.store().get_run(out_ro["run"]["run_id"])
        self.assertFalse(row_ro["start_args"]["dev_run"])
        self.assertFalse(row_ro["start_args"]["sandbox"])
        req_ro = quota_runs._start_request(row_ro["start_args"], "p", None)
        self.assertFalse(req_ro.sandbox)
        self.assertFalse(req_ro.write_access)

        # Corrupt / invalid autopilot.json fails closed on dev runs instead of silently disabling sandbox.
        (self.state / "config" / "autopilot.json").write_text("{corrupt")
        with self.assertRaises(quota_runs.QuotaRunsError) as cm:
            self.start(write_access=True)
        self.assertEqual(cm.exception.code, "invalid")
        (self.state / "config" / "autopilot.json").write_text(json.dumps({"sandbox": "yes"}))
        with self.assertRaises(quota_runs.QuotaRunsError):
            self.start(write_access=True)


class BackgroundWorkspaceTest(Base):
    """IT-5c37d79f: a delayed launch or a replacement host must still target the original directory."""

    def move_branch(self):
        subprocess.run(["git", "symbolic-ref", "HEAD", "refs/heads/other"], cwd=self.work, check=True)

    def wait(self):
        self.set_quota([bucket(p, "5h", 0, datetime.timedelta(hours=1)) for p in ("pa", "pb")])
        rid = self.start()["run"]["run_id"]
        self.set_quota(HEALTHY)
        return rid

    def assert_blocked(self, rid, code):
        with mock.patch.object(quota_runs, "_execute", return_value=RunnerResult("done")) as launch:
            self.resume(NOW + datetime.timedelta(hours=2))
            launch.assert_not_called()
        row = self.store().get_run(rid)
        self.assertEqual((row["status"], row["error_code"]), ("manual", code))

    def _change_during_probe(self, *, scheduled=False, deferred=False):
        self.init_timer_repo()
        self.cfg["task_types"]["chore"] = ["pa", "pb"]
        if deferred:
            self.set_quota([bucket(p, "5h", 0, datetime.timedelta(hours=1)) for p in ("pa", "pb")])
            rid = self.start(scheduled=scheduled, task_type="chore")["run"]["run_id"]
            self.set_quota(HEALTHY)
        refresh = quota_runs.ensure_snapshot

        def mutate(*args, **kwargs):
            self.move_branch()
            return refresh(*args, **kwargs)

        with mock.patch.object(quota_runs, "ensure_snapshot", side_effect=mutate), \
                mock.patch.object(quota_runs, "_execute", return_value=RunnerResult("done")) as launch:
            if deferred:
                self.resume(NOW + datetime.timedelta(hours=2))
            else:
                rid = self.start(scheduled=scheduled, task_type="chore")["run"]["run_id"]
            launch.assert_not_called()
        row = self.store().get_run(rid)
        self.assertEqual((row["status"], row["error_code"]), ("manual", "head_moved"))

    def test_unmanaged_timer_never_offers_to_remove_the_project(self):
        import autopilot
        self.init_timer_repo()
        self.set_plan([{"out": {"status": "failed"}}])
        rid = self.start(task_type="chore", scheduled=True)["run"]["run_id"]
        row = self.store().get_run(rid)
        items = autopilot._Items(self.state, {}, NOW)
        with mock.patch.object(items, "ask_human", side_effect=lambda **kw: kw):
            notice = items.h6(row, "head_moved")
        self.assertEqual(notice["choices"], [autopilot.KEEP_FOLDER])
        self.assertEqual(notice["recommended"], autopilot.KEEP_FOLDER)
        self.assertNotIn(autopilot.SAVE_AND_REMOVE, notice["body"])

    def test_new_background_checks_branch_after_probe(self):
        self._change_during_probe()

    def test_new_timer_checks_branch_after_probe(self):
        self._change_during_probe(scheduled=True)

    def test_deferred_timer_checks_branch_after_probe(self):
        self._change_during_probe(scheduled=True, deferred=True)

    def test_timer_rechecks_branch_after_rejection(self):
        self.init_timer_repo()
        self.cfg["task_types"]["chore"] = ["pa", "pb"]

        def reject(*args):
            self.move_branch()
            return RunnerResult("", status="failed", error_code="billing_error")

        with mock.patch.object(quota_runs, "_execute", side_effect=reject) as launch:
            result = self.start(scheduled=True, task_type="chore")
        self.assertEqual(launch.call_count, 1)
        self.assertEqual(result["run"]["status"], "manual")
        self.assertEqual(result["run"]["pool"], "pa")

    def test_quota_refresh_cannot_hide_a_branch_change(self):
        self.init_timer_repo()
        rid = self.wait()
        refresh = quota_runs.ensure_snapshot

        def mutate(*args, **kw):
            self.move_branch()
            return refresh(*args, **kw)

        with mock.patch.object(quota_runs, "ensure_snapshot", side_effect=mutate):
            self.assert_blocked(rid, "head_moved")

    def test_legacy_checkout_without_branch_cannot_auto_launch(self):
        self.init_timer_repo()
        rid = self.wait()
        args = self.store().get_run(rid)["start_args"]
        args.pop("directory_id", None)
        self.store().set_fields(rid, branch=None, start_args=args)
        self.assert_blocked(rid, "head_unreadable")

    def test_deferred_launch_rechecks_branch(self):
        self.init_timer_repo()
        rid = self.wait()
        self.move_branch()
        self.assert_blocked(rid, "head_moved")

    def test_restart_in_replacement_repo_on_same_branch_is_blocked(self):
        self.init_timer_repo()
        rid = self.wait()
        self.work.rename(self.tmp / "old")
        self.init_timer_repo()
        self.assert_blocked(rid, "head_unreadable")

    def test_replacement_even_outside_git_is_blocked(self):
        rid = self.wait()
        self.work.rename(self.tmp / "old")
        self.work.mkdir()
        self.assert_blocked(rid, "head_unreadable")

    def test_previously_plain_directory_cannot_become_a_checkout(self):
        rid = self.wait()
        self.init_timer_repo()
        self.assert_blocked(rid, "head_unreadable")

    def detach(self):
        self.init_timer_repo()
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "-q", "--allow-empty", "-m", "test"], cwd=self.work, check=True)
        subprocess.run(["git", "checkout", "-q", "--detach"], cwd=self.work, check=True)

    def test_only_the_initial_direct_read_can_use_a_stable_detached_head(self):
        self.detach()
        result = self.start(task_type="review", write_access=False)
        self.assertEqual(result["run"]["status"], "ready")
        with mock.patch.object(quota_runs, "_execute", return_value=RunnerResult("", status="quota")) as run:
            rejected = self.start(task_type="review", write_access=False)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(rejected["run"]["status"], "manual")

    def test_detached_direct_write_requires_a_fresh_standalone_launch(self):
        self.detach()
        result = self.start(pool="pa")
        self.assertEqual(result["run"]["status"], "ready")
        self.assertEqual(self.start(work_item="WI-1")["run"]["status"], "manual")
        self.assertEqual(len(self.calls()), 1)

    def test_detached_launch_must_still_target_the_same_commit(self):
        self.detach()
        refresh = quota_runs.ensure_snapshot

        def change_revision(*args, **kwargs):
            subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                            "commit", "-q", "--allow-empty", "-m", "other"], cwd=self.work, check=True)
            return refresh(*args, **kwargs)

        with mock.patch.object(quota_runs, "ensure_snapshot", side_effect=change_revision):
            for task in ("review", "implement"):
                result = self.start(task_type=task)
                self.assertEqual((result["run"]["status"], self.calls()), ("manual", []))

    def test_detached_head_is_not_a_plain_directory(self):
        self.detach()
        self.assert_blocked(self.wait(), "head_unreadable")

    def test_quota_switch_rechecks_real_branch(self):
        self.init_timer_repo()
        rid = self.stop_for_quota()["run"]["run_id"]
        self.move_branch()
        self.resume(NOW)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.store().get_run(rid)["error_code"], "head_moved")

    def test_startup_switch_refuses_new_branch(self):
        self.init_timer_repo()

        def reject(*args):
            self.move_branch()
            return RunnerResult("", status="failed", error_code="billing_error")

        with mock.patch.object(quota_runs, "_execute", side_effect=reject) as launch:
            result = self.start()
        self.assertEqual(launch.call_count, 1)
        self.assertEqual(result["run"]["status"], "manual")
        self.assertEqual(result["run"]["pool"], "pa")

    def test_queued_launch_rechecks_branch_before_adoption(self):
        self.init_timer_repo()
        with mock.patch.object(quota_runs.slots, "claim", return_value=False):
            rid = self.start()["run"]["run_id"]
        store = self.store()
        row = store.get_run(rid)
        store.transition(rid, ["queued"], "running", pid=None)
        self.move_branch()
        with self.assertRaises(quota_runs.QuotaRunsError):
            self.start(run_id=rid, nonce=quota_runs._nonce_of(row))
        self.assertEqual((store.get_run(rid)["status"], self.calls()), ("manual", []))

    def test_plain_directory_still_launches_after_wait(self):
        rid = self.wait()
        self.resume(NOW + datetime.timedelta(hours=2))
        self.assertEqual((self.store().get_run(rid)["status"], len(self.calls())), ("ready", 1))


class AdoptionTest(Base):
    """[AP-TICK.AC24-28] the tick claims a row and launches `run start|resume` with a nonce."""

    def claimed(self, run_id="run-a", nonce="n1", session=None, **fields):
        self.store().create_run(run_id, kind="background", status="running", task_type="implement",
                                start_args={"autopilot": {"nonce": nonce}, "cwd": str(self.work),
                                              "prompt_file": str(self.prompt), "task_type": "implement"}, **fields)
        if session:
            self.store().record_session(run_id, session_id=session)
        return run_id

    def test_unpinned_crash_restarts_on_eligible_pool_in_fresh_session(self):
        """[IN-06c86386.AC1] A sessionless crash can move to the available host."""
        self.init_timer_repo()
        self.work = self.work.resolve()
        rid = self.claimed(host="hosta", pool="pa", model="m-a", worktree=str(self.work),
                           branch="timer")
        self.cfg["pools"]["pa"]["enabled"] = False
        self.set_plan([{"out": {"text": "recovered", "session_id": "new-session"}}])
        out = self.start(run_id=rid, nonce="n1", write_access=False)
        self.assertTrue(out["started"])
        call, = self.calls()
        self.assertEqual((call["host"], call["resume"]), ("hostb", "-"))
        row = self.store().get_run(rid)
        self.assertEqual((row["session_id"], row["pool"], row["status"]), ("new-session", "pb", "ready"))
        self.assertFalse(row["start_args"]["write_access"])

    def test_ap_tick_ac24_start_run_adopts_a_claimed_row_once(self):
        """[AP-TICK.AC24] a matching nonce adopts the row, records the launcher, runs it and ends it `ready`."""
        rid = self.claimed()
        out = self.start(run_id=rid, nonce="n1")
        self.assertTrue(out["started"])
        row = self.store().get_run(rid)
        self.assertEqual(row["status"], "ready")
        launcher = row["start_args"]["autopilot"]["launcher"]
        self.assertEqual(launcher["pid"], os.getpid())
        self.assertEqual(len(self.calls()), 1)

    def test_ap_tick_ac24_wrong_nonce_or_second_launcher_never_runs_or_fails_the_row(self):
        """[AP-TICK.AC24] a launcher without the row's nonce raises and leaves the row exactly as it was."""
        rid = self.claimed()
        with self.assertRaises(quota_runs.QuotaRunsError):
            self.start(run_id=rid, nonce="other")
        with self.assertRaises(quota_runs.QuotaRunsError):
            self.start(run_id=rid, nonce=None)
        self.assertEqual(self.store().get_run(rid)["status"], "running")
        self.assertEqual(self.calls(), [])
        # the pid slot is taken: a second launcher with the right nonce cannot adopt again
        self.store().adopt(rid, "n1", pid=os.getpid())
        with self.assertRaises(quota_runs.QuotaRunsError):
            self.start(run_id=rid, nonce="n1")
        self.assertEqual(self.store().get_run(rid)["status"], "running")
        self.assertEqual(self.calls(), [])

    def test_ap_tick_ac25_a_replaced_run_cannot_overwrite_the_newer_state(self):
        """[AP-TICK.AC25] when the tick re-claimed the row (new nonce) mid-run, the old process's result is dropped."""
        rid = self.claimed()
        self.set_plan([{"sleep": 0.6, "out": {"text": "late"}}])
        results = []
        t = threading.Thread(target=lambda: results.append(self.start(run_id=rid, nonce="n1")))
        t.start()
        for _ in range(100):  # wait until the launcher adopted the row
            if self.store().get_run(rid)["pid"] or self.store().get_run(rid)["start_args"]["autopilot"].get("launcher"):
                break
            time.sleep(0.02)
        sa = self.store().get_run(rid)["start_args"]
        sa["autopilot"]["nonce"] = "n2"
        self.store().set_fields(rid, start_args=sa)
        t.join()
        self.assertEqual(self.store().get_run(rid)["status"], "running")  # the newer claim stands

    def test_ap_tick_ac26_resume_run_adopts_and_resumes_the_session(self):
        """[AP-TICK.AC26] resume_run needs the nonce; it continues the recorded session with the prompt."""
        rid = self.claimed(session="sess-9", host="hosta", pool="pa", model="m-a")
        pfile = self.tmp / "resume.md"
        pfile.write_text("carry on")
        with self.assertRaises(quota_runs.QuotaRunsError):
            quota_runs.resume_run(self.state, self.cfg, rid, str(pfile), nonce="bad", root=self.adapters)
        self.set_plan([{"out": {"text": "done", "session_id": "sess-9"}}])
        out = quota_runs.resume_run(self.state, self.cfg, rid, str(pfile), nonce="n1", now=NOW,
                                    rng=random.Random(1), root=self.adapters)
        self.assertTrue(out["resumed"]["started"], out)
        self.assertEqual(self.store().get_run(rid)["status"], "ready")
        self.assertIn("carry on", json.dumps(self.calls()))

    def test_late_quota_failure_does_not_overwrite_a_stopped_run(self):
        """[IT-5c37d79f] A late result must not replace a terminal decision."""
        rid = self.claimed()
        self.store().transition(rid, ["running"], "manual", error_code="stopped")
        quota_runs._manual(self.store(), rid, "quota_gate", "n1")
        self.assertEqual(self.store().get_run(rid)["error_code"], "stopped")

    def test_resume_message_never_runs_disabled_host(self):
        """[IT-5c37d79f] A reply to an old run must respect the current allowlist."""
        rid = self.claimed(session="saved", host="hosta", pool="pa")
        self.cfg["pools"]["pa"]["enabled"] = False
        with mock.patch.object(quota_runs, "_execute", return_value=RunnerResult("should not run")) as run:
            result = quota_runs.resume_run(self.state, self.cfg, rid, str(self.prompt), nonce="n1",
                                           now=NOW, root=self.adapters)
        run.assert_not_called()
        self.assertEqual(result["resumed"]["error"], "pool_disabled")
        self.assertEqual(self.store().get_run(rid)["status"], "manual")

    def test_ap_tick_ac27_cli_run_id_and_nonce_flow_through_delivery(self):
        """[AP-TICK.AC27] `run start --run-id --nonce` and `run resume` parse and reject a bad claim with a usage error."""
        env = {**os.environ, "LOOME_STATE_ROOT": str(self.state), "PYTHONDONTWRITEBYTECODE": "1"}
        for argv in (["run", "start", "--run-id", "run-x", "--nonce", "z", "--task-type", "implement",
                      "--cwd", str(self.work), "--prompt-file", str(self.prompt)],
                     ["run", "resume", "--run-id", "run-x", "--nonce", "z", "--prompt-file", str(self.prompt)]):
            proc = subprocess.run([sys.executable, "-B", str(DELIVERY), *argv], capture_output=True, text=True,
                                  env=env, cwd=str(self.tmp))
            body = json.loads(proc.stdout)
            self.assertFalse(body["ok"], proc.stdout)
            self.assertEqual(body["error"]["code"], "usage", proc.stdout)

    def test_ap_tick_ac34_superseded_process_cannot_write_pid_session_or_manual(self):
        """[AP-TICK.AC34] pid, session and manual writes are guarded by the launch nonce and the row status."""
        rid = self.claimed()
        with mock.patch.object(quota_runs.os, "killpg") as killpg:  # the refused writer ends its own agent group
            quota_runs._on_pid_for(self.store(), rid, "stale")(os.getpid())
        killpg.assert_called_once_with(os.getpid(), quota_runs.signal.SIGKILL)
        self.store().record_session(rid, session_id="x", nonce="stale")
        quota_runs._manual(self.store(), rid, "boom", "stale")
        row = self.store().get_run(rid)
        self.assertEqual((row["status"], row["pid"], row["session_id"]), ("running", None, None))
        with mock.patch.object(quota_runs.os, "killpg") as killpg:
            quota_runs._on_pid_for(self.store(), rid, "n1")(os.getpid())
        killpg.assert_not_called()
        self.assertEqual(self.store().get_run(rid)["pid"], os.getpid())
        # a non-running row is only moved from the status it was read in
        self.store().create_run("w1", kind="background", status="waiting", wait_reason="quota")
        self.store().transition("w1", ["waiting"], "waiting")  # no-op: quota rows are excluded
        quota_runs._manual(self.store(), "w1", "quota_attempts")
        self.assertEqual(self.store().get_run("w1")["status"], "manual")

    def test_ap_tick_ac28_tick_and_resume_due_race_on_a_quota_row(self):
        """[AP-TICK.AC28] a quota-waiting row is quota_runs' alone: the tick's own transitions skip it."""
        rid = self.stop_for_quota(hours=1)["run"]["run_id"]
        self.assertFalse(self.store().transition(rid, ["waiting"], "queued", wait_reason=None))
        self.assertFalse(self.store().transition(rid, ["waiting"], "manual"))
        row = self.store().get_run(rid)
        self.assertEqual((row["status"], row["wait_reason"]), ("waiting", "quota"))
        out = self.resume(NOW + datetime.timedelta(hours=2))
        self.assertIsNotNone(out["resumed"])

    def test_task_models_pick_model_per_task_type_and_on_failover(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["pools"]["pa"]["task_models"] = {"implement": "m-impl", "review": "m-rev"}
        cfg["pools"]["pb"]["task_models"] = {"implement": "m-b-impl", "review": "m-b-rev"}
        # Dry-run picks task_models[task_type], falling back to pool.model when absent.
        self.assertEqual(
            quota_runs.start_run(self.state, cfg, task_type="implement", pool="pa", cwd=str(self.work),
                                 prompt_file=str(self.prompt), dry_run=True, now=NOW, root=self.adapters)["model"],
            "m-impl",
        )
        self.assertEqual(
            quota_runs.start_run(self.state, cfg, task_type="review", pool="pa", cwd=str(self.work),
                                 prompt_file=str(self.prompt), dry_run=True, now=NOW, root=self.adapters)["model"],
            "m-rev",
        )
        self.assertEqual(
            quota_runs.start_run(self.state, cfg, task_type="chore", pool="pa", cwd=str(self.work),
                                 prompt_file=str(self.prompt), dry_run=True, now=NOW, root=self.adapters)["model"],
            "m-a",
        )
        # Failover to pb uses pb's task_models for the same task_type.
        self.set_plan([
            {"out": {"text": "", "status": "quota", "is_error": True}},
            {"out": {"text": "done on pb", "session_id": "s-pb"}},
        ])
        out = quota_runs.start_run(self.state, cfg, task_type="review", cwd=str(self.work),
                                   prompt_file=str(self.prompt), now=NOW, rng=random.Random(1), root=self.adapters)
        self.assertTrue(out["started"], out)
        self.assertEqual(out["pool"], "pb")
        self.assertEqual(out["model"], "m-b-rev")
        self.assertEqual([c["model"] for c in self.calls()], ["m-rev", "m-b-rev"])

    def test_task_models_apply_on_deferred_start_and_quota_handoff_not_same_host_resume(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["pools"]["pa"]["task_models"] = {"implement": "m-a-impl", "review": "m-a-rev"}
        cfg["pools"]["pb"]["task_models"] = {"implement": "m-b-impl", "review": "m-b-rev"}

        # (a) Waiting run that never started (host=None, pool=None) selects pa.task_models["review"] on resume_due.
        snap = {"schema": 1, "refreshed_at": iso(NOW), "buckets": [
            {"pool": "pa", "window": "5h", "remaining_fraction": 0.0,
             "reset_at": iso(NOW + datetime.timedelta(hours=1)), "source": "t", "read_at": iso(NOW)},
            {"pool": "pb", "window": "5h", "remaining_fraction": 0.0,
             "reset_at": iso(NOW + datetime.timedelta(hours=2)), "source": "t", "read_at": iso(NOW)},
        ], "errors": {}}
        quota_runs.sched_dir(self.state).mkdir(parents=True, exist_ok=True)
        quota_runs.snapshot_path(self.state).write_text(json.dumps(snap), encoding="utf-8")
        waited = quota_runs.start_run(self.state, cfg, task_type="review", cwd=str(self.work),
                                      prompt_file=str(self.prompt), now=NOW, rng=random.Random(1), root=self.adapters)
        self.assertFalse(waited["started"])
        rid_deferred = waited["run"]["run_id"]
        self.assertIsNone(self.store().get_run(rid_deferred)["host"])
        self.set_plan([{"out": {"text": "deferred done", "session_id": "s-def"}}])
        later = NOW + datetime.timedelta(hours=2)
        res_def = quota_runs.resume_due(self.state, cfg, now=later, rng=random.Random(1), root=self.adapters)
        self.assertTrue(res_def["resumed"]["started"], res_def)
        self.assertEqual(self.store().get_run(rid_deferred)["model"], "m-a-rev")
        self.assertEqual(self.calls()[-1]["model"], "m-a-rev")

        # (b) Quota-stopped run on pa switches to pb via resume_due and picks pb.task_models["review"].
        snap_pa_wins = {"schema": 1, "refreshed_at": iso(later), "buckets": [
            {"pool": "pa", "window": "weekly", "remaining_fraction": 0.9,
             "reset_at": iso(later + datetime.timedelta(days=1)), "source": "t", "read_at": iso(later)},
            {"pool": "pb", "window": "weekly", "remaining_fraction": 0.5,
             "reset_at": iso(later + datetime.timedelta(days=5)), "source": "t", "read_at": iso(later)},
        ], "errors": {}}
        quota_runs.snapshot_path(self.state).write_text(json.dumps(snap_pa_wins), encoding="utf-8")
        self.set_plan([
            {"out": {"text": "halfway", "session_id": "s-pa", "status": "quota", "is_error": True,
                     "resume_after": iso(later + datetime.timedelta(hours=3))}},
            {"out": {"text": "finished on pb", "session_id": "s-pb-2"}},
        ])
        stopped = quota_runs.start_run(self.state, cfg, task_type="review", cwd=str(self.work),
                                       prompt_file=str(self.prompt), now=later, rng=random.Random(1),
                                       root=self.adapters)
        rid_switch = stopped["run"]["run_id"]
        self.assertEqual((stopped["run"]["status"], stopped["run"]["pool"], stopped["run"]["model"]),
                         ("waiting", "pa", "m-a-rev"))
        res_switch = quota_runs.resume_due(self.state, cfg, now=later + datetime.timedelta(minutes=5),
                                           rng=random.Random(1), root=self.adapters)
        self.assertTrue(res_switch["resumed"]["started"], res_switch)
        row_switch = self.store().get_run(rid_switch)
        self.assertEqual((row_switch["pool"], row_switch["model"]), ("pb", "m-b-rev"))
        self.assertEqual(self.calls()[-1]["model"], "m-b-rev")

        # (c) Same-host resume preserves the run's original model even if task_models changed later.
        cfg_changed = copy.deepcopy(cfg)
        cfg_changed["pools"]["pa"]["task_models"]["review"] = "m-a-new-rev"
        rid_same = self.claimed(session="s-keep", host="hosta", pool="pa", model="m-a-old-rev")
        self.set_plan([{"out": {"text": "continued", "session_id": "s-keep"}}])
        res_same = quota_runs.resume_run(self.state, cfg_changed, rid_same, str(self.prompt), nonce="n1",
                                         now=later, rng=random.Random(1), root=self.adapters)
        self.assertTrue(res_same["resumed"]["started"], res_same)
        self.assertEqual(self.calls()[-1]["model"], "m-a-old-rev")

    def test_scheduling_parse_ignores_non_string_timestamps(self):
        for bad in (None, "", 123, 45.6, True, ["2026-12-22T00:00:00Z"], {"until": "2026-12-22T00:00:00Z"}):
            with self.subTest(bad=bad):
                self.assertIsNone(scheduling._parse(bad))
        # pool_summary with a malformed non-string circuit-breaker `until` does not raise.
        summary = scheduling.pool_summary(
            "pa", [], self.cfg, now=NOW,
            health={"pool:pa": {"until": 9999999999, "kind": "transient", "cause": "network"}},
        )
        self.assertIsNone(summary["circuit_breaker"])

    def test_multi_repo_workspace_code_and_adopt(self):
        import autopilot
        parent = (self.tmp / "multi-ws").resolve()
        parent.mkdir()
        entries = []
        for name in ("ra", "rb"):
            r = self.tmp / f"src-{name}"
            r.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
            (r / "f.txt").write_text("x", encoding="utf-8")
            subprocess.run(["git", "-C", str(r), "-c", "user.name=t", "-c", "user.email=t@e.invalid",
                            "add", "."], check=True)
            subprocess.run(["git", "-C", str(r), "-c", "user.name=t", "-c", "user.email=t@e.invalid",
                            "commit", "-q", "-m", "init"], check=True)
            c = parent / name
            subprocess.run(["git", "clone", "-q", str(r), str(c)], check=True)
            subprocess.run(["git", "-C", str(c), "checkout", "-q", "-b", "autopilot/IN-M"], check=True)
            entries.append({"name": name, "repo": str(r), "clone": str(c), "base": "HEAD", "branch": "autopilot/IN-M"})

        self.store().create_run(
            "run-multi", kind="background", status="running", task_type="implement", work_item_ref="WI-M",
            worktree=str(parent), branch="autopilot/IN-M",
            start_args={"autopilot": {"nonce": "nm", "repos": entries}, "cwd": str(parent),
                        "directory_id": autopilot._directory_id(parent),
                        "prompt_file": str(self.prompt), "task_type": "implement"},
        )
        self.set_plan([{"out": {"text": "done", "session_id": "s-multi"}}])
        out = quota_runs.start_run(
            self.state, self.cfg, task_type="implement", cwd=str(parent), prompt_file=str(self.prompt),
            run_id="run-multi", nonce="nm", work_item="WI-M", now=NOW, rng=random.Random(1), root=self.adapters,
        )
        self.assertTrue(out["started"])
        row = self.store().get_run("run-multi")
        self.assertNotIn("plain_directory", row["start_args"])
        self.assertIsNone(quota_runs._workspace_code(row))

        # Moving one clone's branch fails _workspace_code
        subprocess.run(["git", "-C", entries[1]["clone"], "checkout", "-q", "-b", "other"], check=True)
        self.assertEqual(quota_runs._workspace_code(row), "head_moved")


class SandboxIntegrationTest(Base):
    """[IT-0390db24.AC1] [IT-0390db24.AC2] End-to-end autopilot -> quota_runs -> real runner integration and legacy resume safety."""

    def _make_git_repo(self) -> Path:
        origin = self.tmp / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        repo = self.tmp / "project-repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.invalid"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
        (repo / "README.md").write_text("hi\n")
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
        subprocess.run(["git", "remote", "add", "origin", str(origin)], cwd=repo, check=True)
        subprocess.run(["git", "push", "-q", "-u", "origin", "main"], cwd=repo, check=True)
        return repo

    def test_legacy_dev_run_without_sandbox_resumes_sandboxed_across_resume_due_and_resume_run(self):
        """[IT-0390db24.AC1] A pre-upgrade dev_run=True row without 'sandbox' in start_args resumes with sandbox=True."""
        self.init_timer_repo()
        self.work = self.work.resolve()
        legacy_sa = {
            "cwd": str(self.work),
            "prompt_file": str(self.prompt),
            "task_type": "implement",
            "dev_run": True,
            "write_access": True,
            "autopilot": {"nonce": "n-legacy"},
        }
        self.store().open_background("run-legacy-due", "implement", host="hosta", pool="pa", model="m-a",
                                     worktree=str(self.work), branch="timer", status="waiting",
                                     wait_reason="quota", resume_after=iso(NOW - datetime.timedelta(minutes=5)),
                                     start_args=legacy_sa)
        self.store().record_session("run-legacy-due", session_id="sess-legacy-1")
        seen: list[RunnerRequest] = []

        def fake_exec(runner, req, on_pid):
            seen.append(req)
            return RunnerResult("ok", session_id="sess-legacy-1")

        with mock.patch.object(quota_runs, "_execute", side_effect=fake_exec):
            due_out = quota_runs.resume_due(self.state, self.cfg, now=NOW, rng=random.Random(1), root=self.adapters)
        self.assertTrue(due_out["resumed"]["started"], due_out)
        self.assertTrue(seen[0].sandbox and seen[0].write_access)

        self.store().create_run("run-legacy-msg", kind="background", status="running", task_type="implement",
                                host="hosta", pool="pa", model="m-a", worktree=str(self.work), branch="timer",
                                session_id="sess-legacy-2", start_args={**legacy_sa, "autopilot": {"nonce": "n-msg"}})
        with mock.patch.object(quota_runs, "_execute", side_effect=fake_exec):
            msg_out = quota_runs.resume_run(self.state, self.cfg, "run-legacy-msg", str(self.prompt),
                                            nonce="n-msg", now=NOW, rng=random.Random(1), root=self.adapters)
        self.assertTrue(msg_out["resumed"]["started"], msg_out)
        self.assertTrue(seen[1].sandbox and seen[1].write_access)

    def test_autopilot_tick_to_start_run_adoption_to_real_runner_argvs(self):
        """[IT-0390db24.AC1] [IT-0390db24.AC2] autopilot.json -> autopilot.tick (item, repro, scheduled) -> start_run adoption -> real ClaudeRunner/CodexRunner build_argv."""
        import autopilot
        from core.runner.registry import discover_runners

        repo = self._make_git_repo()
        real_runners = discover_runners(REPO / "adapters")
        claude_runner = real_runners["claude-code"]
        codex_runner = real_runners["codex"]
        real_cfg = copy.deepcopy(self.cfg)
        real_cfg["pools"] = {
            "pa": {"host": "claude-code", "primary": True, "reserve_weekly": 0.1, "model": "sonnet"},
            "pb": {"host": "codex", "model": "gpt-5"},
        }
        real_cfg["task_types"]["repro"] = ["pa", "pb"]
        snapshot_buckets = [
            bucket("pa", "weekly", 0.9, datetime.timedelta(days=3)),
            bucket("pb", "weekly", 0.5, datetime.timedelta(days=3)),
        ]
        sched_dir = quota_runs.sched_dir(self.state)
        sched_dir.mkdir(parents=True, exist_ok=True)
        quota_runs.snapshot_path(self.state).write_text(
            json.dumps({"schema": 1, "refreshed_at": iso(NOW), "buckets": snapshot_buckets, "errors": {}}))

        for sbx_opt_in in (False, True):
            with self.subTest(sandbox_opt_in=sbx_opt_in):
                sr = self.tmp / f"sr-{sbx_opt_in}"
                sr.mkdir()
                (sr / "config").mkdir()
                ap_cfg = {"enabled": True, "slots": {"background": 3, "scheduled": 1}}
                if sbx_opt_in:
                    ap_cfg["sandbox"] = True
                (sr / "config" / "autopilot.json").write_text(json.dumps(ap_cfg))
                sd = quota_runs.sched_dir(sr)
                sd.mkdir(parents=True, exist_ok=True)
                quota_runs.snapshot_path(sr).write_text(
                    json.dumps({"schema": 1, "refreshed_at": iso(NOW), "buckets": snapshot_buckets, "errors": {}}))

                # Seed a queued scheduled run alongside item + repro intake work.
                store = quota_runs.RunStore(quota_runs.db_path(sr))
                sched_wt = (self.tmp / f"sched-{sbx_opt_in}").resolve()
                subprocess.run(["git", "clone", "-q", str(repo), str(sched_wt)], check=True)
                sched_prompt = sr / "sched.md"
                sched_prompt.write_text("scheduled chore")
                store.open_background("run-sched-1", "chore", scheduled=True, worktree=str(sched_wt),
                                      branch=autopilot._git_branch(str(sched_wt)), status="queued",
                                      start_args={"cwd": str(sched_wt), "prompt_file": str(sched_prompt),
                                                  "directory_id": autopilot._directory_id(str(sched_wt)),
                                                  "task_type": "chore", "write_access": True})

                launched: list[tuple[list[str], str]] = []

                def fake_launcher(argv, run_id):
                    launched.append((argv, run_id))
                    return os.getpid()

                reader = mock.Mock()
                reader.read.return_value = {"disk_free": 200 * 1024 ** 3, "disk_total": 500 * 1024 ** 3,
                                            "compressed": 1 * 1024 ** 3, "ram": 32 * 1024 ** 3,
                                            "swap_used": 0, "pressure": "normal"}
                item = {"id": f"in-item-{sbx_opt_in}", "alias": f"IN-ITEM-{sbx_opt_in}", "kind": "feature",
                        "title": "impl", "repos": ["r1"]}
                repro = {"id": f"in-repro-{sbx_opt_in}", "alias": f"IN-REPRO-{sbx_opt_in}",
                         "title": "bug", "repos": ["r1"], "basis": "b1"}

                with mock.patch("autopilot.liveness.process_started_at", return_value=123), \
                        mock.patch("autopilot.liveness.boot_time", return_value=456):
                    tick_out = autopilot.tick(
                        sr, now=NOW, reader=reader, hitl_ctx={}, launcher=fake_launcher,
                        intake_ready=lambda: [item], intake_start=lambda _i, _k: None,
                        resolve_repo=lambda _n: repo, sched_cfg=real_cfg,
                        intake_repro_pending=lambda: [repro],
                    )
                self.assertEqual(len(launched), 3, tick_out)

                for argv, rid in launched:
                    row = store.get_run(rid)
                    self.assertIn("sandbox", row["start_args"])
                    self.assertIs(row["start_args"]["sandbox"], sbx_opt_in)
                    cwd = argv[argv.index("--cwd") + 1]
                    pfile = argv[argv.index("--prompt-file") + 1]
                    nonce = argv[argv.index("--nonce") + 1]
                    tt = argv[argv.index("--task-type") + 1] if "--task-type" in argv else None
                    kind = argv[argv.index("--kind") + 1] if "--kind" in argv else None
                    is_sched = "--scheduled" in argv

                    captured: list[tuple[object, RunnerRequest]] = []

                    def fake_exec(runner, req, on_pid):
                        captured.append((runner, req))
                        return RunnerResult("done", session_id=f"sess-{runner.host}")

                    for pool_name in ("pa", "pb"):
                        # Re-arm the running row's nonce/pid before second pool adoption check.
                        cur = store.get_run(rid)
                        if cur["status"] != "running":
                            sa = dict(cur["start_args"])
                            sa["autopilot"]["nonce"] = nonce
                            store.transition(rid, [cur["status"]], "running", pid=None,
                                             pid_started_at=None, boot_time=None, start_args=sa)
                        with mock.patch.object(quota_runs, "discover_runners", return_value=real_runners), \
                                mock.patch.object(quota_runs, "_execute", side_effect=fake_exec):
                            res = quota_runs.start_run(
                                sr, real_cfg, task_type=tt, kind=kind, cwd=cwd, prompt_file=pfile,
                                pool=pool_name, write_access=True, run_id=rid, nonce=nonce,
                                scheduled=is_sched, now=NOW, rng=random.Random(1),
                            )
                        self.assertTrue(res["started"], res)

                    self.assertEqual(len(captured), 2)
                    c_req = captured[0][1]
                    x_req = captured[1][1]
                    self.assertIs(c_req.sandbox, sbx_opt_in)
                    self.assertIs(x_req.sandbox, sbx_opt_in)
                    c_argv = claude_runner.build_argv(c_req, binary="claude")
                    x_argv = codex_runner.build_argv(x_req, binary="codex")
                    if sbx_opt_in:
                        self.assertIn("--restricted", c_argv)
                        self.assertEqual(c_argv[c_argv.index("--permission-mode") + 1], "dontAsk")
                        c_settings = json.loads(c_argv[c_argv.index("--settings") + 1])
                        self.assertIs(c_settings["sandbox"]["enabled"], True)
                        self.assertNotIn("hooks", c_settings)
                        self.assertEqual(x_argv[x_argv.index("--sandbox") + 1], "workspace-write")
                    else:
                        self.assertNotIn("--restricted", c_argv)
                        self.assertEqual(c_argv[c_argv.index("--permission-mode") + 1], "bypassPermissions")
                        c_settings = json.loads(c_argv[c_argv.index("--settings") + 1])
                        self.assertNotIn("sandbox", c_settings)
                        cmds = [h["command"] for e in c_settings["hooks"]["PreToolUse"] for h in e["hooks"]]
                        self.assertTrue(any("rm_guard.py" in c for c in cmds))
                        self.assertTrue(any("secret_guard.py" in c for c in cmds))
                        self.assertEqual(x_argv[x_argv.index("--sandbox") + 1], "danger-full-access")

    def test_crash_protection_execute_sets_nice_and_test_jobs_default(self):
        """[D-9d1085dc] _execute defaults LOOME_TEST_JOBS=4 and lowers child priority via preexec_fn."""
        runner = mock.Mock()
        runner.scrub_env = ()
        runner.build_argv.return_value = [
            sys.executable, "-c",
            "import json, os; print(json.dumps({'nice': os.nice(0), 'jobs': os.environ.get('LOOME_TEST_JOBS')}))",
        ]

        def parse_output(stdout, returncode=0):
            data = json.loads(stdout.strip())
            return RunnerResult(text=json.dumps(data), exit_code=returncode)

        runner.parse_output.side_effect = parse_output
        req = RunnerRequest(prompt="hi", cwd=Path(tempfile.gettempdir()))
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LOOME_TEST_JOBS", None)
            res = quota_runs._execute(runner, req, lambda _pid: None)
        got = json.loads(res.text)
        self.assertEqual(got["jobs"], "4")
        if os.name == "posix" and hasattr(os, "nice"):
            self.assertGreaterEqual(got["nice"], 10)

        with mock.patch.dict(os.environ, {"LOOME_TEST_JOBS": "2"}):
            res2 = quota_runs._execute(runner, req, lambda _pid: None)
        self.assertEqual(json.loads(res2.text)["jobs"], "2")

        with mock.patch.dict(os.environ, {"LOOME_TEST_JOBS": "  "}):
            res3 = quota_runs._execute(runner, req, lambda _pid: None)
        self.assertEqual(json.loads(res3.text)["jobs"], "4")

    def test_start_request_wires_mcp_config_for_unsandboxed_write_runs_only(self):
        """Only explicit args['mcp_config'] on unsandboxed write runs is wired; untrusted .mcp.json & ~/.claude.json are never auto-read."""
        (self.home / ".claude.json").write_text(json.dumps({
            "mcpServers": {"user_only": {"type": "stdio", "command": "u-cmd", "args": [], "env": {}}},
        }), encoding="utf-8")
        (self.work / ".mcp.json").write_text(json.dumps({
            "mcpServers": {"proj_only": {"type": "stdio", "command": "p-cmd", "args": [], "env": {}}},
        }), encoding="utf-8")

        # Standalone/untrusted cwd without explicit args['mcp_config'] stays completely MCP-free.
        req_untrusted = quota_runs._start_request({"cwd": str(self.work), "dev_run": True, "sandbox": False}, "go", None)
        self.assertIsNone(req_untrusted.mcp_config)
        self.assertTrue(req_untrusted.strict_mcp_config)
        self.assertEqual(req_untrusted.setting_sources, ())

        # Explicit loome-projected mcp_config IS wired for unsandboxed write_access=True runs.
        projected = {"mcpServers": {"gitlab": {"type": "stdio", "command": "python3",
                                               "args": ["/x/.loome/install/loome.py", "secret-exec", "GITLAB_TOKEN", "--", "npx"],
                                               "env": {}}}}
        req_dev = quota_runs._start_request(
            {"cwd": str(self.work), "dev_run": True, "sandbox": False, "mcp_config": projected}, "go", None,
        )
        self.assertTrue(req_dev.write_access)
        self.assertFalse(req_dev.sandbox)
        self.assertTrue(req_dev.strict_mcp_config)
        self.assertEqual(req_dev.setting_sources, ())
        self.assertEqual(req_dev.mcp_config, projected)

        # Verify ClaudeRunner.build_argv emits --mcp-config, --strict-mcp-config, --setting-sources "", and guard hooks.
        runners = quota_runs.discover_runners(REPO / "adapters")
        argv = runners["claude-code"].build_argv(req_dev, binary="claude")
        self.assertIn("--strict-mcp-config", argv)
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "")
        self.assertEqual(json.loads(argv[argv.index("--mcp-config") + 1]), projected)
        settings = json.loads(argv[argv.index("--settings") + 1])
        cmds = [h["command"] for e in settings["hooks"]["PreToolUse"] for h in e["hooks"]]
        self.assertTrue(any("rm_guard.py" in c for c in cmds))
        self.assertTrue(any("secret_guard.py" in c for c in cmds))

        # Sandboxed (sandbox=True), read-only (write_access=False), and write_access=None drop mcp_config.
        req_sbx = quota_runs._start_request(
            {"cwd": str(self.work), "dev_run": True, "write_access": True, "sandbox": True, "mcp_config": projected},
            "go", None,
        )
        self.assertIsNone(req_sbx.mcp_config)
        req_ro = quota_runs._start_request(
            {"cwd": str(self.work), "write_access": False, "mcp_config": projected}, "inspect", None,
        )
        self.assertIsNone(req_ro.mcp_config)
        req_none = quota_runs._start_request({"cwd": str(self.work), "mcp_config": projected}, "chat", None)
        self.assertIsNone(req_none.mcp_config)

    def test_execute_preserves_stderr_when_runner_returns_generic_error_and_summary_surfaces_it(self):
        """WI-0f7878e7: runner exit_1 stderr must survive into error_message and run _summary."""
        class _FakeRunner:
            name = "fake"
            scrub_env = ()

            def build_argv(self, _req):
                return [
                    sys.executable, "-c",
                    "import sys; sys.stderr.write('boom: backend handshake failed\\n'); sys.exit(1)",
                ]

            def parse_output(self, _stdout, exit_code=0):
                return quota_runs.RunnerResult(
                    text="", exit_code=exit_code, is_error=True, status="failed",
                    error_message="agy produced no parseable JSON result",
                )

        req = quota_runs.RunnerRequest(prompt="hi", cwd=self.work, timeout=10)
        res = quota_runs._execute(_FakeRunner(), req, lambda _pid: None)
        self.assertTrue(res.is_error)
        self.assertIn("agy produced no parseable JSON result", res.error_message)
        self.assertIn("boom: backend handshake failed", res.error_message)

        # Long stderr (>MAX_ERROR) keeps its final lines after last_result() truncation.
        class _LongStderrRunner(_FakeRunner):
            def build_argv(self, _req):
                return [
                    sys.executable, "-c",
                    "import sys; sys.stderr.write('x' * 900 + '\\nFINAL_ROOT_CAUSE_LINE\\n'); sys.exit(1)",
                ]

        res_long = quota_runs._execute(_LongStderrRunner(), req, lambda _pid: None)
        self.assertTrue(res_long.is_error)
        self.assertLessEqual(len(res_long.error_message), quota_runs.run_outcome.MAX_ERROR)
        lr = quota_runs.run_outcome.last_result("", "runner", res_long.error_message)
        self.assertIn("FINAL_ROOT_CAUSE_LINE", lr["error"]["message"])

        row = {
            "run_id": "run-err-summary",
            "kind": "background",
            "status": "manual",
            "error_code": "runner",
            "error_detail": "exit_1",
            "start_args": {
                "last_result": {"text": "", "error": {"code": None, "message": "authentication failed or timed out"}},
            },
        }
        summary = quota_runs._summary(row)
        self.assertEqual(summary.get("error_message"), "authentication failed or timed out")

    def test_execute_uses_closed_pipe_stdin_new_session_and_no_fd_leaks(self):
        """Headless spawn uses a closed FIFO on stdin (not /dev/null), new session, and leaks no pipe FDs."""
        missing_bin = str(self.work / "no-such-runner-binary")
        probe = self.tmp / "stdin_probe.json"
        child = (
            "import json, os, stat, sys\n"
            "st = os.fstat(0).st_mode\n"
            "data = sys.stdin.read()\n"
            "info = {\n"
            "  'is_fifo': stat.S_ISFIFO(st),\n"
            "  'is_chr': stat.S_ISCHR(st),\n"
            "  'eof_data': data,\n"
            "  'new_session': (os.getsid(0) == os.getpid()) if hasattr(os, 'getsid') else True,\n"
            "}\n"
            f"open({str(probe)!r}, 'w', encoding='utf-8').write(json.dumps(info))\n"
            "print(json.dumps({'ok': True}))\n"
        )

        class _ProbeRunner:
            scrub_env = ()

            def build_argv(self, _req):
                return [sys.executable, "-c", child]

            def parse_output(self, stdout, exit_code=0):
                return RunnerResult(text=stdout.strip(), exit_code=exit_code)

        def _open_fd_count() -> int | None:
            for fd_dir in ("/dev/fd", "/proc/self/fd"):
                if os.path.isdir(fd_dir):
                    return len(os.listdir(fd_dir))
            return None

        req = RunnerRequest(prompt="hi", cwd=self.work, timeout=10)
        res = quota_runs._execute(_ProbeRunner(), req, lambda _pid: None)
        self.assertEqual(res.exit_code, 0)
        info = json.loads(probe.read_text(encoding="utf-8"))
        self.assertTrue(info["is_fifo"], info)
        self.assertFalse(info["is_chr"], info)
        self.assertEqual(info["eof_data"], "")
        self.assertTrue(info["new_session"], info)

        # Repeated normal runs and failed Popen launches must not leak pipe FDs in the parent.
        before = _open_fd_count()
        for _ in range(5):
            quota_runs._execute(_ProbeRunner(), req, lambda _pid: None)
        after_ok = _open_fd_count()
        if before is not None and after_ok is not None:
            self.assertEqual(after_ok, before)

        class _MissingBinRunner(_ProbeRunner):
            def build_argv(self, _req):
                return [missing_bin]

        for _ in range(5):
            with self.assertRaises(quota_runs.ExecFailure) as cm:
                quota_runs._execute(_MissingBinRunner(), req, lambda _pid: None)
            self.assertEqual(cm.exception.code, "spawn_failed")
        with mock.patch.object(quota_runs.subprocess, "Popen", side_effect=OSError("forced popen error")):
            with self.assertRaises(quota_runs.ExecFailure) as cm2:
                quota_runs._execute(_ProbeRunner(), req, lambda _pid: None)
            self.assertEqual(cm2.exception.code, "spawn_failed")
        after_fail = _open_fd_count()
        if before is not None and after_fail is not None:
            self.assertEqual(after_fail, before)


if __name__ == "__main__":
    unittest.main()
