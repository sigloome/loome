"""Tests for automatic feedback chain Step 3:
- Event log, redaction (PV-2), fingerprints, 90-day deletion (PV-4), 0700/0600 perms, symlink refusal;
- Transcript readers (Claude Code & Codex) emitting redacted events + PV-1/PV-6 consent gating;
- `delivery.py signals import|group|prune`;
- `intake` `telemetry` source, `fixed_in`, and `regressed` reopen (semver, prior opaque versions,
  timezone-safe event_at, duplicate/declined/linked-done, post-regression re-close);
- `signal` hook pointer & privacy/stage/provider gating (PV-1, PV-6, PS-1, PS-5) + common events
  `permission_request` and `post_tool_use_failure`.

Uses fake HOME / CODEX_HOME / CLAUDE_CONFIG_DIR and temporary directories only.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
DELIVERY_DIR = ROOT / "core" / "delivery-workflow"
DELIVERY_CLI = DELIVERY_DIR / "delivery.py"
STORE_CLI = ROOT / "core" / "store" / "loome_data.py"
HOOKS_DIR = ROOT / "core" / "hooks"
SIGNAL_HOOK = HOOKS_DIR / "signal_hook.py"

sys.path.insert(0, str(DELIVERY_DIR))
import signals  # noqa: E402


def _load_transcripts(host: str):
    spec = importlib.util.spec_from_file_location(
        f"transcripts_{host.replace('-', '_')}", ROOT / "adapters" / host / "transcripts" / "transcripts.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


claude_transcripts = _load_transcripts("claude-code")
codex_transcripts = _load_transcripts("codex")
agy_transcripts = _load_transcripts("antigravity")


def _clean_env(home: Path, state_root: Path, db: Path) -> dict[str, str]:
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith(("LOOME_", "GIT_"))
        and k not in ("CODEX_HOME", "CLAUDE_CONFIG_DIR")
    }
    env.update({
        "HOME": str(home),
        "CODEX_HOME": str(home / ".codex"),
        "CLAUDE_CONFIG_DIR": str(home / ".claude"),
        "LOOME_STATE_ROOT": str(state_root),
        "LOOME_DATA_DB": str(db),
        "LOOME_DATA_CLI": str(STORE_CLI),
        "GIT_CONFIG_NOSYSTEM": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    return env


class SignalsUnitTests(unittest.TestCase):
    def test_redaction_strips_auth_headers_secrets_emails_phones_home_and_caps_200(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp).resolve() / "fakehome"
            fake_home.mkdir()
            with mock.patch.dict(os.environ, {"HOME": str(fake_home)}):
                raw = (
                    f"failed in {fake_home}/secret/proj "
                    "Authorization: Bearer eyJhbGciOi.payload.sig123 "
                    "Authorization: Basic dXNlcjpwYXNz "
                    "token=supersecret123 ghp_abcdefghijklmnopqrstuvwxyz123456 "
                    "user@example.com 13800138000 /Users/alice/private/key.pem "
                )
                out = signals.redact(raw, max_len=200)
                self.assertLessEqual(len(out), 200)
                self.assertNotIn(str(fake_home), out)
                self.assertNotIn("eyJhbGciOi", out)
                self.assertNotIn("dXNlcjpwYXNz", out)
                self.assertNotIn("supersecret123", out)
                self.assertNotIn("ghp_abcdefghijklmnopqrstuvwxyz123456", out)
                self.assertNotIn("user@example.com", out)
                self.assertNotIn("13800138000", out)
                self.assertNotIn("/Users/alice", out)
                # Negative max_len clamps to 0.
                self.assertEqual(signals.redact("abc", max_len=-5), "")

    def test_features_redacted_before_persistence_and_fingerprinting(self):
        ev = signals.validate_event({
            "kind": "tool_error",
            "features": {
                "tool": "Bash",
                "command_head": "cat /Users/alice/secret token=xyz999",
            },
            "detail": "err",
        })
        self.assertNotIn("/Users/alice", ev["features"]["command_head"])
        self.assertNotIn("xyz999", ev["features"]["command_head"])
        fp1 = signals.fingerprint("tool_error", {"tool": "Bash", "command_head": "git  push", "raw_text": "ignored"})
        fp2 = signals.fingerprint("tool_error", {"tool": "bash", "command_head": "git push"})
        fp3 = signals.fingerprint("permission", {"tool": "bash", "command_head": "git push"})
        self.assertEqual(fp1, fp2)
        self.assertNotEqual(fp1, fp3)
        self.assertEqual(len(fp1), 12)

    def test_append_prune_90_days_partial_month_perms_symlinks_and_grouping(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            sr = base / "state"
            now = dt.datetime(2026, 11, 30, 12, 0, 0, tzinfo=dt.timezone.utc)
            # Expired month (2026-07), boundary month (2026-09) with one old + one kept event.
            signals.append_event(
                sr,
                {"at": "2026-07-10T10:00:00Z", "host": "claude-code", "session": "s0",
                 "repo": "loome", "kind": "tool_error", "features": {"tool": "Bash"}, "detail": "old"},
                retention_days=0,
            )
            signals.append_event(
                sr,
                {"at": "2026-09-01T00:00:00Z", "host": "claude-code", "session": "s0",
                 "repo": "loome", "kind": "tool_error", "features": {"tool": "Bash"}, "detail": "boundary-old"},
                retention_days=0,
            )
            signals.append_event(
                sr,
                {"at": "2026-09-10T00:00:00Z", "host": "claude-code", "session": "s0",
                 "repo": "loome", "kind": "tool_error", "features": {"tool": "Bash"}, "detail": "boundary-kept"},
                retention_days=0,
            )
            # Bogus month filename (2026-99.jsonl) must not crash prune_events.
            (signals.events_dir(sr) / "2026-99.jsonl").write_text("{}\n", encoding="utf-8")

            # Three recent events across two sessions (crosses default 3 events / 2 sessions / 14d).
            for sid, day in (("s1", "2026-11-25"), ("s1", "2026-11-26"), ("s2", "2026-11-28")):
                signals.append_event(
                    sr,
                    {"at": f"{day}T10:00:00Z", "host": "claude-code", "session": sid,
                     "repo": "loome", "kind": "tool_error",
                     "features": {"tool": "Bash", "command_head": "pytest"},
                     "subject_version": "abc1234", "detail": "pytest failed"},
                    retention_days=0,
                )

            # Verify 0700 dir and 0600 file permissions.
            self.assertEqual(stat.S_IMODE(signals.feedback_dir(sr).stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(signals.events_dir(sr).stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((signals.events_dir(sr) / "2026-11.jsonl").stat().st_mode), 0o600)

            pruned = signals.prune_events(sr, retention_days=90, now_dt=now)
            self.assertEqual(pruned["removed_files"], 1)  # 2026-07 deleted; 2026-09 partially kept
            self.assertEqual(pruned["removed_events"], 2)  # 1 in 2026-07 + 1 in 2026-09
            self.assertFalse((signals.events_dir(sr) / "2026-07.jsonl").exists())
            self.assertTrue((signals.events_dir(sr) / "2026-09.jsonl").exists())

            evs = signals.load_events(sr)
            self.assertEqual(len(evs), 4)  # 1 boundary-kept + 3 recent
            grouped = signals.group_events(evs, now_dt=now, state_root=sr)
            self.assertEqual(len(grouped["crossing"]), 1)
            self.assertEqual(grouped["crossing"][0]["window_count"], 3)
            self.assertEqual(grouped["crossing"][0]["window_sessions"], ["s1", "s2"])
            self.assertEqual(stat.S_IMODE(signals.groups_path(sr).stat().st_mode), 0o600)

            # Bool threshold rejected.
            with self.assertRaises(signals.SignalError):
                signals.group_events(evs, thresholds={"group_count": True})

            # Symlink refusal on feedback/events and monthly file.
            sym_sr = base / "sym-state"
            outside = base / "outside"
            outside.mkdir()
            (sym_sr / "feedback").mkdir(parents=True)
            (sym_sr / "feedback" / "events").symlink_to(outside)
            with self.assertRaises(signals.SignalError):
                signals.append_event(sym_sr, {"kind": "nudge", "detail": "x"}, retention_days=0)


class TranscriptReadersAndCliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.state = self.tmp / "state"
        self.db = self.tmp / "loome.db"
        self.env = _clean_env(self.home, self.state, self.db)

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, cmd: list[str], *, cwd: Path | None = None, stdin_text: str | None = None,
             expect: int = 0) -> subprocess.CompletedProcess:
        proc = subprocess.run(
            cmd,
            cwd=cwd or self.tmp,
            env=self.env,
            input=stdin_text,
            stdin=None if stdin_text is not None else subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, expect, f"cmd={cmd}\nstdout={proc.stdout}\nstderr={proc.stderr}")
        return proc

    def _delivery(self, *args: str, expect: int = 0) -> dict:
        proc = self._run([sys.executable, "-B", str(DELIVERY_CLI), *args], expect=expect)
        return json.loads(proc.stdout)

    def _set_env(self, env_name: str, pipeline_cfg: dict) -> None:
        env_file = self.home / ".loome" / "local" / "environment.json"
        env_file.parent.mkdir(parents=True, exist_ok=True)
        env_file.write_text(json.dumps({
            "env": env_name,
            "delivery": {"pipeline": pipeline_cfg},
        }), encoding="utf-8")

    def test_claude_and_codex_transcript_readers_consent_and_redaction(self):
        # Claude Code transcript fixture with a secret straddling char 160.
        cdir = self.home / ".claude" / "projects" / "demo"
        cdir.mkdir(parents=True)
        claude_tx = cdir / "sess-c1.jsonl"
        straddle_err = ("x" * 145) + " ghp_abcdefghijklmnopqrstuvwxyz123456 end"
        claude_lines = [
            {"type": "assistant", "timestamp": "2026-11-30T10:00:00Z", "cwd": "/tmp/demo",
             "message": {"content": [{"type": "tool_use", "id": "tu1", "name": "Bash",
                                      "input": {"command": "API_KEY=leakenv1 git push origin main"}}]}},
            {"type": "user", "timestamp": "2026-11-30T10:00:01Z",
             "permissionDecision": {"source": "user", "decision": "accept"},
             "message": {"content": [{"type": "tool_result", "tool_use_id": "tu1", "content": "ok"}]}},
            {"type": "assistant", "timestamp": "2026-11-30T10:00:02Z",
             "message": {"content": [{"type": "tool_use", "id": "tu2", "name": "Bash",
                                      "input": {"command": "curl https://api.test"}}]}},
            {"type": "user", "timestamp": "2026-11-30T10:00:03Z",
             "message": {"content": [{"type": "tool_result", "tool_use_id": "tu2", "is_error": True,
                                      "content": straddle_err}]}},
            {"type": "user", "timestamp": "2026-11-30T10:00:04Z", "origin": {"kind": "human"},
             "message": {"content": "继续"}},
            {"type": "user", "timestamp": "2026-11-30T10:00:05Z", "origin": {"kind": "human"},
             "message": {"content": "不对，不要删那个secret_file"}},
            {"type": "user", "timestamp": "2026-11-30T10:00:06Z",
             "message": {"content": "[Request interrupted by user for tool use]"}},
            # Structured question tool followed by a short reply must NOT emit a nudge.
            {"type": "assistant", "timestamp": "2026-11-30T10:00:07Z",
             "message": {"content": [{"type": "tool_use", "id": "tu3", "name": "ExitPlanMode", "input": {}}]}},
            {"type": "user", "timestamp": "2026-11-30T10:00:08Z", "origin": {"kind": "human"},
             "message": {"content": "ok"}},
            # Slash command after an assistant stop must NOT emit a nudge.
            {"type": "assistant", "timestamp": "2026-11-30T10:00:09Z",
             "message": {"content": [{"type": "text", "text": "Ready."}]}},
            {"type": "user", "timestamp": "2026-11-30T10:00:10Z", "origin": {"kind": "human"},
             "message": {"content": "/compact"}},
        ]
        claude_tx.write_text("\n".join(json.dumps(x) for x in claude_lines) + "\n", encoding="utf-8")

        # Codex rollout fixture.
        xdir = self.home / ".codex" / "sessions" / "2026" / "11" / "30"
        xdir.mkdir(parents=True)
        codex_tx = xdir / "rollout-20261130-sess-x1.jsonl"
        codex_lines = [
            {"type": "session_meta", "timestamp": "2026-11-30T11:00:00Z",
             "payload": {"id": "sess-x1", "cwd": "/tmp/demo"}},
            {"type": "event_msg", "timestamp": "2026-11-30T11:00:01Z",
             "payload": {"type": "exec_approval_request"}},
            {"type": "response_item", "timestamp": "2026-11-30T11:00:02Z",
             "payload": {"type": "function_call", "call_id": "c1", "name": "shell",
                         "arguments": json.dumps({"cmd": "SECRET=hide1 pytest tests/"})}},
            {"type": "response_item", "timestamp": "2026-11-30T11:00:03Z",
             "payload": {"type": "function_call_output", "call_id": "c1",
                         "output": "Process exited with code 2\npassword=topsecret"}},
            # Non-shell tool mentioning "exit code: 1" in output should NOT falsely fire tool_error.
            {"type": "response_item", "timestamp": "2026-11-30T11:00:03Z",
             "payload": {"type": "function_call", "call_id": "c2", "name": "read_file"}},
            {"type": "response_item", "timestamp": "2026-11-30T11:00:03Z",
             "payload": {"type": "function_call_output", "call_id": "c2",
                         "output": "docs mention exit code: 1 means failure"}},
            {"type": "response_item", "timestamp": "2026-11-30T11:00:04Z",
             "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "continue"}]}},
            {"type": "event_msg", "timestamp": "2026-11-30T11:00:05Z",
             "payload": {"type": "turn_aborted", "reason": "interrupted"}},
            # Structured request_user_input followed by short reply must NOT emit a nudge.
            {"type": "response_item", "timestamp": "2026-11-30T11:00:06Z",
             "payload": {"type": "function_call", "call_id": "c3", "name": "request_user_input",
                         "arguments": json.dumps({"questions": [{"question": "Proceed?"}]})}},
            {"type": "response_item", "timestamp": "2026-11-30T11:00:07Z",
             "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "yes"}]}},
        ]
        codex_tx.write_text("\n".join(json.dumps(x) for x in codex_lines) + "\n", encoding="utf-8")

        # PV-1: without sessions: true consent, collect_transcript_events returns [].
        self.assertEqual(signals.collect_transcript_events(ROOT, env=self.env, since_days=30), [])

        # PV-6: in bot or cloud env even with sessions: true, returns [].
        for bad_env in ("bot", "cloud"):
            self._set_env(bad_env, {"sessions": True})
            self.assertEqual(signals.collect_transcript_events(ROOT, env=self.env, since_days=30), [])

        # With sessions: true in local env, collects redacted events from both hosts.
        self._set_env("local", {"sessions": True})
        evs = signals.collect_transcript_events(ROOT, env=self.env, since_days=30)
        by_host = {(e["host"], e["kind"]) for e in evs}
        self.assertEqual(by_host, {
            ("claude-code", "permission"),
            ("claude-code", "tool_error"),
            ("claude-code", "nudge"),
            ("claude-code", "correction"),
            ("codex", "permission"),
            ("codex", "tool_error"),
            ("codex", "nudge"),
            ("codex", "correction"),
        })
        # Structural signal checks: nudges use short_reply_after_stop; corrections are interrupts only.
        nudge_evs = [e for e in evs if e["kind"] == "nudge"]
        self.assertEqual(len(nudge_evs), 2)
        self.assertTrue(all(e["features"].get("mech") == "short_reply_after_stop" for e in nudge_evs))
        corr_evs = [e for e in evs if e["kind"] == "correction"]
        self.assertEqual(len(corr_evs), 2)
        self.assertTrue(all(e["features"].get("mech") == "user_interrupt" for e in corr_evs))
        # Non-shell read_file was not falsely counted as tool_error.
        codex_errs = [e for e in evs if e["host"] == "codex" and e["kind"] == "tool_error"]
        self.assertEqual(len(codex_errs), 1)
        self.assertEqual(codex_errs[0]["features"]["command_head"], "pytest tests/")

        # PV-2 / PV-3: no secrets, tokens, env assignments, or raw prompt text leak anywhere.
        dumped = json.dumps(evs)
        for secret in ("ghp_abcdefghijklmnopqrstuvwxyz", "leakenv1", "hide1", "topsecret", "secret_file"):
            self.assertNotIn(secret, dumped)

    def test_emitters_wrap_ask_survives_closing_text_but_not_later_tools(self):
        """A wrap_up ask stays pending through the agent's closing text; only a later non-question
        tool call or a new human turn clears it. Question tools answered inside the turn are
        cleared by later text or tools."""
        def jl(path, rows):
            path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

        def nudges(evs):
            return [e for e in evs if e["kind"] == "nudge"]

        ask = {"ask": "Proceed?"}
        t = lambda n: f"2026-11-30T10:00:0{n}Z"  # noqa: E731
        cc = lambda blocks, n: {"type": "assistant", "timestamp": t(n), "message": {"content": blocks}}  # noqa: E731
        wrap = {"type": "tool_use", "id": "w", "name": "mcp__loome__wrap_up", "input": ask}
        quest = {"type": "tool_use", "id": "q", "name": "AskUserQuestion", "input": {}}
        read = {"type": "tool_use", "id": "r", "name": "Read", "input": {"file_path": "a"}}
        text = {"type": "text", "text": "Done."}
        cc_user = {"type": "user", "timestamp": t(8), "origin": {"kind": "human"}, "message": {"content": "ok"}}
        cc_cases = (
            ("wrap-text", [cc([wrap], 1), cc([text], 2)], 0),
            ("wrap-tool-text", [cc([wrap], 1), cc([read], 2), cc([text], 3)], 1),
            ("question-text", [cc([quest], 1), cc([text], 2)], 1),
            ("wrap-only", [cc([wrap], 1)], 0),
        )
        for label, rows, expect in cc_cases:
            p = self.tmp / f"cc-{label}.jsonl"
            jl(p, [*rows, cc_user])
            self.assertEqual(len(nudges(claude_transcripts.emit_events(p, repo="r"))), expect, label)

        def cx(payload, n):
            return {"type": "response_item", "timestamp": t(n), "payload": payload}
        cx_wrap = {"type": "function_call", "call_id": "w", "name": "mcp__loome__wrap_up",
                   "arguments": json.dumps(ask)}
        cx_quest = {"type": "function_call", "call_id": "q", "name": "request_user_input", "arguments": "{}"}
        cx_read = {"type": "function_call", "call_id": "r", "name": "read_file", "arguments": "{}"}
        cx_text = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Done."}]}
        cx_user = cx({"type": "message", "role": "user", "content": [{"type": "input_text", "text": "ok"}]}, 8)
        meta = {"type": "session_meta", "timestamp": t(0), "payload": {"id": "s"}}
        cx_cases = (
            ("wrap-text", [cx(cx_wrap, 1), cx(cx_text, 2)], 0),
            ("wrap-tool-text", [cx(cx_wrap, 1), cx(cx_read, 2), cx(cx_text, 3)], 1),
            ("question-text", [cx(cx_quest, 1), cx(cx_text, 2)], 1),
            ("wrap-only", [cx(cx_wrap, 1)], 0),
        )
        for label, rows, expect in cx_cases:
            p = self.tmp / f"cx-{label}.jsonl"
            jl(p, [meta, *rows, cx_user])
            self.assertEqual(len(nudges(codex_transcripts.emit_events(p, repo="r"))), expect, label)

        def ag(step, content="", calls=()):
            return {"step_index": step, "source": "MODEL", "type": "PLANNER_RESPONSE",
                    "created_at": t(step), "content": content, "tool_calls": list(calls)}
        ag_wrap = {"name": "mcp__loome__wrap_up", "args": ask}
        ag_quest = {"name": "ask_question", "args": {}}
        ag_read = {"name": "view_file", "args": {}}
        ag_user = {"step_index": 9, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                   "created_at": t(9), "content": "<USER_REQUEST>ok</USER_REQUEST>"}
        ag_cases = (
            ("wrap-text", [ag(1, calls=[ag_wrap]), ag(2, content="Done.")], 0),
            ("wrap-tool-text", [ag(1, calls=[ag_wrap]), ag(2, calls=[ag_read]), ag(3, content="Done.")], 1),
            ("question-text", [ag(1, calls=[ag_quest]), ag(2, content="Done.")], 1),
            ("wrap-only", [ag(1, calls=[ag_wrap])], 0),
        )
        for label, rows, expect in ag_cases:
            p = self.tmp / f"ag-{label}.jsonl"
            jl(p, [*rows, ag_user])
            self.assertEqual(len(nudges(agy_transcripts.emit_events(p, repo="r"))), expect, label)

    def test_claude_forked_sessions_and_subagent_copies_count_once(self):
        """A forked/resumed Claude Code session copies the parent's records (same uuid, timestamp
        and sessionId) into a new file, often under another project folder, together with copies
        of its subagent transcripts. Each original event must be counted once, re-collecting must
        append nothing, and the fingerprints of the other kinds must stay as already filed (the nudge fingerprint changed
        once with its mech, `short_reply_after_stop`)."""
        def tool_use(ts, tid, cmd, sid):
            return {"type": "assistant", "timestamp": ts, "sessionId": sid, "cwd": "/tmp/demo",
                    "message": {"content": [{"type": "tool_use", "id": tid, "name": "Bash",
                                             "input": {"command": cmd}}]}}

        def tool_err(ts, tid, text, sid, uuid):
            return {"type": "user", "timestamp": ts, "sessionId": sid, "uuid": uuid,
                    "message": {"content": [{"type": "tool_result", "tool_use_id": tid,
                                             "is_error": True, "content": text}]}}

        def human(ts, text, sid, uuid):
            return {"type": "user", "timestamp": ts, "sessionId": sid, "uuid": uuid,
                    "origin": {"kind": "human"}, "message": {"content": text}}

        parent = [
            tool_use("2026-11-30T10:00:00Z", "tu1", "git push origin main", "orig-1"),
            {"type": "user", "timestamp": "2026-11-30T10:00:01Z", "sessionId": "orig-1", "uuid": "u1",
             "permissionDecision": {"source": "user", "decision": "accept"},
             "message": {"content": [{"type": "tool_result", "tool_use_id": "tu1", "content": "ok"}]}},
            human("2026-11-30T10:00:02Z", "继续", "orig-1", "u2"),
        ]
        sub = [
            tool_use("2026-11-30T10:00:03Z", "tu9", "npm test", "orig-1"),
            tool_err("2026-11-30T10:00:04Z", "tu9", "PreToolUse hook did not respond in time", "orig-1", "u9"),
        ]
        fork_own = [
            {"type": "assistant", "timestamp": "2026-11-30T11:59:00Z", "sessionId": "fork-2",
             "message": {"content": [{"type": "text", "text": "Done."}]}},
            human("2026-11-30T12:00:00Z", "continue", "fork-2", "u20"),
        ]

        def write(path: Path, lines: list[dict]) -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

        projects = self.home / ".claude" / "projects"
        write(projects / "demo" / "orig-1.jsonl", parent)
        write(projects / "demo" / "orig-1" / "subagents" / "agent-a.jsonl", sub)
        # Two forks in other project folders, each with a copy of the history and of the subagent.
        for fork in ("fork-2", "fork-3"):
            own = fork_own if fork == "fork-2" else []
            write(projects / f"wt-{fork}" / f"{fork}.jsonl", parent + own)
            write(projects / f"wt-{fork}" / fork / "subagents" / "agent-a.jsonl", sub)

        self._set_env("local", {"sessions": True})
        evs = signals.collect_transcript_events(ROOT, env=self.env, since_days=30000, hosts=["claude-code"])
        res = signals.append_events(self.state, evs, retention_days=0)
        logged = signals.load_events(self.state)
        by_kind: dict[str, list[dict]] = {}
        for e in logged:
            by_kind.setdefault(e["kind"], []).append(e)
        self.assertEqual({k: len(v) for k, v in by_kind.items()},
                         {"permission": 1, "tool_error": 1, "nudge": 2}, logged)
        self.assertEqual(res["appended"], 4)
        # Copied events keep the session they happened in; the fork's own nudge keeps the fork's.
        self.assertEqual(by_kind["permission"][0]["session"], "orig-1")
        self.assertEqual(sorted(e["session"] for e in by_kind["nudge"]), ["fork-2", "orig-1"])
        # Re-collecting the same forked transcripts appends nothing.
        again = signals.collect_transcript_events(ROOT, env=self.env, since_days=30000, hosts=["claude-code"])
        self.assertEqual(signals.append_events(self.state, again, retention_days=0)["appended"], 0)
        # Fingerprints of filed groups do not change.
        self.assertEqual(by_kind["nudge"][0]["fingerprint"], "5834529df20c")
        self.assertEqual(by_kind["permission"][0]["fingerprint"], "c1c59719b7c9")
        self.assertEqual(by_kind["tool_error"][0]["fingerprint"], "c46cd0e94965")

    def test_signals_cli_import_group_prune_and_intake_telemetry_regression(self):
        now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        src_jsonl = self.tmp / "ext-signals.jsonl"
        rows = [
            {"at": now_iso, "host": "claude-code", "session": "s1", "repo": "app",
             "kind": "tool_error", "features": {"tool": "Bash", "command_head": "npm test"},
             "subject_version": "v1.0.0", "detail": "token=leak123 failed"},
            {"at": now_iso, "host": "claude-code", "session": "s2", "repo": "app",
             "kind": "tool_error", "features": {"tool": "Bash", "command_head": "npm test"},
             "subject_version": "v1.0.0", "detail": "npm test failed again"},
            {"at": now_iso, "host": "codex", "session": "s3", "repo": "app",
             "kind": "tool_error", "features": {"tool": "Bash", "command_head": "npm test"},
             "subject_version": "v1.0.0", "detail": "npm test failed third"},
        ]
        src_jsonl.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

        imp = self._delivery("signals", "import", "--from", str(src_jsonl))["data"]
        self.assertEqual((imp["imported"], imp["skipped"]), (3, 0))
        imp2 = self._delivery("signals", "import", "--from", str(src_jsonl))["data"]
        self.assertEqual((imp2["imported"], imp2["skipped"]), (0, 3))

        # Symlink source rejected.
        sym_src = self.tmp / "sym.jsonl"
        sym_src.symlink_to(src_jsonl)
        self._delivery("signals", "import", "--from", str(sym_src), expect=2)

        grp = self._delivery("signals", "group", "--write")["data"]
        self.assertEqual(len(grp["crossing"]), 1)
        fp = grp["crossing"][0]["fingerprint"]
        self.assertNotIn("leak123", json.dumps(grp))

        # Prune CLI path works cleanly.
        pr = self._delivery("signals", "prune", "--days", "90")["data"]
        self.assertEqual(pr["removed_events"], 0)

        # Intake telemetry + fixed_in + regression reopen rules.
        self._delivery("data", "init")
        added = self._delivery(
            "intake", "add", "--source", "telemetry", "--ref", f"fp:{fp}",
            "--title", "npm test fails repeatedly", "--kind", "bug", "--subject-version", "v1.0.0",
        )["data"]
        self.assertEqual(added["status"], "new")

        # Decline with fixed_in=v1.0.1.
        self._delivery(
            "intake", "decide", added["alias"], "--decision", "decline",
            "--by", "alice", "--reason", "fixed upstream", "--fixed-in", "v1.0.1",
        )
        # Non-fixed_in edit on closed item is rejected.
        self._delivery("intake", "edit", added["alias"], "--by", "alice", "--title", "new title", expect=1)

        # Older version (v1.0.0) and same version (v1.0.1) do NOT reopen.
        for non_reg_ver in ("v1.0.0", "v1.0.1"):
            res = self._delivery(
                "intake", "add", "--source", "telemetry", "--ref", f"fp:{fp}",
                "--title", "npm test fails repeatedly", "--subject-version", non_reg_ver,
            )["data"]
            self.assertEqual(res["status"], "declined")
            self.assertNotIn("regressed", res)

        # Older received_at timestamp does NOT reopen even with newer version string.
        old_ts = self._delivery(
            "intake", "add", "--source", "telemetry", "--ref", f"fp:{fp}",
            "--title", "npm test fails repeatedly", "--subject-version", "v1.0.2",
            "--received-at", "2020-01-01T00:00:00+00:00",
        )["data"]
        self.assertEqual(old_ts["status"], "declined")

        # Newer version v1.0.2 reopens back to `new` and clears fixed_in so a later re-decline won't loop.
        reg = self._delivery(
            "intake", "add", "--source", "telemetry", "--ref", f"fp:{fp}",
            "--title", "npm test fails repeatedly", "--subject-version", "v1.0.2",
        )["data"]
        self.assertEqual(reg["status"], "new")
        self.assertTrue(reg["regressed"])
        reopened = self._delivery("intake", "show", added["alias"])["data"]
        self.assertNotIn("fixed_in", reopened)
        self.assertEqual(reopened["regressed_from"], "v1.0.1")

        # Re-decline without --fixed-in -> subsequent event does NOT reopen again.
        self._delivery("intake", "decide", added["alias"], "--decision", "decline",
                       "--by", "alice", "--reason", "wontfix")
        no_loop = self._delivery(
            "intake", "add", "--source", "telemetry", "--ref", f"fp:{fp}",
            "--title", "npm test fails repeatedly", "--subject-version", "v1.0.9",
        )["data"]
        self.assertEqual(no_loop["status"], "declined")

        # Duplicate item with fixed_in also reopens on newer version.
        other = self._delivery("intake", "add", "--source", "manual", "--ref", "m-1",
                               "--title", "keeper")["data"]
        dup_item = self._delivery("intake", "add", "--source", "telemetry", "--ref", "fp:dup111111111",
                                  "--title", "dup issue", "--subject-version", "commit-a")["data"]
        self._delivery("intake", "decide", dup_item["alias"], "--decision", "duplicate",
                       "--duplicate-of", other["alias"], "--by", "alice", "--reason", "same",
                       "--fixed-in", "commit-b")
        # Prior opaque version commit-a does not reopen; new commit-c DOES reopen.
        r_old = self._delivery("intake", "add", "--source", "telemetry", "--ref", "fp:dup111111111",
                               "--title", "dup issue", "--subject-version", "commit-a")["data"]
        self.assertEqual(r_old["status"], "duplicate")
        r_new = self._delivery("intake", "add", "--source", "telemetry", "--ref", "fp:dup111111111",
                               "--title", "dup issue", "--subject-version", "commit-c")["data"]
        self.assertEqual(r_new["status"], "new")
        self.assertTrue(r_new["regressed"])

        # Linked item: does NOT reopen while linked iteration is open, DOES reopen once done.
        self._delivery("intake", "decide", dup_item["alias"], "--decision", "accept",
                       "--priority", "P1", "--by", "alice")
        started = self._delivery("intake", "start", dup_item["alias"], "--by", "alice", "--key", "REQ-REG")["data"]
        self._delivery("intake", "edit", dup_item["alias"], "--by", "alice", "--fixed-in", "v2.0.0")
        still_linked = self._delivery("intake", "add", "--source", "telemetry", "--ref", "fp:dup111111111",
                                      "--title", "dup issue", "--subject-version", "v2.0.1")["data"]
        self.assertEqual(still_linked["status"], "linked")
        self._delivery("data", "update", started["iteration"]["id"], "--status", "done")
        reg_linked = self._delivery("intake", "add", "--source", "telemetry", "--ref", "fp:dup111111111",
                                    "--title", "dup issue", "--subject-version", "v2.0.1")["data"]
        self.assertEqual(reg_linked["status"], "new")
        self.assertTrue(reg_linked["regressed"])

    def test_signal_hook_privacy_modes_provider_and_all_event_modes(self):
        proj = self.tmp / "proj"
        (proj / ".loome" / "config").mkdir(parents=True)
        (proj / ".git").mkdir()

        payload_err = json.dumps({
            "cwd": str(proj),
            "session_id": "s-hook",
            "tool_name": "Bash",
            "tool_input": {"command": "TOKEN=sec1 pytest tests/"},
            "error": "exit 1 token=abc123secret",
        })
        # Default (no sessions: true) -> silent (PV-1, PS-1).
        self._run([sys.executable, str(SIGNAL_HOOK), "tool-failure"], stdin_text=payload_err)
        self.assertEqual(signals.load_events(self.state), [])

        # Unknown preset stays off (PS-1).
        self._set_env("local", {"sessions": True})
        (proj / ".loome" / "config" / "project.json").write_text(
            json.dumps({"delivery": {"pipeline": {"preset": "bogus@9"}}}), encoding="utf-8"
        )
        self._run([sys.executable, str(SIGNAL_HOOK), "tool-failure"], stdin_text=payload_err)
        self.assertEqual(signals.load_events(self.state), [])

        # provider: "external" stays silent (PS-5).
        (proj / ".loome" / "config" / "project.json").write_text(
            json.dumps({"delivery": {"pipeline": {"preset": "standard@1",
                                                  "stages": {"signals": {"provider": "external"}}}}}),
            encoding="utf-8",
        )
        self._run([sys.executable, str(SIGNAL_HOOK), "tool-failure"], stdin_text=payload_err)
        self.assertEqual(signals.load_events(self.state), [])

        # Bot and cloud environments stay silent even with standard@1 (PV-6).
        (proj / ".loome" / "config" / "project.json").write_text(
            json.dumps({"delivery": {"pipeline": {"preset": "standard@1"}}}), encoding="utf-8"
        )
        for bad_env in ("bot", "cloud"):
            self._set_env(bad_env, {"sessions": True, "stages": {"signals": {"mode": "observe"}}})
            self._run([sys.executable, str(SIGNAL_HOOK), "tool-failure"], stdin_text=payload_err)
        self.assertEqual(signals.load_events(self.state), [])

        # Enabled in local env -> test all hook modes + AskUserQuestion skip + structural nudge boundaries.
        self._set_env("local", {"sessions": True})
        self._run([sys.executable, str(SIGNAL_HOOK), "tool-failure"], stdin_text=payload_err)
        self._run([sys.executable, str(SIGNAL_HOOK), "tool"], stdin_text=json.dumps({
            "cwd": str(proj), "session_id": "s-hook", "tool_name": "Bash",
            "tool_input": {"command": "ls /missing"},
            "tool_response": {"exit_code": 2, "stderr": "No such file"},
        }))
        self._run([sys.executable, str(SIGNAL_HOOK), "permission"], stdin_text=json.dumps({
            "cwd": str(proj), "session_id": "s-hook", "tool_name": "AskUserQuestion",
        }))
        self._run([sys.executable, str(SIGNAL_HOOK), "permission"], stdin_text=json.dumps({
            "cwd": str(proj), "session_id": "s-hook", "tool_name": "Bash",
            "tool_input": {"command": "git push origin main"},
        }))
        def _asst(*blocks):
            return {"type": "assistant", "message": {"content": list(blocks)}}

        def _tool(name, **inp):
            return {"type": "tool_use", "id": "t", "name": name, "input": inp}

        text = {"type": "text", "text": "Done."}

        def _prompt(prompt, records=None, *, raw=None):
            payload = {"cwd": str(proj), "session_id": "s-hook", "prompt": prompt}
            if records is not None:
                tx = self.tmp / "hook-transcript.jsonl"
                tx.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
                payload["transcript_path"] = str(tx)
            if raw is not None:
                payload["transcript_path"] = raw
            self._run([sys.executable, str(SIGNAL_HOOK), "prompt"], stdin_text=json.dumps(payload))
            return len(signals.load_events(self.state))

        before = len(signals.load_events(self.state))
        # No usable transcript (absent, missing file, directory) -> no nudge, no state.
        self.assertEqual(_prompt("继续"), before)
        self.assertEqual(_prompt("继续", raw=str(self.tmp / "missing.jsonl")), before)
        self.assertEqual(_prompt("继续", raw=str(self.tmp)), before)
        self.assertFalse((self.state / "feedback" / "turn_state.json").exists())
        # Agent stopped with text, then a short reply (already echoed as the last record) -> nudge.
        human = {"type": "user", "origin": {"kind": "human"}, "message": {"content": "继续"}}
        self.assertEqual(_prompt("继续", [_asst(text), human]), before + 1)
        # A cut first line (bounded tail) does not break parsing.
        self.assertEqual(_prompt("ok", [_asst(text)]), before + 2)
        # Structured question / plan / wrap_up ask as the last step -> no nudge.
        self.assertEqual(_prompt("A", [_asst(_tool("AskUserQuestion", questions=[]))]), before + 2)
        self.assertEqual(_prompt("A", [_asst(_tool("ExitPlanMode"))]), before + 2)
        self.assertEqual(_prompt("yes", [_asst(_tool("mcp__loome__wrap_up", ask="Deploy?"))]), before + 2)
        self.assertEqual(_prompt("yes", [{"type": "response_item", "payload": {
            "type": "function_call", "name": "request_user_input", "arguments": "{}"}}]), before + 2)
        # Later non-question activity clears an earlier question; so does later text for a question tool.
        self.assertEqual(_prompt("go", [_asst(_tool("AskUserQuestion")), _asst(_tool("Read", file_path="a"))]),
                         before + 3)
        self.assertEqual(_prompt("go", [_asst(_tool("AskUserQuestion")), _asst(text)]), before + 4)
        # wrap_up ask stays pending through closing text; a later non-question tool clears it.
        self.assertEqual(_prompt("go", [_asst(_tool("mcp__loome__wrap_up", ask="Deploy?")), _asst(text)]),
                         before + 4)
        self.assertEqual(_prompt("go", [_asst(_tool("mcp__loome__wrap_up", ask="Deploy?")),
                                        _asst(_tool("Read", file_path="a")), _asst(text)]), before + 5)
        # Slash commands, long replies, and a reply with no agent turn since the last human turn -> none.
        self.assertEqual(_prompt("/help", [_asst(text)]), before + 5)
        self.assertEqual(_prompt("不对，不要碰secret_pw，请重新检查这个文件", [_asst(text)]), before + 5)
        self.assertEqual(_prompt("ok", [_asst(text), human, {"type": "user", "origin": {"kind": "human"},
                                                             "message": {"content": "wait"}}]), before + 5)
        # A symlinked transcript is refused.
        link = self.tmp / "link.jsonl"
        link.symlink_to(self.tmp / "hook-transcript.jsonl")
        self.assertEqual(_prompt("ok", raw=str(link)), before + 5)
        self.assertEqual(_prompt("please explain this function"), before + 5)

        evs = signals.load_events(self.state)
        self.assertEqual(len(evs), 8)
        self.assertEqual({e["kind"] for e in evs}, {"tool_error", "permission", "nudge"})
        nudges = [e for e in evs if e["kind"] == "nudge"]
        self.assertEqual(len(nudges), 5)
        self.assertTrue(all(n["features"]["mech"] == "short_reply_after_stop" for n in nudges))
        dumped = json.dumps(evs)
        for leak in ("abc123secret", "sec1", "secret_pw"):
            self.assertNotIn(leak, dumped)


if __name__ == "__main__":
    unittest.main()
