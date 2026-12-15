"""Synthetic isolation checks. Never invoke candidate code in these tests."""
from pathlib import Path
import os
import sys
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import candidate
import lib


class ProbeTests(unittest.TestCase):
    def test_unavailable_or_failed_sandbox_never_runs_candidate(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(candidate.confine, "available", return_value="unavailable"), \
                 mock.patch.object(candidate.subprocess, "run") as launch:
                with self.assertRaises(candidate.confine.ConfineError):
                    candidate.run(Path(d), [sys.executable, "-I", "-V"], timeout=3)
                launch.assert_not_called()
            with mock.patch.object(candidate.confine, "available", return_value=None), \
                 mock.patch.object(candidate.confine, "selftest", side_effect=candidate.confine.ConfineError("bad")), \
                 mock.patch.object(candidate.subprocess, "run") as launch:
                with self.assertRaises(candidate.confine.ConfineError):
                    candidate.run(Path(d), [sys.executable, "-I", "-V"], timeout=3)
                launch.assert_not_called()

    @unittest.skipIf(candidate.confine.available(), "a macOS sandbox cannot be applied here")
    def test_real_profile_runs_and_denies_reads_outside_the_copy(self):
        # [IN-b06e35a0] Exercise dyld and the unmodified confinement canaries on a synthetic probe.
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            app, owner = root / "app", root / "owner"
            app.mkdir()
            owner.mkdir()
            (app / "sample").write_text("fixture")
            (root / "outside").write_text("canary")
            script = f"""from pathlib import Path
print(Path('sample').read_text())
try:
    Path({str(root / "outside")!r}).read_text()
except PermissionError:
    print("denied")
"""
            with mock.patch.object(candidate.confine, "real_home", return_value=owner):
                result = candidate.run(app, [sys.executable, "-IBS", "-c", script], timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.splitlines(), ["fixture", "denied"])

    def test_fresh_home_private_copy_and_no_outbound_network(self):
        with tempfile.TemporaryDirectory() as d:
            app = Path(d) / "app"
            app.mkdir()
            (app / "sample").write_text("fixture")
            hidden = Path(d) / "hidden.js"
            hidden.write_text("fixture")
            def inspect(argv, *, cwd, env, **kw):
                self.assertEqual(argv[:2], [candidate.confine.SANDBOX_EXEC, "-f"])
                profile = Path(argv[2]).read_text()
                self.assertTrue(profile.rstrip().endswith("(deny network*)"))
                self.assertEqual(set(env), {"PATH", "HOME", "TMPDIR", "LANG"})
                self.assertNotEqual(Path(env["HOME"]), Path.home())
                self.assertEqual((cwd / "sample").read_text(), "fixture")
                self.assertNotEqual(cwd.resolve(), app.resolve())
                self.assertNotIn(str(hidden), argv)
                self.assertEqual(Path(argv[-1]).read_text(), "fixture")
                self.assertEqual(kw["stdin"], candidate.subprocess.DEVNULL)
            with mock.patch.dict(os.environ, {"LOOME_BENCH_JUDGE_SECRETS_ENV": "/test-only/key"}), \
                 mock.patch.object(candidate.confine, "available", return_value=None), \
                 mock.patch.object(candidate.confine, "selftest") as check, \
                 mock.patch.object(candidate.subprocess, "run", side_effect=inspect) as launch:
                candidate.run(app, [sys.executable, "-I", str(hidden)], timeout=3, hidden=hidden)
                self.assertEqual((check.call_count, launch.call_count), (1, 1))

    def test_script_execution_requires_an_unambiguous_successful_result(self):
        def result(text, failed=False):
            return {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t", "is_error": failed, "content": text}]}}
        self.assertFalse(lib.successful_execution([{}], 0, "t"))
        self.assertFalse(lib.successful_execution([{}, result("partial", True)], 0, "t"))
        self.assertFalse(lib.successful_execution([{}, result("Process exited with code 2")], 0, "t"))
        self.assertFalse(lib.successful_execution([{}, result("ok"), result("ok")], 0, "t"))
        self.assertFalse(lib.successful_execution([result("ok"), {}], 1, "t"))
        self.assertTrue(lib.successful_execution([{}, result("1\n1")], 0, "t"))
        event = {"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "t",
                                                        "output": "Process exited with code 0\n1\n1"}}
        self.assertTrue(lib.successful_execution([{}, event], 0, "t"))
        event["payload"]["output"] = '{"exit_code":2,"output":"partial"}'
        self.assertFalse(lib.successful_execution([{}, event], 0, "t"))

    def test_script_is_resolved_at_call_time_by_full_path(self):
        def write(path, text, cid, failed=False):
            return [{"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": cid, "name": "Write", "input": {"file_path": path, "content": text}}]}},
                    {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": cid, "is_error": failed, "content": "result"}]}}]
        path = "/a/x.mjs"
        events = write(path, "first", "a") + write("/b/x.mjs", "other", "b") + write(path, "later", "c")
        self.assertEqual(lib.script_snapshot(events, 4, path), "first")
        self.assertEqual(lib.script_snapshot(events, 4, "/c/x.mjs"), "")
        self.assertEqual(lib.script_snapshot(events, 4, "x.mjs"), "")
        self.assertEqual(lib.script_snapshot(events, 6, path), "later")
        self.assertEqual(lib.script_snapshot(events, 1, path), "")
        for changes in (write(path, "", "d"), write(path, "failed", "e", True)):
            self.assertEqual(lib.script_snapshot(events + changes, 8, path), "")
        delete = {"payload": {"type": "custom_tool_call", "call_id": "z", "name": "apply_patch",
                              "input": "*** Begin Patch\n*** Delete File: /a/x.mjs\n*** End Patch"}}
        self.assertEqual(lib.script_snapshot(events + [delete], 7, path), "")

    def test_heredoc_and_codex_write_before_node(self):
        path = "/tmp/check.mjs"
        for name, body in (("exec_command", {"cmd": "cat > /tmp/check.mjs <<'EOF'\ncheck()\nEOF"}),
                           ("apply_patch", "*** Begin Patch\n*** Add File: /tmp/check.mjs\n+check()\n*** End Patch")):
            events = [{"payload": {"type": "custom_tool_call", "name": name, "call_id": "w", "input": body}},
                      {"payload": {"type": "custom_tool_call_output", "call_id": "w", "output": "ok"}}]
            self.assertEqual(lib.node_source(["node", path], events, 2), "check()")
            self.assertEqual(lib.node_source(["node", "/other.js", path], events, 2), "")
            events[1]["payload"]["output"] = '{"exit_code": 1}'
            self.assertEqual(lib.node_source(["node", path], events, 2), "")

    def test_heredoc_overwrite_in_same_command_cannot_restore_old_checks(self):
        command = "cat > /tmp/x.js <<'EOF'\ncheck()\nEOF\ncat > /tmp/x.js <<'EOF'\nEOF"
        events = [{"payload": {"type": "function_call", "name": "exec_command", "call_id": "w",
                               "arguments": {"cmd": command}}},
                  {"payload": {"type": "function_call_output", "call_id": "w", "output": "ok"}}]
        self.assertEqual(lib.script_snapshot(events, 2, "/tmp/x.js"), "")

    def test_node_arguments_do_not_run_as_scripts(self):
        self.assertEqual(lib.node_source(["node", "/a/x.js", "/other.js"], [], 0), "")
        self.assertEqual(lib.node_source(["node", "-e", "hello", "-e", "other"], [], 0), "hello")
        self.assertEqual(lib.node_source(["node", "run", "-e", "other"], [], 0), "")


if __name__ == "__main__":
    unittest.main()
