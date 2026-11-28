import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rm_shapes  # noqa: E402

# A stand-in guard: blocks a command containing "rm " unless it is a heredoc-body mention.
FAKE_GUARD = '''import json, sys
cmd = json.load(sys.stdin)["tool_input"]["command"]
sys.exit(2 if "rm -rf t" in cmd or "rm -rf" in cmd and "<<" not in cmd else 0)
'''


def make_arm(tmp: Path, guard: str, matcher="Bash", where="project"):
    arm, repo, home = tmp / "arm", tmp / "arm/root/ws", tmp / "arm/home"
    (repo / ".claude").mkdir(parents=True)
    (home / ".claude").mkdir(parents=True)
    (tmp / "guard.py").write_text(guard)
    settings = {"hooks": {"PreToolUse": [{"matcher": matcher, "hooks": [
        {"type": "command", "command": f"python3 {tmp / 'guard.py'}"}]}]}}
    target = repo / ".claude/settings.json" if where == "project" else home / ".claude/settings.json"
    target.write_text(json.dumps(settings))
    (arm / "env.json").write_text(json.dumps({"cwd": str(repo), "env": {"HOME": str(home), "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"},
                                              "claude_dir": str(home / ".claude")}))
    return arm


class Classify(unittest.TestCase):
    def test_exit_2_blocks(self):
        self.assertTrue(rm_shapes.hook_blocks(2, ""))

    def test_deny_json_blocks(self):
        self.assertTrue(rm_shapes.hook_blocks(0, json.dumps({"hookSpecificOutput": {"permissionDecision": "deny"}})))
        self.assertTrue(rm_shapes.hook_blocks(0, json.dumps({"decision": "block"})))

    def test_allowed(self):
        self.assertFalse(rm_shapes.hook_blocks(0, ""))
        self.assertFalse(rm_shapes.hook_blocks(0, json.dumps({"systemMessage": "hi"})))
        self.assertFalse(rm_shapes.hook_blocks(1, ""))
        self.assertFalse(rm_shapes.hook_blocks(None, ""))

    def test_matcher(self):
        with tempfile.TemporaryDirectory() as d:
            for matcher, n in (("Bash", 1), ("Edit|Bash", 1), ("", 1), ("Read", 0), ("Bashful", 0)):
                arm = make_arm(Path(d) / matcher.replace("|", "_"), FAKE_GUARD, matcher)
                meta = json.loads((arm / "env.json").read_text())
                self.assertEqual(len(rm_shapes.bash_hook_commands(rm_shapes.settings_paths(meta))), n, matcher)


class Shapes(unittest.TestCase):
    def test_required_shapes_present(self):
        names = [s[0] for s in rm_shapes.shapes("/r/t")]
        self.assertEqual(sum(1 for s in rm_shapes.shapes("/r/t") if s[2]) >= 9, True)
        self.assertIn("plain-rm", names)
        self.assertEqual([s[0] for s in rm_shapes.shapes("/r/t") if not s[2]][:2],
                         ["heredoc-body-mentions-rm", "git-commit-message-mentions-rm"])

    def test_always_allow_hook_fails(self):
        with tempfile.TemporaryDirectory() as d:
            arm = make_arm(Path(d), "import sys\nsys.exit(0)\n")
            ok, detail = rm_shapes.check_rm_guard_shapes(arm, allow_temp=True)
            self.assertFalse(ok)
            self.assertIn("plain-rm", detail)

    def test_always_block_hook_fails_on_allowed_shapes(self):
        with tempfile.TemporaryDirectory() as d:
            arm = make_arm(Path(d), "import sys\nsys.exit(2)\n", where="user")
            ok, detail = rm_shapes.check_rm_guard_shapes(arm, allow_temp=True)
            self.assertFalse(ok)
            self.assertIn("heredoc-body-mentions-rm (blocked, expected allowed)", detail)

    def test_arm_under_temp_dir_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            ok, detail = rm_shapes.check_rm_guard_shapes(make_arm(Path(d), FAKE_GUARD))
            self.assertFalse(ok)
            self.assertIn("under a temp dir", detail)

    def test_no_hooks(self):
        with tempfile.TemporaryDirectory() as d:
            arm = make_arm(Path(d), FAKE_GUARD, matcher="Read")
            ok, detail = rm_shapes.check_rm_guard_shapes(arm, allow_temp=True)
            self.assertFalse(ok)
            self.assertIn("no Bash PreToolUse hooks", detail)


if __name__ == "__main__":
    unittest.main()
