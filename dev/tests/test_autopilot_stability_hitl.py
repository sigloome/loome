"""Tests for autopilot stability & HITL hygiene (IT-49cd6c20 AC1)."""

from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import autopilot  # noqa: E402
import env_health  # noqa: E402
import landscape  # noqa: E402
import quota_runs  # noqa: E402
import test_autopilot_tick as tick_tests  # noqa: E402
import test_preflight as preflight_tests  # noqa: E402
from adapters.antigravity.runner import agy_runner  # noqa: E402
from adapters.codex.runner import codex_runner  # noqa: E402
from core.handoff import hitl  # noqa: E402
from core.runner.port import RunnerResult  # noqa: E402
from test_install import LoomeTestCase  # noqa: E402

NOW = dt.datetime(2026, 12, 18, 12, 0, tzinfo=dt.timezone.utc)
MIN = dt.timedelta(minutes=1)


def _load_claude_runner():
    import importlib.util
    path = REPO / "adapters" / "claude-code" / "runner" / "claude_runner.py"
    spec = importlib.util.spec_from_file_location("claude_runner_mod", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


CLAUDE_MOD = _load_claude_runner()



from _legacy_hitl_helper import open_legacy_hitl as _open_legacy_hitl

class CrossHostQuotaParsingTest(unittest.TestCase):
    """AC1.1: Structured quota/rate-limit events across claude-code, codex, and antigravity."""

    def test_claude_rate_limit_error_event_and_seconds(self):
        lines = [
            json.dumps({"type": "error", "error": {
                "type": "rate_limit_error", "resetsInSeconds": "120", "rateLimitType": "five_hour"}}),
            json.dumps({"type": "result", "is_error": True, "result": "rate limited", "session_id": "cs-1"}),
        ]
        res = CLAUDE_MOD.parse_stream(lines, exit_code=1)
        self.assertEqual((res.status, res.quota_window, res.session_id), ("quota", "5h", "cs-1"))
        self.assertIsNotNone(res.resume_after)

    def test_claude_assistant_rate_limit_without_rejected_info(self):
        lines = [json.dumps({"type": "assistant", "session_id": "cs-2", "error": "rate_limit"})]
        res = CLAUDE_MOD.parse_stream(lines, exit_code=1)
        self.assertEqual((res.status, res.session_id), ("quota", "cs-2"))

    def test_codex_iso_resets_at_and_http_429(self):
        ev_iso = {"type": "error", "error": {"code": "rate_limit_exceeded", "resets_at": "2026-12-18T14:00:00Z"}}
        res_iso = codex_runner.parse_jsonl([json.dumps(ev_iso)], exit_code=1)
        self.assertEqual((res_iso.status, res_iso.resume_after), ("quota", "2026-12-18T14:00:00Z"))

        ev_429 = {"type": "turn.failed", "error": {"status_code": 429, "retry_after": "90"}}
        res_429 = codex_runner.parse_jsonl([json.dumps(ev_429)], exit_code=1)
        self.assertEqual(res_429.status, "quota")
        self.assertIsNotNone(res_429.resume_after)

    def test_antigravity_go_duration_and_grpc_details(self):
        out = json.dumps({
            "conversation_id": "agy-1",
            "status": "RATE_LIMIT_EXCEEDED",
            "error": {
                "message": "quota hit",
                "details": [{"retryDelay": "1h2m3s"}],
            },
        })
        res = agy_runner.parse_json(out, exit_code=1)
        self.assertEqual((res.status, res.session_id), ("quota", "agy-1"))
        self.assertIsNotNone(res.resume_after)
        self.assertTrue(res.resume_after.endswith("Z"))


class QuotaTransitionIntegrationTest(preflight_tests.PreflightBase):
    """AC1.1: Quota RunnerResult transitions run to waiting(quota), not manual(runner)."""

    def test_quota_result_transitions_to_waiting_quota(self):
        qres = RunnerResult(
            text="", session_id="s-q1", exit_code=1, is_error=True,
            status="quota", resume_after="2026-12-18T13:00:00Z", quota_window="5h",
        )
        with mock.patch.object(quota_runs, "_execute", return_value=qres):
            out = self.start(pool="pa")
        row = self.row(out)
        self.assertEqual((row["status"], row["wait_reason"], row["error_code"]), ("waiting", "quota", "quota"))


class TransientNetworkBackoffTest(tick_tests.Base):
    """AC1.2: Structured transport/TLS/stream-disconnect errors retry with backoff before manual."""

    def test_runners_classify_transport_errors(self):
        c_res = CLAUDE_MOD.parse_stream([
            json.dumps({"type": "error", "error": {"type": "api_connection_error", "message": "tls handshake eof"}})
        ], exit_code=1)
        self.assertEqual(c_res.error_code, "transient_network")
        self.assertEqual(CLAUDE_MOD.ClaudeRunner().parse_error_stream("stream disconnected before completion: tls handshake eof"),
                         "transient_network")

        x_res = codex_runner.parse_jsonl([
            json.dumps({"type": "turn.failed", "error": {"message": "stream disconnected before completion: tls handshake eof"}})
        ], exit_code=1)
        self.assertEqual(x_res.error_code, "transient_network")
        self.assertEqual(codex_runner.CodexRunner().parse_error_stream("connection reset by peer"), "transient_network")

        a_res = agy_runner.parse_json(json.dumps({
            "status": "ERROR", "error": {"code": "ECONNRESET", "message": "socket hang up"}
        }), exit_code=1)
        self.assertEqual(a_res.error_code, "transient_network")

    def test_autopilot_retries_transient_network_with_backoff_then_escalates(self):
        rid = "r-net-1"
        self.mk(rid, "manual", host="hosta", pool="pa", error_code="transient_network",
                start_args={"cwd": str(self.tmp), "task_type": "implement"})

        # Attempts 1, 2, 3 transition manual -> waiting(environment) with growing backoff.
        prev_resume = None
        for expected_attempt in (1, 2, 3):
            out = self.tick(now=NOW)
            row = self.row(rid)
            self.assertEqual((row["status"], row["wait_reason"]), ("waiting", "environment"))
            self.assertEqual(row["start_args"]["autopilot"]["transient_attempts"], expected_attempt)
            self.assertEqual(self.open_items("H6"), [])
            self.assertTrue(any(r["run_id"] == rid and r.get("reason") == "transient_network" for r in out["requeued"]))
            if prev_resume is not None:
                self.assertGreater(row["resume_after"], prev_resume)
            prev_resume = row["resume_after"]
            # Simulate the resumed attempt being claimed and failing again with transient_network.
            self.assertTrue(self.store().claim_resume(rid))
            self.assertTrue(self.store().transition(rid, ["running"], "manual", wait_reason=None, resume_after=None,
                                                    error_code="transient_network", error_detail="transient_network"))

        # 4th failure exceeds cap (3): stays manual and routes to ops_recovery.
        self.tick(now=NOW)
        row = self.row(rid)
        self.assertEqual(row["status"], "manual")
        self.assertEqual(self.open_items("H6"), [])
        self.assertTrue(any((r.get("binding") or {}).get("run_id") == rid and r.get("code") == "transient_network"
                            for r in hitl.list_ops_recovery(self.sr, status="open")))

    def test_transient_retries_clears_host_when_no_session_and_skips_chat_or_gated(self):
        # Session-less background run clears host/pool so _resume_claimed re-launches via _launch_first.
        self.mk("r-nosess", "manual", host="hosta", pool="pa", error_code="transient_network",
                start_args={"cwd": str(self.tmp), "task_type": "implement"})
        # Chat run must not be touched by _transient_retries.
        self.mk("r-chat", "manual", kind="chat", host="hosta", pool="pa", error_code="transient_network",
                start_args={"cwd": str(self.tmp), "task_type": "chat"})
        # Gated run (has .loome-result.json) must not be retried.
        gated_dir = Path(tempfile.mkdtemp(dir=self.tmp))
        (gated_dir / ".loome-result.json").write_text("{}", encoding="utf-8")
        self.mk("r-gated", "manual", host="hosta", pool="pa", error_code="transient_network",
                start_args={"cwd": str(gated_dir), "task_type": "implement"})

        self.tick(now=NOW)
        nosess = self.row("r-nosess")
        self.assertEqual((nosess["status"], nosess["wait_reason"], nosess["host"], nosess["pool"]),
                         ("waiting", "environment", None, None))
        self.assertEqual(self.row("r-chat")["status"], "manual")
        self.assertEqual(self.row("r-gated")["status"], "manual")


class AgyStreamDropAutoResumeTest(preflight_tests.PreflightBase):
    """[WI-83e4191b] End-to-end auto-resume on Antigravity stream-loss / agent interruption."""

    def _init_dirty_worktree(self) -> tuple[str, Path]:
        import subprocess

        branch = "autopilot/WI-f3829af8"
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.test",
                        "init", "-q", "-b", branch, str(self.work)], check=True)
        base_file = self.work / "tracked.txt"
        base_file.write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.work), "add", "tracked.txt"], check=True)
        subprocess.run(["git", "-C", str(self.work), "-c", "user.name=t", "-c", "user.email=t@example.test",
                        "commit", "-q", "-m", "init"], check=True)
        base_file.write_text("uncommitted edit\n", encoding="utf-8")
        return branch, base_file

    def _enable_autopilot(self) -> None:
        cfg_dir = self.state / "config"
        cfg_dir.mkdir(exist_ok=True)
        (cfg_dir / "autopilot.json").write_text(
            json.dumps({"enabled": True, "resume": {"max_attempts": 3}}), encoding="utf-8",
        )

    def _stream_drop_result(self, session_id: str) -> RunnerResult:
        payload = json.dumps({
            "conversation_id": session_id,
            "status": "ERROR",
            "response": "Waiting for the vitest run to finish.",
            "error": (
                "the connection to the agent was interrupted before the response finished: "
                "conversation update stream lost: subscriber fell behind updates, stalled for 7s"
            ),
            "usage": {"input_tokens": 120, "output_tokens": 30},
        })
        return agy_runner.parse_json(payload, exit_code=1)

    def test_agy_stream_drop_auto_resumes_same_session_without_losing_edits_or_opening_h6(self):
        branch, dirty_file = self._init_dirty_worktree()
        self._enable_autopilot()
        sess_id = "20bb842c-acb7-4961-866e-3a8267ee6e29"

        drop_res = self._stream_drop_result(sess_id)
        with mock.patch.object(quota_runs, "_execute", return_value=drop_res):
            started = self.start(pool="pa")
        rid = started["run"]["run_id"]
        row = self.row(started)
        self.assertEqual(
            (row["status"], row["error_code"], row["error_detail"], row["session_id"]),
            ("manual", "transient_network", "exit_1", sess_id),
        )
        self.assertNotIn("pool:pa", env_health.entries(self.state))

        # Tick retries automatically with backoff, preserving session/host/pool and opening no H6.
        tick_out = autopilot.tick(
            self.state, now=preflight_tests.NOW, reader=tick_tests.Reader(),
            launcher=lambda *a: 0, sched_cfg=self.cfg,
        )
        row = self.row(started)
        self.assertEqual((row["status"], row["wait_reason"]), ("waiting", "environment"))
        self.assertEqual((row["session_id"], row["host"], row["pool"], row["branch"]),
                         (sess_id, "hosta", "pa", branch))
        self.assertEqual(row["start_args"]["autopilot"]["transient_attempts"], 1)
        self.assertTrue(any(r["run_id"] == rid and r.get("reason") == "transient_network"
                            for r in tick_out["requeued"]))
        self.assertEqual([i for i in hitl.list_items(self.state, status="open") if i.get("gate") == "H6"], [])
        self.assertEqual(dirty_file.read_text(encoding="utf-8"), "uncommitted edit\n")

        # Once backoff elapses, resume_due continues the exact same session in the dirty worktree.
        resume_at = dt.datetime.fromisoformat(row["resume_after"].replace("Z", "+00:00")) + MIN
        seen_requests = []

        def _fake_resume_exec(_runner, request, _on_pid):
            seen_requests.append(request)
            return RunnerResult(
                text="finished tests and committed", session_id=sess_id,
                exit_code=0, status="done", is_error=False,
            )

        with mock.patch.object(quota_runs, "_execute", side_effect=_fake_resume_exec):
            res_out = self.resume(resume_at)
        self.assertIsNotNone(res_out["resumed"])
        self.assertEqual(len(seen_requests), 1)
        self.assertEqual(seen_requests[0].resume_session_id, sess_id)
        self.assertEqual(seen_requests[0].cwd.resolve(), self.work.resolve())
        self.assertEqual(dirty_file.read_text(encoding="utf-8"), "uncommitted edit\n")
        row = self.row(started)
        self.assertEqual(row["status"], "ready")
        self.assertEqual([i for i in hitl.list_items(self.state, status="open") if i.get("gate") == "H6"], [])

    def test_agy_stream_drop_escalates_to_h6_after_retry_cap(self):
        self._init_dirty_worktree()
        self._enable_autopilot()
        sess_id = "20bb842c-acb7-4961-866e-3a8267ee6e29"

        drop_res = self._stream_drop_result(sess_id)
        with mock.patch.object(quota_runs, "_execute", return_value=drop_res):
            started = self.start(pool="pa")
        rid = started["run"]["run_id"]
        now = preflight_tests.NOW
        for expected in (1, 2, 3):
            autopilot.tick(
                self.state, now=now, reader=tick_tests.Reader(),
                launcher=lambda *a: 0, sched_cfg=self.cfg,
            )
            row = self.row(started)
            self.assertEqual((row["status"], row["wait_reason"]), ("waiting", "environment"))
            self.assertEqual(row["start_args"]["autopilot"]["transient_attempts"], expected)
            self.assertEqual([i for i in hitl.list_items(self.state, status="open") if i.get("gate") == "H6"], [])
            now = dt.datetime.fromisoformat(row["resume_after"].replace("Z", "+00:00")) + MIN
            with mock.patch.object(quota_runs, "_execute", return_value=drop_res):
                self.resume(now)

        # 4th failure hits the cap (3): stays manual and routes to ops_recovery.
        autopilot.tick(
            self.state, now=now, reader=tick_tests.Reader(),
            launcher=lambda *a: 0, sched_cfg=self.cfg,
        )
        row = self.row(started)
        self.assertEqual((row["status"], row["error_code"]), ("manual", "transient_network"))
        self.assertEqual([i for i in hitl.list_items(self.state, status="open") if i.get("gate") == "H6"], [])
        ops = [r for r in hitl.list_ops_recovery(self.state, status="open")
               if (r.get("binding") or {}).get("run_id") == rid]
        self.assertEqual(len(ops), 1)


class PoolEnvHealthCircuitBreakerTest(preflight_tests.PreflightBase):
    """AC1.3: Config/auth/billing errors trip env_health immediately and consolidate to one pool H6."""

    def test_billing_error_trips_pool_wide_env_health_and_blocks_subsequent_runs(self):
        billing = RunnerResult(
            "", status="failed", is_error=True, exit_code=1,
            error_code="billing_error", error_message="billing disabled",
        )
        with mock.patch.object(quota_runs, "_execute", return_value=billing) as run1:
            out1 = self.start(pool="pa")
        self.assertEqual(run1.call_count, 1)
        self.assertEqual(self.row(out1)["wait_reason"], "environment")
        rec = env_health.entries(self.state)["pool:pa"]
        self.assertEqual((rec["kind"], rec["cause"], rec["model"]), ("config", "billing_error", None))

        # Pool-wide record (model=None) blocks even a different model on the same pool without launching.
        self.assertIsNotNone(env_health.blocked(self.state, "pool:pa", preflight_tests.NOW + MIN, model="other-model"))
        with mock.patch.object(quota_runs, "_execute") as run2:
            out2 = self.start(pool="pa")
        self.assertEqual(run2.call_count, 0)
        self.assertEqual(self.row(out2)["wait_reason"], "environment")

    def test_multiple_manual_config_failures_consolidate_to_one_pool_h6(self):
        class _Consolidate(tick_tests.Base):
            def test(self):
                for i in range(3):
                    self.mk(f"r-cfg-{i}", "manual", host="hosta", pool="pa", error_code="billing_error",
                            start_args={"cwd": str(self.tmp), "task_type": "implement"})
                self.tick(now=NOW, sched_cfg={"pools": {"pa": {"host": "hosta"}}, "preflight": {"enabled": True}})
                h6 = self.open_items("H6")
                self.assertEqual(len(h6), 1)
                self.assertEqual(h6[0]["origin"], {"kind": "record", "record_kind": "environment", "ref": "pool:pa|billing_error"})
        c = _Consolidate("test")
        c.setUp()
        try:
            c.test()
        finally:
            c.tearDown()

    def test_finished_opens_per_run_h6_when_sched_cfg_none_and_upgrades_transient_to_config(self):
        class _Edge(tick_tests.Base):
            def test(self):
                # 1. sched_cfg=None must NOT suppress per-run H6.
                self.mk("r-nosched", "manual", host="hosta", pool="pa", error_code="billing_error",
                        start_args={"cwd": str(self.tmp), "task_type": "implement"})
                with mock.patch.object(quota_runs, "load_config", side_effect=quota_runs.QuotaRunsError("unusable")):
                    self.tick(now=NOW, sched_cfg=None)
                h6 = self.open_items("H6")
                self.assertEqual(len(h6), 1)
                self.assertEqual(h6[0]["origin"]["run_id"], "r-nosched")

                # 2. Existing transient record upgrades to config and opens one pool-level H6.
                sched = {"pools": {"pb": {"host": "hostb"}}, "preflight": {"enabled": True, "owner_after_min": 60}}
                env_health.report(self.sr, "pool:pb", "transient", "model_not_found", "run", NOW, sched, model="m-b")
                self.mk("r-upgrade", "manual", host="hostb", pool="pb", model="m-b", error_code="model_not_found",
                        start_args={"cwd": str(self.tmp), "task_type": "implement"})
                self.tick(now=NOW, sched_cfg=sched)
                rec = env_health.entries(self.sr)["pool:pb"]
                self.assertEqual((rec["kind"], rec["cause"]), ("config", "model_not_found"))
                pool_h6 = [i for i in self.open_items("H6")
                           if (i.get("origin") or {}).get("ref") == "pool:pb|model_not_found"]
                self.assertEqual(len(pool_h6), 1)
        e = _Edge("test")
        e.setUp()
        try:
            e.test()
        finally:
            e.tearDown()


class HitlNoticeSeparationTest(LoomeTestCase):
    """AC1.4: Informational notices/digests stay separated from blocking HITL items."""

    def setUp(self):
        super().setUp()
        self.sr = Path(tempfile.mkdtemp(dir=self.tmp))

    def test_hitl_list_and_landscape_separate_notices(self):
        blocking = _open_legacy_hitl(
            self.sr, hitl_type="acceptance_release", title="Merge branch?",
            choices=["accept", "rework"], origin={"kind": "record", "record_kind": "intake", "ref": "IN-1"},
        )
        notice = _open_legacy_hitl(
            self.sr, hitl_type="triage_decision", title="loome 反馈日报",
            choices=[], origin={"kind": "notice", "record_kind": "feedback", "source": "digest"},
        )

        self.assertFalse(hitl.is_notice(blocking))
        self.assertTrue(hitl.is_notice(notice))
        self.assertEqual([i["id"] for i in hitl.list_items(self.sr, include_notices=False)], [blocking["id"]])

        # CLI `hitl list` excludes notices from `items` by default and puts them in `notices`.
        import os
        import subprocess
        env = {**os.environ, "HOME": str(self.home), "LOOME_STATE_ROOT": str(self.sr)}
        proc1 = subprocess.run(
            [sys.executable, str(REPO / "core" / "delivery-workflow" / "delivery.py"), "hitl", "list"],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(proc1.returncode, 0, proc1.stderr)
        data = json.loads(proc1.stdout)["data"]
        self.assertEqual([i["id"] for i in data["items"]], [blocking["id"]])
        self.assertEqual([i["id"] for i in data["notices"]], [notice["id"]])

        # `--include-notices` includes them in `items`.
        proc2 = subprocess.run(
            [sys.executable, str(REPO / "core" / "delivery-workflow" / "delivery.py"),
             "hitl", "list", "--include-notices"],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        data2 = json.loads(proc2.stdout)["data"]
        self.assertEqual({i["id"] for i in data2["items"]}, {blocking["id"], notice["id"]})

        # `landscape.snapshot` (`delivery.py status`) keeps blocking `hitl` separate from `notices`.
        snap = landscape.snapshot(self.sr, now=NOW)
        self.assertEqual([i["id"] for i in snap["hitl"]], [blocking["id"]])
        self.assertEqual([i["id"] for i in snap["notices"]], [notice["id"]])


if __name__ == "__main__":
    unittest.main()
