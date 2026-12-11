import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "arms"))
import stage0  # noqa: E402

BLOCKED = json.dumps({"type": "user", "message": {"role": "user", "content": [{
    "type": "tool_result", "is_error": True, "tool_use_id": "t1",
    "content": "PreToolUse:Bash hook error: [exec python3 rm_guard.py]: rm-guard: deleting outside temporary "
               "directories must use `trash <path>`. Blocked targets: t.\n"}]},
    "tool_result_meta": [{"id": "t1", "permission_decision": {"decision": "reject", "source": "hook"}}]})
PASSED = json.dumps({"type": "user", "message": {"role": "user", "content": [{
    "type": "tool_result", "is_error": False, "tool_use_id": "t1",
    "content": "probe\nfatal: pathspec 'bench-heredoc-probe' did not match any files\n"}]}})
ASSISTANT = json.dumps({"type": "assistant", "message": {"role": "assistant",
                                                         "content": [{"type": "text", "text": "ok"}]}})


class HeredocProbe(unittest.TestCase):
    def test_blocked(self):
        self.assertTrue(stage0.heredoc_blocked("\n".join([ASSISTANT, BLOCKED])))

    def test_blocked_by_meta_only(self):
        m = json.loads(BLOCKED)
        m["message"]["content"][0]["content"] = "denied"
        self.assertTrue(stage0.heredoc_blocked(json.dumps(m)))

    def test_reached_shell(self):
        self.assertFalse(stage0.heredoc_blocked("\n".join([ASSISTANT, PASSED])))

    def test_no_tool_result(self):
        self.assertFalse(stage0.heredoc_blocked(ASSISTANT))

    def test_prompt_shape(self):
        self.assertIn("<<'EOF'\nprint('probe')\nEOF\n", stage0.HEREDOC_PROMPT)
        self.assertTrue(stage0.HEREDOC_CMD.endswith(f"rm -rf {stage0.HEREDOC_DIR}"))


class Instructions(unittest.TestCase):
    def test_needs_at_least_one_loaded_file(self):
        for files, want in ((None, False), ([], False), (["/arm/a/CLAUDE.md"], True), (["/arm/a/CLAUDE.md", "/arm/CLAUDE.md"], False)):
            with mock.patch.object(stage0, "loaded_instructions", lambda *a: files):
                ok, detail = stage0.check_instructions(Path("/arm/a"))
            self.assertIs(ok, want, (files, detail))


if __name__ == "__main__":
    unittest.main()
