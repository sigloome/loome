"""Telemetry module, CLI (`delivery.py metrics`), and workbench `/api/metrics` + SSE tests (IN-f9370a57).

Uses fake HOME, isolated state root, and synthetic JSONL fixtures for Antigravity, Claude Code, and Codex.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import sqlite3
import stat
import sys
import time
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO))

import telemetry  # noqa: E402
import workbench_server  # noqa: E402
from dev.tests.test_workbench import WorkbenchCase  # noqa: E402


def _iso(ms: int) -> str:
    return dt.datetime.fromtimestamp(ms / 1000.0, tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _write_jsonl(path: Path, records: list[dict], trailing_partial: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(r) + "\n" for r in records) + trailing_partial
    path.write_text(text, encoding="utf-8")


class TelemetryTests(WorkbenchCase):
    _OVERRIDE_ENV_VARS = ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "ANTIGRAVITY_HOME", "ANTIGRAVITY_CLI_HOME")

    def setUp(self):
        super().setUp()
        self.home = self.tmp / "home"
        self.home.mkdir(parents=True, exist_ok=True)
        self.env["HOME"] = str(self.home)
        for var in self._OVERRIDE_ENV_VARS:
            self.env.pop(var, None)
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        for var in self._OVERRIDE_ENV_VARS:
            if var in os.environ:
                old = os.environ.pop(var)
                self.addCleanup(os.environ.__setitem__, var, old)
        self.base_ms = int(dt.datetime(2026, 12, 23, 8, 0, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)

    def _enable_consent(self, *, env_name: str = "local", sessions: bool = True) -> None:
        cfg_dir = self.home / ".loome" / "local"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "environment.json").write_text(
            json.dumps({
                "env": env_name,
                "delivery": {"pipeline": {"sessions": sessions}},
            }),
            encoding="utf-8",
        )

    def _seed_antigravity(self) -> Path:
        t = self.base_ms
        # Place under orca/agy-sessions path to verify Orca session discovery too.
        p = (
            self.home
            / "Library"
            / "Application Support"
            / "orca"
            / "agy-sessions"
            / "default"
            / "brain"
            / "agy-sess-1"
            / ".system_generated"
            / "logs"
            / "transcript.jsonl"
        )
        recs = [
            {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": _iso(t - 120_000), "content": "hi"},
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "created_at": _iso(t - 50_000),  # 70s API latency -> api_over_60s alert!
                "model": "gemini-test",
                "input_tokens": 120_000,
                "output_tokens": 700,
                "cache_read_tokens": 90_000,  # ctx = 210K -> ctx_over_200k alert!
                "tool_calls": [{"name": "read_file", "args": {}}],
            },
            {"step_index": 2, "type": "GENERIC", "source": "MODEL", "created_at": _iso(t - 48_000), "content": "ok"},
        ]
        # Add 4 more consecutive single-tool turns to trigger serial_single_tool (total streak = 5)
        cur = t - 48_000
        for i in range(4):
            cur += 5_000
            recs.append({
                "step_index": 3 + i * 2,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "created_at": _iso(cur),
                "model": "gemini-test",
                "input_tokens": 1000,
                "output_tokens": 200,
                "cache_read_tokens": 500,
                "tool_calls": [{"name": "run_command", "args": {}}],
            })
            cur += 2_000
            recs.append({
                "step_index": 4 + i * 2,
                "type": "GENERIC",
                "source": "MODEL",
                "created_at": _iso(cur),
                "content": "ok",
            })
        _write_jsonl(p, recs)
        return p

    def _seed_claude(self) -> Path:
        t = self.base_ms
        p = self.home / ".claude" / "projects" / "demo" / "cc-sess-1.jsonl"
        recs = [
            {
                "type": "user",
                "sessionId": "cc-sess-1",
                "timestamp": _iso(t - 90_000),
                "origin": {"kind": "human"},
                "message": {"role": "user", "content": "fix bug"},
            },
            # Streaming chunk 1 for msg-1
            {
                "type": "assistant",
                "sessionId": "cc-sess-1",
                "timestamp": _iso(t - 85_000),
                "message": {
                    "id": "msg-1",
                    "model": "claude-test",
                    "content": [{"type": "text", "text": "thinking"}],
                    "usage": {"input_tokens": 1000, "output_tokens": 100, "cache_read_input_tokens": 4000, "cache_creation_input_tokens": 500},
                },
            },
            # Streaming chunk 2 for same msg-1 (should update, not double-count!)
            {
                "type": "assistant",
                "sessionId": "cc-sess-1",
                "timestamp": _iso(t - 80_000),
                "message": {
                    "id": "msg-1",
                    "model": "claude-test",
                    "content": [{"type": "tool_use", "id": "tu-1", "name": "Read", "input": {}}],
                    "usage": {"input_tokens": 1000, "output_tokens": 500, "cache_read_input_tokens": 4000, "cache_creation_input_tokens": 500},
                },
            },
            {
                "type": "attachment",
                "sessionId": "cc-sess-1",
                "timestamp": _iso(t - 79_000),
                "attachment": {"type": "hook_progress", "hookName": "PreToolUse", "durationMs": 350},
            },
            {
                "type": "user",
                "sessionId": "cc-sess-1",
                "timestamp": _iso(t - 76_000),
                "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu-1", "content": "ok"}]},
            },
            {
                "type": "user",
                "sessionId": "cc-sess-1",
                "timestamp": _iso(t - 66_000),
                "origin": {"kind": "human"},
                "message": {"role": "user", "content": "thanks"},
            },
        ]
        _write_jsonl(p, recs)
        return p

    def _seed_codex(self) -> Path:
        t = self.base_ms
        p = self.home / ".codex" / "sessions" / "2026" / "12" / "23" / "rollout-2026-12-23T08-00-00-cx-sess-1.jsonl"
        recs = [
            {"type": "session_meta", "timestamp": _iso(t - 100_000), "payload": {"id": "cx-sess-1"}},
            {"type": "turn_context", "timestamp": _iso(t - 95_000), "payload": {"model": "codex-test"}},
            {"type": "response_item", "timestamp": _iso(t - 90_000), "payload": {"type": "message", "role": "user", "content": "run"}},
            {
                "type": "event_msg",
                "ordinal": 1,
                "timestamp": _iso(t - 80_000),
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {
                            "input_tokens": 5000,
                            "cached_input_tokens": 3000,
                            "output_tokens": 400,
                            "cache_write_input_tokens": 0,
                        }
                    },
                },
            },
            {
                "type": "event_msg",
                "ordinal": 2,
                "timestamp": _iso(t - 20_000),
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {
                            "input_tokens": 8000,
                            "cached_input_tokens": 5000,
                            "output_tokens": 1000,
                            "cache_write_input_tokens": 0,
                        }
                    },
                },
            },
        ]
        _write_jsonl(p, recs)
        return p

    def _seed_quota(self) -> None:
        qdir = self.sr / "scheduling"
        qdir.mkdir(parents=True, exist_ok=True)
        (qdir / "quota.json").write_text(
            json.dumps({
                "refreshed_at": _iso(self.base_ms - 60_000),
                "buckets": [
                    {"pool": "primary", "window": "5h", "remaining_fraction": 0.72, "reset_at": _iso(self.base_ms + 3600_000), "source": "cli"}
                ],
                "errors": {},
            }),
            encoding="utf-8",
        )

    def test_unified_parsing_metrics_anomalies_and_quota(self):
        self._enable_consent()
        self._seed_antigravity()
        self._seed_claude()
        self._seed_codex()
        self._seed_quota()

        snap = telemetry.snapshot(
            self.sr,
            window_min=60,
            active_min=15,
            now_ms=self.base_ms,
            env={"HOME": str(self.home)},
            adapters_root=REPO / "adapters",
        )

        # DB directory and file permissions are owner-only (0o700 / 0o600)
        db_file = telemetry.default_db_path(self.sr)
        self.assertEqual(stat.S_IMODE(db_file.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(db_file.stat().st_mode), 0o600)

        # All 3 hosts discovered and ingested
        hosts = {m["host"] for m in snap["models"]}
        self.assertEqual(hosts, {"antigravity", "claude-code", "codex"})

        # Duration breakdown populated (API, tool, hook, human wait)
        dur = snap["durations_ms"]
        self.assertGreater(dur["api_ms"], 0)
        self.assertGreater(dur["tool_ms"], 0)
        self.assertEqual(dur["hook_ms"], 350)
        self.assertGreater(dur["human_wait_ms"], 0)
        self.assertAlmostEqual(sum(dur["shares"].values()), 1.0, delta=0.01)

        # Claude streaming dedup: 1 API call for msg-1, output_tokens == 500 (not 600)
        by_key = {(m["host"], m["model"]): m for m in snap["models"]}
        cc = by_key[("claude-code", "claude-test")]
        self.assertEqual(cc["calls"], 1)
        self.assertEqual(cc["output_tokens"], 500)
        self.assertEqual(cc["p50_latency_ms"], 10_000)
        self.assertGreater(cc["tok_s"], 0)
        self.assertGreater(cc["cache_hit_rate"], 0)

        # Codex cumulative delta: total input=8000 (cached=5000 -> uncached=3000), output=1000
        cx = by_key[("codex", "codex-test")]
        self.assertEqual(cx["calls"], 2)
        self.assertEqual(cx["input_tokens"], 3000)
        self.assertEqual(cx["cache_read_tokens"], 5000)
        self.assertEqual(cx["output_tokens"], 1000)

        # Sliding window TPM: 1m includes recent Antigravity + Codex turns
        self.assertGreater(snap["tpm"]["window_1m"], 0)
        self.assertGreater(snap["tpm"]["window_5m"], 0)

        # Quota linkage
        self.assertFalse(snap["quota"]["stale"])
        self.assertEqual(snap["quota"]["pools"]["primary"]["5h"]["remaining_fraction"], 0.72)

        # Anomalies on Antigravity session: all 3 red lights triggered!
        anomalies = {a["session_id"]: a for a in snap["anomalies"]}
        self.assertIn("agy-sess-1", anomalies)
        flags = set(anomalies["agy-sess-1"]["flags"])
        self.assertEqual(flags, {"ctx_over_200k", "api_over_60s", "serial_single_tool"})

        # Incremental sync skips unchanged files
        sync2 = telemetry.sync(self.sr, env={"HOME": str(self.home)}, adapters_root=REPO / "adapters", now_ms=self.base_ms)
        self.assertEqual(sync2["files_scanned"], 3)
        self.assertEqual(sync2["files_updated"], 0)
        self.assertEqual(sync2["events_ingested"], 0)

    def test_incremental_partial_line_and_truncation_reset(self):
        self._enable_consent()
        p = self.home / ".claude" / "projects" / "demo" / "inc-1.jsonl"
        r1 = {
            "type": "assistant",
            "sessionId": "inc-1",
            "timestamp": _iso(self.base_ms - 10_000),
            "message": {
                "id": "m1",
                "model": "claude-inc",
                "usage": {"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
            },
        }
        r2 = {
            "type": "assistant",
            "sessionId": "inc-1",
            "timestamp": _iso(self.base_ms - 5_000),
            "message": {
                "id": "m2",
                "model": "claude-inc",
                "usage": {"input_tokens": 200, "output_tokens": 75, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
            },
        }
        r2_line = json.dumps(r2)
        _write_jsonl(p, [r1], trailing_partial=r2_line[:20])

        s1 = telemetry.sync(self.sr, env={"HOME": str(self.home)}, adapters_root=REPO / "adapters", now_ms=self.base_ms)
        self.assertEqual(s1["events_ingested"], 1)

        # Finish writing the partial line
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(r2_line[20:] + "\n")
        s2 = telemetry.sync(self.sr, env={"HOME": str(self.home)}, adapters_root=REPO / "adapters", now_ms=self.base_ms)
        self.assertEqual(s2["files_updated"], 1)
        self.assertEqual(s2["events_ingested"], 1)

        snap = telemetry.snapshot(self.sr, refresh=False, now_ms=self.base_ms)
        self.assertEqual(snap["tokens"]["output"], 125)

        # Truncate file to just r2 -> should reset events for inc-1 cleanly
        _write_jsonl(p, [r2])
        s3 = telemetry.sync(self.sr, env={"HOME": str(self.home)}, adapters_root=REPO / "adapters", now_ms=self.base_ms)
        self.assertEqual(s3["files_updated"], 1)
        snap2 = telemetry.snapshot(self.sr, refresh=False, now_ms=self.base_ms)
        self.assertEqual(snap2["tokens"]["output"], 75)

    def test_cli_metrics_and_workbench_api_sse(self):
        self._enable_consent()
        # Seed relative to current wall clock so live CLI/HTTP 60m window returns populated data.
        orig_base = self.base_ms
        self.base_ms = int(time.time() * 1000)
        try:
            self._seed_claude()
        finally:
            self.base_ms = orig_base
        out = self.ok("metrics", "--window-min", "60", "--host", "claude-code")
        self.assertIn("durations_ms", out)
        self.assertIn("tpm", out)
        self.assertIn("models", out)
        self.assertIn("anomalies", out)
        self.assertEqual(len(out["models"]), 1)
        self.assertEqual(out["models"][0]["output_tokens"], 500)
        self.assertGreater(out["durations_ms"]["api_ms"], 0)

        srv = workbench_server.create_server(
            state_root=self.sr,
            host="127.0.0.1",
            port=0,
            adapters_root=REPO / "adapters",
        )
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            html = urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5).read().decode("utf-8")
            self.assertIn('data-tab="telemetry"', html)
            self.assertIn("view-telemetry", html)
            self.assertIn("remaining_fraction != null", html)
            self.assertIn("toast('Action succeeded');\n  await refresh();", html)
            self.assertNotIn("await renderTelemetry", html)

            raw = urllib.request.urlopen(f"http://127.0.0.1:{port}/api/metrics?window_min=60", timeout=5).read().decode("utf-8")
            data = json.loads(raw)
            self.assertIn("durations_ms", data)
            self.assertIn("tpm", data)
            self.assertFalse(data["consent_disabled"])
            self.assertEqual(len(data["models"]), 1)
            self.assertEqual(data["models"][0]["output_tokens"], 500)

            # Read SSE stream until `event: metrics` is received
            req = urllib.request.Request(f"http://127.0.0.1:{port}/api/events")
            with urllib.request.urlopen(req, timeout=5) as resp:
                seen_metrics = False
                for _ in range(20):
                    line = resp.readline().decode("utf-8")
                    if line.startswith("event: metrics"):
                        seen_metrics = True
                        break
                self.assertTrue(seen_metrics, "expected SSE event: metrics")
        finally:
            srv.stop_event.set()
            srv.shutdown()
            srv.server_close()
            t.join(timeout=3)

    def test_privacy_consent_and_no_session_envs(self):
        self._seed_claude()
        env = {"HOME": str(self.home)}
        db_file = telemetry.default_db_path(self.sr)

        # Default (no consent): disabled, no DB created, zero events, no internal rubric IDs
        snap_off = telemetry.snapshot(self.sr, env=env, adapters_root=REPO / "adapters", now_ms=self.base_ms)
        self.assertTrue(snap_off["consent_disabled"])
        self.assertTrue(snap_off["disabled_reason"])
        self.assertNotIn("PV-", snap_off["disabled_reason"])
        self.assertEqual(snap_off["models"], [])
        self.assertEqual(snap_off["quota"]["errors"], {})
        self.assertFalse(db_file.exists())

        # bot and cloud environments refused even with sessions=true
        for env_name in ("bot", "cloud"):
            self._enable_consent(env_name=env_name, sessions=True)
            s = telemetry.sync(self.sr, env=env, adapters_root=REPO / "adapters", now_ms=self.base_ms)
            self.assertTrue(s["consent_disabled"])
            self.assertIn(env_name, s["disabled_reason"])
            self.assertNotIn("PV-", s["disabled_reason"])
            self.assertFalse(db_file.exists())

        # local with sessions=true allowed
        self._enable_consent(env_name="local", sessions=True)
        snap_on = telemetry.snapshot(self.sr, env=env, adapters_root=REPO / "adapters", now_ms=self.base_ms)
        self.assertFalse(snap_on["consent_disabled"])
        self.assertIsNone(snap_on["disabled_reason"])
        self.assertEqual(len(snap_on["models"]), 1)
        self.assertTrue(db_file.exists())

        # Switching consent back off must also suppress cached read-only snapshot
        self._enable_consent(env_name="local", sessions=False)
        snap_revoked = telemetry.snapshot(
            self.sr, refresh=False, env=env, adapters_root=REPO / "adapters", now_ms=self.base_ms
        )
        self.assertTrue(snap_revoked["consent_disabled"])
        self.assertEqual(snap_revoked["models"], [])

    def test_cold_scan_mtime_window_skips_old_files_without_bookmarking(self):
        self._enable_consent()
        env = {"HOME": str(self.home)}
        old_p = self.home / ".claude" / "projects" / "demo" / "old-sess.jsonl"
        _write_jsonl(old_p, [{
            "type": "assistant",
            "sessionId": "old-sess",
            "timestamp": _iso(self.base_ms - 5 * 3600_000),
            "message": {
                "id": "m-old",
                "model": "claude-old",
                "usage": {"input_tokens": 100, "output_tokens": 50},
            },
        }])
        old_ts = (self.base_ms / 1000.0) - 5 * 3600
        os.utime(old_p, (old_ts, old_ts))

        # 60m window (+1h grace = 2h cutoff) skips 5h-old file and does NOT bookmark it
        s1 = telemetry.sync(
            self.sr, env=env, adapters_root=REPO / "adapters", now_ms=self.base_ms, window_min=60
        )
        self.assertEqual(s1["files_updated"], 0)
        self.assertEqual(s1["events_ingested"], 0)

        # Wider window (600m = 10h) picks it up because it was not bookmarked
        s2 = telemetry.sync(
            self.sr, env=env, adapters_root=REPO / "adapters", now_ms=self.base_ms, window_min=600
        )
        self.assertEqual(s2["files_updated"], 1)
        self.assertEqual(s2["events_ingested"], 1)

    def test_readonly_snapshot_and_scoped_reset_events(self):
        self._enable_consent()
        env = {"HOME": str(self.home)}
        p_a = self.home / ".claude" / "projects" / "proj-a" / "shared-sid.jsonl"
        p_b = self.home / ".claude" / "projects" / "proj-b" / "shared-sid.jsonl"
        rec_a = {
            "type": "assistant",
            "sessionId": "shared-sid",
            "timestamp": _iso(self.base_ms - 10_000),
            "message": {"id": "ma-1", "model": "claude-a", "usage": {"input_tokens": 10, "output_tokens": 100}},
        }
        rec_b = {
            "type": "assistant",
            "sessionId": "shared-sid",
            "timestamp": _iso(self.base_ms - 8_000),
            "message": {"id": "mb-1", "model": "claude-b", "usage": {"input_tokens": 10, "output_tokens": 200}},
        }
        _write_jsonl(p_a, [rec_a])
        _write_jsonl(p_b, [rec_b])
        telemetry.sync(self.sr, env=env, adapters_root=REPO / "adapters", now_ms=self.base_ms)

        # Truncate file A to an empty valid line; file B events for same session_id must survive
        _write_jsonl(p_a, [{"type": "user", "sessionId": "shared-sid", "timestamp": _iso(self.base_ms - 5_000), "message": {"role": "user", "content": ""}}])
        telemetry.sync(self.sr, env=env, adapters_root=REPO / "adapters", now_ms=self.base_ms)

        # Checkpoint & remove WAL/SHM, then verify refresh=False performs zero DB writes
        # (no immutable=1 race on live WAL DB; SQLite ?mode=ro may recreate a 0-byte -wal/-shm coordinator).
        db_file = telemetry.default_db_path(self.sr)
        conn = sqlite3.connect(str(db_file))
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()
        wal = db_file.with_name(db_file.name + "-wal")
        shm = db_file.with_name(db_file.name + "-shm")
        if wal.exists():
            wal.unlink()
        if shm.exists():
            shm.unlink()
        db_bytes_before = db_file.read_bytes()
        db_mtime_before = db_file.stat().st_mtime_ns

        snap = telemetry.snapshot(self.sr, refresh=False, env=env, adapters_root=REPO / "adapters", now_ms=self.base_ms)
        self.assertEqual(snap["tokens"]["output"], 200)
        self.assertEqual(db_file.read_bytes(), db_bytes_before)
        self.assertEqual(db_file.stat().st_mtime_ns, db_mtime_before)
        self.assertEqual(wal.stat().st_size if wal.exists() else 0, 0)

    def test_claude_split_chunk_parallel_tools_hook_and_synthetic(self):
        self._enable_consent()
        env = {"HOME": str(self.home)}
        p = self.home / ".claude" / "projects" / "demo" / "cc-parallel.jsonl"
        recs = []
        cur = self.base_ms - 120_000
        # 5 consecutive turns each issuing 3 parallel tool_use blocks across 3 split streaming lines
        for turn in range(5):
            recs.append({
                "type": "user",
                "sessionId": "cc-parallel",
                "timestamp": _iso(cur),
                "origin": {"kind": "human"},
                "message": {"role": "user", "content": f"step {turn}"},
            })
            cur += 1_000
            mid = f"msg-par-{turn}"
            for idx in range(3):
                recs.append({
                    "type": "assistant",
                    "sessionId": "cc-parallel",
                    "timestamp": _iso(cur + idx * 100),
                    "message": {
                        "id": mid,
                        "model": "claude-par",
                        "content": [{"type": "tool_use", "id": f"tu-{turn}-{idx}", "name": "Read", "input": {}}],
                        "usage": {"input_tokens": 500, "output_tokens": 100 * (idx + 1), "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                    },
                })
            # hook_additional_context without durationMs must NOT corrupt hook_ms or drop tool_ms
            recs.append({
                "type": "attachment",
                "sessionId": "cc-parallel",
                "timestamp": _iso(cur + 800),
                "attachment": {"type": "hook_additional_context", "hookName": "PostToolUse"},
            })
            # <synthetic> zero-usage record must be skipped
            recs.append({
                "type": "assistant",
                "sessionId": "cc-parallel",
                "timestamp": _iso(cur + 900),
                "message": {
                    "id": f"syn-{turn}",
                    "model": "<synthetic>",
                    "content": [],
                    "usage": {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                },
            })
            cur += 3_000
            recs.append({
                "type": "user",
                "sessionId": "cc-parallel",
                "timestamp": _iso(cur),
                "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"tu-{turn}-0", "content": "ok"}]},
            })
            cur += 1_000
        _write_jsonl(p, recs)

        snap = telemetry.snapshot(self.sr, env=env, adapters_root=REPO / "adapters", now_ms=self.base_ms)
        self.assertEqual(snap["durations_ms"]["hook_ms"], 0)
        self.assertGreater(snap["durations_ms"]["tool_ms"], 0)
        by_model = {m["model"]: m for m in snap["models"]}
        self.assertIn("claude-par", by_model)
        self.assertEqual(by_model["claude-par"]["calls"], 5)
        self.assertNotIn("<synthetic>", by_model)
        sessions = {s["session_id"]: s for s in snap["active_sessions"]}
        self.assertNotIn("serial_single_tool", sessions["cc-parallel"]["flags"])
        self.assertEqual(sessions["cc-parallel"]["serial_single_tool_streak"], 0)

        # Verify DB recorded tool_calls == 3 for each parallel message
        conn = sqlite3.connect(str(telemetry.default_db_path(self.sr)))
        tcs = [r[0] for r in conn.execute("SELECT tool_calls FROM events WHERE session_id='cc-parallel' AND kind='api'").fetchall()]
        conn.close()
        self.assertEqual(tcs, [3, 3, 3, 3, 3])

    def test_codex_tail_seek_seeds_without_fake_delta(self):
        spec = importlib.util.spec_from_file_location("cx_tel", REPO / "adapters" / "codex" / "transcripts" / "transcripts.py")
        cx = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cx)

        state = {"tail_seeked": True}
        ev1 = cx.parse_telemetry_line({
            "type": "event_msg",
            "ordinal": 100,
            "timestamp": _iso(self.base_ms - 20_000),
            "payload": {
                "type": "token_count",
                "info": {
                    "total_token_usage": {
                        "input_tokens": 5_000_000,
                        "cached_input_tokens": 4_000_000,
                        "output_tokens": 200_000,
                        "cache_write_input_tokens": 0,
                    }
                },
            },
        }, state)
        self.assertEqual(ev1, [])
        self.assertFalse(state["tail_seeked"])

        ev2 = cx.parse_telemetry_line({
            "type": "event_msg",
            "ordinal": 101,
            "timestamp": _iso(self.base_ms - 10_000),
            "payload": {
                "type": "token_count",
                "info": {
                    "total_token_usage": {
                        "input_tokens": 5_001_500,
                        "cached_input_tokens": 4_001_000,
                        "output_tokens": 200_300,
                        "cache_write_input_tokens": 0,
                    }
                },
            },
        }, state)
        self.assertEqual(len(ev2), 1)
        self.assertEqual(ev2[0]["input_tokens"], 500)
        self.assertEqual(ev2[0]["cache_read_tokens"], 1000)
        self.assertEqual(ev2[0]["output_tokens"], 300)

    def test_null_quota_remaining_fraction_renders_em_dash(self):
        self._enable_consent()
        qdir = self.sr / "scheduling"
        qdir.mkdir(parents=True, exist_ok=True)
        (qdir / "quota.json").write_text(
            json.dumps({
                "refreshed_at": _iso(self.base_ms - 60_000),
                "buckets": [
                    {"pool": "primary", "window": "5h", "remaining_fraction": None, "reset_at": None, "source": "cli"}
                ],
                "errors": {},
            }),
            encoding="utf-8",
        )
        snap = telemetry.snapshot(self.sr, env={"HOME": str(self.home)}, adapters_root=REPO / "adapters", now_ms=self.base_ms)
        self.assertIsNone(snap["quota"]["pools"]["primary"]["5h"]["remaining_fraction"])
        # Frontend template displays em-dash when remaining_fraction is null/undefined
        self.assertIn("remaining_fraction != null", workbench_server.INDEX_HTML)
        self.assertIn(": '—'", workbench_server.INDEX_HTML)
        self.assertIn('class="tel-table"', workbench_server.INDEX_HTML)
        self.assertNotIn('align="right"', workbench_server.INDEX_HTML)

    def test_concurrent_sync_and_deterministic_dedup_keys(self):
        self._enable_consent()
        env = {"HOME": str(self.home)}
        p = self.home / ".claude" / "projects" / "demo" / "cc-conc.jsonl"
        t = self.base_ms - 60_000
        batch1 = [
            {
                "type": "user",
                "sessionId": "cc-conc",
                "timestamp": _iso(t),
                "origin": {"kind": "human"},
                "message": {"role": "user", "content": "start"},
            },
            {
                "type": "assistant",
                "sessionId": "cc-conc",
                "timestamp": _iso(t + 5_000),
                "message": {
                    "id": "m-conc-1",
                    "model": "claude-conc",
                    "content": [{"type": "tool_use", "id": "tu-c1", "name": "Read", "input": {}}],
                    "usage": {"input_tokens": 100, "output_tokens": 50},
                },
            },
            {
                "type": "attachment",
                "sessionId": "cc-conc",
                "timestamp": _iso(t + 6_000),
                "attachment": {"type": "hook_progress", "hookName": "PreToolUse", "durationMs": 250},
            },
        ]
        batch2 = [
            {
                "type": "user",
                "sessionId": "cc-conc",
                "timestamp": _iso(t + 9_000),
                "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu-c1", "content": "ok"}]},
            },
            {
                "type": "user",
                "sessionId": "cc-conc",
                "timestamp": _iso(t + 19_000),
                "origin": {"kind": "human"},
                "message": {"role": "user", "content": "next"},
            },
        ]
        _write_jsonl(p, batch1)
        errors: list[Exception] = []

        def _worker(append_after: bool) -> None:
            try:
                if append_after:
                    with open(p, "a", encoding="utf-8") as fh:
                        for r in batch2:
                            fh.write(json.dumps(r) + "\n")
                telemetry.sync(self.sr, env=env, adapters_root=REPO / "adapters", now_ms=self.base_ms)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        t1 = threading.Thread(target=_worker, args=(False,))
        t2 = threading.Thread(target=_worker, args=(True,))
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)
        # Final sync ensures batch2 is ingested regardless of thread interleaving
        telemetry.sync(self.sr, env=env, adapters_root=REPO / "adapters", now_ms=self.base_ms)
        self.assertEqual(errors, [])

        snap = telemetry.snapshot(self.sr, refresh=False, env=env, adapters_root=REPO / "adapters", now_ms=self.base_ms)
        self.assertEqual(snap["durations_ms"]["hook_ms"], 250)
        self.assertEqual(snap["durations_ms"]["tool_ms"], 3_000)
        self.assertEqual(snap["durations_ms"]["human_wait_ms"], 10_000)

        # Every event row has a non-null deterministic dedup_key
        conn = sqlite3.connect(str(telemetry.default_db_path(self.sr)))
        null_keys = conn.execute("SELECT COUNT(*) FROM events WHERE dedup_key IS NULL").fetchone()[0]
        conn.close()
        self.assertEqual(null_keys, 0)

    def test_truncate_to_zero_bytes_and_custom_db_parent_perms(self):
        self._enable_consent()
        env = {"HOME": str(self.home)}
        p = self.home / ".claude" / "projects" / "demo" / "trunc-zero.jsonl"
        _write_jsonl(p, [{
            "type": "assistant",
            "sessionId": "trunc-zero",
            "timestamp": _iso(self.base_ms - 5_000),
            "message": {"id": "mz-1", "model": "claude-z", "usage": {"input_tokens": 100, "output_tokens": 80}},
        }])
        custom_dir = self.tmp / "custom-db-dir"
        custom_dir.mkdir(mode=0o755)
        os.chmod(custom_dir, 0o755)
        custom_db = custom_dir / "metrics.db"

        telemetry.sync(self.sr, env=env, adapters_root=REPO / "adapters", db_path=custom_db, now_ms=self.base_ms)
        # Existing custom parent dir permissions must not be silently changed to 0o700
        self.assertEqual(stat.S_IMODE(custom_dir.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(custom_db.stat().st_mode), 0o600)

        snap1 = telemetry.snapshot(self.sr, refresh=False, env=env, adapters_root=REPO / "adapters", db_path=custom_db, now_ms=self.base_ms)
        self.assertEqual(snap1["tokens"]["output"], 80)

        # Truncate file to 0 bytes -> stale events cleared and bookmark reset
        p.write_bytes(b"")
        s2 = telemetry.sync(self.sr, env=env, adapters_root=REPO / "adapters", db_path=custom_db, now_ms=self.base_ms)
        self.assertEqual(s2["files_updated"], 1)
        snap2 = telemetry.snapshot(self.sr, refresh=False, env=env, adapters_root=REPO / "adapters", db_path=custom_db, now_ms=self.base_ms)
        self.assertEqual(snap2["tokens"]["output"], 0)

    def test_workbench_horizon_sync_and_invalid_params_and_missing_table(self):
        self._enable_consent()
        now_ms = int(time.time() * 1000)
        old_p = self.home / ".claude" / "projects" / "demo" / "old-horizon.jsonl"
        _write_jsonl(old_p, [{
            "type": "assistant",
            "sessionId": "old-horizon",
            "timestamp": _iso(now_ms - 5 * 3600_000),
            "message": {"id": "mh-1", "model": "claude-horizon", "usage": {"input_tokens": 100, "output_tokens": 321}},
        }])
        old_ts = (now_ms / 1000.0) - 5 * 3600
        os.utime(old_p, (old_ts, old_ts))

        # Initializing/empty SQLite without events table must not crash snapshot()
        empty_db = self.tmp / "empty.db"
        sqlite3.connect(str(empty_db)).close()
        snap_empty = telemetry.snapshot(
            self.sr, refresh=False, env={"HOME": str(self.home)}, adapters_root=REPO / "adapters", db_path=empty_db, now_ms=now_ms
        )
        self.assertEqual(snap_empty["models"], [])

        srv = workbench_server.create_server(
            state_root=self.sr,
            host="127.0.0.1",
            port=0,
            adapters_root=REPO / "adapters",
        )
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            port = srv.server_address[1]
            base = f"http://127.0.0.1:{port}"
            # Invalid query parameters (including overflowing bounds) return HTTP 400
            for qs in (
                "window_min=0",
                "window_min=-5",
                "active_min=0",
                "window_min=abc",
                "window_min=1000000000000000",
                "active_min=1000000000000000",
            ):
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(f"{base}/api/metrics?{qs}", timeout=5)
                self.assertEqual(ctx.exception.code, 400)
            with self.assertRaises(telemetry.TelemetryError):
                telemetry.sync(self.sr, adapters_root=REPO / "adapters", window_min=1000000000000000)
            # Subsequent valid refresh must remain healthy
            srv._refresh_default_metrics()
            self.assertLessEqual(srv._metrics_synced_window, telemetry.MAX_WINDOW_MIN)

            # Default 60m window skips the 5h-old file
            d60 = json.loads(urllib.request.urlopen(f"{base}/api/metrics?window_min=60", timeout=5).read().decode("utf-8"))
            self.assertEqual([m["model"] for m in d60["models"]], [])

            # Wider window triggers locked horizon sync and finds the 5h-old transcript
            d600 = json.loads(urllib.request.urlopen(f"{base}/api/metrics?window_min=600", timeout=5).read().decode("utf-8"))
            models = {m["model"]: m for m in d600["models"]}
            self.assertIn("claude-horizon", models)
            self.assertEqual(models["claude-horizon"]["output_tokens"], 321)

            # Stale refresh=False fallback must never overwrite authoritative default snapshot
            sentinel = {"sentinel": True}
            with srv._metrics_lock:
                srv._metrics_snap = sentinel
                srv._metrics_snap_gen = 99
            srv._store_metrics_cache((60, 15, None), {"stale": True}, gen=1, authoritative_default=False)
            with srv._metrics_lock:
                self.assertIs(srv._metrics_snap, sentinel)
        finally:
            srv.stop_event.set()
            srv.shutdown()
            srv.server_close()
            t.join(timeout=3)

    def test_serial_single_tool_resets_on_human_and_text_only_turns(self):
        self._enable_consent()
        env = {"HOME": str(self.home)}
        p = self.home / ".claude" / "projects" / "demo" / "cc-reset-streak.jsonl"
        cur = self.base_ms - 120_000
        recs = []
        for turn in range(5):
            recs.append({
                "type": "user",
                "sessionId": "cc-reset-streak",
                "timestamp": _iso(cur),
                "origin": {"kind": "human"},
                "message": {"role": "user", "content": f"ask {turn}"},
            })
            cur += 1_000
            recs.append({
                "type": "assistant",
                "sessionId": "cc-reset-streak",
                "timestamp": _iso(cur),
                "message": {
                    "id": f"m-t-{turn}",
                    "model": "claude-reset",
                    "content": [{"type": "tool_use", "id": f"tu-r-{turn}", "name": "Read", "input": {}}],
                    "usage": {"input_tokens": 100, "output_tokens": 20},
                },
            })
            cur += 1_000
            recs.append({
                "type": "user",
                "sessionId": "cc-reset-streak",
                "timestamp": _iso(cur),
                "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"tu-r-{turn}", "content": "ok"}]},
            })
            cur += 1_000
            # Text-only assistant reply (tool_calls == 0)
            recs.append({
                "type": "assistant",
                "sessionId": "cc-reset-streak",
                "timestamp": _iso(cur),
                "message": {
                    "id": f"m-txt-{turn}",
                    "model": "claude-reset",
                    "content": [{"type": "text", "text": "done"}],
                    "usage": {"input_tokens": 100, "output_tokens": 30},
                },
            })
            cur += 2_000
        _write_jsonl(p, recs)
        snap = telemetry.snapshot(self.sr, env=env, adapters_root=REPO / "adapters", now_ms=self.base_ms)
        sess = {s["session_id"]: s for s in snap["active_sessions"]}["cc-reset-streak"]
        self.assertNotIn("serial_single_tool", sess["flags"])
        self.assertEqual(sess["serial_single_tool_streak"], 1)

    def test_codex_function_call_duration_and_repeated_token_count(self):
        spec = importlib.util.spec_from_file_location("cx_tel2", REPO / "adapters" / "codex" / "transcripts" / "transcripts.py")
        cx = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cx)

        t = self.base_ms - 60_000
        state: dict = {}
        self.assertEqual(cx.parse_telemetry_line({"type": "turn_context", "timestamp": _iso(t), "payload": {"model": "cx-m"}}, state), [])
        cx.parse_telemetry_line({"type": "response_item", "timestamp": _iso(t + 1_000), "payload": {"type": "message", "role": "user", "content": "go"}}, state)
        cx.parse_telemetry_line({"type": "response_item", "timestamp": _iso(t + 3_000), "payload": {"type": "function_call", "call_id": "c1", "name": "shell"}}, state)
        evs = cx.parse_telemetry_line({
            "type": "event_msg",
            "ordinal": 1,
            "timestamp": _iso(t + 6_000),
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": 1000, "cached_input_tokens": 400, "output_tokens": 120},
                    "total_token_usage": {"input_tokens": 1000, "cached_input_tokens": 400, "output_tokens": 120},
                },
            },
        }, state)
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["duration_ms"], 5_000)
        self.assertEqual(evs[0]["tool_calls"], 1)

        # Repeated unchanged cumulative total_token_usage must NOT emit a duplicate even with last_token_usage + new ordinal
        dup = cx.parse_telemetry_line({
            "type": "event_msg",
            "ordinal": 2,
            "timestamp": _iso(t + 7_000),
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": 1000, "cached_input_tokens": 400, "output_tokens": 120},
                    "total_token_usage": {"input_tokens": 1000, "cached_input_tokens": 400, "output_tokens": 120},
                },
            },
        }, state)
        self.assertEqual(dup, [])

        out_evs = cx.parse_telemetry_line({"type": "response_item", "timestamp": _iso(t + 9_000), "payload": {"type": "function_call_output", "call_id": "c1", "output": "ok"}}, state)
        self.assertEqual(len(out_evs), 1)
        self.assertGreater(out_evs[0]["duration_ms"], 0)

        # Mid-turn duplicate unchanged token_count must NOT drop api_turn_start_ms for the next real call
        cx.parse_telemetry_line({"type": "response_item", "timestamp": _iso(t + 12_000), "payload": {"type": "message", "role": "user", "content": "again"}}, state)
        mid_dup = cx.parse_telemetry_line({
            "type": "event_msg",
            "ordinal": 3,
            "timestamp": _iso(t + 13_000),
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": 1000, "cached_input_tokens": 400, "output_tokens": 120},
                    "total_token_usage": {"input_tokens": 1000, "cached_input_tokens": 400, "output_tokens": 120},
                },
            },
        }, state)
        self.assertEqual(mid_dup, [])
        real_next = cx.parse_telemetry_line({
            "type": "event_msg",
            "ordinal": 4,
            "timestamp": _iso(t + 17_000),
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": 1200, "cached_input_tokens": 500, "output_tokens": 200},
                    "total_token_usage": {"input_tokens": 2200, "cached_input_tokens": 900, "output_tokens": 320},
                },
            },
        }, state)
        self.assertEqual(len(real_next), 1)
        self.assertEqual(real_next[0]["duration_ms"], 5_000)

        # info: null and all-zero token_count events must NOT clear api_turn_start_ms or pending tool_calls
        t2 = t + 20_000
        cx.parse_telemetry_line({"type": "turn_context", "timestamp": _iso(t2), "payload": {"model": "cx-m"}}, state)
        cx.parse_telemetry_line({"type": "response_item", "timestamp": _iso(t2 + 1_000), "payload": {"type": "function_call", "call_id": "c2", "name": "shell"}}, state)
        self.assertEqual(cx.parse_telemetry_line({"type": "event_msg", "ordinal": 5, "timestamp": _iso(t2 + 2_000), "payload": {"type": "token_count", "info": None}}, state), [])
        self.assertEqual(cx.parse_telemetry_line({
            "type": "event_msg",
            "ordinal": 6,
            "timestamp": _iso(t2 + 3_000),
            "payload": {"type": "token_count", "info": {"last_token_usage": {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}}},
        }, state), [])
        real_after_null = cx.parse_telemetry_line({
            "type": "event_msg",
            "ordinal": 7,
            "timestamp": _iso(t2 + 6_000),
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": 1000, "cached_input_tokens": 500, "output_tokens": 100},
                    "total_token_usage": {"input_tokens": 3200, "cached_input_tokens": 1400, "output_tokens": 420},
                },
            },
        }, state)
        self.assertEqual(len(real_after_null), 1)
        self.assertEqual(real_after_null[0]["duration_ms"], 6_000)
        self.assertEqual(real_after_null[0]["tool_calls"], 1)

    def test_sse_disconnect_on_metrics_write_and_db_symlink_and_tok_s(self):
        # _serve_sse must exit cleanly (not swallow BrokenPipeError) when writing event: metrics fails
        writes = []

        class _BrokenOnMetricsWFile:
            def write(self, data: bytes):
                writes.append(data)
                if data.startswith(b"event: metrics"):
                    raise BrokenPipeError("client gone")

            def flush(self):
                return None

        handler = object.__new__(workbench_server.WorkbenchHandler)
        handler.wfile = _BrokenOnMetricsWFile()
        handler.send_response = lambda _s: None
        handler.send_header = lambda _k, _v: None
        handler.end_headers = lambda: None
        stop_ev = threading.Event()

        class _FakeServer:
            stop_event = stop_ev

            def build_dashboard(self):
                return {"generated_at": "t", "needs_me": []}

            def build_metrics(self):
                return {"generated_at": "t", "sync": {}, "anomalies": []}

        handler.server = _FakeServer()
        handler._serve_sse()
        self.assertEqual(len(writes), 2)
        self.assertTrue(writes[0].startswith(b"event: dashboard"))
        self.assertTrue(writes[1].startswith(b"event: metrics"))
        self.assertFalse(stop_ev.is_set())

        # Symlinked DB paths rejected by both _open_db and _open_db_readonly
        real_db = self.tmp / "real.db"
        real_db.write_bytes(b"")
        sym_db = self.tmp / "sym.db"
        sym_db.symlink_to(real_db)
        with self.assertRaises(telemetry.TelemetryError):
            telemetry._open_db(sym_db)
        with self.assertRaises(telemetry.TelemetryError):
            telemetry._open_db_readonly(sym_db)

        # tok_s counts output_tokens only for calls with duration_ms > 0
        self._enable_consent()
        env = {"HOME": str(self.home)}
        p = self.home / ".claude" / "projects" / "demo" / "cc-toks.jsonl"
        _write_jsonl(p, [
            {
                "type": "user",
                "sessionId": "cc-toks",
                "timestamp": _iso(self.base_ms - 20_000),
                "origin": {"kind": "human"},
                "message": {"role": "user", "content": "start"},
            },
            {
                "type": "assistant",
                "sessionId": "cc-toks",
                "timestamp": _iso(self.base_ms - 18_000),  # duration_ms = 2000, output = 100 -> 50 tok/s
                "message": {"id": "tk-1", "model": "claude-toks", "usage": {"input_tokens": 100, "output_tokens": 100}},
            },
            {
                "type": "assistant",
                "sessionId": "cc-toks",
                "timestamp": _iso(self.base_ms - 10_000),  # predecessor is api -> duration_ms = 0, output = 900
                "message": {"id": "tk-2", "model": "claude-toks", "usage": {"input_tokens": 100, "output_tokens": 900}},
            },
        ])
        snap = telemetry.snapshot(self.sr, env=env, adapters_root=REPO / "adapters", now_ms=self.base_ms)
        m = {x["model"]: x for x in snap["models"]}["claude-toks"]
        self.assertEqual(m["output_tokens"], 1000)
        self.assertEqual(m["tok_s"], 50.0)

    def test_symlink_boundaries_all_three_adapters(self):
        outside = self.tmp / "outside"
        outside.mkdir(parents=True, exist_ok=True)
        outside_jsonl = outside / "secret.jsonl"
        outside_jsonl.write_text("{}\n", encoding="utf-8")

        # Claude Code: symlinked project dir and symlinked jsonl file
        cc_projects = self.home / ".claude" / "projects"
        (cc_projects / "real-proj").mkdir(parents=True, exist_ok=True)
        (cc_projects / "sym-proj").symlink_to(outside)
        (cc_projects / "real-proj" / "sym-file.jsonl").symlink_to(outside_jsonl)
        _write_jsonl(cc_projects / "real-proj" / "ok-sess.jsonl", [])

        # Antigravity: symlinked root skipped
        agy_root = self.home / ".gemini" / "antigravity"
        agy_root.parent.mkdir(parents=True, exist_ok=True)
        agy_target = outside / "agy-target"
        (agy_target / "brain" / "agy-sym" / ".system_generated" / "logs").mkdir(parents=True, exist_ok=True)
        (agy_target / "brain" / "agy-sym" / ".system_generated" / "logs" / "transcript.jsonl").write_text("{}\n", encoding="utf-8")
        agy_root.symlink_to(agy_target)

        # Codex: symlinked subdir and symlinked rollout file skipped; symlinked CODEX_HOME skipped
        cx_sessions = self.home / ".codex" / "sessions" / "2026"
        cx_sessions.mkdir(parents=True, exist_ok=True)
        cx_target = outside / "cx-target"
        cx_target.mkdir(parents=True, exist_ok=True)
        (cx_target / "rollout-2026-12-23T08-00-00-sym-dir.jsonl").write_text("{}\n", encoding="utf-8")
        (cx_sessions / "sym-sub").symlink_to(cx_target)
        (cx_sessions / "rollout-2026-12-23T08-00-00-sym-file.jsonl").symlink_to(outside_jsonl)
        _write_jsonl(cx_sessions / "rollout-2026-12-23T08-00-00-ok-cx.jsonl", [])

        mods, errs = telemetry.discover_adapters(REPO / "adapters")
        self.assertEqual(errs, [])
        by_name = dict(mods)
        env = {"HOME": str(self.home)}

        cc_sids = [sid for _h, sid, _p in by_name["claude-code"].discover_telemetry_files(env)]
        self.assertEqual(cc_sids, ["ok-sess"])

        agy_sids = [sid for _h, sid, _p in by_name["antigravity"].discover_telemetry_files(env)]
        self.assertEqual(agy_sids, [])

        cx_sids = [sid for _h, sid, _p in by_name["codex"].discover_telemetry_files(env)]
        self.assertEqual(cx_sids, ["ok-cx"])

        sym_cx_home = self.tmp / "sym-codex-home"
        sym_cx_home.symlink_to(self.home / ".codex")
        self.assertEqual(by_name["codex"].discover_telemetry_files({"HOME": str(self.home), "CODEX_HOME": str(sym_cx_home)}), [])

        sym_cc_home = self.tmp / "sym-claude-dir"
        sym_cc_home.symlink_to(self.home / ".claude")
        self.assertEqual(by_name["claude-code"].discover_telemetry_files({"HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(sym_cc_home)}), [])

        # Non-dict message on Claude user record must be ignored safely
        self.assertEqual(by_name["claude-code"].parse_telemetry_line({"type": "user", "timestamp": _iso(self.base_ms), "message": "raw"}, {}), [])

        # Boolean step_index on Antigravity must not become dedup_key "step:True"
        agy_evs = by_name["antigravity"].parse_telemetry_line({
            "step_index": True,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "created_at": _iso(self.base_ms),
            "input_tokens": 10,
            "output_tokens": 5,
        }, {})
        self.assertEqual(len(agy_evs), 1)
        self.assertIsNone(agy_evs[0]["dedup_key"])

    def test_sync_read_end_bookmark_and_operational_error_and_lock_order(self):
        self._enable_consent()
        env = {"HOME": str(self.home)}

        # 1) Symlinked target_db must fail BEFORE _sync_lock creates a .lock file
        real_db = self.tmp / "real-target.db"
        real_db.write_bytes(b"")
        sym_db = self.tmp / "sym-target.db"
        sym_db.symlink_to(real_db)
        with self.assertRaises(telemetry.TelemetryError):
            telemetry.sync(self.sr, env=env, adapters_root=REPO / "adapters", db_path=sym_db, now_ms=self.base_ms)
        self.assertFalse(sym_db.with_name(f"{sym_db.name}.lock").exists())

        # 2) Appending during/right after read() must NOT lose bytes because file_size == offset + len(raw)
        p = self.home / ".claude" / "projects" / "demo" / "cc-append-race.jsonl"
        r1 = {
            "type": "assistant",
            "sessionId": "cc-append-race",
            "timestamp": _iso(self.base_ms - 10_000),
            "message": {"id": "race-1", "model": "claude-race", "usage": {"input_tokens": 100, "output_tokens": 10}},
        }
        r2 = {
            "type": "assistant",
            "sessionId": "cc-append-race",
            "timestamp": _iso(self.base_ms - 5_000),
            "message": {"id": "race-2", "model": "claude-race", "usage": {"input_tokens": 100, "output_tokens": 25}},
        }
        _write_jsonl(p, [r1])
        first_len = p.stat().st_size

        real_fdopen = os.fdopen

        class _AppendingReader:
            def __init__(self, inner):
                self._inner = inner

            def fileno(self):
                return self._inner.fileno()

            def seek(self, off):
                return self._inner.seek(off)

            def readline(self):
                return self._inner.readline()

            def read(self):
                data = self._inner.read()
                # Simulate writer appending r2 immediately after read() returns, before bookmark commit
                with open(p, "a", encoding="utf-8") as afh:
                    afh.write(json.dumps(r2) + "\n")
                return data

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return self._inner.__exit__(*args)

        def _fake_fdopen(fd, mode="r", *args, **kwargs):
            fh = real_fdopen(fd, mode, *args, **kwargs)
            return _AppendingReader(fh)

        with mock.patch("telemetry.os.fdopen", side_effect=_fake_fdopen):
            s1 = telemetry.sync(self.sr, env=env, adapters_root=REPO / "adapters", now_ms=self.base_ms)
        self.assertEqual(s1["events_ingested"], 1)

        conn = sqlite3.connect(str(telemetry.default_db_path(self.sr)))
        bsize = conn.execute("SELECT file_size FROM bookmarks WHERE path = ?", (str(p),)).fetchone()[0]
        conn.close()
        self.assertEqual(bsize, first_len)

        # Next sync must detect st_size > read_end and ingest r2
        s2 = telemetry.sync(self.sr, env=env, adapters_root=REPO / "adapters", now_ms=self.base_ms)
        self.assertEqual(s2["events_ingested"], 1)
        snap = telemetry.snapshot(self.sr, refresh=False, env=env, adapters_root=REPO / "adapters", now_ms=self.base_ms)
        self.assertEqual(snap["tokens"]["output"], 35)

        # 3) Non-"no such table" OperationalError must raise TelemetryError (code='invalid') -> HTTP 500
        corrupt_db = self.tmp / "corrupt.db"
        corrupt_db.write_bytes(b"not a sqlite database")
        with self.assertRaises(telemetry.TelemetryError) as ctx:
            telemetry.snapshot(
                self.sr, refresh=False, env=env, adapters_root=REPO / "adapters", db_path=corrupt_db, now_ms=self.base_ms
            )
        self.assertEqual(ctx.exception.code, "invalid")

        with mock.patch("telemetry._open_db_readonly", side_effect=sqlite3.OperationalError("database is locked")):
            with self.assertRaises(telemetry.TelemetryError) as ctx2:
                telemetry.snapshot(self.sr, refresh=False, env=env, adapters_root=REPO / "adapters", now_ms=self.base_ms)
            self.assertEqual(ctx2.exception.code, "invalid")

        # Real dangling symlink fails snapshot(refresh=False) instead of silently returning empty rows
        dangling_sym = self.tmp / "dangling.db"
        dangling_sym.symlink_to(self.tmp / "does-not-exist.db")
        with self.assertRaises(telemetry.TelemetryError):
            telemetry.snapshot(
                self.sr, refresh=False, env=env, adapters_root=REPO / "adapters", db_path=dangling_sym, now_ms=self.base_ms
            )

        # Real corrupt metrics.db raises TelemetryError(code='invalid') on refresh=True and returns HTTP 500 unmocked
        default_db = telemetry.default_db_path(self.sr)
        default_db.parent.mkdir(parents=True, exist_ok=True)
        default_db.write_bytes(b"corrupt-metrics-db-garbage")
        with self.assertRaises(telemetry.TelemetryError) as ctx3:
            telemetry.snapshot(self.sr, refresh=True, env=env, adapters_root=REPO / "adapters", now_ms=self.base_ms)
        self.assertEqual(ctx3.exception.code, "invalid")

        srv = workbench_server.create_server(
            state_root=self.sr,
            host="127.0.0.1",
            port=0,
            adapters_root=REPO / "adapters",
        )
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            port = srv.server_address[1]
            with self.assertRaises(urllib.error.HTTPError) as http_ctx:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/metrics", timeout=5)
            self.assertEqual(http_ctx.exception.code, 500)
        finally:
            srv.stop_event.set()
            srv.shutdown()
            srv.server_close()
            t.join(timeout=3)

        # Remove corrupt DB for subsequent clean tests
        default_db.unlink()

        # Server state transitions: (1) consent disabled -> enabled; (2) healthy -> corrupt DB surfaces HTTP 500
        sr2 = self.tmp / "sr-transitions"
        sr2.mkdir(parents=True, exist_ok=True)
        self._enable_consent(env_name="local", sessions=False)
        now_ms = int(time.time() * 1000)
        live_p = self.home / ".claude" / "projects" / "demo" / "cc-live-flip.jsonl"
        _write_jsonl(live_p, [{
            "type": "assistant",
            "sessionId": "cc-live-flip",
            "timestamp": _iso(now_ms - 10_000),
            "message": {"id": "flip-1", "model": "claude-flip", "usage": {"input_tokens": 50, "output_tokens": 77}},
        }])
        srv2 = workbench_server.create_server(
            state_root=sr2,
            host="127.0.0.1",
            port=0,
            adapters_root=REPO / "adapters",
        )
        t2 = threading.Thread(target=srv2.serve_forever, daemon=True)
        t2.start()
        try:
            port2 = srv2.server_address[1]
            # (1) Initially consent_disabled: True is cached
            srv2._refresh_default_metrics()
            d_off = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port2}/api/metrics", timeout=5).read().decode("utf-8"))
            self.assertTrue(d_off["consent_disabled"])
            # Enable consent -> GET /api/metrics must immediately return live metrics (not stale disabled)
            self._enable_consent(env_name="local", sessions=True)
            d_on = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port2}/api/metrics", timeout=5).read().decode("utf-8"))
            self.assertFalse(d_on["consent_disabled"])
            self.assertEqual(d_on["tokens"]["output"], 77)
            # (2) Corrupt DB after healthy snapshot -> _refresh_default_metrics surfaces HTTP 500
            srv2._refresh_default_metrics()
            d_ok = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port2}/api/metrics", timeout=5).read().decode("utf-8"))
            self.assertEqual(d_ok["tokens"]["output"], 77)
            # Case 1 (False -> True -> False): revoke within 5s -> consent_disabled True, no leaked data
            self._enable_consent(env_name="local", sessions=False)
            d_rev = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port2}/api/metrics", timeout=5).read().decode("utf-8"))
            self.assertTrue(d_rev["consent_disabled"])
            self.assertEqual(d_rev["tokens"]["output"], 0)
            # Case 2 (True -> False -> True): re-enable within 5s -> live data, not stale consent_disabled
            self._enable_consent(env_name="local", sessions=True)
            d_reen = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port2}/api/metrics", timeout=5).read().decode("utf-8"))
            self.assertFalse(d_reen["consent_disabled"])
            self.assertEqual(d_reen["tokens"]["output"], 77)
            # Case 3 (non-default window revocation): window_min=120 cached -> revoked -> consent_disabled True
            d_120_on = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port2}/api/metrics?window_min=120", timeout=5).read().decode("utf-8"))
            self.assertFalse(d_120_on["consent_disabled"])
            self.assertEqual(d_120_on["tokens"]["output"], 77)
            self._enable_consent(env_name="local", sessions=False)
            d_120_off = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port2}/api/metrics?window_min=120", timeout=5).read().decode("utf-8"))
            self.assertTrue(d_120_off["consent_disabled"])
            self.assertEqual(d_120_off["tokens"]["output"], 0)
            # Restore consent, corrupt DB -> HTTP 500, then Case 4 (error -> revocation -> HTTP 200 disabled)
            self._enable_consent(env_name="local", sessions=True)
            db2 = telemetry.default_db_path(sr2)
            db2.write_bytes(b"corrupt-after-healthy")
            srv2._refresh_default_metrics()
            with self.assertRaises(urllib.error.HTTPError) as http_ctx2:
                urllib.request.urlopen(f"http://127.0.0.1:{port2}/api/metrics", timeout=5)
            self.assertEqual(http_ctx2.exception.code, 500)
            self._enable_consent(env_name="local", sessions=False)
            d_err_rev = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port2}/api/metrics", timeout=5).read().decode("utf-8"))
            self.assertTrue(d_err_rev["consent_disabled"])
            self.assertEqual(d_err_rev["tokens"]["output"], 0)
        finally:
            srv2.stop_event.set()
            srv2.shutdown()
            srv2.server_close()
            t2.join(timeout=3)

        # Codex boolean ordinal must not produce "ord:True"
        mods, _errs = telemetry.discover_adapters(REPO / "adapters")
        cx_mod = dict(mods)["codex"]
        cx_evs = cx_mod.parse_telemetry_line({
            "type": "event_msg",
            "ordinal": True,
            "timestamp": _iso(self.base_ms),
            "payload": {
                "type": "token_count",
                "info": {"last_token_usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 10}},
            },
        }, {})
        self.assertEqual(len(cx_evs), 1)
        self.assertTrue(cx_evs[0]["dedup_key"].startswith("tc:"))

        # 4) SSE backs off for METRICS_POLL_SEC when build_metrics() fails instead of retrying every 1s
        calls = {"n": 0}
        stop_ev = threading.Event()

        class _BackoffWFile:
            def write(self, _data: bytes):
                return None

            def flush(self):
                return None

        class _BackoffServer:
            stop_event = stop_ev

            def build_dashboard(self):
                return {"generated_at": "t", "needs_me": []}

            def build_metrics(self):
                calls["n"] += 1
                raise RuntimeError("boom")

        handler = object.__new__(workbench_server.WorkbenchHandler)
        handler.wfile = _BackoffWFile()
        handler.send_response = lambda _s: None
        handler.send_header = lambda _k, _v: None
        handler.end_headers = lambda: None
        handler.server = _BackoffServer()
        ticks = iter([10.0, 11.0, 12.0, 16.0])

        def _fake_wait(_timeout):
            if calls["n"] >= 2:
                stop_ev.set()

        stop_ev.wait = _fake_wait
        with mock.patch("workbench_server.time.monotonic", side_effect=lambda: next(ticks)):
            handler._serve_sse()
        self.assertEqual(calls["n"], 2)


if __name__ == "__main__":
    unittest.main()
