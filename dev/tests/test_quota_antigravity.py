"""Tests for the Antigravity runner and quota reader (IN-3fbe9580, subtask S4)."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from core.runner.port import RunnerRequest  # noqa: E402
from core.runner.quota import discover_readers  # noqa: E402


def _load(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


agy_runner = _load("adapters/antigravity/runner/agy_runner.py", "loome_agy_runner")

USAGE = {
    "status": "SUCCESS",
    "command": {"name": "usage", "data": {"groups": [
        {"name": "Gemini Models", "buckets": [
            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.635,
             "reset_time": "2026-12-08T05:58:48Z"},
            {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.99,
             "reset_time": "1970-01-01T00:00:00Z"},
        ]},
        {"name": "Claude and GPT models", "buckets": [
            {"id": "cg-weekly", "window": "weekly", "remaining_fraction": 0.1,
             "reset_time": "2026-12-08T05:58:48Z"},
        ]},
    ]}},
}


class AgyRunnerTest(unittest.TestCase):
    def test_startup_unavailable_is_structural(self):
        """IT-5c37d79f.AC3 Distinguish a service code from ordinary message text."""
        out = json.dumps({"status": "ERROR", "error": {"code": "UNAVAILABLE"}})
        self.assertEqual(agy_runner.parse_json(out, 1).error_code, "service_unavailable")
        out = json.dumps({"status": "ERROR", "error": {"message": "UNAVAILABLE"}})
        self.assertEqual(agy_runner.parse_json(out, 1).error_code, "")

    def test_sandbox_is_required_on_start_and_resume(self):
        # IT-5c37d79f.AC3 Preserve the caller's boundary even if the default settings are permissive.
        r = agy_runner.AgyRunner()
        settings = {"enableTerminalSandbox": False, "toolPermission": "always-proceed", "theme": "dark"}
        req = RunnerRequest(prompt="edit", cwd=Path("/w"), settings=settings, sandbox=True, write_access=True)
        for argv in [r.build_argv(req), r.build_resume_argv("s", "resume", req)]:
            self.assertIn("--sandbox", argv)
            self.assertEqual(json.loads(argv[argv.index("--settings") + 1]),
                             {"enableTerminalSandbox": True, "toolPermission": "request-review", "theme": "dark"})
        self.assertIs(settings["enableTerminalSandbox"], False)
        self.assertNotIn("--sandbox", r.build_argv(RunnerRequest(prompt="hi", cwd=Path("/w"))))

    def test_unsupported_constraints_never_produce_an_argv(self):
        r = agy_runner.AgyRunner()
        for fields in [{"write_access": False}, {"tools": ("Read",)}, {"allowed_tools": ("Read",)}]:
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                r.build_argv(RunnerRequest(prompt="inspect", cwd=Path("/w"), **fields))

    def test_argv_new_and_resume(self):
        r = agy_runner.AgyRunner()
        req = RunnerRequest(prompt="hi", cwd=Path("/w"), model="gemini-x", add_dirs=(Path("/a"),), timeout=90)
        argv = r.build_argv(req, binary="/bin/agy")
        # agy 1.5.26: -p takes the prompt as its own value, and --print-timeout is a Go duration.
        self.assertEqual(argv[:4], ["/bin/agy", "-p=hi", "--output-format", "json"])
        self.assertIn("--model", argv)
        self.assertNotIn("--conversation", argv)
        self.assertNotIn("hi", argv)
        self.assertEqual(argv[argv.index("--add-dir") + 1], "/a")
        self.assertEqual(argv[argv.index("--print-timeout") + 1], "90s")
        dashed = r.build_argv(RunnerRequest(prompt="--not a flag\nsecond line", cwd=Path("/w")), binary="agy")
        self.assertEqual(dashed[1], "-p=--not a flag\nsecond line")
        resumed = r.build_argv(RunnerRequest(prompt="go on", cwd=Path("/w"), model="gemini-x",
                                             add_dirs=(Path("/a"),), timeout=90, resume_session_id="c-1"))
        self.assertEqual(resumed[resumed.index("--conversation") + 1], "c-1")
        self.assertEqual(resumed[resumed.index("--model") + 1], "gemini-x")
        self.assertEqual(resumed[resumed.index("--add-dir") + 1], "/a")
        self.assertEqual(r.build_resume_argv("c-1", "go on", req), resumed)

    def test_parse_success(self):
        out = json.dumps({"conversation_id": "c-9", "status": "SUCCESS", "response": "done!",
                          "usage": {"input_tokens": 3}})
        res = agy_runner.AgyRunner().parse_output("noise\n" + out, exit_code=0)
        self.assertEqual((res.text, res.session_id, res.status, res.is_error), ("done!", "c-9", "done", False))
        self.assertEqual(res.usage, {"input_tokens": 3})

    def test_parse_quota_structural(self):
        out = json.dumps({"conversation_id": "c-9", "status": "RESOURCE_EXHAUSTED",
                          "error": {"message": "x", "reset_time": "2026-12-03T00:00:00Z"}})
        res = agy_runner.parse_json(out, exit_code=1)
        self.assertEqual((res.status, res.session_id, res.resume_after), ("quota", "c-9", "2026-12-03T00:00:00Z"))

    def test_parse_failure_and_garbage(self):
        res = agy_runner.parse_json(json.dumps({"status": "ERROR", "error": "quota exceeded please"}), exit_code=1)
        self.assertEqual((res.status, res.is_error), ("failed", True))  # free text never maps to quota
        bad = agy_runner.parse_json("not json", exit_code=0)
        self.assertEqual((bad.status, bad.is_error), ("failed", True))


class AgyQuotaReaderTest(unittest.TestCase):
    def _fake(self, tmp: str, body: str) -> dict[str, str]:
        p = Path(tmp) / "agy"
        p.write_text("#!/bin/sh\n" + body)
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
        return {"PATH": tmp + os.pathsep + os.environ.get("PATH", "")}

    def _reader(self):
        mod = _load("adapters/antigravity/quota/agy_usage.py", "loome_agy_usage")
        return mod.AgyUsageReader()

    def test_reads_gemini_group_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = self._fake(tmp, f"cat <<'EOF'\n{json.dumps(USAGE)}\nEOF\n")
            buckets = self._reader().read(env)
        self.assertEqual({b.pool for b in buckets}, {"agy-gemini"})
        self.assertEqual([b.window for b in buckets], ["weekly", "5h"])
        self.assertAlmostEqual(buckets[0].remaining_fraction, 0.635)
        self.assertEqual(buckets[0].reset_at, "2026-12-08T05:58:48Z")
        self.assertIsNone(buckets[1].reset_at)  # 1970 epoch means no active window

    def test_bin_override_and_errors_raise(self):
        mod = _load("adapters/antigravity/quota/agy_usage.py", "loome_agy_usage_err")
        with tempfile.TemporaryDirectory() as tmp:
            reader = mod.AgyUsageReader()
            with self.assertRaisesRegex(mod.AgyUsageError, "exited 3"):
                reader.read(self._fake(tmp, "exit 3\n"))
            with self.assertRaises(mod.AgyUsageError):
                reader.read(self._fake(tmp, "echo not-json\n"))
            with self.assertRaises(mod.AgyUsageError):
                reader.read({"LOOME_AGY_BIN": str(Path(tmp) / "missing")})

    def test_renamed_pools_read_under_their_own_id_and_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = self._fake(tmp, f"cat <<'EOF'\n{json.dumps(USAGE)}\nEOF\n")
            buckets = self._reader().read(env, pools={"agy-b": {"host": "antigravity", "group": "Gemini Models"}})
        self.assertEqual({b.pool for b in buckets}, {"agy-b"})
        self.assertTrue(buckets)

    def test_discover_contract(self):
        readers = discover_readers(REPO / "adapters")
        self.assertIn(("agy-gemini",), [tuple(r.pools) for r in readers])


if __name__ == "__main__":
    unittest.main()
