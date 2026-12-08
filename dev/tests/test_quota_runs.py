"""Tests for the run-store v2 migration, quota snapshot, quota runs and auto-continue.

Work item: IN-3fbe9580 (multi-subscription quota balancing), subtask S6.
Fake HOME, temporary state root and fake adapters; no real agent or quota source is touched.
"""

from __future__ import annotations

import copy
import datetime
import json
import os
import random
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
from core.workflow.run_store import RunStore  # noqa: E402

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
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 2)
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
        bad.write_text("#!/bin/sh\nexit 3\n")
        bad.chmod(0o755)
        cfg = {"pools": {"agy-x": {"host": "antigravity", "group": "Gemini Models"}}}
        snap = quota_runs.refresh_quota(self.state, cfg, root=REPO / "adapters", now=NOW,
                                        env={"LOOME_AGY_BIN": str(bad)})
        self.assertEqual(snap["buckets"], [])
        self.assertIn("exited 3", snap["errors"]["agy-x"])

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
        out = self.stop_for_quota(hours=2)
        rid = out["run"]["run_id"]
        self.assertIsNone(self.resume(NOW + datetime.timedelta(hours=1))["resumed"])  # not due yet
        self.set_quota([bucket("pa", "weekly", 0.1, datetime.timedelta(days=6)),  # pb now clearly better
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
        """[AP-TICK.AC23] the row records pid_started_at and boot_time; a background write run is a dev run."""
        out = self.start(write_access=True)
        row = self.store().get_run(out["run"]["run_id"])
        self.assertTrue(row["pid"])
        self.assertTrue(row["start_args"]["dev_run"])
        req = quota_runs._start_request(row["start_args"], "p", None)
        self.assertTrue(req.restricted)
        self.assertTrue(req.sandbox)
        self.assertTrue(req.write_access)
        self.assertEqual(tuple(req.tools or ()), ())  # the adapter names the tools, not the core
        chat = quota_runs._start_request({"cwd": "/x", "dev_run": False}, "p", None)
        self.assertTrue(chat.restricted)
        self.assertFalse(chat.sandbox)


class AdoptionTest(Base):
    """[AP-TICK.AC24-28] the tick claims a row and launches `run start|resume` with a nonce."""

    def claimed(self, run_id="run-a", nonce="n1", session=None, **fields):
        self.store().create_run(run_id, kind="background", status="running", task_type="implement",
                                start_args={"autopilot": {"nonce": nonce}, "cwd": str(self.work),
                                              "prompt_file": str(self.prompt), "task_type": "implement"}, **fields)
        if session:
            self.store().record_session(run_id, session_id=session)
        return run_id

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


if __name__ == "__main__":
    unittest.main()
