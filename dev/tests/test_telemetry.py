"""Telemetry module, CLI (`delivery.py metrics`), and workbench `/api/metrics` + SSE tests (IN-f9370a57).

Uses fake HOME, isolated state root, and synthetic JSONL fixtures for Antigravity, Claude Code, and Codex.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sys
import threading
import unittest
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
    def setUp(self):
        super().setUp()
        self.home = self.tmp / "home"
        self.home.mkdir(parents=True, exist_ok=True)
        self.env["HOME"] = str(self.home)
        self.base_ms = int(dt.datetime(2026, 12, 23, 8, 0, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)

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
        self._seed_claude()
        out = self.ok("metrics", "--window-min", "60", "--host", "claude-code")
        self.assertIn("durations_ms", out)
        self.assertIn("tpm", out)
        self.assertIn("models", out)
        self.assertIn("anomalies", out)

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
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

                raw = urllib.request.urlopen(f"http://127.0.0.1:{port}/api/metrics?window_min=60", timeout=5).read().decode("utf-8")
                data = json.loads(raw)
                self.assertIn("durations_ms", data)
                self.assertIn("tpm", data)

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


if __name__ == "__main__":
    unittest.main()
