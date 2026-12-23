"""Tests for Codex resume argv, session capture, quota stops and the rollout quota reader.

Work item: IN-3fbe9580 (multi-subscription quota balancing), subtask S3.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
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


codex_runner = _load("adapters/codex/runner/codex_runner.py", "loome_codex_runner_quota")
EPOCH = 1796039292


def _lines(*events):
    return "\n".join(json.dumps(e) for e in events)


class CodexResumeTest(unittest.TestCase):
    def _req(self, **kw):
        return RunnerRequest(prompt="go", cwd=Path("/w"), model="gpt-5", tools=("Edit",),
                             add_dirs=(Path("/extra"),), **kw)

    def test_resume_argv_keeps_flags(self):
        runner = codex_runner.CodexRunner()
        start = runner.build_argv(self._req(), binary="codex")
        resumed = runner.build_argv(self._req(resume_session_id="thr-1"), binary="codex")
        i = resumed.index("resume")
        self.assertEqual(resumed[i:i + 2], ["resume", "thr-1"])
        self.assertEqual(resumed[:i], start[:start.index("--")])
        self.assertEqual(resumed[-2:], ["--", "go"])
        self.assertNotIn("resume", start)

    def test_build_resume_argv_uses_new_prompt(self):
        argv = codex_runner.CodexRunner().build_resume_argv("thr-2", "continue", self._req(), binary="codex")
        self.assertEqual(argv[-2:], ["--", "continue"])
        self.assertEqual(argv[argv.index("resume") + 1], "thr-2")
        self.assertEqual(argv[argv.index("-m") + 1], "gpt-5")


class CodexParseTest(unittest.TestCase):
    def test_transient_error_before_terminal_success(self):
        """[IT-5c37d79f] Retry diagnostics are not a terminal error after recovery."""
        error = {"type": "error", "message": "temporary transport error"}
        completed = {"type": "turn.completed", "usage": {"output_tokens": 2}}
        message = {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}}
        parse = codex_runner.CodexRunner().parse_output
        result = parse(_lines(error, message, completed))
        self.assertEqual((result.status, result.error_message, result.text), ("done", "", "ok"))
        self.assertFalse(parse(_lines(error, message, {"type": "turn.completed"})).is_error)
        self.assertFalse(parse(_lines(dict(error, code="ECONNRESET"), message, completed)).is_error)
        self.assertTrue(parse(_lines(error, message, completed), exit_code=1).is_error)
        self.assertTrue(parse(_lines(error, message)).is_error)
        self.assertTrue(parse(_lines(completed, error)).is_error)
        self.assertTrue(parse(_lines({"type": "turn.failed"}, completed)).is_error)
        self.assertEqual(parse(_lines({"type": "error", "code": "usage_limit_reached"},
                                      completed)).status, "quota")

    def test_reconnect_diagnostics_before_completion_are_not_a_failure(self):
        """[IT-66326755.AC1] A run that reconnected and then completed (exit 0) is done, not manual."""
        reconnect = {"type": "error", "message": "Reconnecting... 2/5 (stream disconnected before completion: "
                                                 "tls handshake eof)"}
        message = {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}}
        out = _lines({"type": "thread.started", "thread_id": "t"}, dict(reconnect, message=reconnect["message"].replace("2/5", "1/5")),
                     reconnect, message, {"type": "turn.completed", "usage": {"output_tokens": 2}})
        res = codex_runner.CodexRunner().parse_output(out, exit_code=0)
        self.assertEqual((res.status, res.is_error, res.error_message, res.text), ("done", False, "", "ok"))

    def test_tool_work_without_thread_start_prevents_replaying_the_prompt(self):
        """[IT-5c37d79f] A tool may already have side effects even if only its start survived."""
        for event in ("item.started", "item.updated", "item.completed"):
            for kind in ("command_execution", "file_change", "mcp_tool_call", "web_search",
                         "collab_tool_call", "dynamic_tool_call", "function_call", "custom_tool_call"):
                with self.subTest(event=event, kind=kind):
                    out = _lines({"type": event, "item": {"type": kind, "command": "private"}},
                                 {"type": "turn.failed", "error": {"code": "rate_limit_exceeded"}})
                    res = codex_runner.CodexRunner().parse_output(out, exit_code=1)
                    self.assertEqual((res.status, res.session_id, res.text), ("quota", None, ""))
                    self.assertEqual(res.tool_calls, (kind,))

    def test_tool_lifecycle_is_counted_once_and_never_copies_arguments(self):
        """[IT-5c37d79f] Keep only structural tool types in the run evidence."""
        item = {"id": "item_1", "type": "command_execution", "command": "private"}
        out = _lines({"type": "item.started", "item": item},
                     {"type": "item.completed", "item": item},
                     {"type": "item.completed", "item": {**item, "id": "item_2"}},
                     {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}})
        res = codex_runner.CodexRunner().parse_output(out)
        self.assertEqual(res.tool_calls, ("command_execution", "command_execution"))
        self.assertEqual((res.status, res.text), ("done", "done"))

    def test_service_codes_without_messages_survive_but_prose_is_not_a_code(self):
        """[IT-5c37d79f] Only structured rejections can trigger a startup fallback."""
        for code in ("service_unavailable", "overloaded_error", "billing_error",
                     "billing_hard_limit_reached", "insufficient_quota"):
            for key in ("code", "type"):
                with self.subTest(code=code, key=key):
                    out = _lines({"type": "turn.failed", "error": {key: code}})
                    res = codex_runner.CodexRunner().parse_output(out, exit_code=1)
                    self.assertEqual((res.error_code, res.status, res.tool_calls), (code, "failed", ()))
        out = _lines({"type": "error", "message": "service_unavailable"})
        self.assertEqual(codex_runner.CodexRunner().parse_output(out, exit_code=1).error_code, "")


    def test_session_id_captured(self):
        res = codex_runner.parse_jsonl(_lines({"type": "thread.started", "thread_id": "thr-9"}).splitlines())
        self.assertEqual(res.session_id, "thr-9")
        self.assertEqual(res.status, "done")

    def test_quota_from_embedded_body_resets_at(self):
        body = {"error": {"type": "usage_limit_reached", "resets_at": EPOCH}}
        out = _lines({"type": "thread.started", "thread_id": "t"},
                     {"type": "error", "message": json.dumps(body)},
                     {"type": "turn.failed", "error": {"message": json.dumps(body)}})
        res = codex_runner.parse_jsonl(out.splitlines(), exit_code=1)
        self.assertEqual(res.status, "quota")
        self.assertTrue(res.is_error)
        self.assertEqual(res.session_id, "t")
        self.assertEqual(res.resume_after,
                         datetime.fromtimestamp(EPOCH, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.assertIn(res.quota_window, ("5h", "weekly"))

    def test_quota_resets_in_seconds_windows(self):
        def run(secs):
            ev = {"type": "error", "error": {"code": "rate_limit_exceeded", "resets_in_seconds": secs}}
            return codex_runner.parse_jsonl([json.dumps(ev)], exit_code=1)
        self.assertEqual(run(3600).quota_window, "5h")
        self.assertEqual(run(7 * 24 * 3600).quota_window, "weekly")
        self.assertIsNotNone(run(3600).resume_after)

    def test_non_quota_error_is_failed(self):
        res = codex_runner.parse_jsonl([json.dumps({"type": "error", "message": "boom"})], exit_code=1)
        self.assertEqual(res.status, "failed")
        self.assertIsNone(res.resume_after)

    def test_text_without_code_is_not_quota(self):
        res = codex_runner.parse_jsonl(
            [json.dumps({"type": "error", "message": "usage limit reached, try later"})], exit_code=1)
        self.assertEqual(res.status, "failed")


class CodexQuotaWindowTest(unittest.TestCase):
    def _stop(self, **fields):
        ev = {"type": "error", "error": {"code": "usage_limit_reached", **fields}}
        return codex_runner.parse_jsonl([json.dumps(ev)], exit_code=1)

    def test_window_minutes_wins_over_reset_distance(self):
        self.assertEqual(self._stop(resets_in_seconds=7 * 24 * 3600, window_minutes=300).quota_window, "5h")
        self.assertEqual(self._stop(resets_in_seconds=3600, window_minutes=10080).quota_window, "weekly")
        self.assertEqual(self._stop(resets_in_seconds=3600).quota_window, "5h")  # fallback

    def test_write_access_sets_sandbox_independent_of_tools(self):
        """[IT-0390db24.AC2] write_access=True uses danger-full-access unless sandbox=True; inferred tools stay workspace-write; write_access=False stays read-only."""
        runner = codex_runner.CodexRunner()

        def sandbox(**kw):
            argv = runner.build_argv(RunnerRequest(prompt="p", cwd=Path("/w"), **kw), binary="codex")
            return argv[argv.index("--sandbox") + 1]
        self.assertEqual(sandbox(), "read-only")
        # Inferred write access from tools (write_access=None) stays sandboxed in workspace-write.
        self.assertEqual(sandbox(tools=("Edit",)), "workspace-write")
        self.assertEqual(sandbox(tools=("Write", "Bash")), "workspace-write")
        # Explicit write_access=True uses danger-full-access unless sandbox=True opts into workspace-write.
        self.assertEqual(sandbox(write_access=True), "danger-full-access")
        self.assertEqual(sandbox(write_access=True, sandbox=True), "workspace-write")
        self.assertEqual(sandbox(tools=("Edit",), sandbox=True), "workspace-write")
        self.assertEqual(sandbox(tools=("Edit",), write_access=False), "read-only")
        self.assertEqual(sandbox(tools=("Edit",), write_access=False, sandbox=True), "read-only")

    def test_unsandboxed_write_keeps_user_config_while_read_only_ignores_it(self):
        """[D-02a97955] Unsandboxed dev runs keep $CODEX_HOME/config.toml & hooks.json; read-only stays isolated."""
        runner = codex_runner.CodexRunner()
        write_argv = runner.build_argv(
            RunnerRequest(prompt="fix", cwd=Path("/w"), write_access=True), binary="codex")
        self.assertEqual(write_argv[write_argv.index("--sandbox") + 1], "danger-full-access")
        self.assertNotIn("--ignore-user-config", write_argv)
        self.assertNotIn("--ignore-rules", write_argv)
        self.assertNotIn("--dangerously-bypass-hook-trust", write_argv)

        ro_argv = runner.build_argv(
            RunnerRequest(prompt="inspect", cwd=Path("/w"), write_access=False), binary="codex")
        self.assertEqual(ro_argv[ro_argv.index("--sandbox") + 1], "read-only")
        self.assertIn("--ignore-user-config", ro_argv)
        self.assertIn("--ignore-rules", ro_argv)

    def test_supports_read_only_binary_and_job_env(self):
        import os
        import stat
        import subprocess
        from unittest import mock
        from core.runner.port import UnsupportedRequest

        runner = codex_runner.CodexRunner()
        self.assertIs(runner.supports_read_only, True)
        self.assertEqual(runner.read_only_tools, ())
        req = RunnerRequest(prompt="review", cwd=Path("/w"), tools=runner.read_only_tools,
                            write_access=False, restricted=True, persist_session=False)
        argv = runner.build_argv(req, binary="codex")
        self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")
        for flag in ("--ignore-user-config", "--ignore-rules", "--no-subagents", "--ephemeral", "--skip-git-repo-check"):
            self.assertIn(flag, argv)
        resumed = runner.build_resume_argv("thr-ro", "again", req, binary="codex")
        self.assertEqual(resumed[resumed.index("--sandbox") + 1], "read-only")
        for flag in ("--ignore-user-config", "--ignore-rules", "--ephemeral", "--skip-git-repo-check"):
            self.assertIn(flag, resumed)
        self.assertNotIn("--no-subagents", resumed)

        # Unsupported constraints in read-only mode / allowed_tools fail closed.
        for bad in (
            RunnerRequest(prompt="p", cwd=Path("/w"), allowed_tools=("Read",)),
            RunnerRequest(prompt="p", cwd=Path("/w"), write_access=False, slash_command="/review"),
            RunnerRequest(prompt="p", cwd=Path("/w"), write_access=False, add_dirs=(Path("/extra"),)),
        ):
            with self.subTest(bad=bad), self.assertRaises(UnsupportedRequest):
                runner.build_argv(bad, binary="codex")

        with tempfile.TemporaryDirectory() as tmp:
            git_dir = Path(tmp) / "repo"
            git_dir.mkdir()
            subprocess.run(["git", "init", "-q", str(git_dir)], check=True)
            self.assertNotIn("--skip-git-repo-check",
                             runner.build_argv(RunnerRequest(prompt="w", cwd=git_dir, write_access=True), binary="codex"))
            self.assertIn("--skip-git-repo-check",
                          runner.build_argv(RunnerRequest(prompt="r", cwd=git_dir, write_access=False), binary="codex"))

            fake_home = Path(tmp) / "home"
            bin_dir = fake_home / "bin"
            bin_dir.mkdir(parents=True)
            fake_bin = bin_dir / "codex"
            fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_bin.chmod(fake_bin.stat().st_mode | stat.S_IEXEC)
            with mock.patch.dict(os.environ, {"LOOME_CODEX_BIN": str(fake_bin), "PATH": ""}):
                self.assertEqual(runner.binary(), str(fake_bin))
                self.assertEqual(runner.job_env(), {"LOOME_CODEX_BIN": str(fake_bin.resolve())})
                self.assertEqual(runner.build_argv(req)[0], str(fake_bin))
            with mock.patch.dict(os.environ, {"HOME": str(fake_home), "LOOME_CODEX_BIN": "~/bin/codex", "PATH": ""}):
                self.assertEqual(runner.binary(), str(fake_bin))
                self.assertEqual(runner.job_env(), {"LOOME_CODEX_BIN": str(fake_bin.resolve())})
            with mock.patch.dict(os.environ, {"LOOME_CODEX_BIN": "codex", "PATH": str(bin_dir)}):
                self.assertEqual(runner.binary(), str(fake_bin))
                self.assertEqual(runner.job_env(), {"LOOME_CODEX_BIN": str(fake_bin.resolve())})
            with mock.patch.dict(os.environ, {"LOOME_CODEX_BIN": "", "PATH": ""}):
                self.assertEqual(runner.binary(), "codex")
                self.assertEqual(runner.job_env(), {})


class CodexReaderTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.reader = discover_readers(REPO / "adapters")
        self.reader = [r for r in self.reader if "codex" in r.pools][0]

    def _rollout(self, name, *limits_events, base="codex"):
        d = self.home / base / "sessions" / "2026" / "12" / "02"
        d.mkdir(parents=True, exist_ok=True)
        path = d / name
        path.write_text("\n".join(json.dumps(e) for e in limits_events) + "\n")
        return path

    @staticmethod
    def _tc(ts, limits):
        return {"timestamp": ts, "type": "event_msg",
                "payload": {"type": "token_count", "info": None, "rate_limits": limits}}

    def test_no_data(self):
        self.assertEqual(self.reader.read({"CODEX_HOME": str(self.home / "none")}), [])
        self._rollout("rollout-a.jsonl", {"timestamp": "2026-12-02T00:00:00Z", "type": "x"})
        self.assertEqual(self.reader.read({"CODEX_HOME": str(self.home / "codex")}), [])

    def test_mapping_by_window_minutes_and_epoch(self):
        limits = {"primary": {"used_percent": 25.0, "window_minutes": 10080, "resets_at": EPOCH},
                  "secondary": {"used_percent": 90, "window_minutes": 300, "resets_at": EPOCH + 5}}
        self._rollout("rollout-a.jsonl", self._tc("2026-12-02T00:00:00Z", limits))
        by = {b.window: b for b in self.reader.read({"CODEX_HOME": str(self.home / "codex")})}
        self.assertAlmostEqual(by["weekly"].remaining_fraction, 0.75)
        self.assertAlmostEqual(by["5h"].remaining_fraction, 0.10)
        self.assertEqual(by["weekly"].pool, "codex")
        self.assertEqual(by["5h"].reset_at,
                         datetime.fromtimestamp(EPOCH + 5, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))

    def test_resets_in_seconds_and_default_windows_via_home(self):
        limits = {"primary": {"used_percent": 100, "resets_in_seconds": 600},
                  "secondary": {"used_percent": 10, "resets_in_seconds": 86400}}
        self._rollout("rollout-a.jsonl", self._tc("2026-12-02T00:00:00Z", limits), base=".codex")
        by = {b.window: b for b in self.reader.read({"HOME": str(self.home)})}
        self.assertEqual(by["5h"].remaining_fraction, 0.0)
        self.assertEqual(by["5h"].reset_at, "2026-12-02T00:10:00Z")
        self.assertEqual(by["weekly"].reset_at, "2026-12-03T00:00:00Z")

    def test_latest_event_in_newest_file(self):
        old = self._rollout("rollout-old.jsonl", self._tc(
            "2026-12-01T00:00:00Z", {"primary": {"used_percent": 99, "window_minutes": 300, "resets_at": EPOCH}}))
        import os
        os.utime(old, (1, 1))
        self._rollout("rollout-new.jsonl",
                      self._tc("2026-12-02T00:00:00Z", {"primary": {"used_percent": 50, "window_minutes": 300, "resets_at": EPOCH}}),
                      self._tc("2026-12-02T01:00:00Z", {"primary": {"used_percent": 60, "window_minutes": 300, "resets_at": EPOCH}}))
        got = self.reader.read({"CODEX_HOME": str(self.home / "codex")})
        self.assertEqual(len(got), 1)
        self.assertAlmostEqual(got[0].remaining_fraction, 0.4)

    def test_read_at_is_the_event_time_not_now(self):
        limits = {"primary": {"used_percent": 10, "window_minutes": 300, "resets_at": EPOCH}}
        self._rollout("rollout-a.jsonl", self._tc("2026-12-02T00:00:00Z", limits))
        got = self.reader.read({"CODEX_HOME": str(self.home / "codex")})
        self.assertEqual(got[0].read_at, "2026-12-02T00:00:00Z")

    def test_other_limit_ids_and_empty_events_are_skipped(self):
        good = {"limit_id": "codex", "primary": {"used_percent": 30, "window_minutes": 300, "resets_at": EPOCH}}
        other = {"limit_id": "codex_other", "primary": {"used_percent": 99, "window_minutes": 300, "resets_at": EPOCH}}
        empty = {"limit_id": "codex", "primary": None, "secondary": None}
        self._rollout("rollout-a.jsonl", self._tc("2026-12-02T00:00:00Z", good),
                      self._tc("2026-12-02T01:00:00Z", other), self._tc("2026-12-02T02:00:00Z", empty))
        got = self.reader.read({"CODEX_HOME": str(self.home / "codex")})
        self.assertEqual([(b.window, round(b.remaining_fraction, 2)) for b in got], [("5h", 0.7)])
        self.assertEqual(got[0].read_at, "2026-12-02T00:00:00Z")

    def test_scan_continues_to_older_files_when_newest_has_nothing_usable(self):
        import os
        old = self._rollout("rollout-old.jsonl", self._tc(
            "2026-12-01T00:00:00Z", {"primary": {"used_percent": 20, "window_minutes": 300, "resets_at": EPOCH}}))
        os.utime(old, (1, 1))
        self._rollout("rollout-new.jsonl", self._tc("2026-12-02T00:00:00Z", {"limit_id": "other", "primary": {
            "used_percent": 90, "window_minutes": 300, "resets_at": EPOCH}}))
        got = self.reader.read({"CODEX_HOME": str(self.home / "codex")})
        self.assertAlmostEqual(got[0].remaining_fraction, 0.8)

    def test_configured_pool_ids_are_used(self):
        limits = {"primary": {"used_percent": 10, "window_minutes": 300, "resets_at": EPOCH}}
        self._rollout("rollout-a.jsonl", self._tc("2026-12-02T00:00:00Z", limits))
        got = self.reader.read({"CODEX_HOME": str(self.home / "codex")}, pools={"codex-b": {"host": "codex"}})
        self.assertEqual({b.pool for b in got}, {"codex-b"})


if __name__ == "__main__":
    unittest.main()
