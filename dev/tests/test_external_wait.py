"""Tests for ExternalWait (WI-91d0a7c1): runs.db v3, CAS, two-stage matching, timers,
autopilot resume/drift, CLI, loopback callback endpoint, dashboard view, and adapters."""

from __future__ import annotations

import datetime as dt
import http.client
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

LOOME_ROOT = Path(__file__).resolve().parents[2]
WF_DIR = LOOME_ROOT / "core" / "delivery-workflow"
for p in (str(LOOME_ROOT), str(WF_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import autopilot  # noqa: E402
import dashboard  # noqa: E402
import landscape  # noqa: E402
import workbench_server  # noqa: E402
from core.handoff import hitl  # noqa: E402
from core.workflow import external_wait, run_store  # noqa: E402
from core.workflow.run_store import EXTERNAL_WAIT_REASON, SCHEMA_VERSION, RunStore, default_db_path  # noqa: E402


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestRunStoreV3AndCAS(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.sr = Path(self.tmp.name)
        self.db_path = default_db_path(self.sr)

    def tearDown(self):
        self.tmp.cleanup()

    def test_v2_to_v3_migration_preserves_runs_and_is_idempotent(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), isolation_level=None)
        conn.execute(f"CREATE TABLE runs ({run_store.RUNS_COLUMNS})")
        conn.execute(
            "INSERT INTO runs (run_id, status, created_at, updated_at, kind) "
            "VALUES ('r-old', 'queued', '2026-12-01T00:00:00+00:00', '2026-12-01T00:00:00+00:00', 'background')"
        )
        conn.execute("PRAGMA user_version = 2")
        conn.close()

        store = RunStore(self.db_path)
        self.assertEqual(store.get_run("r-old")["status"], "queued")
        self.assertEqual(store.count_external_waits(), 0)

        conn2 = sqlite3.connect(str(self.db_path))
        self.assertEqual(conn2.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
        tables = {r[0] for r in conn2.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        conn2.close()
        self.assertIn("external_waits", tables)
        self.assertIn("external_events", tables)

        # Re-open is idempotent.
        store2 = RunStore(self.db_path)
        self.assertEqual(store2.get_run("r-old")["run_id"], "r-old")

    def test_owner_kinds_and_cas_double_resolve(self):
        store = RunStore(self.db_path)
        for kind, oid in (("run", "r-1"), ("work_item", "WI-123"), ("session", "sess-1")):
            w = external_wait.register_wait(
                store, owner_kind=kind, owner_id=oid, channel="gitlab", target_ref="org/repo#1", suspend_run=False
            )
            self.assertEqual(w["owner_kind"], kind)
            self.assertEqual(w["status"], "pending")

        w = store.list_external_waits(owner_kind="work_item", owner_id="WI-123")[0]
        self.assertTrue(store.transition_external_wait(w["wait_id"], ["pending"], "resolved", expected_version=w["version"]))
        # Stale version or already resolved must fail.
        self.assertFalse(store.transition_external_wait(w["wait_id"], ["pending"], "resolved", expected_version=w["version"]))
        self.assertFalse(store.transition_external_wait(w["wait_id"], ["pending"], "cancelled"))

    def test_fan_in_any_and_all(self):
        store = RunStore(self.db_path)
        w1 = external_wait.register_wait(
            store, owner_kind="work_item", owner_id="WI-any", channel="dingtalk",
            group_id="grp-any", fan_in_mode="any", suspend_run=False,
        )
        external_wait.register_wait(
            store, owner_kind="work_item", owner_id="WI-any", channel="gitlab",
            group_id="grp-any", fan_in_mode="any", suspend_run=False,
        )
        self.assertFalse(store.group_fan_in_state("grp-any")["satisfied"])
        store.transition_external_wait(w1["wait_id"], ["pending"], "resolved")
        self.assertTrue(store.group_fan_in_state("grp-any")["satisfied"])

        a1 = external_wait.register_wait(
            store, owner_kind="work_item", owner_id="WI-all", channel="dingtalk",
            group_id="grp-all", fan_in_mode="all", suspend_run=False,
        )
        a2 = external_wait.register_wait(
            store, owner_kind="work_item", owner_id="WI-all", channel="tapd",
            group_id="grp-all", fan_in_mode="all", suspend_run=False,
        )
        store.transition_external_wait(a1["wait_id"], ["pending"], "resolved")
        self.assertFalse(store.group_fan_in_state("grp-all")["satisfied"])
        store.transition_external_wait(a2["wait_id"], ["pending"], "resolved")
        self.assertTrue(store.group_fan_in_state("grp-all")["satisfied"])


class TestMatchingSecurityTimersAndLateReplies(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.sr = Path(self.tmp.name)
        self.store = RunStore(default_db_path(self.sr))

    def tearDown(self):
        self.tmp.cleanup()

    def test_stage_a_token_and_json_structural_match(self):
        w = external_wait.register_wait(
            self.store, owner_kind="work_item", owner_id="WI-1", channel="dingtalk",
            target_ref="cid-1", correlation_token="EW-ABCD1234", suspend_run=False,
        )
        res = external_wait.ingest_event(
            self.store, channel="dingtalk", source_ref="cid-1", actor="alice",
            payload="done EW-ABCD1234 sk-1234567890abcdefghijklmnop",
            idempotency_key="k1", state_root=self.sr,
        )
        self.assertFalse(res["duplicate"])
        self.assertEqual(res["resolved_waits"], [w["wait_id"]])
        self.assertEqual(res["event"]["trust"], "external")
        # G1 redaction must strip secret tokens from stored payload.
        self.assertNotIn("sk-1234567890abcdefghijklmnop", res["event"]["payload_sanitized"])

        # Duplicate idempotency_key is ignored.
        dup = external_wait.ingest_event(
            self.store, channel="dingtalk", source_ref="cid-1", actor="alice",
            payload="done EW-ABCD1234", idempotency_key="k1", state_root=self.sr,
        )
        self.assertTrue(dup["duplicate"])

        # Structural json_equals match.
        wj = external_wait.register_wait(
            self.store, owner_kind="work_item", owner_id="WI-2", channel="webhook",
            target_ref="ci/build", match_spec={"json_equals": {"status": "passed"}}, suspend_run=False,
        )
        res_bad = external_wait.ingest_event(
            self.store, channel="webhook", source_ref="ci/build", payload={"status": "failed"},
            idempotency_key="k-fail", state_root=self.sr,
        )
        self.assertEqual(res_bad["resolved_waits"], [])
        res_ok = external_wait.ingest_event(
            self.store, channel="webhook", source_ref="ci/build", payload={"status": "passed"},
            idempotency_key="k-pass", state_root=self.sr,
        )
        self.assertEqual(res_ok["resolved_waits"], [wj["wait_id"]])

    def test_stage_b_q_llm_verdicts_and_fail_safe(self):
        w = external_wait.register_wait(
            self.store, owner_kind="work_item", owner_id="WI-q", channel="dingtalk",
            target_ref="cid-noisy", correlation_token="EW-NOISY123",
            match_spec={"expected_summary": "tester confirms fix verified"}, suspend_run=False,
        )
        # ack_defer does not resolve.
        r1 = external_wait.ingest_event(
            self.store, channel="dingtalk", source_ref="cid-noisy", actor="bob",
            payload="I will look later", idempotency_key="q1", state_root=self.sr,
            llm_judge=lambda prompt, ctx: {"verdict": "ack_defer", "reason": "deferred", "confidence": "high"},
        )
        self.assertEqual(r1["resolved_waits"], [])
        self.assertEqual(r1["event"]["match_verdict"], "ack_defer")

        # Malformed Q-LLM output fails safe to ambiguous.
        r2 = external_wait.ingest_event(
            self.store, channel="dingtalk", source_ref="cid-noisy", actor="bob",
            payload="unclear text", idempotency_key="q2", state_root=self.sr,
            llm_judge=lambda prompt, ctx: "not valid json at all",
        )
        self.assertEqual(r2["resolved_waits"], [])
        self.assertEqual(r2["event"]["match_verdict"], "ambiguous")

        # resolved verdict transitions wait to resolved.
        def judge_ok(prompt, ctx):
            self.assertFalse(ctx["tools_allowed"])
            self.assertEqual(ctx["trust"], "external")
            self.assertIn("EXTERNAL_DATA", prompt)
            return json.dumps({"verdict": "resolved", "reason": "confirmed", "confidence": "high"})

        r3 = external_wait.ingest_event(
            self.store, channel="dingtalk", source_ref="cid-noisy", actor="bob",
            payload="checked on dev, works fine", idempotency_key="q3", state_root=self.sr,
            llm_judge=judge_ok,
        )
        self.assertEqual(r3["resolved_waits"], [w["wait_id"]])

    def test_dual_timers_and_late_reply_notice(self):
        t0 = dt.datetime(2026, 12, 24, 12, 0, 0, tzinfo=dt.timezone.utc)
        w = external_wait.register_wait(
            self.store, owner_kind="work_item", owner_id="WI-t", channel="dingtalk",
            target_ref="cid-t", correlation_token="EW-TIME1234",
            nudge_after_sec=60, deadline_after_sec=120, state_root=self.sr, now=t0,
        )
        # Before nudge_at: nothing fires.
        r0 = external_wait.check_timers(self.store, state_root=self.sr, now=t0 + dt.timedelta(seconds=30))
        self.assertEqual(r0["nudged"], [])
        self.assertEqual(r0["escalated"], [])

        # At nudge_at: owner notice emitted once.
        r1 = external_wait.check_timers(self.store, state_root=self.sr, now=t0 + dt.timedelta(seconds=65))
        self.assertEqual(len(r1["nudged"]), 1)
        r1b = external_wait.check_timers(self.store, state_root=self.sr, now=t0 + dt.timedelta(seconds=70))
        self.assertEqual(r1b["nudged"], [])

        # At deadline_at: escalates to Owner HITL.
        r2 = external_wait.check_timers(self.store, state_root=self.sr, now=t0 + dt.timedelta(seconds=130))
        self.assertEqual(len(r2["escalated"]), 1)
        self.assertEqual(self.store.get_external_wait(w["wait_id"])["status"], "escalated")
        hitl_items = hitl.list_items(self.sr, status=None)
        self.assertTrue(any((i.get("origin") or {}).get("purpose") == "external_wait_deadline" for i in hitl_items))

        # Late reply emits owner notice without resurrecting wait.
        late = external_wait.ingest_event(
            self.store, channel="dingtalk", source_ref="cid-t", actor="carol",
            payload="late reply EW-TIME1234", idempotency_key="late-1", state_root=self.sr, now=t0 + dt.timedelta(seconds=200),
        )
        self.assertEqual(len(late["late_waits"]), 1)
        self.assertEqual(self.store.get_external_wait(w["wait_id"])["status"], "escalated")
        hitl_items2 = hitl.list_items(self.sr, status=None)
        self.assertTrue(any((i.get("origin") or {}).get("purpose") == "external_wait_late" for i in hitl_items2))


class TestAutopilotResumeAndDrift(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.sr = Path(self.tmp.name)
        self.store = RunStore(default_db_path(self.sr))

    def tearDown(self):
        self.tmp.cleanup()

    def test_suspend_and_resume_with_external_data_and_drift_check(self):
        self.store.create_run("r-ew", kind="background", status="running", branch="feat/ew")
        w = external_wait.register_wait(
            self.store, owner_kind="run", owner_id="r-ew", channel="gitlab",
            target_ref="org/repo#9", correlation_token="EW-RUN99999",
            suspend_run=True, state_root=self.sr,
        )
        self.assertTrue(w["run_suspended"])
        row = self.store.get_run("r-ew")
        self.assertEqual(row["status"], "waiting")
        self.assertEqual(row["wait_reason"], EXTERNAL_WAIT_REASON)

        # Resolve the external wait.
        external_wait.ingest_event(
            self.store, channel="gitlab", source_ref="org/repo#9", actor="reviewer",
            payload="approved EW-RUN99999", idempotency_key="g-1", state_root=self.sr,
        )

        # Drift check holds resume when _head_code returns an error.
        out_drift = {"answered": [], "held_messages": []}
        with mock.patch.object(autopilot, "_head_code", return_value="head_drift"):
            autopilot._answered_external_waits(self.sr, self.store, out_drift)
        self.assertEqual(out_drift["answered"], [])
        self.assertEqual(len(out_drift["held_messages"]), 1)
        self.assertEqual(self.store.get_run("r-ew")["status"], "waiting")

        # Clean HEAD resumes run to queued with trust=external framing.
        out_ok = {"answered": [], "held_messages": []}
        with mock.patch.object(autopilot, "_head_code", return_value=None):
            autopilot._answered_external_waits(self.sr, self.store, out_ok)
        self.assertEqual(len(out_ok["answered"]), 1)
        resumed = self.store.get_run("r-ew")
        self.assertEqual(resumed["status"], "queued")
        self.assertIsNone(resumed["wait_reason"])
        ap = (resumed.get("start_args") or {}).get("autopilot") or {}
        self.assertIn(w["wait_id"], ap.get("answered_external_waits") or [])
        prompt = Path(ap["resume"]["prompt_file"]).read_text(encoding="utf-8")
        self.assertIn("trust=external", prompt)
        self.assertIn("untrusted external data", prompt)


class TestCLIWorkbenchAndDashboard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.sr = Path(self.tmp.name)
        self.env = {**os.environ, "LOOME_STATE_ROOT": str(self.sr)}

    def tearDown(self):
        self.tmp.cleanup()

    def _run_cli(self, *args: str) -> dict:
        proc = subprocess.run(
            [sys.executable, "-B", str(WF_DIR / "delivery.py"), *args],
            capture_output=True, text=True, env=self.env, check=False,
        )
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr} stdout={proc.stdout}")
        parsed = json.loads(proc.stdout)
        return parsed["data"] if isinstance(parsed, dict) and "data" in parsed and "ok" in parsed else parsed

    def test_cli_wait_lifecycle_and_dashboard_view(self):
        reg = self._run_cli(
            "wait", "register", "--owner-kind", "work_item", "--owner-id", "WI-cli",
            "--channel", "local", "--target", "ci-job-1", "--token", "EW-CLI12345",
        )
        wid = reg["wait_id"]
        listed = self._run_cli("wait", "list", "--status", "pending")
        self.assertEqual(listed["count"], 1)

        snap = landscape.snapshot(self.sr)
        dash = dashboard.from_snapshot(snap, self.sr)
        self.assertEqual(dash["fleet"]["counts"]["waiting_external"], 1)
        self.assertEqual(dash["waiting_external"][0]["wait_id"], wid)

        shown = self._run_cli("wait", "show", wid)
        self.assertEqual(shown["wait"]["status"], "pending")

        ing = self._run_cli(
            "wait", "ingest", "--channel", "local", "--source-ref", "ci-job-1",
            "--payload", "ok EW-CLI12345", "--idempotency-key", "cli-ev-1",
        )
        self.assertEqual(ing["resolved_waits"], [wid])

    def test_workbench_loopback_callback_endpoint(self):
        store = RunStore(default_db_path(self.sr))
        w = external_wait.register_wait(
            store, owner_kind="work_item", owner_id="WI-http", channel="webhook",
            target_ref="build/1", correlation_token="EW-HTTP1234", suspend_run=False,
        )
        srv = workbench_server.create_server(state_root=self.sr, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/api/external-waits?status=pending")
            r_list = json.loads(conn.getresponse().read().decode("utf-8"))
            self.assertEqual(r_list["count"], 1)

            body = json.dumps({
                "channel": "webhook",
                "source_ref": "build/1",
                "actor": "ci",
                "payload": "done EW-HTTP1234",
                "idempotency_key": "http-1",
            })
            conn.request("POST", "/api/callbacks/external", body=body, headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(resp.status, 200)
            self.assertEqual(data["resolved_waits"], [w["wait_id"]])
            conn.close()
        finally:
            srv.shutdown()
            srv.server_close()


class TestWaitAdapters(unittest.TestCase):
    def test_discover_wait_adapters(self):
        found = external_wait.discover_wait_adapters(LOOME_ROOT / "adapters")
        self.assertIn("gitlab", found)
        self.assertIn("dingtalk", found)
        self.assertIn("tapd", found)

    def test_gitlab_poller_incremental_and_approvals(self):
        mod = _load_module("gl_wait", LOOME_ROOT / "adapters" / "gitlab" / "wait" / "poller.py")

        def fake_api(ep):
            if "notes" in ep:
                return [
                    {"id": 10, "system": False, "body": "old", "author": {"username": "a"}, "created_at": "2026-12-24T01:00:00Z"},
                    {"id": 11, "system": True, "body": "system note"},
                    {"id": 12, "system": False, "body": "LGTM EW-GL123456", "author": {"username": "b"}, "created_at": "2026-12-24T02:00:00Z"},
                ]
            return {"approved_by": [{"user": {"username": "reviewer1"}}]}

        out = mod.poll({"target_ref": "grp/repo!42", "cursor": "note:10"}, api_get=fake_api)
        self.assertEqual(out["cursor"], "note:12")
        self.assertEqual(len(out["events"]), 2)
        self.assertEqual(out["events"][0]["correlation_token"], "EW-GL123456")
        self.assertEqual(out["events"][1]["event_type"], "approval")

    def test_dingtalk_poller_incremental(self):
        mod = _load_module("dt_wait", LOOME_ROOT / "adapters" / "dingtalk" / "wait" / "poller.py")

        def fake_dws(args):
            self.assertIn("+chat-messages", args)
            return {"messages": [
                {"message_id": "m1", "createTime": "2026-12-24T01:00:00Z", "senderId": "u1", "text": "old"},
                {"message_id": "m2", "createTime": "2026-12-24T02:00:00Z", "senderId": "u2", "text": "done EW-DT123456"},
            ]}

        out = mod.poll({"target_ref": "cid-abc", "cursor": "2026-12-24T01:00:00Z"}, runner=fake_dws)
        self.assertEqual(out["cursor"], "2026-12-24T02:00:00Z")
        self.assertEqual(len(out["events"]), 1)
        self.assertEqual(out["events"][0]["correlation_token"], "EW-DT123456")

    def test_tapd_poller_incremental_and_graceful_unconfigured(self):
        mod = _load_module("tp_wait", LOOME_ROOT / "adapters" / "tapd" / "wait" / "poller.py")
        self.assertEqual(mod.poll({"target_ref": "tapd:bug:123:456"}, client=None)["events"], [])

        class FakeClient:
            def get_comments(self, entity_type, ws, eid, since=None):
                return [{"id": "c2", "created": "2026-12-24T03:00:00Z", "author": "qa", "description": "verified EW-TP123456"}]

            def get_entity(self, entity_type, ws, eid):
                return {"status": "closed", "current_owner": "qa", "modified": "2026-12-24T03:05:00Z"}

        out = mod.poll({"target_ref": "tapd:bug:123:456", "cursor": "2026-12-24T01:00:00Z"}, client=FakeClient())
        self.assertEqual(len(out["events"]), 2)
        self.assertEqual(out["events"][0]["correlation_token"], "EW-TP123456")
        self.assertEqual(out["events"][1]["event_type"], "status_change")

    def test_dingtalk_push_adapter_stream_and_card_actions(self):
        mod = _load_module("dt_push", LOOME_ROOT / "adapters" / "dingtalk" / "wait" / "push.py")
        # Internal card actions must be ignored.
        self.assertIsNone(mod.parse_stream_event(
            {"conversation_id": "dm", "staff_id": "u1", "card_action": {"event": "handoff_send"}},
            event_type="card_action",
        ))
        # Regular stream message and custom card action normalize cleanly.
        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp)
            store = RunStore(default_db_path(sr))
            w = external_wait.register_wait(
                store, owner_kind="work_item", owner_id="WI-push", channel="dingtalk",
                target_ref="cid-push", correlation_token="EW-PUSH1234", suspend_run=False,
            )
            res = mod.push_event(
                store,
                {"conversation_id": "cid-push", "staff_id": "u2", "message_id": "m-9", "text": "ok EW-PUSH1234"},
                event_type="message",
                state_root=sr,
            )
            self.assertEqual(res["resolved_waits"], [w["wait_id"]])


class TestReviewMustFixes(unittest.TestCase):
    def test_workbench_tab_handler_toggles_view_external(self):
        self.assertIn("getElementById('view-external').hidden = state.tab !== 'external'", workbench_server.INDEX_HTML)

    def test_deadline_hitl_item_is_answerable_and_handles_all_choices(self):
        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp)
            store = RunStore(default_db_path(sr))
            t0 = dt.datetime(2026, 12, 24, 12, 0, 0, tzinfo=dt.timezone.utc)
            w = external_wait.register_wait(
                store, owner_kind="work_item", owner_id="WI-esc", channel="gitlab",
                target_ref="org/repo#1", deadline_after_sec=10, state_root=sr, now=t0,
            )
            esc = external_wait.check_timers(store, state_root=sr, now=t0 + dt.timedelta(seconds=20))
            hitl_id = esc["escalated"][0]["hitl_id"]
            self.assertEqual(store.get_external_wait(w["wait_id"])["status"], "escalated")

            # Answeraing via hitl.answer succeeds (no unsupported origin kind error).
            ans = hitl.answer(sr, hitl_id, "keep waiting", by="owner")
            self.assertEqual(ans["dispatch"]["kind"], "external_wait")
            self.assertEqual(ans["dispatch"]["wait_id"], w["wait_id"])

            # Reopening via handle_hitl_answer moves escalated -> pending and clears deadline_at.
            reopen = external_wait.handle_hitl_answer(store, w["wait_id"], "keep waiting", by="owner", state_root=sr)
            self.assertTrue(reopen["ok"])
            fresh = store.get_external_wait(w["wait_id"])
            self.assertEqual(fresh["status"], "pending")
            self.assertIsNone(fresh["deadline_at"])

            # continue anyway resolves wait.
            res_ok = external_wait.handle_hitl_answer(store, w["wait_id"], "continue anyway", by="owner", state_root=sr)
            self.assertTrue(res_ok["ok"])
            self.assertEqual(store.get_external_wait(w["wait_id"])["status"], "resolved")

            # cancel cancels an escalated wait.
            w2 = external_wait.register_wait(
                store, owner_kind="work_item", owner_id="WI-esc2", channel="gitlab",
                target_ref="org/repo#2", deadline_after_sec=10, state_root=sr, now=t0,
            )
            external_wait.check_timers(store, state_root=sr, now=t0 + dt.timedelta(seconds=20))
            res_c = external_wait.handle_hitl_answer(store, w2["wait_id"], "cancel", by="owner", state_root=sr)
            self.assertTrue(res_c["ok"])
            self.assertEqual(store.get_external_wait(w2["wait_id"])["status"], "cancelled")

    def test_default_llm_judge_from_config(self):
        from types import SimpleNamespace
        self.assertIsNone(external_wait.default_llm_judge(config={}))

        seen = {}

        def fake_runner(cmd, **kwargs):
            seen["cmd"] = cmd
            seen["env"] = kwargs.get("env")
            seen["input"] = kwargs.get("input")
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"verdict": "resolved", "reason": "ok", "confidence": "high"}),
                stderr="",
            )

        judge = external_wait.default_llm_judge(
            config={"external_wait": {"q_llm": {"command": ["qllm-bin", "--no-tools"]}}},
            runner=fake_runner,
        )
        self.assertIsNotNone(judge)
        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp)
            store = RunStore(default_db_path(sr))
            w = external_wait.register_wait(
                store, owner_kind="work_item", owner_id="WI-ql", channel="dingtalk",
                target_ref="cid-q", correlation_token="EW-QL99999", suspend_run=False,
            )
            res = external_wait.ingest_event(
                store, channel="dingtalk", source_ref="cid-q", actor="tester",
                payload="looks good now", idempotency_key="ql-1", state_root=sr, llm_judge=judge,
            )
            self.assertEqual(res["resolved_waits"], [w["wait_id"]])
            self.assertEqual(seen["cmd"], ["qllm-bin", "--no-tools"])
            self.assertIn("EXTERNAL_DATA", seen["input"])

    def test_sanitize_preserves_long_json_tokens_and_strips_pem(self):
        pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAtestsecret\n-----END RSA PRIVATE KEY-----"
        cleaned_pem = external_wait.sanitize_external_payload(f"header\n{pem}\nfooter")
        self.assertNotIn("MIIEowIBAAKCAQEAtestsecret", cleaned_pem)
        self.assertIn("<private_key>", cleaned_pem)
        self.assertIn("\n", cleaned_pem)

        long_prefix = "x" * 260
        long_text = f"{long_prefix}\nEW-LONG1234"
        cleaned_long = external_wait.sanitize_external_payload(long_text)
        self.assertGreater(len(cleaned_long), 260)
        self.assertIn("EW-LONG1234", cleaned_long)

        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp)
            store = RunStore(default_db_path(sr))
            wj = external_wait.register_wait(
                store, owner_kind="work_item", owner_id="WI-longj", channel="webhook",
                target_ref="ci/long", match_spec={"json_equals": {"status": "passed"}}, suspend_run=False,
            )
            res = external_wait.ingest_event(
                store, channel="webhook", source_ref="ci/long",
                payload={"pad": "a" * 320, "status": "passed"}, idempotency_key="long-j-1", state_root=sr,
            )
            self.assertEqual(res["resolved_waits"], [wj["wait_id"]])

    def test_stage_b_cannot_bypass_strict_stage_a_guards(self):
        called = {"count": 0}

        def always_resolve(_prompt, _ctx):
            called["count"] += 1
            return {"verdict": "resolved", "reason": "should not run", "confidence": "high"}

        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp)
            store = RunStore(default_db_path(sr))
            w_actor = external_wait.register_wait(
                store, owner_kind="work_item", owner_id="WI-ga", channel="dingtalk",
                target_ref="cid-g", match_spec={"actors": ["alice"], "event_types": ["message"]}, suspend_run=False,
            )
            w_tok = external_wait.register_wait(
                store, owner_kind="work_item", owner_id="WI-gt", channel="dingtalk",
                target_ref="cid-g", correlation_token="EW-REQ99999", match_spec={"require_token": True}, suspend_run=False,
            )
            w_json = external_wait.register_wait(
                store, owner_kind="work_item", owner_id="WI-gj", channel="dingtalk",
                target_ref="cid-g", match_spec={"json_equals": {"ok": True}}, suspend_run=False,
            )
            res = external_wait.ingest_event(
                store, channel="dingtalk", source_ref="cid-g", actor="mallory",
                event_type="comment", payload='{"ok": false}', idempotency_key="guard-1",
                state_root=sr, llm_judge=always_resolve,
            )
            self.assertEqual(res["resolved_waits"], [])
            self.assertEqual(called["count"], 0)
            for wid in (w_actor["wait_id"], w_tok["wait_id"], w_json["wait_id"]):
                self.assertEqual(store.get_external_wait(wid)["status"], "pending")

    def test_ingest_preserves_resolved_verdict_over_later_non_resolved(self):
        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp)
            store = RunStore(default_db_path(sr))
            w1 = external_wait.register_wait(
                store, owner_kind="work_item", owner_id="WI-p1", channel="dingtalk",
                target_ref="cid-same", correlation_token="EW-WIN12345", suspend_run=False,
            )
            w2 = external_wait.register_wait(
                store, owner_kind="work_item", owner_id="WI-p2", channel="dingtalk",
                target_ref="cid-same", correlation_token="EW-OTH67890", suspend_run=False,
            )
            res = external_wait.ingest_event(
                store, channel="dingtalk", source_ref="cid-same", actor="alice",
                payload="done EW-WIN12345", idempotency_key="pres-1", state_root=sr,
                llm_judge=lambda _p, _c: {"verdict": "irrelevant", "reason": "other wait", "confidence": "high"},
            )
            self.assertEqual(res["resolved_waits"], [w1["wait_id"]])
            self.assertEqual(store.get_external_wait(w2["wait_id"])["status"], "pending")
            self.assertEqual(res["event"]["matched_wait_id"], w1["wait_id"])
            self.assertEqual(res["event"]["match_verdict"], "resolved")
            stored_ev = store.get_external_event(res["event"]["event_id"])
            self.assertEqual(stored_ev["matched_wait_id"], w1["wait_id"])
            self.assertEqual(stored_ev["match_verdict"], "resolved")

    def test_record_external_event_atomic_idempotency(self):
        import concurrent.futures
        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp)
            store = RunStore(default_db_path(sr))

            def _insert(i: int):
                return store.record_external_event(
                    f"ee-race-{i}",
                    channel="dingtalk",
                    source_ref="cid-race",
                    payload_sanitized="hello",
                    idempotency_key="race-key-1",
                )

            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                results = list(pool.map(_insert, range(6)))
            created_flags = [created for _row, created in results]
            self.assertEqual(created_flags.count(True), 1)
            self.assertEqual(created_flags.count(False), 5)

    def test_poll_adapters_shared_target_and_cursor_on_error(self):
        from core.workflow import plugins as plugins_mod
        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp)
            adapters_root = sr / "adapters"
            mock_root = adapters_root / "mockch"
            poller_dir = mock_root / "wait"
            poller_dir.mkdir(parents=True)
            (mock_root / "plugin.json").write_text(
                json.dumps({
                    "name": "mockch",
                    "version": "0.1.0",
                    "extensions": {
                        "loome": {
                            "id": "mockch",
                            "requires_core": ">=1,<2",
                            "provides": [{"provider": "wait_poller", "impl": "wait.poller:PROVIDER"}],
                        }
                    },
                }),
                encoding="utf-8",
            )
            (poller_dir / "poller.py").write_text(
                "def poll(wait):\n"
                "    return {\n"
                "        'cursor': 'c-2',\n"
                "        'events': [\n"
                "            {'channel': 'mockch', 'source_ref': 'grp-1', 'actor': 'bob',\n"
                "             'event_type': 'message', 'payload': 'EW-SH11111 EW-SH22222',\n"
                "             'idempotency_key': 'mockch:shared:1'},\n"
                "        ],\n"
                "    }\n"
                "PROVIDER = {'channel': 'mockch', 'poll': poll}\n",
                encoding="utf-8",
            )
            layers = [plugins_mod.Layer(kind=plugins_mod.PROJECT, label="test", plugins={"enabled": ["mockch"]})]
            store = RunStore(default_db_path(sr))
            w1 = external_wait.register_wait(
                store, owner_kind="work_item", owner_id="WI-s1", channel="mockch",
                target_ref="grp-1", correlation_token="EW-SH11111", suspend_run=False,
            )
            w2 = external_wait.register_wait(
                store, owner_kind="work_item", owner_id="WI-s2", channel="mockch",
                target_ref="grp-1", correlation_token="EW-SH22222", suspend_run=False,
            )
            out = external_wait.poll_adapters(
                store, channel="mockch", adapters_root=adapters_root, plugin_layers=layers, state_root=sr,
            )
            self.assertEqual(set(out["resolved"]), {w1["wait_id"], w2["wait_id"]})
            self.assertEqual(store.get_external_wait(w1["wait_id"])["cursor"], "c-2")
            self.assertEqual(store.get_external_wait(w2["wait_id"])["cursor"], "c-2")

            # Cursor must NOT advance when ingest_event raises mid-batch.
            w3 = external_wait.register_wait(
                store, owner_kind="work_item", owner_id="WI-s3", channel="mockch",
                target_ref="grp-1", cursor="c-0", suspend_run=False,
            )
            with mock.patch.object(external_wait, "ingest_event", side_effect=RuntimeError("boom")):
                err_out = external_wait.poll_adapters(
                    store, channel="mockch", adapters_root=adapters_root, plugin_layers=layers, state_root=sr,
                )
            self.assertTrue(err_out["errors"])
            self.assertEqual(store.get_external_wait(w3["wait_id"])["cursor"], "c-0")

            # Disabled plugin must NOT be polled even though manifest exists.
            w4 = external_wait.register_wait(
                store, owner_kind="work_item", owner_id="WI-s4", channel="mockch",
                target_ref="grp-1", suspend_run=False,
            )
            disabled_layers = [plugins_mod.Layer(kind=plugins_mod.PROJECT, label="test", plugins={"disabled": ["mockch"]})]
            off_out = external_wait.poll_adapters(
                store, channel="mockch", adapters_root=adapters_root, plugin_layers=disabled_layers, state_root=sr,
            )
            self.assertEqual(off_out["polled"], 0)
            self.assertEqual(store.get_external_wait(w4["wait_id"])["status"], "pending")

    def test_dingtalk_poller_push_key_alignment(self):
        poller = _load_module("dt_wait_poller", LOOME_ROOT / "adapters" / "dingtalk" / "wait" / "poller.py")
        push = _load_module("dt_wait_push", LOOME_ROOT / "adapters" / "dingtalk" / "wait" / "push.py")

        # Explicit message_id produces identical key between poller and push.
        p_out = poller.poll(
            {"target_ref": "cid-align", "cursor": None},
            runner=lambda _args: [{"message_id": "m-42", "senderId": "u1", "text": "ok EW-AL12345", "created_at": "2026-12-30T00:00:00Z"}],
        )
        push_ev = push.parse_stream_event(
            {"conversation_id": "cid-align", "message_id": "m-42", "senderId": "u1", "text": "ok EW-AL12345"},
        )
        self.assertEqual(p_out["events"][0]["idempotency_key"], push_ev["idempotency_key"])
        self.assertEqual(push_ev["idempotency_key"], "dingtalk:cid-align:message:m-42")

        # Missing message_id uses deterministic sha256 (matching push.py).
        p_nomid = poller.poll(
            {"target_ref": "cid-align", "cursor": None},
            runner=lambda _args: [{"senderId": "u1", "text": "no id reply", "created_at": "2026-12-30T00:00:01Z"}],
        )
        push_nomid = push.parse_stream_event(
            {"conversation_id": "cid-align", "senderId": "u1", "text": "no id reply"},
        )
        self.assertEqual(p_nomid["events"][0]["idempotency_key"], push_nomid["idempotency_key"])

    def test_stage_a_json_equals_and_free_text_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp)
            store = RunStore(default_db_path(sr))
            # (1) Token must NOT bypass failing json_equals.
            wj = external_wait.register_wait(
                store, owner_kind="work_item", owner_id="WI-je", channel="webhook",
                target_ref="ci/job", correlation_token="EW-JE12345",
                match_spec={"json_equals": {"status": "passed"}}, suspend_run=False,
            )
            res_fail = external_wait.ingest_event(
                store, channel="webhook", source_ref="ci/job",
                payload={"status": "failed", "token": "EW-JE12345"},
                correlation_token="EW-JE12345", idempotency_key="je-fail", state_root=sr,
            )
            self.assertEqual(res_fail["resolved_waits"], [])
            self.assertEqual(store.get_external_wait(wj["wait_id"])["status"], "pending")

            # (2) event_types=['message'] with expected_summary must NOT auto-resolve free-text.
            wm = external_wait.register_wait(
                store, owner_kind="work_item", owner_id="WI-ft", channel="dingtalk",
                target_ref="cid-ft",
                match_spec={"event_types": ["message"], "expected_summary": "confirmed deployed"},
                suspend_run=False,
            )
            res_ft = external_wait.ingest_event(
                store, channel="dingtalk", source_ref="cid-ft", actor="bob",
                event_type="message", payload="received, will check later",
                idempotency_key="ft-1", state_root=sr,
            )
            self.assertEqual(res_ft["resolved_waits"], [])
            self.assertEqual(store.get_external_wait(wm["wait_id"])["status"], "pending")

    def test_gitlab_poller_paginates_past_100_notes(self):
        gl = _load_module("gl_wait_pg", LOOME_ROOT / "adapters" / "gitlab" / "wait" / "poller.py")
        # 125 notes ordered descending (newest first across 2 pages).
        all_notes = [
            {"id": nid, "body": f"note {nid}", "system": False, "author": {"username": "alice"}, "created_at": "2026-12-30T00:00:00Z"}
            for nid in range(125, 0, -1)
        ]

        def fake_get(ep: str):
            if "/approvals" in ep:
                return {"approved_by": []}
            if "page=2" in ep:
                return all_notes[100:]
            return all_notes[:100]

        res = gl.poll({"target_ref": "org/repo#9", "cursor": "note:120", "match_spec": {}}, api_get=fake_get)
        ids = [e["idempotency_key"] for e in res["events"]]
        self.assertEqual(
            ids,
            [f"gitlab:issue:org/repo:9:note:{n}" for n in range(121, 126)],
        )
        self.assertEqual(res["cursor"], "note:125")

    def test_discover_wait_adapters_rejects_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "adapters"
            target = Path(tmp) / "evil.py"
            target.write_text("def poll(w): return []\n", encoding="utf-8")
            (root / "symdir").mkdir(parents=True)
            link_poller_dir = root / "symfile" / "wait"
            link_poller_dir.mkdir(parents=True)
            (link_poller_dir / "poller.py").symlink_to(target)
            real_dir = Path(tmp) / "outside"
            (real_dir / "wait").mkdir(parents=True)
            (real_dir / "wait" / "poller.py").write_text("def poll(w): return []\n", encoding="utf-8")
            (root / "extdir").symlink_to(real_dir)
            found = external_wait.discover_wait_adapters(root)
            self.assertEqual(found, {})

    def test_check_timers_keeps_retryable_on_hitl_error_and_calls_notify(self):
        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp)
            store = RunStore(default_db_path(sr))
            t0 = dt.datetime(2026, 12, 30, 1, 0, tzinfo=dt.timezone.utc)
            w_nudge = external_wait.register_wait(
                store, owner_kind="work_item", owner_id="WI-n1", channel="gitlab",
                target_ref="org/repo#10", nudge_after_sec=10, deadline_after_sec=300,
                suspend_run=False, now=t0,
            )
            w_esc = external_wait.register_wait(
                store, owner_kind="work_item", owner_id="WI-e1", channel="gitlab",
                target_ref="org/repo#11", deadline_after_sec=10,
                suspend_run=False, now=t0,
            )
            with mock.patch.object(external_wait, "_open_owner_notice", side_effect=RuntimeError("hitl down")):
                res = external_wait.check_timers(store, state_root=sr, now=t0 + dt.timedelta(seconds=20))
            self.assertEqual(res["nudged"], [])
            self.assertEqual(res["escalated"], [])
            self.assertEqual(len(res.get("errors") or []), 2)
            # Wait remains pending and nudge_sent_at remains unset so next tick retries.
            self.assertIsNone(store.get_external_wait(w_nudge["wait_id"])["nudge_sent_at"])
            self.assertEqual(store.get_external_wait(w_esc["wait_id"])["status"], "pending")

            # When HITL succeeds, hitl_mod.notify is called.
            with mock.patch.object(external_wait.hitl_mod, "notify") as mock_notify:
                res2 = external_wait.check_timers(store, state_root=sr, now=t0 + dt.timedelta(seconds=25))
            self.assertEqual(len(res2["nudged"]), 1)
            self.assertEqual(len(res2["escalated"]), 1)
            self.assertEqual(mock_notify.call_count, 2)

    def test_handle_hitl_answer_no_orphan_event_on_settled_wait(self):
        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp)
            store = RunStore(default_db_path(sr))
            w = external_wait.register_wait(
                store, owner_kind="work_item", owner_id="WI-ho", channel="gitlab",
                target_ref="org/repo#55", suspend_run=False,
            )
            external_wait.cancel_wait(store, w["wait_id"], reason="done")
            res = external_wait.handle_hitl_answer(
                store, w["wait_id"], "continue anyway", text="replay", by="owner", state_root=sr,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(store.list_external_events(matched_wait_id=w["wait_id"]), [])

    def test_autopilot_answered_external_waits_liveness_escalated_and_cancelled(self):
        import autopilot
        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp)
            store = RunStore(default_db_path(sr))
            # (1) Live process must NOT transition waiting -> queued.
            store.create_run("r-live", kind="background", worktree=str(sr), start_args={"autopilot": {}})
            store.transition("r-live", ["queued"], "waiting", wait_reason=EXTERNAL_WAIT_REASON)
            w_live = external_wait.register_wait(
                store, owner_kind="run", owner_id="r-live", channel="gitlab",
                target_ref="org/repo#1", suspend_run=False,
            )
            external_wait.resolve_wait_manual(store, w_live["wait_id"], summary="ok", state_root=sr)
            out_live = {"answered": []}
            with mock.patch.object(autopilot, "_effective_liveness", return_value="alive"):
                autopilot._answered_external_waits(sr, store, out_live, run_ids={"r-live"})
            self.assertEqual(out_live["answered"], [])
            self.assertEqual(store.get_run("r-live")["status"], "waiting")

            # (2) Escalated wait blocks resuming when another wait resolves.
            store.create_run("r-esc", kind="background", worktree=str(sr), start_args={"autopilot": {}})
            store.transition("r-esc", ["queued"], "waiting", wait_reason=EXTERNAL_WAIT_REASON)
            w_r1 = external_wait.register_wait(
                store, owner_kind="run", owner_id="r-esc", channel="gitlab",
                target_ref="org/repo#2", suspend_run=False,
            )
            w_r2 = external_wait.register_wait(
                store, owner_kind="work_item", owner_id="WI-esc", run_id="r-esc",
                channel="gitlab", target_ref="org/repo#3", suspend_run=False,
            )
            external_wait.resolve_wait_manual(store, w_r1["wait_id"], summary="ok", state_root=sr)
            store.transition_external_wait(w_r2["wait_id"], ["pending"], "escalated")
            out_esc = {"answered": []}
            with mock.patch.object(autopilot, "_effective_liveness", return_value="exited"), \
                 mock.patch.object(autopilot, "_head_code", return_value=None):
                autopilot._answered_external_waits(sr, store, out_esc, run_ids={"r-esc"})
            self.assertEqual(out_esc["answered"], [])

            # (3) All-cancelled waits resume run instead of stranding forever.
            store.create_run("r-can", kind="background", worktree=str(sr), start_args={"autopilot": {}})
            store.transition("r-can", ["queued"], "waiting", wait_reason=EXTERNAL_WAIT_REASON)
            w_c1 = external_wait.register_wait(
                store, owner_kind="run", owner_id="r-can", channel="gitlab",
                target_ref="org/repo#4", suspend_run=False,
            )
            external_wait.cancel_wait(store, w_c1["wait_id"], reason="owner cancelled")
            out_can = {"answered": []}
            with mock.patch.object(autopilot, "_effective_liveness", return_value="exited"), \
                 mock.patch.object(autopilot, "_head_code", return_value=None):
                autopilot._answered_external_waits(sr, store, out_can, run_ids={"r-can"})
            self.assertEqual(len(out_can["answered"]), 1)
            self.assertEqual(store.get_run("r-can")["status"], "queued")

    def test_workbench_external_callback_checks_origin(self):
        import urllib.error
        import urllib.request
        import threading
        import workbench_server
        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp)
            srv = workbench_server.WorkbenchHTTPServer(("127.0.0.1", 0), state_root=sr, token=None)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/callbacks/external",
                    data=b'{"channel":"webhook","payload":"hi"}',
                    headers={
                        "Content-Type": "application/json",
                        "Origin": "https://evil.example",
                    },
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(cm.exception.code, 403)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_registry_declares_wait_poller_port(self):
        from core.workflow import registry
        self.assertIn("wait_poller", registry.COLLECT_PORTS)

    def test_register_wait_does_not_suspend_queued_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp)
            store = RunStore(default_db_path(sr))
            store.create_run("r-q", kind="background", status="queued", start_args={"autopilot": {}})
            w = external_wait.register_wait(
                store, owner_kind="run", owner_id="r-q", channel="gitlab",
                target_ref="org/repo#1", suspend_run=True, state_root=sr,
            )
            self.assertFalse(w["run_suspended"])
            self.assertEqual(store.get_run("r-q")["status"], "queued")

    def test_late_reply_not_suppressed_by_unrelated_stage_b_irrelevant(self):
        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp)
            store = RunStore(default_db_path(sr))
            w_done = external_wait.register_wait(
                store, owner_kind="work_item", owner_id="WI-ld", channel="dingtalk",
                target_ref="cid-late", correlation_token="EW-LATE9999", suspend_run=False,
            )
            external_wait.resolve_wait_manual(store, w_done["wait_id"], summary="first", state_root=sr)
            external_wait.register_wait(
                store, owner_kind="work_item", owner_id="WI-other", channel="dingtalk",
                target_ref="cid-late", correlation_token="EW-OTHER111", suspend_run=False,
            )
            res = external_wait.ingest_event(
                store, channel="dingtalk", source_ref="cid-late", actor="alice",
                payload="late follow-up EW-LATE9999", idempotency_key="late-irr-1",
                state_root=sr,
                llm_judge=lambda _p, _c: {"verdict": "irrelevant", "reason": "not for other wait", "confidence": "high"},
            )
            self.assertEqual(len(res["late_waits"]), 1)
            self.assertEqual(res["late_waits"][0]["wait_id"], w_done["wait_id"])
            self.assertEqual(res["event"]["match_verdict"], "late")

    def test_check_timers_requires_hitl_id_and_closes_leaked_on_cas_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp)
            store = RunStore(default_db_path(sr))
            t0 = dt.datetime(2026, 12, 30, 2, 0, tzinfo=dt.timezone.utc)
            w = external_wait.register_wait(
                store, owner_kind="work_item", owner_id="WI-nohitl", channel="gitlab",
                target_ref="org/repo#99", deadline_after_sec=5, suspend_run=False, now=t0,
            )
            # Without state_root, no HITL card can be opened so wait MUST stay pending.
            res_none = external_wait.check_timers(store, state_root=None, now=t0 + dt.timedelta(seconds=10))
            self.assertEqual(res_none["escalated"], [])
            self.assertTrue(res_none.get("errors"))
            self.assertEqual(store.get_external_wait(w["wait_id"])["status"], "pending")

            # If CAS fails after opening HITL card, close_item(..., reason="superseded") is called.
            with mock.patch.object(external_wait, "_open_owner_notice", return_value="hitl-leaked-1"), \
                 mock.patch.object(store, "transition_external_wait", return_value=False), \
                 mock.patch.object(external_wait.hitl_mod, "close_item") as mock_close:
                res_cas = external_wait.check_timers(store, state_root=sr, now=t0 + dt.timedelta(seconds=10))
            self.assertEqual(res_cas["escalated"], [])
            mock_close.assert_called_once_with(sr, "hitl-leaked-1", reason="superseded", by="external_wait")

    def test_answered_external_waits_mixed_all_and_any_siblings(self):
        import autopilot
        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp)
            store = RunStore(default_db_path(sr))

            # (1) fan_in_mode='all' with 1 resolved + 1 cancelled keeps BOTH in resume_body.
            store.create_run("r-mix", kind="background", worktree=str(sr), start_args={"autopilot": {}})
            store.transition("r-mix", ["queued"], "waiting", wait_reason=EXTERNAL_WAIT_REASON)
            wm1 = external_wait.register_wait(
                store, owner_kind="run", owner_id="r-mix", channel="gitlab",
                target_ref="org/repo#11", group_id="g-mix", fan_in_mode="all", suspend_run=False,
            )
            wm2 = external_wait.register_wait(
                store, owner_kind="run", owner_id="r-mix", channel="gitlab",
                target_ref="org/repo#12", group_id="g-mix", fan_in_mode="all", suspend_run=False,
            )
            external_wait.resolve_wait_manual(store, wm1["wait_id"], summary="MIX_OK_PAYLOAD", state_root=sr)
            external_wait.cancel_wait(store, wm2["wait_id"], reason="closed no reply")
            out_mix = {"answered": []}
            with mock.patch.object(autopilot, "_effective_liveness", return_value="exited"), \
                 mock.patch.object(autopilot, "_head_code", return_value=None):
                autopilot._answered_external_waits(sr, store, out_mix, run_ids={"r-mix"})
            self.assertEqual(len(out_mix["answered"]), 1)
            self.assertEqual(set(out_mix["answered"][0]["external_waits"]), {wm1["wait_id"], wm2["wait_id"]})
            prompt_path = Path(store.get_run("r-mix")["start_args"]["autopilot"]["resume"]["prompt_file"])
            prompt_text = prompt_path.read_text(encoding="utf-8")
            self.assertIn("MIX_OK_PAYLOAD", prompt_text)
            self.assertIn(wm2["wait_id"], prompt_text)

            # (2) fan_in_mode='any' closes remaining pending sibling as cancelled when satisfied.
            store.create_run("r-any", kind="background", worktree=str(sr), start_args={"autopilot": {}})
            store.transition("r-any", ["queued"], "waiting", wait_reason=EXTERNAL_WAIT_REASON)
            wa1 = external_wait.register_wait(
                store, owner_kind="run", owner_id="r-any", channel="gitlab",
                target_ref="org/repo#21", group_id="g-any", fan_in_mode="any", suspend_run=False,
            )
            wa2 = external_wait.register_wait(
                store, owner_kind="run", owner_id="r-any", channel="gitlab",
                target_ref="org/repo#22", group_id="g-any", fan_in_mode="any", suspend_run=False,
            )
            external_wait.resolve_wait_manual(store, wa1["wait_id"], summary="ANY_WIN", state_root=sr)
            out_any = {"answered": []}
            with mock.patch.object(autopilot, "_effective_liveness", return_value="exited"), \
                 mock.patch.object(autopilot, "_head_code", return_value=None):
                autopilot._answered_external_waits(sr, store, out_any, run_ids={"r-any"})
            self.assertEqual(store.get_external_wait(wa2["wait_id"])["status"], "cancelled")

    def test_autopilot_send_rejects_external_wait(self):
        import autopilot
        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp)
            store = RunStore(default_db_path(sr))
            store.create_run("r-send-ew", kind="background", worktree=str(sr), start_args={"autopilot": {}})
            store.transition("r-send-ew", ["queued"], "waiting", wait_reason=EXTERNAL_WAIT_REASON)
            with self.assertRaises(autopilot.AutopilotError):
                autopilot.send(sr, "r-send-ew", "hello")

    def test_delivery_wait_cli_and_hitl_answer_seam(self):
        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp)
            env = {
                **os.environ,
                "HOME": str(sr),
                "LOOME_STATE_ROOT": str(sr),
                "LOOME_EXTERNAL_WAIT_Q_LLM_CMD": "",
            }

            def _cli(*args: str) -> dict:
                proc = subprocess.run(
                    [sys.executable, "-B", str(LOOME_ROOT / "core" / "delivery-workflow" / "delivery.py"), *args],
                    capture_output=True, text=True, env=env, check=False,
                )
                self.assertEqual(proc.returncode, 0, f"cmd={args} stderr={proc.stderr} stdout={proc.stdout}")
                return json.loads(proc.stdout.strip().splitlines()[-1])

            store = RunStore(default_db_path(sr))
            w1 = external_wait.register_wait(
                store, owner_kind="work_item", owner_id="WI-cli1", channel="gitlab",
                target_ref="org/repo#101", suspend_run=False,
            )
            w2 = external_wait.register_wait(
                store, owner_kind="work_item", owner_id="WI-cli2", channel="gitlab",
                target_ref="org/repo#102", suspend_run=False,
            )
            c_res = _cli("wait", "cancel", w1["wait_id"], "--reason", "cli cancel")
            self.assertTrue(c_res["ok"])
            self.assertEqual(store.get_external_wait(w1["wait_id"])["status"], "cancelled")

            r_res = _cli("wait", "resolve", w2["wait_id"], "--summary", "cli resolved")
            self.assertTrue(r_res["ok"])
            self.assertEqual(store.get_external_wait(w2["wait_id"])["status"], "resolved")

            p_res = _cli("wait", "poll")
            self.assertTrue(p_res["ok"])
            t_res = _cli("wait", "timers")
            self.assertTrue(t_res["ok"])

            # End-to-end delivery.py hitl answer on escalated external_wait card + idempotent retry.
            t0 = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=60)
            w3 = external_wait.register_wait(
                store, owner_kind="work_item", owner_id="WI-cli3", channel="gitlab",
                target_ref="org/repo#103", deadline_at=t0.isoformat(timespec="seconds"), suspend_run=False,
            )
            esc = external_wait.check_timers(store, state_root=sr)
            hitl_id = esc["escalated"][0]["hitl_id"]
            ans1 = _cli("hitl", "answer", hitl_id, "continue anyway", "--text", "ok go", "--by", "owner")
            self.assertTrue(ans1["ok"])
            self.assertEqual(store.get_external_wait(w3["wait_id"])["status"], "resolved")
            # Re-answer recovers idempotently without creating orphan events.
            ans2 = _cli("hitl", "answer", hitl_id, "continue anyway", "--text", "ok go", "--by", "owner")
            self.assertTrue(ans2["ok"])
            self.assertEqual(len(store.list_external_events(matched_wait_id=w3["wait_id"])), 1)

    def test_discover_wait_adapters_with_plugin_layers(self):
        from core.workflow import plugins as plugins_mod
        enabled = [plugins_mod.Layer(kind=plugins_mod.PROJECT, label="test", plugins={"enabled": ["gitlab"]})]
        found_on = external_wait.discover_wait_adapters(LOOME_ROOT / "adapters", plugin_layers=enabled)
        self.assertIn("gitlab", found_on)
        self.assertNotIn("tapd", found_on)

        disabled = [plugins_mod.Layer(kind=plugins_mod.PROJECT, label="test", plugins={"disabled": ["gitlab"]})]
        found_off = external_wait.discover_wait_adapters(LOOME_ROOT / "adapters", plugin_layers=disabled)
        self.assertEqual(found_off, {})

    def test_any_group_siblings_not_cancelled_before_ready_or_on_drift(self):
        import autopilot
        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp)
            store = RunStore(default_db_path(sr))
            store.create_run("r-any-hold", kind="background", worktree=str(sr), start_args={"autopilot": {}})
            store.transition("r-any-hold", ["queued"], "waiting", wait_reason=EXTERNAL_WAIT_REASON)
            wa1 = external_wait.register_wait(
                store, owner_kind="run", owner_id="r-any-hold", channel="gitlab",
                target_ref="org/repo#31", group_id="g-any-h", fan_in_mode="any", suspend_run=False,
            )
            wa2 = external_wait.register_wait(
                store, owner_kind="run", owner_id="r-any-hold", channel="gitlab",
                target_ref="org/repo#32", group_id="g-any-h", fan_in_mode="any", suspend_run=False,
            )
            w_other = external_wait.register_wait(
                store, owner_kind="run", owner_id="r-any-hold", channel="gitlab",
                target_ref="org/repo#33", suspend_run=False,
            )
            external_wait.resolve_wait_manual(store, wa1["wait_id"], summary="win", state_root=sr)
            # Blocked by pending ungrouped wait: sibling wa2 must stay pending.
            out1 = {"answered": []}
            with mock.patch.object(autopilot, "_effective_liveness", return_value="exited"), \
                 mock.patch.object(autopilot, "_head_code", return_value=None):
                autopilot._answered_external_waits(sr, store, out1, run_ids={"r-any-hold"})
            self.assertEqual(store.get_external_wait(wa2["wait_id"])["status"], "pending")

            # Blocked by HEAD drift: sibling wa2 must still stay pending.
            external_wait.resolve_wait_manual(store, w_other["wait_id"], summary="other", state_root=sr)
            out2 = {"answered": []}
            with mock.patch.object(autopilot, "_effective_liveness", return_value="exited"), \
                 mock.patch.object(autopilot, "_head_code", return_value="branch_drift"):
                autopilot._answered_external_waits(sr, store, out2, run_ids={"r-any-hold"})
            self.assertEqual(store.get_external_wait(wa2["wait_id"])["status"], "pending")
            self.assertTrue(out2.get("held_messages"))

    def test_external_wait_timers_surfaces_errors_and_drops_wake_on_expire(self):
        import autopilot
        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp)
            store = RunStore(default_db_path(sr))
            t0 = dt.datetime(2026, 12, 30, 3, 0, tzinfo=dt.timezone.utc)
            w_err = external_wait.register_wait(
                store, owner_kind="work_item", owner_id="WI-te", channel="gitlab",
                target_ref="org/repo#41", deadline_after_sec=5, suspend_run=False, now=t0,
            )
            out_err: dict = {}
            with mock.patch.object(external_wait, "_open_owner_notice", side_effect=RuntimeError("hitl fail")):
                autopilot._external_wait_timers(sr, store, t0 + dt.timedelta(seconds=10), out_err)
            self.assertIn("external_wait_timers", out_err)
            self.assertTrue(out_err["external_wait_timers"].get("errors"))
            self.assertEqual(store.get_external_wait(w_err["wait_id"])["status"], "pending")

            w_exp = external_wait.register_wait(
                store, owner_kind="work_item", owner_id="WI-tx", channel="gitlab",
                target_ref="org/repo#42", deadline_after_sec=5, deadline_action="expire",
                run_id="r-tx", suspend_run=False, now=t0,
            )
            with mock.patch.object(external_wait.wake_mod, "drop") as mock_drop:
                res_exp = external_wait.check_timers(store, state_root=sr, now=t0 + dt.timedelta(seconds=10))
            self.assertTrue(any(e["wait_id"] == w_exp["wait_id"] for e in res_exp["expired"]))
            self.assertGreaterEqual(mock_drop.call_count, 2)


if __name__ == "__main__":
    unittest.main()
