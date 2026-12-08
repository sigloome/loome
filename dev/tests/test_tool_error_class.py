"""tool_error fingerprints separate unrelated failures: validate_event derives a coarse,
redaction-safe error_class from the error text, and command_head keeps its case."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core" / "delivery-workflow"))
import signals  # noqa: E402


def _ev(detail: str, tool: str = "Bash", head: str = "git -c", error_class: str = "tool_error") -> dict:
    feats = {"tool": tool, "error_class": error_class}
    if head:
        feats["command_head"] = head
    return signals.validate_event({"at": "2026-12-01T00:00:00Z", "kind": "tool_error",
                                   "session": "s", "features": feats, "detail": detail})


class ClassifyTests(unittest.TestCase):
    CASES = {
        "Bash: Exit code 1\nsome output": "exit_1",
        "Bash: Exit code 2 usage": "exit_2",
        "Bash: exit 127: command not found": "exit_127",
        "Bash: Exit code 28 curl": "exit_other",
        "Bash: PreToolUse:Bash hook error: [x]: rm-guard: refused": "guard_rm",
        "Bash: PreToolUse:Bash hook error: [x]: secret-guard: refused": "guard_secret",
        "Write: PreToolUse:Write hook error: This session is running in an isolated git worktree at x": "guard_worktree",
        "Edit: <tool_use_error>File has not been read yet. Read it first</tool_use_error>": "not_read_yet",
        "Write: <tool_use_error>File has been modified since read, either by x</tool_use_error>": "modified_since_read",
        "Read: PreToolUse hook did not respond before its timeout": "hook_timeout",
        "Bash: Exit code 1 mkdir: x: Operation not permitted": "operation_not_permitted",
        "Bash: Exit code 1 tail: x: No such file or directory": "no_such_file",
        "Read: file does not exist": "no_such_file",
        "WebFetch: Socket is closed": "generic",
        "Bash: Exit code -1 killed": "exit_other",
        "Bash: Exit code 137 killed": "exit_other",
        "Bash: Exit code 1 FAIL assertEqual: " + "x" * 120 + " Operation not permitted": "exit_1",
        "": "generic",
    }

    def test_classes(self):
        for text, want in self.CASES.items():
            with self.subTest(text=text):
                self.assertEqual(signals.classify_tool_error(text), want)


class FingerprintTests(unittest.TestCase):
    def test_unrelated_failures_with_same_head_get_different_fingerprints(self):
        a = _ev("Bash: Exit code 1\ndiff output")
        b = _ev("Bash: Exit code 1 x: Operation not permitted")
        c = _ev("Bash: PreToolUse:Bash hook error: [x]: rm-guard: no")
        self.assertEqual(len({a["fingerprint"], b["fingerprint"], c["fingerprint"]}), 3)
        self.assertEqual(b["features"]["error_class"], "operation_not_permitted")

    def test_same_class_keeps_one_fingerprint_across_details(self):
        self.assertEqual(_ev("Bash: Exit code 1 aaa")["fingerprint"], _ev("Bash: Exit code 1 bbb")["fingerprint"])

    def test_explicit_non_default_error_class_is_kept(self):
        ev = _ev("Bash: Exit code 1", error_class="custom_class")
        self.assertEqual(ev["features"]["error_class"], "custom_class")

    def test_other_kinds_are_untouched(self):
        ev = signals.validate_event({"at": "2026-12-01T00:00:00Z", "kind": "permission",
                                     "features": {"tool": "Bash", "mech": "permission"}, "detail": "Exit code 1"})
        self.assertNotIn("error_class", ev["features"])

    def test_explicit_fingerprint_is_kept(self):
        ev = signals.validate_event({"at": "2026-12-01T00:00:00Z", "kind": "tool_error", "fingerprint": "abcdef123456",
                                     "features": {"tool": "Bash", "error_class": "tool_error"}, "detail": "Exit code 1"})
        self.assertEqual(ev["fingerprint"], "abcdef123456")

    def test_command_head_keeps_case(self):
        up = _ev("Bash: Exit code 1", head="git -C")
        lo = _ev("Bash: Exit code 1", head="git -c")
        self.assertEqual(up["features"]["command_head"], "git -C")
        self.assertNotEqual(up["fingerprint"], lo["fingerprint"])


class PinnedFingerprintTests(unittest.TestCase):
    """Fingerprints of other kinds must equal main's, or already-filed groups are orphaned."""

    def test_permission_with_uppercase_command_head_is_unchanged(self):
        feats = {"tool": "Bash", "mech": "permission", "command_head": "git -C"}
        self.assertEqual(signals.fingerprint("permission", feats), "a463b9703d7a")
        ev = signals.validate_event({"at": "2026-12-01T00:00:00Z", "kind": "permission", "features": feats})
        self.assertEqual(ev["fingerprint"], "a463b9703d7a")

    def test_nudge_is_unchanged(self):
        self.assertEqual(signals.fingerprint("nudge", {"mech": "nudge"}), "6e587331d01b")


class HookAndTranscriptShapesTests(unittest.TestCase):
    def test_full_text_and_truncated_detail_give_the_same_class(self):
        err = "Exit code 1 mkdir: x: Operation not permitted " + "y" * 500
        full = _ev("Bash: " + err)
        short = _ev(("Bash: " + err)[:200])
        self.assertEqual(full["fingerprint"], short["fingerprint"])


if __name__ == "__main__":
    unittest.main()
