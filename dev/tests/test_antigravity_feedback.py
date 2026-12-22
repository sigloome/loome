"""Tests for Step 9: Antigravity transcripts port, signal emission, PostToolUse signal bridge, and bench metrics."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_antigravity import AntigravityTestCase  # noqa: E402
from test_testing import TestsTestCase, write_json  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_ag_transcripts(repo_root: Path):
    mod_path = repo_root / "adapters" / "antigravity" / "transcripts" / "transcripts.py"
    spec = importlib.util.spec_from_file_location("test_ag_transcripts", mod_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_hook_bridge(repo_root: Path):
    mod_path = repo_root / "adapters" / "antigravity" / "hook_bridge.py"
    spec = importlib.util.spec_from_file_location("test_ag_hook_bridge", mod_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_sample_transcript(path: Path, workspace: Path, home_dir: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    steps = [
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "created_at": "2026-11-30T10:00:00Z",
            "content": (
                f"<ADDITIONAL_METADATA>\nActive Workspaces:\n- {workspace}\n"
                f"Command Working Directory: {workspace}\n</ADDITIONAL_METADATA>\n"
                "<USER_REQUEST>\nFix the login bug\n</USER_REQUEST>"
            ),
        },
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "created_at": "2026-11-30T10:00:05Z",
            "content": "Running command now.",
            "tool_calls": [
                {
                    "name": "run_command",
                    "args": {
                        "CommandLine": '"TOKEN=ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 git push origin main"',
                        "BypassSandbox": "true",
                        "toolSummary": '"Push branch"',
                    },
                },
                {
                    "name": "run_command",
                    "args": {
                        "CommandLine": '"curl https://example.com"',
                        "BypassSandbox": "false",
                    },
                },
                {
                    "name": "run_command",
                    "args": {
                        "CommandLine": f'"pytest {workspace}/tests/test_auth.py"',
                        "BypassSandbox": "false",
                    },
                },
                {
                    "name": "ask_question",
                    "args": {
                        "questions": json.dumps([{"question": "Ship now?"}, {"question": "Notify team?"}]),
                    },
                },
            ],
        },
        {
            "step_index": 2,
            "type": "GENERIC",
            "source": "MODEL",
            "created_at": "2026-11-30T10:00:08Z",
            "content": "Command exited with code 0.\nEverything up-to-date.",
        },
        {
            "step_index": 3,
            "type": "GENERIC",
            "source": "MODEL",
            "created_at": "2026-11-30T10:00:10Z",
            "content": "Command exited with code 7.\nThere were sandbox errors that may or may not be related to the failure.",
        },
        {
            "step_index": 4,
            "type": "GENERIC",
            "source": "MODEL",
            "created_at": "2026-11-30T10:00:12Z",
            "content": (
                f"Command exited with code 1.\n"
                f"Failed for alice@example.com phone 13812345678 in {home_dir}/secret and /Users/alice/key "
                f"Authorization: Bearer topsecretvalue99999 with ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
            ),
        },
        {
            "step_index": 5,
            "type": "GENERIC",
            "source": "MODEL",
            "created_at": "2026-11-30T10:00:15Z",
            "content": "Answered: Yes",
        },
        {
            "step_index": 6,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "created_at": "2026-11-30T10:00:20Z",
            "content": "Should I proceed?",
            "tool_calls": [],
        },
        {
            "step_index": 7,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "created_at": "2026-11-30T10:00:25Z",
            "content": "<USER_REQUEST>\n继续\n</USER_REQUEST>",
        },
        {
            "step_index": 8,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "content": "<USER_REQUEST>\nwrong, stop doing that and never touch prod\n</USER_REQUEST>",
        },
    ]
    path.write_text("\n".join(json.dumps(s) for s in steps) + "\n", encoding="utf-8")
    return path


class AntigravityTranscriptPortTests(TestsTestCase):
    def setUp(self):
        super().setUp()
        self.state_root = self.tmp / "state-root"
        self.state_root.mkdir()
        self.env["LOOME_STATE_ROOT"] = str(self.state_root)
        # Ensure host Antigravity env vars cannot leak into tests.
        self.env.pop("ANTIGRAVITY_HOME", None)
        self.env.pop("ANTIGRAVITY_CLI_HOME", None)
        self.mod = _load_ag_transcripts(REPO_ROOT)

    def test_port_discover_locate_detect_describe_count_and_emit(self):
        app_tx = self.home / ".gemini" / "antigravity" / "brain" / "conv-app-1" / ".system_generated" / "logs" / "transcript.jsonl"
        cli_tx = self.home / ".gemini" / "antigravity-cli" / "brain" / "conv-cli-2" / ".system_generated" / "logs" / "transcript.jsonl"
        _write_sample_transcript(app_tx, self.repo, self.home)
        _write_sample_transcript(cli_tx, self.repo, self.home)

        # Old transcript outside since_days, symlinked file, and symlinked intermediate dir must all be skipped.
        old_tx = self.home / ".gemini" / "antigravity-cli" / "brain" / "conv-old" / ".system_generated" / "logs" / "transcript.jsonl"
        _write_sample_transcript(old_tx, self.repo, self.home)
        old_mtime = time.time() - 30 * 86400
        os.utime(old_tx, (old_mtime, old_mtime))

        outside = self.tmp / "outside-tx.jsonl"
        _write_sample_transcript(outside, self.repo, self.home)
        sym_dir = self.home / ".gemini" / "antigravity-cli" / "brain" / "conv-sym" / ".system_generated" / "logs"
        sym_dir.mkdir(parents=True)
        (sym_dir / "transcript.jsonl").symlink_to(outside)

        outside_dir = self.tmp / "outside-conv"
        _write_sample_transcript(outside_dir / ".system_generated" / "logs" / "transcript.jsonl", self.repo, self.home)
        (self.home / ".gemini" / "antigravity-cli" / "brain" / "conv-symdir").symlink_to(outside_dir)

        found = self.mod.discover_transcripts(self.env, since_days=14)
        self.assertEqual(found, sorted([app_tx, cli_tx]))
        self.assertEqual(self.mod.locate("conv-cli-2", self.env), [cli_tx])
        self.assertEqual(self.mod.locate("conv-sym", self.env), [])
        self.assertEqual(self.mod.locate("conv-symdir", self.env), [])
        self.assertTrue(self.mod.detect(cli_tx))
        self.assertEqual(self.mod.companions(cli_tx), [])

        meta = self.mod.describe(cli_tx)
        self.assertEqual(meta["session_id"], "conv-cli-2")
        self.assertEqual(meta["entrypoint"], "cli")
        self.assertEqual(meta["cwd"], str(self.repo))
        self.assertEqual(meta["started_at"], "2026-11-30T10:00:00Z")
        self.assertEqual(meta["ended_at"], "2026-11-30T10:00:25Z")

        counts = self.mod.count(cli_tx)
        self.assertEqual(counts["tool_calls"], 4)
        self.assertEqual(counts["question_rounds"], 1)
        self.assertEqual(counts["questions_total"], 2)
        self.assertEqual(counts["human_messages"], 3)
        self.assertEqual(counts["text_questions"], 1)
        self.assertIsNone(counts["permission_prompts"])
        self.assertEqual(counts["permission_by_tool"], {"run_command": 2})

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            events = self.mod.emit_events(cli_tx)
        kinds = [e["kind"] for e in events]
        self.assertEqual(kinds, ["permission", "permission", "tool_error"])
        self.assertTrue(all(e["host"] == "antigravity" for e in events))
        self.assertTrue(all(e["session"] == "conv-cli-2" for e in events))
        # Tool names are normalized identically to hook_bridge.py so fingerprints match live hooks.
        self.assertEqual(events[0]["features"]["tool"], "Bash")
        self.assertEqual(events[0]["features"]["command_head"], "git push")
        self.assertEqual(events[0]["features"]["mech"], "sandbox_bypass")
        self.assertEqual(events[1]["features"]["tool"], "Bash")
        self.assertEqual(events[1]["features"]["mech"], "sandbox_error")
        self.assertEqual(events[2]["features"]["tool"], "Bash")
        # PV-2/PV-3: secrets, emails, phones, auth headers, home paths, and raw user text never leak.
        serialized = json.dumps(events)
        self.assertNotIn("ghp_ABCDEF", serialized)
        self.assertNotIn("alice@example.com", serialized)
        self.assertNotIn("13812345678", serialized)
        self.assertNotIn("topsecretvalue99999", serialized)
        self.assertNotIn("/Users/alice", serialized)
        self.assertNotIn(str(self.home), serialized)
        self.assertNotIn("never touch prod", serialized)

        # Bench CLI recognizes and collects Antigravity transcripts automatically.
        bench = subprocess.run(
            [sys.executable, "-B", str(REPO_ROOT / "core/bench/loome_bench.py"),
             "collect", "--session", "conv-cli-2", "--arm", "loome", "--task", "t1", "--trial", "1",
             "--fingerprint", "fp1"],
            capture_output=True, text=True, env=self.env, stdin=subprocess.DEVNULL,
        )
        self.assertEqual(bench.returncode, 0, bench.stderr)
        bdata = json.loads(bench.stdout)["data"]
        self.assertEqual(bdata["host"], "antigravity")
        self.assertEqual(bdata["status"], "collected")
        run_doc = json.loads((Path(bdata["path"]) / "run.json").read_text(encoding="utf-8"))
        self.assertEqual(run_doc["metrics"]["question_rounds"], 1)

    def test_orca_roots_discovery_and_human_turns_exclude_cli(self):
        orca_base = self.home / "Library" / "Application Support" / "orca" / "agy-sessions"
        orca_a = orca_base / "prov-a"
        orca_b = orca_base / "prov-b"
        orca_empty = orca_base / "prov-no-brain"
        orca_empty.mkdir(parents=True)
        outside = self.tmp / "outside-orca"
        (outside / "brain").mkdir(parents=True)
        (orca_base / "prov-sym").symlink_to(outside)
        sym_brain = orca_base / "prov-symbrain"
        sym_brain.mkdir(parents=True)
        (sym_brain / "brain").symlink_to(outside / "brain")

        orca_tx = orca_a / "brain" / "conv-orca-1" / ".system_generated" / "logs" / "transcript.jsonl"
        _write_sample_transcript(orca_tx, self.repo, self.home)
        (orca_b / "brain").mkdir(parents=True)

        roots = self.mod.antigravity_roots(self.env)
        self.assertEqual([k for k, _ in roots], ["app", "cli", "orca:prov-a", "orca:prov-b"])
        self.assertEqual(self.mod.locate("conv-orca-1", self.env), [orca_tx])
        self.assertIn(orca_tx, self.mod.discover_transcripts(self.env, since_days=14))
        self.assertEqual(self.mod.describe(orca_tx)["entrypoint"], "orca")

        # human_turns returns interactive Orca/App turns with valid timestamps and skips CLI transcripts.
        cli_tx = self.home / ".gemini" / "antigravity-cli" / "brain" / "conv-cli-only" / ".system_generated/logs" / "transcript.jsonl"
        _write_sample_transcript(cli_tx, self.repo, self.home)
        self.assertEqual(self.mod.human_turns("conv-cli-only", self.env), [])
        turns = self.mod.human_turns("conv-orca-1", self.env)
        self.assertEqual([t["text"] for t in turns], ["Fix the login bug", "继续"])
        self.assertEqual(turns[0]["at"], "2026-11-30T10:00:00Z")
        self.assertEqual(turns[0]["queued"], False)
        self.assertIn("Ship now?", turns[1]["before"])
        self.assertIn("Should I proceed?", turns[1]["before"])

    def test_human_turns_strict_envelope_echoes_options_and_symlinked_orca_ancestor(self):
        # Symlinked `orca` ancestor disables Orca root discovery without touching App/CLI.
        orca_parent = self.home / "Library" / "Application Support"
        orca_parent.mkdir(parents=True)
        real_orca = self.tmp / "real-orca"
        (real_orca / "agy-sessions" / "prov-a" / "brain").mkdir(parents=True)
        (orca_parent / "orca").symlink_to(real_orca)
        self.assertEqual([k for k, _ in self.mod.antigravity_roots(self.env)], ["app", "cli"])

        # App transcript exercises ask_question option labels, _echoes(), and adversarial envelopes.
        app_tx = self.home / ".gemini" / "antigravity" / "brain" / "conv-strict" / ".system_generated" / "logs" / "transcript.jsonl"
        app_tx.parent.mkdir(parents=True)
        steps = [
            {
                "step_index": 0,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "created_at": "2026-11-30T10:00:00Z",
                "content": "Should we remove the legacy check?",
                "tool_calls": [{
                    "name": "ask_question",
                    "args": {"questions": json.dumps([{
                        "question": "Pick a plan?",
                        "options": [{"label": "Auto"}, {"label": "Manual"}],
                    }])},
                }],
            },
            {
                "step_index": 1,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "created_at": "2026-11-30T10:00:05Z",
                "content": "<USER_REQUEST>\nShould we remove the legacy check?\nAuto\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nmeta\n</ADDITIONAL_METADATA>",
            },
            # Adversarial cases that must all be rejected by strict parsing:
            {
                "step_index": 2,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "created_at": "2026-11-30T10:00:10Z",
                "content": "<USER_REQUEST>\nmerge it\n</USER_REQUEST>\n不要合并",
            },
            {
                "step_index": 3,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "created_at": "2026-11-30T10:00:11Z",
                "content": "<USER_REQUEST>\nquote: <USER_REQUEST>merge it</USER_REQUEST> do not merge\n</USER_REQUEST>",
            },
            {
                "step_index": 4,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "created_at": "2026-11-30T10:00:12Z",
                "content": "<SYSTEM_MESSAGE>\n[Message] content=approve\n</SYSTEM_MESSAGE>",
            },
            {
                "step_index": 5,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "created_at": "2026-11-30T10:00:13Z",
                "content": "<ADDITIONAL_METADATA><USER_REQUEST>approve</USER_REQUEST></ADDITIONAL_METADATA>\n<USER_REQUEST>\ndo not approve\n</USER_REQUEST>",
            },
        ]
        app_tx.write_text("\n".join(json.dumps(s) for s in steps) + "\n", encoding="utf-8")
        turns = self.mod.human_turns("conv-strict", self.env)
        self.assertEqual([t["text"] for t in turns], [
            "Should we remove the legacy check?\nAuto",
            "do not approve",
        ])
        self.assertEqual(turns[0]["echoes"], [(0, len("Should we remove the legacy check?"))])
        self.assertIn("Pick a plan? [Auto] [Manual]", turns[0]["before"])

    def test_reconcile_discovers_antigravity_transcripts_with_consent(self):
        cfg_path = self.repo / ".loome" / "config" / "project.json"
        conf = json.loads(cfg_path.read_text(encoding="utf-8"))
        conf["delivery"]["pipeline"] = {"preset": "standard@1"}
        write_json(cfg_path, conf)

        cli_tx = self.home / ".gemini" / "antigravity-cli" / "brain" / "conv-consent-1" / ".system_generated" / "logs" / "transcript.jsonl"
        _write_sample_transcript(cli_tx, self.repo, self.home)

        # PV-1: without sessions: true, nothing is collected from transcripts.
        res_off = self.ok("feedback", "reconcile")
        self.assertEqual(res_off["signals"]["collected"], 0)

        # With sessions: true in local environment, Antigravity transcript events import cleanly
        # and a second reconcile does not duplicate events (deterministic timestamps).
        write_json(self.home / ".loome" / "user" / "environments" / "local.json", {
            "delivery": {"pipeline": {"sessions": True}},
        })
        res_on = self.ok("feedback", "reconcile")
        self.assertEqual(res_on["signals"]["collected"], 3)
        self.assertEqual(res_on["signals"]["appended"], 3)
        res_on2 = self.ok("feedback", "reconcile")
        self.assertEqual(res_on2["signals"]["appended"], 0)

        # PV-6: bot environment suppresses transcript collection even when user file has sessions: true.
        cli_tx2 = self.home / ".gemini" / "antigravity-cli" / "brain" / "conv-consent-2" / ".system_generated" / "logs" / "transcript.jsonl"
        _write_sample_transcript(cli_tx2, self.repo, self.home)
        write_json(self.home / ".loome" / "local" / "environment.json", {"env": "bot"})
        res_bot = self.ok("feedback", "reconcile")
        self.assertEqual(res_bot["signals"]["collected"], 0)


class AntigravityPostToolSignalBridgeTests(AntigravityTestCase):
    def setUp(self):
        super().setUp()
        self.env.pop("ANTIGRAVITY_HOME", None)
        self.env.pop("ANTIGRAVITY_CLI_HOME", None)

    def test_post_tool_use_bridge_records_signal_event_and_matches_transcript_fingerprint(self):
        self.ok(self.install_user())
        self.write_json(self.repo / ".loome/config/project.json", {
            "schema": 1,
            "project": "demo",
            "delivery": {"pipeline": {"preset": "standard@1"}},
        })
        self.write_json(self.root / "user/environments/local.json", {
            "delivery": {"pipeline": {"sessions": True}},
        })
        state_root = self.tmp / "signal-state"
        state_root.mkdir()
        env = dict(self.env, LOOME_STATE_ROOT=str(state_root))

        hooks = json.loads((self.gemini_cfg / "hooks.json").read_text())["loome"]
        post_cmd = next(
            g["hooks"][0]["command"] for g in hooks["PostToolUse"]
            if "signal_hook.py" in g["hooks"][0]["command"]
        )

        # Successful PostToolUse -> returns {} and writes no event.
        r_ok = subprocess.run(
            ["sh", "-c", post_cmd],
            input=json.dumps({
                "hookEventName": "PostToolUse",
                "conversationId": "conv-hook-1",
                "cwd": str(self.repo),
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
                "toolResponse": {"exitCode": 0, "output": "clean"},
            }),
            text=True, capture_output=True, cwd=self.gemini_cfg, env=env, stdin=None,
        )
        self.assertEqual((r_ok.returncode, json.loads(r_ok.stdout)), (0, {}))
        self.assertFalse((state_root / "feedback" / "events").exists())

        # Failed PostToolUse with `error` field -> returns {} and records redacted tool_error event.
        r_err = subprocess.run(
            ["sh", "-c", post_cmd],
            input=json.dumps({
                "hookEventName": "PostToolUse",
                "conversationId": "conv-hook-1",
                "cwd": str(self.repo),
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git push origin main"}},
                "error": f"remote rejected for alice@example.com in {self.home}/secret",
            }),
            text=True, capture_output=True, cwd=self.gemini_cfg, env=env, stdin=None,
        )
        self.assertEqual((r_err.returncode, json.loads(r_err.stdout)), (0, {}))
        ev_files = sorted((state_root / "feedback" / "events").glob("*.jsonl"))
        self.assertEqual(len(ev_files), 1)
        evs = [json.loads(ln) for ln in ev_files[0].read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["host"], "antigravity")
        self.assertEqual(evs[0]["session"], "conv-hook-1")
        self.assertEqual(evs[0]["kind"], "tool_error")
        self.assertEqual(evs[0]["features"]["tool"], "bash")
        self.assertEqual(evs[0]["features"]["command_head"], "git push")
        self.assertNotIn("alice@example.com", evs[0]["detail"])
        self.assertNotIn(str(self.home), evs[0]["detail"])

        # Same failure via transcript emit hashes to the EXACT same fingerprint.
        sys.path.insert(0, str(REPO_ROOT / "core" / "delivery-workflow"))
        try:
            import signals as sig_mod  # noqa: PLC0415
            ag_tx = _load_ag_transcripts(REPO_ROOT)
            tx_path = self.tmp / "same-fail.jsonl"
            tx_path.write_text(
                "\n".join(json.dumps(s) for s in [
                    {"step_index": 0, "type": "PLANNER_RESPONSE", "source": "MODEL",
                     "created_at": "2026-11-30T10:00:00Z",
                     "tool_calls": [{"name": "run_command", "args": {"CommandLine": '"git push origin main"'}}]},
                    {"step_index": 1, "type": "GENERIC", "source": "MODEL",
                     "created_at": "2026-11-30T10:00:01Z",
                     "content": "Command exited with code 1.\nremote rejected"},
                ]) + "\n",
                encoding="utf-8",
            )
            tx_ev = sig_mod.validate_event(ag_tx.emit_events(tx_path)[0])
            self.assertEqual(tx_ev["fingerprint"], evs[0]["fingerprint"])
        finally:
            sys.path.remove(str(REPO_ROOT / "core" / "delivery-workflow"))

        # String toolResponse with a token straddling index 300 is NOT truncated before redaction (PV-2).
        padding = "x" * 290
        str_resp = f"Command exited with code 1.\n{padding} ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
        r_str = subprocess.run(
            ["sh", "-c", post_cmd],
            input=json.dumps({
                "hookEventName": "PostToolUse",
                "conversationId": "conv-hook-2",
                "cwd": str(self.repo),
                "toolCall": {"name": "run_command", "args": {"CommandLine": "make test"}},
                "toolResponse": str_resp,
            }),
            text=True, capture_output=True, cwd=self.gemini_cfg, env=env, stdin=None,
        )
        self.assertEqual((r_str.returncode, json.loads(r_str.stdout)), (0, {}))
        all_evs = [json.loads(ln) for ln in ev_files[0].read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(all_evs), 2)
        self.assertNotIn("ghp_ABC", all_evs[1]["detail"])

    def test_translate_post_tool_response_variants(self):
        bridge = _load_hook_bridge(REPO_ROOT)

        # 1. Null exitCode falls back cleanly to exit_code without raw dict repr in error.
        inner1, _ = bridge.to_loome_input("post_tool_use", {
            "cwd": str(self.repo),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest"}},
            "exitCode": None,
            "exit_code": 2,
            "toolResponse": {"output": "failed"},
        })
        self.assertEqual(inner1["error"], "exit 2: failed")
        self.assertEqual(inner1["tool_response"]["exit_code"], 2)

        # 2. Dict error extracts message cleanly.
        inner2, _ = bridge.to_loome_input("post_tool_use", {
            "cwd": str(self.repo),
            "toolCall": {"name": "write_file", "args": {"Path": "a.py"}},
            "error": {"message": "permission denied"},
        })
        self.assertEqual(inner2["tool_name"], "Write")
        self.assertEqual(inner2["error"], "permission denied")
        self.assertTrue(inner2["is_error"])


if __name__ == "__main__":
    unittest.main()
