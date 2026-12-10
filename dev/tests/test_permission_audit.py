"""Tests for the host-neutral auditing-permission-prompts skill and host collectors.

Uses fake HOME / CLAUDE_CONFIG_DIR / CODEX_HOME under a temporary directory;
never touches the real home directory.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_install import LoomeTestCase  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
SKILL_DIR = REPO / "core/skills/auditing-permission-prompts"
AUDIT_SCRIPT = SKILL_DIR / "scripts/audit.py"
TOOL_NAMES_RE = re.compile(r"\b(claude|codex|antigravity|agy|dws)\b", re.I)


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


def load_audit_module():
    spec = importlib.util.spec_from_file_location("loome_audit_under_test", AUDIT_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class PermissionAuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-pa-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.out = self.tmp / "out"
        self.project = self.tmp / "proj"
        self.project.mkdir()
        self.env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "ANTIGRAVITY_HOME", "ANTIGRAVITY_CLI_HOME")
            and not k.startswith("LOOME_")
        }
        self.env["HOME"] = str(self.home)
        self.now = datetime.now(timezone.utc)

    def run_audit(self, *extra: str, script: Path = AUDIT_SCRIPT, env: dict | None = None, check: bool = True):
        proc = subprocess.run(
            [sys.executable, str(script), *extra],
            capture_output=True,
            text=True,
            env=env or self.env,
            cwd=self.project,
            stdin=subprocess.DEVNULL,
        )
        if check and proc.returncode != 0:
            raise AssertionError(f"audit failed:\n{proc.stdout}\n{proc.stderr}")
        return proc

    def test_core_skill_is_host_neutral_and_rubric(self):
        self.assertTrue((SKILL_DIR / "SKILL.md").is_file())
        self.assertFalse((REPO / "adapters/claude-code/skills/auditing-permission-prompts").exists())
        skill_text = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        for token in ("PP-1", "PP-5", "PP-8", "Single-prompt", "Batch audit"):
            self.assertIn(token, skill_text)
        # Core skill files must name no specific host or third-party CLI tool.
        for path in sorted(SKILL_DIR.rglob("*")):
            if not path.is_file() or path.suffix not in (".md", ".py"):
                continue
            text = path.read_text(encoding="utf-8")
            if path.name == "SKILL.md":
                text = re.sub(r"^---\n.*?\n---\n", "", text, count=1, flags=re.S)
            m = TOOL_NAMES_RE.search(text)
            self.assertIsNone(m, f"{path.relative_to(REPO)} names tool {m.group(0)!r}" if m else "")
        res = self.run_audit("--list-hosts")
        hosts = res.stdout.strip().splitlines()
        self.assertEqual(hosts, ["antigravity", "claude-code", "codex"])
        for h in hosts:
            self.assertTrue((REPO / "adapters" / h / "permission_audit" / "guide.md").is_file())

    def test_redaction_headers_cookies_and_long_home(self):
        mod = load_audit_module()
        long_home = "/tmp/very_long_home_directory_name_exceeding_32_characters_12345"
        redact = mod.make_redactor(long_home)
        sample = (
            f"curl -H 'Authorization: Bearer shorttok123' "
            f"-H 'Authorization: Basic dXNlcjpwYXNz' "
            f"-H 'Cookie: sid=abc; extra=secretval' {long_home}/proj/file.txt"
        )
        out = redact(sample, 400)
        for leak in ("shorttok123", "dXNlcjpwYXNz", "secretval", "sid=abc", long_home):
            self.assertNotIn(leak, out)
        self.assertIn("~/proj/file.txt", out)

    def test_classification_safety_git_global_flags_rm_multiarg_mv_and_quotes(self):
        mod = load_audit_module()
        pats = mod.build_syntax_patterns(str(self.project), str(self.home))

        def cl(cmd: str, mech_hint: str | None = None):
            return mod.classify({"tool": "Bash", "tool_kind": "shell", "cmd": cmd, "mech_hint": mech_hint}, pats)

        self.assertEqual(cl("git -C /other/repo push origin main")[:2], ("git push", "C"))
        self.assertEqual(cl("git -C /other/repo reset --hard HEAD")[:2], ("git reset --hard", "C"))
        self.assertEqual(cl("git -C /other/repo branch -D old")[:2], ("git destructive", "C"))
        self.assertEqual(cl("rm -rf /tmp/foo /persistent/important")[:2], ("rm -rf", "C"))
        self.assertEqual(cl("rm -rf /tmp/foo/../../important")[:2], ("rm -rf", "C"))
        self.assertEqual(cl("rm -rf /tmp/foo /tmp/bar")[:2], ("rm -rf (temp/rebuildable)", "B"))
        self.assertEqual(cl("mv a.txt b.txt")[:2], ("trash/mv", "B"))
        # Pipe inside quotes must not trigger compound-chain split.
        self.assertNotEqual(cl('grep -E "a|b" file.txt', mech_hint="sandbox-bypass")[0], "compound chain outside sandbox")
        # cd && git takes precedence over path-outside-project.
        self.assertEqual(cl(f"cd {self.home}/other && git status")[:2], ("cd && git", "B"))

    def test_claude_code_desktop_cli_subagent_and_redaction(self):
        t_emit = datetime.now().astimezone() - timedelta(minutes=5)
        t_resp = t_emit + timedelta(seconds=12)
        t_tu = t_emit - timedelta(seconds=1)
        t_cli = t_emit + timedelta(minutes=1)

        log_file = self.home / "Library/Logs/Claude/main.log"
        log_file.parent.mkdir(parents=True)
        log_file.write_text(
            f"{t_emit:%Y-%m-%d %H:%M:%S} [permissionMode] spawn local_sess1 mode=bypassPermissions\n"
            f"{t_emit:%Y-%m-%d %H:%M:%S} Emitted tool permission request req-1 for Bash in session local_sess1\n"
            f"{t_resp:%Y-%m-%d %H:%M:%S} respondToToolPermission: requestId=req-1, decision=once\n",
            encoding="utf-8",
        )
        meta_file = self.home / "Library/Application Support/Claude/claude-code-sessions/org/local_sess1.json"
        meta_file.parent.mkdir(parents=True)
        meta_file.write_text(
            json.dumps(
                {
                    "sessionId": "local_sess1",
                    "cliSessionId": "cli-sess-1",
                    "isArchived": True,
                    "permissionMode": "bypassPermissions",
                }
            ),
            encoding="utf-8",
        )
        proj_dir = self.home / ".claude/projects/demo"
        write_jsonl(
            proj_dir / "cli-sess-1.jsonl",
            [
                {
                    "type": "assistant",
                    "timestamp": t_cli.isoformat(),
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "tu-cli-1",
                                "name": "Bash",
                                "input": {"command": "git -C /other push origin main", "description": "push branch"},
                            }
                        ]
                    },
                },
                {
                    "type": "user",
                    "timestamp": (t_cli + timedelta(seconds=2)).isoformat(),
                    "permissionDecision": {"source": "user_temporary", "decision": "accept"},
                    "message": {"content": [{"type": "tool_result", "tool_use_id": "tu-cli-1", "content": "ok"}]},
                },
                {
                    "type": "assistant",
                    "timestamp": (t_cli + timedelta(seconds=5)).isoformat(),
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "tu-unatt-1",
                                "name": "Bash",
                                "input": {"command": "curl https://example.invalid", "description": "fetch"},
                            }
                        ]
                    },
                },
                {
                    "type": "user",
                    "timestamp": (t_cli + timedelta(seconds=6)).isoformat(),
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "tu-unatt-1",
                                "is_error": True,
                                "content": "Claude requested permissions to run Bash, but you haven't granted it yet.",
                            }
                        ]
                    },
                },
                {
                    "type": "assistant",
                    "timestamp": (t_cli + timedelta(seconds=10)).isoformat(),
                    "message": {"content": [{"type": "text", "text": "Finished step 1. Shall I continue?"}]},
                },
                {
                    "type": "user",
                    "uuid": "nudge-uuid-1",
                    "timestamp": (t_cli + timedelta(seconds=15)).isoformat(),
                    "message": {"content": "继续"},
                },
            ],
        )
        write_jsonl(
            proj_dir / "cli-sess-1-fork.jsonl",
            [
                {
                    "type": "assistant",
                    "timestamp": (t_cli + timedelta(seconds=10)).isoformat(),
                    "message": {"content": [{"type": "text", "text": "Finished step 1. Shall I continue?"}]},
                },
                {
                    "type": "user",
                    "uuid": "nudge-uuid-1",
                    "timestamp": (t_cli + timedelta(seconds=15)).isoformat(),
                    "message": {"content": "继续"},
                },
            ],
        )
        write_jsonl(
            proj_dir / "cli-sess-1/subagents/agent-1.jsonl",
            [
                {
                    "type": "assistant",
                    "timestamp": t_tu.isoformat(),
                    "message": {
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "tu-sub-1",
                                "name": "Bash",
                                "input": {
                                    "command": (
                                        f"cd {self.home}/repo && git status "
                                        "# token=supersecret123 glpat-AbCdEf123456 user@example.com"
                                    ),
                                    "description": "check status",
                                },
                            }
                        ]
                    },
                },
                {
                    "type": "user",
                    "timestamp": t_resp.isoformat(),
                    "permissionDecision": {"source": "user_temporary", "decision": "accept"},
                    "message": {"content": [{"type": "tool_result", "tool_use_id": "tu-sub-1", "content": "clean"}]},
                },
            ],
        )

        res = self.run_audit(str(self.out), "--host", "claude-code", "--project-root", str(self.project))
        perms = json.loads((self.out / "permissions.json").read_text(encoding="utf-8"))
        nudges = json.loads((self.out / "nudges.json").read_text(encoding="utf-8"))

        # Desktop req-1 matched subagent (not double-counted) + CLI git push + unattended denial = 3 records
        self.assertEqual(len(perms["records"]), 3)
        by_rid = {r["rid"]: r for r in perms["records"]}
        self.assertEqual(by_rid["req-1"]["wait"], 12.0)
        self.assertEqual(by_rid["req-1"]["kind"], "cd && git")
        self.assertEqual(by_rid["req-1"]["archived"], True)
        self.assertEqual(by_rid["cli:tu-cli-1"]["kind"], "git push")
        self.assertEqual(by_rid["cli:tu-cli-1"]["risk"], "C")
        self.assertEqual(by_rid["cli:tu-unatt-1"]["decision"], "unattended-deny")

        raw_out = (self.out / "permissions.json").read_text(encoding="utf-8") + res.stdout
        for leak in ("supersecret123", "glpat-AbCdEf123456", "user@example.com", str(self.home)):
            self.assertNotIn(leak, raw_out)

        self.assertEqual(len(nudges), 1)
        self.assertEqual(nudges[0]["host"], "claude-code")
        self.assertEqual(nudges[0]["why"], "tool error")

    def test_codex_rollout_approvals_escalations_dedup_and_nudges(self):
        codex_home = self.tmp / "codex_home"
        t0 = self.now - timedelta(minutes=10)
        write_jsonl(
            codex_home / "sessions/2026/11/30/rollout-20261130-sessA.jsonl",
            [
                {"timestamp": t0.isoformat(), "type": "session_meta", "payload": {"id": "sessA"}},
                {"timestamp": t0.isoformat(), "type": "turn_context", "payload": {"approval_policy": "on-request"}},
                # event_msg preceding response_item with same call_id must deduplicate to 1 record
                {
                    "timestamp": (t0 + timedelta(seconds=5)).isoformat(),
                    "type": "event_msg",
                    "payload": {
                        "type": "exec_approval_request",
                        "call_id": "call-exec-1",
                        "command": ["git", "push", "origin", "main"],
                        "reason": "push branch",
                    },
                },
                {
                    "timestamp": (t0 + timedelta(seconds=6)).isoformat(),
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "call_id": "call-exec-1",
                        "name": "exec_command",
                        "arguments": json.dumps(
                            {
                                "cmd": "git push origin main",
                                "sandbox_permissions": "require_escalated",
                            }
                        ),
                    },
                },
                {
                    "timestamp": (t0 + timedelta(seconds=10)).isoformat(),
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "call_id": "call-esc-1",
                        "name": "exec_command",
                        "arguments": json.dumps(
                            {
                                "cmd": "ls /tmp && git status",
                                "sandbox_permissions": "require_escalated",
                                "justification": "need outside workspace",
                            }
                        ),
                    },
                },
                # Exit-0 output mentioning "permission denied" must NOT be flagged as sandbox-error
                {
                    "timestamp": (t0 + timedelta(seconds=12)).isoformat(),
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "call_id": "call-ok-1",
                        "name": "exec_command",
                        "arguments": json.dumps({"cmd": "grep 'permission denied' notes.txt"}),
                    },
                },
                {
                    "timestamp": (t0 + timedelta(seconds=13)).isoformat(),
                    "type": "response_item",
                    "payload": {
                        "type": "function_call_output",
                        "call_id": "call-ok-1",
                        "output": "Process exited with code 0\npermission denied",
                    },
                },
                {
                    "timestamp": (t0 + timedelta(seconds=15)).isoformat(),
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "call_id": "call-sbx-1",
                        "name": "exec_command",
                        "arguments": json.dumps({"cmd": "python3 delivery.py data add"}),
                    },
                },
                {
                    "timestamp": (t0 + timedelta(seconds=16)).isoformat(),
                    "type": "response_item",
                    "payload": {
                        "type": "function_call_output",
                        "call_id": "call-sbx-1",
                        "output": "sqlite3.OperationalError: attempt to write a readonly database",
                    },
                },
                {
                    "timestamp": (t0 + timedelta(seconds=20)).isoformat(),
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "call_id": "call-q-1",
                        "name": "request_user_input",
                        "arguments": json.dumps({"questions": [{"question": "Pick option A or B?"}]}),
                    },
                },
                {
                    "timestamp": (t0 + timedelta(seconds=25)).isoformat(),
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "# AGENTS.md instructions\ncontinue"}],
                    },
                },
                {
                    "timestamp": (t0 + timedelta(seconds=30)).isoformat(),
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "Step 1 done."}],
                    },
                },
                {
                    "timestamp": (t0 + timedelta(seconds=35)).isoformat(),
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "continue"}],
                    },
                },
            ],
        )

        env = dict(self.env, CODEX_HOME=str(codex_home))
        self.run_audit(str(self.out), "--host", "codex", "--project-root", str(self.project), env=env)
        perms = json.loads((self.out / "permissions.json").read_text(encoding="utf-8"))
        nudges = json.loads((self.out / "nudges.json").read_text(encoding="utf-8"))

        self.assertEqual(perms["hosts"]["codex"]["coverage"], "transcripts-only")
        self.assertEqual(len(perms["records"]), 4)
        by_rid = {r["rid"]: r for r in perms["records"]}
        self.assertEqual(by_rid["codex:call-exec-1"]["kind"], "git push")
        self.assertEqual(by_rid["codex:call-exec-1"]["risk"], "C")
        self.assertEqual(by_rid["codex:call-esc-1"]["kind"], "compound chain outside sandbox")
        self.assertEqual(by_rid["codex:call-esc-1"]["risk"], "B")
        self.assertEqual(by_rid["codex:err:call-sbx-1"]["decision"], "blocked")
        self.assertEqual(by_rid["codex:err:call-sbx-1"]["mech"], "sandbox-error")
        self.assertEqual(by_rid["codex:call-q-1"]["kind"], "question tool")
        self.assertEqual(by_rid["codex:call-q-1"]["risk"], "C")

        self.assertEqual(len(nudges), 1)
        self.assertEqual(nudges[0]["host"], "codex")
        self.assertEqual(nudges[0]["why"], "unclassified")

    def test_antigravity_app_and_cli_transcripts(self):
        t0 = self.now - timedelta(minutes=8)
        app_tr = self.home / ".gemini/antigravity/brain/conv-app-1/.system_generated/logs/transcript.jsonl"
        write_jsonl(
            app_tr,
            [
                {
                    "step_index": 0,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": t0.isoformat(),
                    "tool_calls": [
                        {
                            "name": "run_command",
                            "args": {
                                "CommandLine": json.dumps("ls /other"),
                                "toolSummary": json.dumps("List other dir"),
                            },
                        },
                        {
                            "name": "run_command",
                            "args": {
                                "BypassSandbox": "true",
                                "CommandLine": json.dumps("ls /other && git status # api_key=secret999"),
                                "toolSummary": json.dumps("Inspect outside repo"),
                            },
                        },
                    ],
                },
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "created_at": (t0 + timedelta(seconds=1)).isoformat(),
                    "content": "Command exited with code 1.\nThere were sandbox errors that may or may not be related to the failure.\nOperation not permitted",
                },
                {
                    "step_index": 2,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "created_at": (t0 + timedelta(seconds=2)).isoformat(),
                    "content": "Command exited with code 0.",
                },
                {
                    "step_index": 3,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": (t0 + timedelta(seconds=5)).isoformat(),
                    "content": "Want me to proceed?",
                },
                {
                    "step_index": 4,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": (t0 + timedelta(seconds=10)).isoformat(),
                    "content": "<USER_REQUEST>\n继续\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nnow\n</ADDITIONAL_METADATA>",
                },
            ],
        )
        cli_tr = self.home / ".gemini/antigravity-cli/brain/conv-cli-1/.system_generated/logs/transcript.jsonl"
        write_jsonl(
            cli_tr,
            [
                {
                    "step_index": 0,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": (t0 + timedelta(seconds=20)).isoformat(),
                    "tool_calls": [
                        {
                            "name": "run_command",
                            "args": {
                                "BypassSandbox": True,
                                "CommandLine": "env FOO=1 git status",
                                "toolSummary": "Check git with wrapper",
                            },
                        },
                        {
                            "name": "ask_question",
                            "args": {"questions": json.dumps([{"question": "Choose A or B?"}])},
                        },
                    ],
                }
            ],
        )

        self.run_audit(str(self.out), "--host", "antigravity", "--project-root", str(self.project))
        perms = json.loads((self.out / "permissions.json").read_text(encoding="utf-8"))
        nudges = json.loads((self.out / "nudges.json").read_text(encoding="utf-8"))

        self.assertEqual(perms["hosts"]["antigravity"]["n_sessions"], 2)
        kinds = {r["rid"]: (r["kind"], r["risk"], r["decision"], r["mech"]) for r in perms["records"]}
        self.assertEqual(
            kinds["agy:app:conv-app-1:0:0:sbx"],
            ("shell other", "B", "blocked", "sandbox-error"),
        )
        self.assertEqual(
            kinds["agy:app:conv-app-1:0:1"],
            ("compound chain outside sandbox", "B", "escalated", "sandbox-bypass:compound"),
        )
        self.assertEqual(
            kinds["agy:cli:conv-cli-1:0:0"],
            ("wrapper binary (blocks prefix match)", "B", "escalated", "sandbox-bypass:prefix-shape"),
        )
        self.assertEqual(
            kinds["agy:cli:conv-cli-1:0:1"],
            ("question tool", "C", "asked", "decision"),
        )
        self.assertNotIn("secret999", (self.out / "permissions.json").read_text(encoding="utf-8"))

        self.assertEqual(len(nudges), 1)
        self.assertEqual(nudges[0]["host"], "antigravity")
        self.assertEqual(nudges[0]["text"], "继续")
        self.assertEqual(nudges[0]["why"], "unclassified")

    def test_symlink_traversal_skipped_across_all_hosts(self):
        outside = self.tmp / "outside_secret"
        outside.mkdir()
        # External transcript files that must never be followed via symlinks.
        # Each fixture has an assistant turn before the short user reply so it WOULD emit a nudge if traversed.
        t_asst = (self.now - timedelta(seconds=5)).isoformat()
        ext_claude = outside / "evil-claude.jsonl"
        write_jsonl(
            ext_claude,
            [
                {
                    "type": "assistant",
                    "timestamp": t_asst,
                    "message": {"content": [{"type": "text", "text": "Step done."}]},
                },
                {
                    "type": "user",
                    "uuid": "u-evil",
                    "timestamp": self.now.isoformat(),
                    "message": {"content": "继续"},
                },
            ],
        )
        c_dir = self.home / ".claude/projects/p1"
        c_dir.mkdir(parents=True)
        os.symlink(ext_claude, c_dir / "evil-claude.jsonl")

        ext_codex_dir = outside / "codex-dir"
        write_jsonl(
            ext_codex_dir / "rollout-evil.jsonl",
            [
                {
                    "timestamp": t_asst,
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "Step done."}],
                    },
                },
                {
                    "timestamp": self.now.isoformat(),
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "continue"}],
                    },
                },
            ],
        )
        codex_sess = self.home / ".codex/sessions/2026"
        codex_sess.mkdir(parents=True)
        os.symlink(ext_codex_dir, codex_sess / "linked")

        ext_agy = outside / "agy-conv"
        write_jsonl(
            ext_agy / ".system_generated/logs/transcript.jsonl",
            [
                {
                    "step_index": 0,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": t_asst,
                    "content": "Step done.",
                },
                {
                    "step_index": 1,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": self.now.isoformat(),
                    "content": "<USER_REQUEST>继续</USER_REQUEST>",
                },
            ],
        )
        agy_brain = self.home / ".gemini/antigravity/brain"
        agy_brain.mkdir(parents=True)
        os.symlink(ext_agy, agy_brain / "linked-conv")

        self.run_audit(str(self.out), "--host", "all")
        perms = json.loads((self.out / "permissions.json").read_text(encoding="utf-8"))
        nudges = json.loads((self.out / "nudges.json").read_text(encoding="utf-8"))
        self.assertEqual(perms["records"], [])
        self.assertEqual(nudges, [])

    def test_mixed_timezone_chronological_nudge_ordering(self):
        tz_plus8 = timezone(timedelta(hours=8))
        # Event A: earlier instant (now - 10m), written in +08:00
        t_earlier = (self.now - timedelta(minutes=10)).astimezone(tz_plus8)
        # Event B: later instant (now - 5m), written in UTC (+00:00)
        t_later = (self.now - timedelta(minutes=5)).astimezone(timezone.utc)

        write_jsonl(
            self.home / ".claude/projects/p/s1.jsonl",
            [
                {
                    "type": "assistant",
                    "timestamp": (t_earlier - timedelta(seconds=5)).isoformat(),
                    "message": {"content": [{"type": "text", "text": "Step 1 done."}]},
                },
                {"type": "user", "uuid": "u1", "timestamp": t_earlier.isoformat(), "message": {"content": "继续"}},
            ],
        )
        write_jsonl(
            self.home / ".gemini/antigravity/brain/c1/.system_generated/logs/transcript.jsonl",
            [
                {
                    "step_index": 0,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": (t_later - timedelta(seconds=5)).isoformat(),
                    "content": "Step 1 done.",
                },
                {
                    "step_index": 1,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": t_later.isoformat(),
                    "content": "<USER_REQUEST>continue</USER_REQUEST>",
                },
            ],
        )

        self.run_audit(str(self.out), "--host", "all")
        nudges = json.loads((self.out / "nudges.json").read_text(encoding="utf-8"))
        self.assertEqual([n["host"] for n in nudges], ["claude-code", "antigravity"])

    def test_structural_nudge_candidate_and_classification(self):
        mod = load_audit_module()
        # No phrase-enumerating regexes remain in audit.py.
        for removed in ("NUDGE", "ASKS", "USER_ACT"):
            self.assertFalse(hasattr(mod, removed), f"unexpected phrase regex {removed} in audit.py")
        self.assertTrue(mod.is_nudge_candidate("ok", after_agent_turn=True))
        self.assertTrue(mod.is_nudge_candidate("x" * mod.SHORT_REPLY_MAX_LEN, after_agent_turn=True))
        self.assertFalse(mod.is_nudge_candidate("x" * (mod.SHORT_REPLY_MAX_LEN + 1), after_agent_turn=True))
        self.assertFalse(mod.is_nudge_candidate("ok", after_agent_turn=False))
        self.assertFalse(mod.is_nudge_candidate("/compact", after_agent_turn=True))
        self.assertFalse(mod.is_nudge_candidate("<task-notification>", after_agent_turn=True))
        self.assertEqual(mod.classify_nudge(last_tool_error=True), "tool error")
        self.assertEqual(mod.classify_nudge(pending_background=True), "background task")
        self.assertEqual(mod.classify_nudge(last_wrap={"ask": "Proceed?"}, pending_background=True), "wrap_up ask (go-ahead)")
        self.assertEqual(mod.classify_nudge(last_tool_kind="question", pending_background=True), "decision tool")
        self.assertEqual(mod.classify_nudge(last_tool_kind="plan"), "decision tool")
        self.assertEqual(mod.classify_nudge(last_tool_kind="shell"), "unclassified")

    def test_collectors_reset_on_interrupts_unquote_wrap_and_track_background(self):
        t0 = self.now - timedelta(minutes=5)
        # Claude Code: interrupt resets turn state so post-interrupt short reply is NOT a nudge;
        # background Bash without notification classifies next short reply as "background task".
        write_jsonl(
            self.home / ".claude/projects/p/s-int.jsonl",
            [
                {
                    "type": "assistant",
                    "timestamp": t0.isoformat(),
                    "message": {"content": [{"type": "tool_use", "id": "b1", "name": "Bash",
                                             "input": {"command": "sleep 10"}}]},
                },
                {
                    "type": "user",
                    "timestamp": (t0 + timedelta(seconds=1)).isoformat(),
                    "message": {"content": [{"type": "tool_result", "tool_use_id": "b1", "is_error": True,
                                             "content": "interrupted"}]},
                },
                {
                    "type": "user",
                    "uuid": "u-int",
                    "timestamp": (t0 + timedelta(seconds=2)).isoformat(),
                    "message": {"content": "[Request interrupted by user for tool use]"},
                },
                {
                    "type": "user",
                    "uuid": "u-after-int",
                    "timestamp": (t0 + timedelta(seconds=3)).isoformat(),
                    "message": {"content": "stop"},
                },
                {
                    "type": "assistant",
                    "timestamp": (t0 + timedelta(seconds=10)).isoformat(),
                    "message": {"content": [{"type": "tool_use", "id": "bg1", "name": "Bash",
                                             "input": {"command": "pytest", "run_in_background": True}}]},
                },
                {
                    "type": "user",
                    "uuid": "u-bg",
                    "timestamp": (t0 + timedelta(seconds=15)).isoformat(),
                    "message": {"content": "status?"},
                },
            ],
        )
        # Codex: turn_aborted(interrupted) resets turn state so post-interrupt short reply is NOT a nudge.
        codex_home = self.tmp / "codex_int"
        write_jsonl(
            codex_home / "sessions/2026/11/30/rollout-20261130-int.jsonl",
            [
                {"timestamp": t0.isoformat(), "type": "session_meta", "payload": {"id": "sess-int"}},
                {
                    "timestamp": (t0 + timedelta(seconds=1)).isoformat(),
                    "type": "response_item",
                    "payload": {"type": "message", "role": "assistant",
                                "content": [{"type": "output_text", "text": "Working..."}]},
                },
                {
                    "timestamp": (t0 + timedelta(seconds=2)).isoformat(),
                    "type": "event_msg",
                    "payload": {"type": "turn_aborted", "reason": "interrupted"},
                },
                {
                    "timestamp": (t0 + timedelta(seconds=3)).isoformat(),
                    "type": "response_item",
                    "payload": {"type": "message", "role": "user",
                                "content": [{"type": "input_text", "text": "stop"}]},
                },
            ],
        )
        # Antigravity: JSON-encoded empty ask ('""') is unquoted (not wrap_up ask), and
        # non-USER_EXPLICIT wakeup clears pending_background from invoke_subagent.
        write_jsonl(
            self.home / ".gemini/antigravity/brain/conv-bg/.system_generated/logs/transcript.jsonl",
            [
                {
                    "step_index": 0,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": t0.isoformat(),
                    "tool_calls": [{"name": "invoke_subagent", "args": {"Role": '"R"'}}],
                },
                {
                    "step_index": 1,
                    "source": "SYSTEM",
                    "type": "USER_INPUT",
                    "created_at": (t0 + timedelta(seconds=2)).isoformat(),
                    "content": "<SYSTEM_MESSAGE>subagent done</SYSTEM_MESSAGE>",
                },
                {
                    "step_index": 2,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": (t0 + timedelta(seconds=4)).isoformat(),
                    "content": "All set.",
                    "tool_calls": [{"name": "mcp__loome__wrap_up", "args": {"ask": '""'}}],
                },
                {
                    "step_index": 3,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": (t0 + timedelta(seconds=6)).isoformat(),
                    "content": "<USER_REQUEST>ok</USER_REQUEST>",
                },
            ],
        )

        env = dict(self.env, CODEX_HOME=str(codex_home))
        self.run_audit(str(self.out), "--host", "all", "--project-root", str(self.project), env=env)
        nudges = json.loads((self.out / "nudges.json").read_text(encoding="utf-8"))
        by_host = {n["host"]: n for n in nudges}
        self.assertEqual(sorted(by_host), ["antigravity", "claude-code"])
        self.assertEqual(by_host["claude-code"]["text"], "status?")
        self.assertEqual(by_host["claude-code"]["why"], "background task")
        self.assertEqual(by_host["antigravity"]["text"], "ok")
        self.assertEqual(by_host["antigravity"]["why"], "unclassified")
        self.assertEqual(by_host["antigravity"]["ask"], "")

    def test_collectors_tool_error_wrap_ask_and_stale_ask_flags(self):
        t0 = self.now - timedelta(minutes=30)

        def at(sec):
            return (t0 + timedelta(seconds=sec)).isoformat()

        # Codex: a shell output with a non-zero exit, an is_error output, a zero exit, a wrap_up ask,
        # and a wrap_up ask that a later tool call or a later text-only stop clears.
        def call(sec, name, args, cid):
            return {"timestamp": at(sec), "type": "response_item",
                    "payload": {"type": "function_call", "name": name, "call_id": cid,
                                "arguments": json.dumps(args)}}

        def out(sec, cid, text, **extra):
            return {"timestamp": at(sec), "type": "response_item",
                    "payload": {"type": "function_call_output", "call_id": cid, "output": text, **extra}}

        def user(sec, text):
            return {"timestamp": at(sec), "type": "response_item",
                    "payload": {"type": "message", "role": "user",
                                "content": [{"type": "input_text", "text": text}]}}

        def asst(sec, text):
            return {"timestamp": at(sec), "type": "response_item",
                    "payload": {"type": "message", "role": "assistant",
                                "content": [{"type": "output_text", "text": text}]}}

        codex_home = self.tmp / "codex_err"
        cases = {
            "c1": [call(1, "exec_command", {"cmd": "ls"}, "k"), out(2, "k", "Process exited with code 2\nboom")],
            "c2": [call(1, "read_file", {"path": "a"}, "k"), out(2, "k", "denied", is_error=True)],
            "c3": [call(1, "exec_command", {"cmd": "ls"}, "k"), out(2, "k", "Process exited with code 0\nfine")],
            "c4": [call(1, "mcp__loome__wrap_up", {"ask": "Proceed?"}, "k")],
            "c5": [call(1, "mcp__loome__wrap_up", {"ask": "Proceed?"}, "k"),
                   call(2, "read_file", {"path": "a"}, "k2")],
            "c6": [call(1, "mcp__loome__wrap_up", {"ask": "Proceed?"}, "k"), asst(2, "Finished.")],
            "c7": [call(1, "mcp__loome__wrap_up", {"ask": "Proceed?"}, "k"),
                   call(2, "read_file", {"path": "a"}, "k2"), asst(3, "Finished.")],
            "c8": [call(1, "request_user_input", {}, "k"), asst(2, "Finished.")],
        }
        for name, rows in cases.items():
            write_jsonl(codex_home / f"sessions/2026/11/30/rollout-{name}.jsonl",
                        [{"timestamp": at(0), "type": "session_meta", "payload": {"id": name}},
                         *rows, user(10, name)])

        # Antigravity: tool errors from a failing command and from a tool-execution error, a clean
        # exit, a wrap_up ask, and a wrap_up ask that a later tool call clears.
        def planner(step, sec, calls, content=""):
            row = {"step_index": step, "source": "MODEL", "type": "PLANNER_RESPONSE",
                   "created_at": at(sec), "tool_calls": calls}
            if content:
                row["content"] = content
            return row

        def generic(step, sec, content):
            return {"step_index": step, "source": "MODEL", "type": "GENERIC", "created_at": at(sec),
                    "content": content}

        def agy_user(step, sec, text):
            return {"step_index": step, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                    "created_at": at(sec), "content": f"<USER_REQUEST>{text}</USER_REQUEST>"}

        run = {"name": "run_command", "args": {"CommandLine": "ls"}}
        agy = {
            "a1": [planner(0, 1, [run]), generic(1, 2, "Command exited with code 1\nboom")],
            "a2": [planner(0, 1, [{"name": "view_file", "args": {"Path": "x"}}]),
                   generic(1, 2, "Encountered error in tool execution: nope")],
            "a3": [planner(0, 1, [run]), generic(1, 2, "Command exited with code 0\nfine")],
            "a4": [planner(0, 1, [{"name": "mcp__loome__wrap_up", "args": {"ask": "Go?"}}])],
            "a5": [planner(0, 1, [{"name": "mcp__loome__wrap_up", "args": {"ask": "Go?"}}]),
                   planner(1, 2, [run])],
            "a6": [planner(0, 1, [{"name": "mcp__loome__wrap_up", "args": {"ask": "Go?"}}]),
                   planner(1, 2, [], content="Closing.")],
            "a7": [planner(0, 1, [{"name": "mcp__loome__wrap_up", "args": {"ask": "Go?"}}]),
                   planner(1, 2, [run]), planner(2, 3, [], content="Closing.")],
            "a8": [planner(0, 1, [{"name": "ask_question", "args": {}}]), planner(1, 2, [], content="Closing.")],
        }
        for name, rows in agy.items():
            write_jsonl(
                self.home / f".gemini/antigravity/brain/conv-{name}/.system_generated/logs/transcript.jsonl",
                [*rows, agy_user(9, 10, name)],
            )

        # Claude Code: a wrap_up ask cleared by a later tool call, and by a later text-only stop.
        def cc_tool(sec, name, inp, tid):
            return {"type": "assistant", "timestamp": at(sec),
                    "message": {"content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]}}

        def cc_user(sec, text, uid):
            return {"type": "user", "uuid": uid, "timestamp": at(sec), "message": {"content": text}}

        write_jsonl(self.home / ".claude/projects/p/s-wrap.jsonl", [
            cc_tool(1, "mcp__loome__wrap_up", {"ask": "Proceed?"}, "w1"), cc_user(5, "k1", "u1"),
            cc_tool(6, "mcp__loome__wrap_up", {"ask": "Proceed?"}, "w2"),
            cc_tool(7, "Read", {"file_path": "a"}, "r1"), cc_user(8, "k2", "u2"),
            cc_tool(9, "mcp__loome__wrap_up", {"ask": "Proceed?"}, "w3"),
            {"type": "assistant", "timestamp": at(10), "message": {"content": [{"type": "text", "text": "Done."}]}},
            cc_user(11, "k3", "u3"),
            cc_tool(12, "mcp__loome__wrap_up", {"ask": "Proceed?"}, "w4"),
            cc_tool(13, "Read", {"file_path": "a"}, "r2"),
            {"type": "assistant", "timestamp": at(14), "message": {"content": [{"type": "text", "text": "Done."}]}},
            cc_user(15, "k4", "u4"),
            cc_tool(16, "AskUserQuestion", {}, "q1"),
            {"type": "assistant", "timestamp": at(17), "message": {"content": [{"type": "text", "text": "Done."}]}},
            cc_user(18, "k5", "u5"),
        ])

        env = dict(self.env, CODEX_HOME=str(codex_home))
        self.run_audit(str(self.out), "--host", "all", "--project-root", str(self.project), env=env)
        nudges = json.loads((self.out / "nudges.json").read_text(encoding="utf-8"))
        why = {n["text"]: n["why"] for n in nudges}
        self.assertEqual(
            {k: why.get(k) for k in ("c1", "c2", "c3", "c4", "c5", "c6", "c7", "c8")},
            {"c1": "tool error", "c2": "tool error", "c3": "unclassified",
             "c4": "wrap_up ask (go-ahead)", "c5": "unclassified", "c6": "wrap_up ask (go-ahead)",
             "c7": "unclassified", "c8": "unclassified"},
        )
        self.assertEqual({k: why.get(k) for k in ("a1", "a2", "a3", "a4", "a5", "a6", "a7", "a8")},
                         {"a1": "tool error", "a2": "tool error", "a3": "unclassified",
                          "a4": "wrap_up ask (go-ahead)", "a5": "unclassified",
                          "a6": "wrap_up ask (go-ahead)", "a7": "unclassified", "a8": "unclassified"})
        self.assertEqual({k: why.get(k) for k in ("k1", "k2", "k3", "k4", "k5")},
                         {"k1": "wrap_up ask (go-ahead)", "k2": "unclassified", "k3": "wrap_up ask (go-ahead)",
                          "k4": "unclassified", "k5": "unclassified"})
        asks = {n["text"]: n["ask"] for n in nudges}
        self.assertEqual((asks["c4"], asks["a4"], asks["k1"]), ("Proceed?", "Go?", "Proceed?"))

    def test_host_filter_and_unknown_host(self):
        self.run_audit(str(self.out), "--host", "codex,antigravity")
        perms = json.loads((self.out / "permissions.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(perms["hosts"]), ["antigravity", "codex"])

        bad = self.run_audit(str(self.out), "--host", "nonexistent", check=False)
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("unknown host", bad.stderr)


class PermissionAuditInstallTests(LoomeTestCase):
    def test_installed_skill_links_and_runs_cleanly_from_install(self):
        self.ok(self.install_user())
        root = self.home / ".loome"
        for d in (".claude/skills", ".agents/skills"):
            link = self.home / d / "auditing-permission-prompts"
            self.assertEqual(
                os.readlink(link),
                "../../.loome/core/skills/auditing-permission-prompts",
            )
            self.assertTrue((link / "SKILL.md").is_file())
        self.assertTrue((self.home / ".gemini/config/skills/auditing-permission-prompts/SKILL.md").is_file())
        installed_script = root / "core/skills/auditing-permission-prompts/scripts/audit.py"
        out_dir = self.tmp / "audit-out"
        proc = subprocess.run(
            [sys.executable, str(installed_script), str(out_dir), "--host", "all"],
            capture_output=True,
            text=True,
            env=self.env,
            stdin=subprocess.DEVNULL,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((out_dir / "permissions.json").is_file())
        self.assertTrue((out_dir / "nudges.json").is_file())
        # Running the installed audit must not leave __pycache__ inside ~/.loome.
        self.assertEqual(list(root.rglob("__pycache__")), [])
        self.ok(self.loome("doctor", script=root / "install/loome.py"))


if __name__ == "__main__":
    unittest.main()
