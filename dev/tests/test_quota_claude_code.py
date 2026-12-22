"""Tests for Claude Code resume and quota reading.

Work item: IN-3fbe9580 (multi-subscription quota balancing), subtask S2.
"""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from core.runner.port import RunnerRequest  # noqa: E402
from core.runner.quota import discover_readers  # noqa: E402


def _load(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


claude_runner = _load("adapters/claude-code/runner/claude_runner.py", "loome_claude_runner_s2")
quota_mod = _load("adapters/claude-code/quota/claude_quota.py", "loome_claude_quota_s2")

FUTURE = int((datetime.now(timezone.utc) + timedelta(hours=3)).timestamp())


def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stream(*events: dict) -> str:
    return "\n".join(json.dumps(e) for e in events)


class ResumeArgvTest(unittest.TestCase):
    def _request(self, **kw) -> RunnerRequest:
        return RunnerRequest(prompt="start", cwd=Path("/w"), model="opus", tools=("Read",),
                             settings={"a": 1}, session_id="sid-1", **kw)

    def test_resume_keeps_flags_and_swaps_session(self):
        runner = claude_runner.ClaudeRunner()
        start = runner.build_argv(self._request())
        resumed = runner.build_resume_argv("sid-1", "go on", self._request())
        self.assertIn("--session-id", start)
        self.assertNotIn("--session-id", resumed)
        self.assertEqual(resumed[resumed.index("--resume") + 1], "sid-1")
        self.assertEqual(resumed[-1], "go on")
        for flag in ("--model", "--settings", "--tools", "--setting-sources"):
            self.assertEqual(start[start.index(flag) + 1], resumed[resumed.index(flag) + 1])

    def test_build_argv_honours_resume_session_id(self):
        argv = claude_runner.ClaudeRunner().build_argv(self._request(resume_session_id="abc"))
        self.assertEqual(argv[argv.index("--resume") + 1], "abc")
        self.assertNotIn("--session-id", argv)

    def test_permission_mode_and_sandbox_across_modes(self):
        """[IT-0390db24.AC2] [D-02a97955] Unsandboxed dev runs omit --restricted, use bypassPermissions + PreToolUse guards; opt-in sandbox=True and read-only keep --restricted + dontAsk."""
        runner = claude_runner.ClaudeRunner()
        dev = runner.build_argv(RunnerRequest(prompt="go", cwd=Path("/w"), write_access=True))
        self.assertNotIn("--restricted", dev)
        self.assertIn("--strict-mcp-config", dev)
        self.assertEqual(dev[dev.index("--setting-sources") + 1], "")
        self.assertEqual(dev[dev.index("--permission-mode") + 1], "bypassPermissions")
        self.assertEqual(dev[dev.index("--permission-prompts") + 1], "none")
        dev_settings = json.loads(dev[dev.index("--settings") + 1])
        self.assertNotIn("sandbox", dev_settings)
        pre = dev_settings["hooks"]["PreToolUse"]
        self.assertEqual([e["matcher"] for e in pre],
                         ["Bash", "Read|Edit|Write|MultiEdit|NotebookEdit|Grep|Glob|Bash"])
        self.assertIn("rm_guard.py", pre[0]["hooks"][0]["command"])
        self.assertIn("secret_guard.py", pre[1]["hooks"][0]["command"])
        self.assertEqual(dev[dev.index("--tools") + 1], ",".join(claude_runner.DEV_TOOLS))
        self.assertEqual(dev[dev.index("--disallowedTools") + 1], "Edit(//w/.git/**),Write(//w/.git/**)")

        # Existing caller settings.hooks are preserved without mutation and disableAllHooks is stripped.
        caller_settings = {
            "disableAllHooks": True,
            "hooks": {
                "PreToolUse": [{"matcher": "Write", "hooks": [{"type": "command", "command": "custom"}]}],
                "Stop": [{"hooks": [{"type": "command", "command": "stop-cmd"}]}],
            },
        }
        merged = runner.build_argv(RunnerRequest(prompt="go", cwd=Path("/w"), write_access=True,
                                               settings=caller_settings))
        merged_settings = json.loads(merged[merged.index("--settings") + 1])
        self.assertNotIn("disableAllHooks", merged_settings)
        self.assertEqual(merged_settings["hooks"]["Stop"], [{"hooks": [{"type": "command", "command": "stop-cmd"}]}])
        self.assertEqual(len(merged_settings["hooks"]["PreToolUse"]), 3)
        self.assertEqual(merged_settings["hooks"]["PreToolUse"][0]["matcher"], "Write")
        self.assertIs(caller_settings["disableAllHooks"], True)
        self.assertEqual(len(caller_settings["hooks"]["PreToolUse"]), 1)

        # Non-dict pointers.json falls back cleanly to default guard hook specs.
        with tempfile.TemporaryDirectory() as tmp:
            bad_root = Path(tmp)
            (bad_root / "core" / "hooks").mkdir(parents=True)
            (bad_root / "core" / "hooks" / "pointers.json").write_text("[]")
            fallback_hooks = claude_runner._dev_guard_hooks(bad_root)
            self.assertEqual([h["matcher"] for h in fallback_hooks],
                             ["Bash", "Read|Edit|Write|MultiEdit|NotebookEdit|Grep|Glob|Bash"])

        sbx = runner.build_argv(RunnerRequest(prompt="go", cwd=Path("/w"), write_access=True, sandbox=True))
        self.assertIn("--restricted", sbx)
        self.assertEqual(sbx[sbx.index("--permission-mode") + 1], "dontAsk")
        self.assertTrue(json.loads(sbx[sbx.index("--settings") + 1])["sandbox"]["enabled"])

        ro = runner.build_argv(RunnerRequest(prompt="go", cwd=Path("/w"), tools=runner.read_only_tools,
                                             write_access=False, sandbox=True))
        self.assertIn("--restricted", ro)
        self.assertEqual(ro[ro.index("--permission-mode") + 1], "dontAsk")
        self.assertNotIn("--settings", ro)
        self.assertNotIn("--disallowedTools", ro)

        chat = runner.build_argv(RunnerRequest(prompt="go", cwd=Path("/w")))
        self.assertIn("--restricted", chat)
        self.assertEqual(chat[chat.index("--permission-mode") + 1], "dontAsk")
        self.assertNotIn("--settings", chat)


class ParseQuotaTest(unittest.TestCase):
    def test_startup_billing_error_is_structural(self):
        """IT-5c37d79f.AC3 Preserve a billing rejection without interpreting human messages."""
        out = _stream({"type": "assistant", "error": "billing_error"},
                      {"type": "result", "is_error": True})
        res = claude_runner.parse_stream(out.splitlines(), exit_code=1)
        self.assertEqual((res.status, res.error_code), ("failed", "billing_error"))

    def test_rate_limit_event_with_error_result(self):
        out = _stream(
            {"type": "rate_limit_event", "session_id": "s1", "rate_limit_info": {
                "status": "rejected", "resetsAt": 1795532400, "rateLimitType": "seven_day"}},
            {"type": "result", "session_id": "s1", "is_error": True, "result": "x"},
        )
        res = claude_runner.parse_stream(out.splitlines(), exit_code=1)
        self.assertEqual((res.status, res.quota_window, res.session_id), ("quota", "weekly", "s1"))
        self.assertEqual(res.resume_after, _iso(1795532400))

    def test_assistant_error_with_iso_resets_at_and_no_result(self):
        out = _stream({"type": "assistant", "session_id": "s2", "error": "rate_limit",
                       "apiErrorParams": {"rate_limit_info": {
                           "status": "rejected", "resetsAt": "2026-12-02T10:00:00+08:00",
                           "rateLimitType": "five_hour"}}})
        res = claude_runner.parse_stream(out.splitlines(), exit_code=1)
        self.assertEqual((res.status, res.quota_window), ("quota", "5h"))
        self.assertEqual(res.resume_after, "2026-12-02T02:00:00Z")

    def test_warning_event_with_success_is_done(self):
        out = _stream(
            {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed_warning", "resetsAt": FUTURE,
                                                             "rateLimitType": "five_hour"}},
            {"type": "result", "is_error": False, "result": "ok", "session_id": "s3"},
        )
        res = claude_runner.parse_stream(out.splitlines())
        self.assertEqual((res.status, res.resume_after), ("done", None))

    def test_other_error_is_failed(self):
        out = _stream({"type": "result", "is_error": True, "result": "boom", "session_id": "s4"})
        res = claude_runner.parse_stream(out.splitlines(), exit_code=1)
        self.assertEqual(res.status, "failed")


class ReaderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.proj = self.home / ".claude" / "projects" / "p"
        self.proj.mkdir(parents=True)
        self.env = {"HOME": str(self.home)}

    def _write(self, name: str, *records: dict, mtime: float | None = None) -> Path:
        path = self.proj / name
        path.write_text("\n".join(json.dumps(r) for r in records) + "\n")
        if mtime:
            os.utime(path, (mtime, mtime))
        return path

    @staticmethod
    def _rec(ts: str, kind: str, **info) -> dict:
        base = {"status": "rejected", "resetsAt": FUTURE, "rateLimitType": kind}
        return {"type": "assistant", "timestamp": ts, "quotaLimits": base | info}

    def test_discoverable_reader(self):
        readers = discover_readers(REPO / "adapters")
        self.assertIn("claude", [p for r in readers for p in r.pools])

    def test_no_data_returns_empty(self):
        self.assertEqual(quota_mod.ClaudeQuotaReader(probe=False).read(self.env), [])
        self._write("a.jsonl", {"type": "user", "message": "hi"})
        self.assertEqual(quota_mod.ClaudeQuotaReader(probe=False).read(self.env), [])

    def test_newest_event_per_window_wins(self):
        self._write("old.jsonl", self._rec("2026-12-01T00:00:00Z", "five_hour", utilization=0.9),
                    mtime=1_000_000)
        self._write("new.jsonl",
                    self._rec("2026-12-02T00:00:00Z", "five_hour", status="allowed_warning", utilization=0.25),
                    self._rec("2026-12-02T01:00:00Z", "seven_day", utilization=0.8),
                    mtime=2_000_000)
        buckets = {b.window: b for b in quota_mod.ClaudeQuotaReader(probe=False).read(self.env)}
        self.assertAlmostEqual(buckets["5h"].remaining_fraction, 0.75)
        self.assertAlmostEqual(buckets["weekly"].remaining_fraction, 0.2)
        self.assertEqual(buckets["5h"].pool, "claude")
        self.assertEqual(buckets["5h"].reset_at, _iso(FUTURE))

    def test_rejected_without_utilization_is_zero_and_past_reset_skipped(self):
        self._write("a.jsonl", self._rec("2026-12-02T00:00:00Z", "seven_day"))
        buckets = quota_mod.ClaudeQuotaReader(probe=False).read(self.env)
        self.assertEqual([(b.window, b.remaining_fraction) for b in buckets], [("weekly", 0.0)])
        self._write("a.jsonl", self._rec("2026-12-02T00:00:00Z", "seven_day", resetsAt=1_000_000))
        self.assertEqual(quota_mod.ClaudeQuotaReader(probe=False).read(self.env), [])

    def test_pool_configurable(self):
        self._write("a.jsonl", self._rec("2026-12-02T00:00:00Z", "five_hour"))
        env = {**self.env, "LOOME_CLAUDE_POOL": "claude-b"}
        self.assertEqual(quota_mod.ClaudeQuotaReader(probe=False).read(env)[0].pool, "claude-b")
        self.assertEqual(quota_mod.ClaudeQuotaReader("x", probe=False).read(self.env)[0].pool, "x")

    def test_opt_in_command_overrides_passive(self):
        self._write("a.jsonl", self._rec("2026-12-02T00:00:00Z", "five_hour"))
        script = self.home / "usage.sh"
        payload = {"five_hour": {"utilization": 40, "resets_at": "2026-12-02T10:00:00+00:00"},
                   "seven_day": {"utilization": 10.0, "resets_at": FUTURE}}
        script.write_text(f"#!/bin/sh\necho '{json.dumps(payload)}'\n")
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        env = {**self.env, "LOOME_CLAUDE_USAGE_CMD": str(script)}
        buckets = {b.window: b for b in quota_mod.ClaudeQuotaReader(probe=False).read(env)}
        self.assertAlmostEqual(buckets["5h"].remaining_fraction, 0.6)
        self.assertEqual(buckets["5h"].reset_at, "2026-12-02T10:00:00Z")
        self.assertAlmostEqual(buckets["weekly"].remaining_fraction, 0.9)
        self.assertEqual(buckets["5h"].source, "claude-usage-cmd")

    def test_bad_command_falls_back_to_passive(self):
        env = {**self.env, "LOOME_CLAUDE_USAGE_CMD": "/nonexistent/cmd"}
        self.assertEqual(quota_mod.ClaudeQuotaReader(probe=False).read(env), [])


STREAM_OK = json.dumps({"type": "rate_limit_event", "rate_limit_info": {
    "status": "allowed", "resetsAt": FUTURE, "rateLimitType": "five_hour",
    "unifiedWindows": {"five_hour": {"utilization": 0.12, "resetsAt": FUTURE, "status": "allowed"},
                       "seven_day": {"utilization": 0.05, "resetsAt": FUTURE + 86400, "status": "allowed"}}}})
STREAM_BLOCKED = json.dumps({"type": "rate_limit_event", "rate_limit_info": {
    "status": "rejected", "resetsAt": FUTURE + 86400, "rateLimitType": "seven_day",
    "unifiedWindows": {"five_hour": {"utilization": 0.3, "resetsAt": FUTURE, "status": "allowed"},
                       "seven_day": {"utilization": 1.0, "resetsAt": FUTURE + 86400, "status": "rejected"}}}})


class ProbeTest(unittest.TestCase):
    """The CLI probe against a fake `claude` binary; the real one is never called."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        (self.home / ".claude" / "projects").mkdir(parents=True)
        self.args_log = self.home / "args.json"

    def fake(self, stdout: str, code: int = 0) -> dict:
        path = self.home / "fake-claude"
        path.write_text("#!/usr/bin/env python3\nimport sys, json, os\n"
                        f"json.dump({{'argv': sys.argv[1:], 'cwd': os.getcwd()}}, open({str(self.args_log)!r}, 'w'))\n"
                        f"sys.stdout.write({stdout!r} + '\\n')\nsys.exit({code})\n")
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
        return {"HOME": str(self.home), "LOOME_CLAUDE_BIN": str(path), "PATH": os.environ["PATH"]}

    def read(self, env, pools=None):
        return quota_mod.ClaudeQuotaReader().read(env, pools=pools)

    def test_probe_parses_windows_and_utilization_becomes_remaining(self):
        buckets = {b.window: b for b in self.read(self.fake(STREAM_OK))}
        self.assertAlmostEqual(buckets["5h"].remaining_fraction, 0.88)
        self.assertAlmostEqual(buckets["weekly"].remaining_fraction, 0.95)
        self.assertEqual(buckets["5h"].source, "claude-probe")
        self.assertEqual(buckets["weekly"].reset_at, _iso(FUTURE + 86400))

    def test_probe_is_minimal_and_isolated(self):
        self.read(self.fake(STREAM_OK), pools={"claude": {"probe_model": "haiku"}})
        call = json.loads(self.args_log.read_text())
        argv = call["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "haiku")
        for flag in ("--no-session-persistence", "--strict-mcp-config", "--verbose"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertNotEqual(os.path.realpath(call["cwd"]), os.path.realpath(os.getcwd()))

    def test_rejected_window_is_blocked(self):
        buckets = {b.window: b for b in self.read(self.fake(STREAM_BLOCKED))}
        self.assertEqual(buckets["weekly"].remaining_fraction, 0.0)
        self.assertAlmostEqual(buckets["5h"].remaining_fraction, 0.7)

    def test_probe_failure_raises_so_the_snapshot_records_an_error(self):
        with self.assertRaises(RuntimeError):
            self.read(self.fake("garbage", code=1))
        with self.assertRaises(RuntimeError):
            self.read({"HOME": str(self.home), "LOOME_CLAUDE_BIN": str(self.home / "missing")})

    def test_probe_failure_keeps_passive_data_when_there_is_some(self):
        rec = {"type": "assistant", "timestamp": "2026-12-02T00:00:00Z",
               "quotaLimits": {"status": "rejected", "resetsAt": FUTURE, "rateLimitType": "seven_day"}}
        (self.home / ".claude" / "projects" / "a.jsonl").write_text(json.dumps(rec) + "\n")
        got = self.read(self.fake("garbage", code=1))
        self.assertEqual([(b.window, b.source) for b in got], [("weekly", "claude-transcript")])

    def test_probe_disabled_uses_passive_only(self):
        env = self.fake(STREAM_OK)
        self.assertEqual(self.read(env, pools={"claude": {"probe": False}}), [])
        self.assertFalse(self.args_log.exists())

    def test_usage_command_wins_over_probe(self):
        cmd = self.home / "usage.py"
        cmd.write_text("import json\nprint(json.dumps({'five_hour': {'utilization': 50, 'resets_at': %d},"
                       " 'seven_day': {'utilization': 10, 'resets_at': %d}}))\n" % (FUTURE, FUTURE))
        env = {**self.fake(STREAM_OK), "LOOME_CLAUDE_USAGE_CMD": f"{sys.executable} {cmd}"}
        got = {b.window: b for b in self.read(env)}
        self.assertEqual({b.source for b in got.values()}, {"claude-usage-cmd"})
        self.assertFalse(self.args_log.exists())


class ReviewFollowUpTest(ProbeTest):
    UNIFIED = {"five_hour": {"utilization": 0.1, "resetsAt": FUTURE, "status": "allowed"},
               "seven_day_opus": {"utilization": 0.9, "resetsAt": FUTURE + 5, "status": "allowed"},
               "seven_day": {"utilization": 0.2, "resetsAt": FUTURE + 86400, "status": "allowed"}}

    def test_exact_seven_day_key_beats_model_specific_whatever_the_order(self):
        for order in (list(self.UNIFIED), list(reversed(self.UNIFIED))):
            info = {"unifiedWindows": {k: self.UNIFIED[k] for k in order}}
            by = {w["window"]: w for w in claude_runner.windows_from_info(info)}
            self.assertAlmostEqual(by["weekly"]["remaining_fraction"], 0.8)
        only = {"unifiedWindows": {"seven_day_opus": self.UNIFIED["seven_day_opus"]}}
        self.assertEqual(claude_runner.windows_from_info(only)[0]["window"], "weekly")

    def test_utilization_above_one_is_clamped_not_read_as_percent(self):
        info = {"unifiedWindows": {"five_hour": {"utilization": 80, "resetsAt": FUTURE}}}
        self.assertEqual(claude_runner.windows_from_info(info)[0]["remaining_fraction"], 0.0)
        self.assertEqual(quota_mod._utilization_fraction(80), 1.0)
        self.assertEqual(quota_mod._utilization_fraction(-1), 0.0)

    def test_probe_isolates_hooks_and_settings_sources(self):
        self.read(self.fake(STREAM_OK))
        argv = json.loads(self.args_log.read_text())["argv"]
        self.assertEqual(json.loads(argv[argv.index("--settings") + 1]), {"disableAllHooks": True})
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "")

    def test_probe_falls_back_to_top_level_rate_limit_type(self):
        event = json.dumps({"type": "rate_limit_event", "rate_limit_info": {
            "status": "rejected", "resetsAt": FUTURE, "rateLimitType": "five_hour"}})
        got = self.read(self.fake(event))
        self.assertEqual([(b.window, b.remaining_fraction, b.source) for b in got], [("5h", 0.0, "claude-probe")])


class RunnerWindowsTest(unittest.TestCase):
    def test_result_carries_quota_windows(self):
        out = _stream(json.loads(STREAM_OK), {"type": "result", "result": "ok", "is_error": False})
        res = claude_runner.ClaudeRunner().parse_output(out)
        by = {w["window"]: w for w in res.quota_windows}
        self.assertAlmostEqual(by["5h"]["remaining_fraction"], 0.88)
        self.assertEqual(by["weekly"]["reset_at"], _iso(FUTURE + 86400))
        self.assertEqual(res.status, "done")

    def test_rejected_window_on_error_result_is_a_quota_stop(self):
        out = _stream(json.loads(STREAM_BLOCKED), {"type": "result", "result": "limit", "is_error": True})
        res = claude_runner.ClaudeRunner().parse_output(out, 1)
        self.assertEqual((res.status, res.quota_window, res.resume_after),
                         ("quota", "weekly", _iso(FUTURE + 86400)))
        self.assertEqual({w["window"] for w in res.quota_windows}, {"5h", "weekly"})


if __name__ == "__main__":
    unittest.main()
