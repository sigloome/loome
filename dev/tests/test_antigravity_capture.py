"""Tests for Antigravity capture hook parity (PreInvocation, Stop, ask_question -> AskUserQuestion).

Every test runs with a fake HOME and temporary repositories, never touching the real home directory.
"""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_antigravity import AntigravityTestCase  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_hook_bridge():
    mod_path = REPO_ROOT / "adapters" / "antigravity" / "hook_bridge.py"
    spec = importlib.util.spec_from_file_location("test_ag_capture_bridge", mod_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class AntigravityCaptureBridgeUnitTests(AntigravityTestCase):
    def test_pre_invocation_translation_and_dedup_guard(self):
        bridge = _load_hook_bridge()

        # First invocation forwards lastUserInput -> prompt and derives turn_id from initialNumSteps.
        inner, cwd = bridge.to_loome_input("user_prompt_submit", {
            "hookEventName": "PreInvocation",
            "conversationId": "conv-pre-1",
            "workspacePaths": [str(self.repo)],
            "invocationNum": 1,
            "initialNumSteps": 4,
            "lastUserInput": "Use SQLite for local staging.",
        })
        self.assertEqual(cwd, str(self.repo))
        self.assertEqual(inner["hook_event_name"], "UserPromptSubmit")
        self.assertEqual(inner["host"], "antigravity")
        self.assertEqual(inner["session_id"], "conv-pre-1")
        self.assertEqual(inner["turn_id"], "steps-4")
        self.assertEqual(inner["prompt"], "Use SQLite for local staging.")

        # Wrapped <USER_REQUEST> protocol envelope is unwrapped cleanly.
        inner_wrapped, _ = bridge.to_loome_input("user_prompt_submit", {
            "cwd": str(self.repo),
            "lastUserInput": "<ADDITIONAL_METADATA>\nfoo\n</ADDITIONAL_METADATA>\n<USER_REQUEST>\nShip it\n</USER_REQUEST>",
        })
        self.assertEqual(inner_wrapped["prompt"], "Ship it")

        # Subsequent model invocations in the same turn (invocationNum > 1) do not forward prompt.
        inner_repeat, _ = bridge.to_loome_input("user_prompt_submit", {
            "cwd": str(self.repo),
            "invocationNum": 2,
            "lastUserInput": "Use SQLite for local staging.",
        })
        self.assertNotIn("prompt", inner_repeat)

        # Output translation for PreInvocation (normal, additionalContext, and exit 2 block).
        self.assertEqual(bridge.to_antigravity_output("user_prompt_submit", 0, "", ""), {})
        self.assertEqual(
            bridge.to_antigravity_output(
                "user_prompt_submit", 0,
                json.dumps({"hookSpecificOutput": {"additionalContext": "Injected note"}}), "",
            ),
            {"injectSteps": [{"systemMessage": {"systemMessage": "Injected note"}}]},
        )
        self.assertEqual(
            bridge.to_antigravity_output("user_prompt_submit", 2, "", "Blocked prompt"),
            {
                "injectSteps": [{"errorMessage": {"userMessage": "Blocked prompt"}}],
                "terminationBehavior": "terminate",
            },
        )

    def test_ask_question_translation_and_response_normalization(self):
        bridge = _load_hook_bridge()

        # JSON-encoded questions string + dict answers.
        inner1, _ = bridge.to_loome_input("post_tool_use", {
            "hookEventName": "PostToolUse",
            "conversationId": "conv-ask-1",
            "cwd": str(self.repo),
            "stepIdx": 7,
            "toolCall": {
                "id": "call-ask-1",
                "name": "ask_question",
                "args": {
                    "questions": json.dumps([{"question": "Store locally?", "options": ["Yes", "No"]}]),
                },
            },
            "toolResponse": {"answers": {"Store locally?": "Yes"}},
        })
        self.assertEqual(inner1["tool_name"], "AskUserQuestion")
        self.assertEqual(inner1["turn_id"], "call-ask-1")
        self.assertEqual(inner1["tool_input"]["questions"], [{"question": "Store locally?", "options": ["Yes", "No"]}])
        self.assertEqual(inner1["tool_response"]["answers"], {"Store locally?": "Yes"})

        # List-shaped answers normalized to {question: answer} dict.
        inner2, _ = bridge.to_loome_input("post_tool_use", {
            "cwd": str(self.repo),
            "toolCall": {
                "name": "ask_question",
                "args": {"questions": [{"question": "Mode?"}]},
            },
            "toolResponse": {"answers": [{"question": "Mode?", "answer": "Strict"}]},
        })
        self.assertEqual(inner2["tool_name"], "AskUserQuestion")
        self.assertEqual(inner2["tool_response"]["answers"], {"Mode?": "Strict"})

        # List content-block response is preserved.
        inner3, _ = bridge.to_loome_input("post_tool_use", {
            "cwd": str(self.repo),
            "toolCall": {"name": "ask_question", "args": {"questions": [{"question": "OK?"}]}},
            "toolResponse": [{"type": "text", "text": "Approved"}],
        })
        self.assertEqual(inner3["tool_response"], [{"type": "text", "text": "Approved"}])

    def test_stop_forwards_direct_assistant_message_or_transcript_tail_safely(self):
        bridge = _load_hook_bridge()

        # Direct lastAssistantMessage (camelCase) forwarded and trimmed to 4000-char tail.
        long_msg = ("A" * 5000) + "FINAL_QUESTION?"
        inner_direct, _ = bridge.to_loome_input("stop", {
            "hookEventName": "Stop",
            "conversationId": "conv-stop-1",
            "cwd": str(self.repo),
            "executionNum": 1,
            "continuationActive": False,
            "lastAssistantMessage": long_msg,
        })
        self.assertEqual(inner_direct["turn_id"], "exec-1")
        self.assertIs(inner_direct["stop_hook_active"], False)
        self.assertEqual(len(inner_direct["last_assistant_message"]), 4000)
        self.assertTrue(inner_direct["last_assistant_message"].endswith("FINAL_QUESTION?"))

        # Fallback: reads last PLANNER_RESPONSE content from transcriptPath when no direct field exists.
        tx = self.tmp / "transcript.jsonl"
        tx.write_text(
            "\n".join(json.dumps(step) for step in [
                {"step_index": 0, "type": "PLANNER_RESPONSE", "source": "MODEL", "content": "Earlier draft"},
                {"step_index": 1, "type": "GENERIC", "source": "MODEL", "content": "Tool output"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "source": "MODEL",
                 "content": "Should we enable 90-day retention?"},
            ]) + "\n",
            encoding="utf-8",
        )
        inner_tx, _ = bridge.to_loome_input("stop", {
            "hookEventName": "Stop",
            "conversationId": "conv-stop-2",
            "cwd": str(self.repo),
            "transcriptPath": str(tx),
        })
        self.assertEqual(inner_tx["last_assistant_message"], "Should we enable 90-day retention?")

        # Symlinked transcriptPath is refused (PV-1 / O_NOFOLLOW).
        sym_tx = self.tmp / "sym-transcript.jsonl"
        sym_tx.symlink_to(tx)
        inner_sym, _ = bridge.to_loome_input("stop", {
            "hookEventName": "Stop",
            "cwd": str(self.repo),
            "transcriptPath": str(sym_tx),
        })
        self.assertNotIn("last_assistant_message", inner_sym)


class AntigravityCaptureEndToEndTests(AntigravityTestCase):
    def setUp(self):
        super().setUp()
        self.ok(self.install_user())
        self.state_root = self.root / "local"
        self.loome_script = self.root / "install" / "loome.py"

        self.proj = self.git_init(self.tmp / "demo-proj")
        (self.proj / ".loome" / "config").mkdir(parents=True)
        (self.proj / ".loome" / "config" / "project.json").write_text(
            json.dumps({
                "schema": 1,
                "project": "demo-proj",
                "delivery": {"pipeline": {"preset": "standard@1"}},
            }),
            encoding="utf-8",
        )

    def test_installed_hooks_register_capture_and_signal_hooks_with_correct_shapes(self):
        hooks = json.loads((self.gemini_cfg / "hooks.json").read_text())["loome"]
        self.assertEqual(sorted(hooks), ["PostToolUse", "PreInvocation", "PreToolUse", "SessionStart", "Stop"])

        # PreInvocation is a flat handler list containing capture-prompt and signal-prompt.
        self.assertTrue(all("command" in h and "hooks" not in h for h in hooks["PreInvocation"]))
        pre_inv_cmds = [h["command"] for h in hooks["PreInvocation"]]
        self.assertTrue(any("capture_ledger.py" in c and "prompt" in c for c in pre_inv_cmds))
        self.assertTrue(any("signal_hook.py" in c and "prompt" in c for c in pre_inv_cmds))

        # Stop is a flat handler list containing capture-stop and signal-stop.
        self.assertTrue(all("command" in h and "hooks" not in h for h in hooks["Stop"]))
        stop_cmds = [h["command"] for h in hooks["Stop"]]
        self.assertTrue(any("capture_ledger.py" in c and "stop" in c for c in stop_cmds))
        self.assertTrue(any("signal_hook.py" in c and "stop" in c for c in stop_cmds))

        # PostToolUse is grouped and maps AskUserQuestion -> ask_question while skipping doc-size.
        ask_groups = [g for g in hooks["PostToolUse"] if "capture_ledger.py" in g["hooks"][0]["command"]]
        self.assertEqual(len(ask_groups), 1)
        self.assertEqual(ask_groups[0]["matcher"], "ask_question")
        self.assertFalse(any("doc_size.py" in g["hooks"][0]["command"] for g in hooks["PostToolUse"]))

    def test_end_to_end_capture_ledger_and_signal_prompt_via_antigravity_hooks(self):
        hooks = json.loads((self.gemini_cfg / "hooks.json").read_text())["loome"]
        stop_cmd = next(h["command"] for h in hooks["Stop"] if "capture_ledger.py" in h["command"])
        stop_sig_cmd = next(h["command"] for h in hooks["Stop"] if "signal_hook.py" in h["command"])
        prompt_cap_cmd = next(h["command"] for h in hooks["PreInvocation"] if "capture_ledger.py" in h["command"])
        prompt_sig_cmd = next(h["command"] for h in hooks["PreInvocation"] if "signal_hook.py" in h["command"])
        ask_cmd = next(
            g["hooks"][0]["command"] for g in hooks["PostToolUse"]
            if "capture_ledger.py" in g["hooks"][0]["command"]
        )

        # Enable PV-1 session consent so signal-prompt also logs signals.
        self.write_json(self.root / "user" / "environments" / "local.json", {
            "delivery": {"pipeline": {"sessions": True}},
        })

        now = datetime.now(timezone.utc)
        ts_stop = (now - timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
        ts_prompt = (now - timedelta(minutes=8)).isoformat().replace("+00:00", "Z")
        ts_ask = (now - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")

        # 1. Stop hook captures assistant message from transcriptPath fallback.
        tx = self.tmp / "ag-stop.jsonl"
        tx.write_text(
            json.dumps({
                "step_index": 0, "type": "PLANNER_RESPONSE", "source": "MODEL",
                "content": "Should we keep observations in queue.jsonl?",
            }) + "\n",
            encoding="utf-8",
        )
        r_stop = self.run_hook(stop_cmd, {
            "hookEventName": "Stop",
            "conversationId": "conv-ag-1",
            "workspacePaths": [str(self.proj)],
            "transcriptPath": str(tx),
            "timestamp": ts_stop,
            "executionNum": 1,
        })
        self.assertEqual((r_stop.returncode, json.loads(r_stop.stdout)), (0, {"decision": "stop"}))

        # 2. PreInvocation (invocationNum=1) captures prompt; invocationNum=2 is suppressed (no dup).
        r_p1 = self.run_hook(prompt_cap_cmd, {
            "hookEventName": "PreInvocation",
            "conversationId": "conv-ag-1",
            "workspacePaths": [str(self.proj)],
            "timestamp": ts_prompt,
            "invocationNum": 1,
            "initialNumSteps": 2,
            "lastUserInput": "Yes, keep observations in private queue.jsonl with 90d retention.",
        })
        self.assertEqual((r_p1.returncode, json.loads(r_p1.stdout)), (0, {}))

        r_p2 = self.run_hook(prompt_cap_cmd, {
            "hookEventName": "PreInvocation",
            "conversationId": "conv-ag-1",
            "workspacePaths": [str(self.proj)],
            "timestamp": ts_prompt,
            "invocationNum": 2,
            "initialNumSteps": 2,
            "lastUserInput": "Yes, keep observations in private queue.jsonl with 90d retention.",
        })
        self.assertEqual((r_p2.returncode, json.loads(r_p2.stdout)), (0, {}))

        # 3. PostToolUse (ask_question) captures structured question + answer.
        r_ask = self.run_hook(ask_cmd, {
            "hookEventName": "PostToolUse",
            "conversationId": "conv-ag-1",
            "workspacePaths": [str(self.proj)],
            "timestamp": ts_ask,
            "toolCall": {
                "id": "ask-1",
                "name": "ask_question",
                "args": {"questions": [{"question": "Use 0600 permissions?", "options": ["Yes", "No"]}]},
            },
            "toolResponse": {"answers": {"Use 0600 permissions?": "Yes"}},
        })
        self.assertEqual((r_ask.returncode, json.loads(r_ask.stdout)), (0, {}))

        # Verify ledger contents, permissions, and review pairing.
        ledger_file = self.state_root / "capture" / "ledger.jsonl"
        self.assertTrue(ledger_file.is_file())
        self.assertEqual(stat.S_IMODE(ledger_file.stat().st_mode), 0o600)
        entries = [json.loads(ln) for ln in ledger_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual([e["event"] for e in entries], ["assistant_stop", "user_prompt", "ask_user_question"])
        self.assertTrue(all(e["host"] == "antigravity" for e in entries))
        self.assertTrue(all(e["session_id"] == "conv-ag-1" for e in entries))

        rev_proc = subprocess.run(
            [sys.executable, str(self.loome_script), "decisions", "review"],
            capture_output=True, text=True, env=self.env, cwd=self.proj,
        )
        self.assertEqual(rev_proc.returncode, 0, rev_proc.stderr)
        rev = json.loads(rev_proc.stdout)["data"]
        self.assertEqual(rev["stats"]["pending_turns"], 2)
        pairs = rev["pending_pairs"]
        self.assertEqual(pairs[0]["host"], "antigravity")
        self.assertIn("private queue.jsonl", pairs[0]["user_text"])
        self.assertIn("queue.jsonl?", pairs[0]["prev_assistant"])
        self.assertEqual(pairs[1]["event"], "ask_user_question")
        self.assertEqual(pairs[1]["user_text"], "Use 0600 permissions?: Yes")

        # 4. signal-stop + signal-prompt on PreInvocation records a structural nudge once (ignores invocationNum > 1).
        r_sig_stop = self.run_hook(stop_sig_cmd, {
            "hookEventName": "Stop",
            "conversationId": "conv-ag-2",
            "workspacePaths": [str(self.proj)],
            "executionNum": 1,
        })
        self.assertEqual((r_sig_stop.returncode, json.loads(r_sig_stop.stdout)), (0, {"decision": "stop"}))
        r_sig1 = self.run_hook(prompt_sig_cmd, {
            "hookEventName": "PreInvocation",
            "conversationId": "conv-ag-2",
            "workspacePaths": [str(self.proj)],
            "invocationNum": 1,
            "lastUserInput": "ok",
        })
        self.assertEqual((r_sig1.returncode, json.loads(r_sig1.stdout)), (0, {}))
        r_sig2 = self.run_hook(prompt_sig_cmd, {
            "hookEventName": "PreInvocation",
            "conversationId": "conv-ag-2",
            "workspacePaths": [str(self.proj)],
            "invocationNum": 2,
            "lastUserInput": "ok",
        })
        self.assertEqual((r_sig2.returncode, json.loads(r_sig2.stdout)), (0, {}))

        ev_files = sorted((self.state_root / "feedback" / "events").glob("*.jsonl"))
        self.assertEqual(len(ev_files), 1)
        sig_evs = [json.loads(ln) for ln in ev_files[0].read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(sig_evs), 1)
        self.assertEqual(sig_evs[0]["host"], "antigravity")
        self.assertEqual(sig_evs[0]["kind"], "nudge")
        self.assertEqual(sig_evs[0]["features"]["mech"], "short_reply_after_stop")


if __name__ == "__main__":
    unittest.main()
