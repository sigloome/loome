"""Tests for decision labels (type, scope, repos) and the decision-capture loop.

Every test runs with a fake HOME and CODEX_HOME and temporary repositories,
never touching the real user home directory.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_install import REPO, LoomeTestCase, sh  # noqa: E402

DATA_CLI = REPO / "core" / "store" / "loome_data.py"
DECISIONS_CLI = REPO / "core" / "decisions" / "loome_decisions.py"


class DecisionLabelsTests(LoomeTestCase):
    def setUp(self):
        super().setUp()
        self.db = self.tmp / "store.db"
        self.data("init")

    def data(self, *args, expect: int = 0):
        proc = subprocess.run(
            [sys.executable, str(DATA_CLI), "--db", str(self.db), *map(str, args)],
            capture_output=True, text=True, env=self.env, cwd=self.tmp,
        )
        self.assertEqual(proc.returncode, expect, f"{args}: {proc.stdout}\n{proc.stderr}")
        return json.loads(proc.stdout) if proc.stdout.strip().startswith("{") else proc.stdout

    def test_store_validates_and_queries_type_scope_and_repos(self):
        rec = self.data(
            "add", "decision", "--title", "Label decisions instead of splitting",
            "--status", "decided", "--type", "process", "--scope", "loome",
            "--repo", "DemoWeb", "--repo", "demo_service",
            "--project", "proj-a",
        )["data"]["record"]
        self.assertEqual(rec["data"]["type"], "process")
        self.assertEqual(rec["data"]["scope"], "loome")
        self.assertEqual(rec["data"]["repos"], ["DemoWeb", "demo_service"])

        self.data("add", "decision", "--title", "Use SQLite", "--status", "decided",
                  "--type", "technical", "--scope", "project", "--project", "proj-a")
        self.data("add", "decision", "--title", "My local alias rule", "--status", "decided",
                  "--type", "product", "--scope", "person")
        # Legacy unlabeled decision stays valid.
        self.data("add", "decision", "--title", "Unlabeled legacy row", "--status", "decided")

        # Invalid type/scope rejected by model validation.
        bad_t = self.data("add", "decision", "--title", "bad", "--set", "type=bogus", expect=1)
        self.assertEqual(bad_t["error"]["code"], "invalid")
        bad_s = self.data("add", "decision", "--title", "bad", "--set", "scope=team", expect=1)
        self.assertEqual(bad_s["error"]["code"], "invalid")

        # Query filters by --type, --scope, --repo and --brief includes labels.
        q_proc = self.data("q", "--kind", "decision", "--type", "process", "--brief")["data"]
        self.assertEqual(len(q_proc), 1)
        self.assertEqual(q_proc[0]["type"], "process")
        self.assertEqual(q_proc[0]["scope"], "loome")
        self.assertEqual(q_proc[0]["repos"], ["DemoWeb", "demo_service"])

        q_person = self.data("q", "--kind", "decision", "--scope", "person")["data"]
        self.assertEqual([r["data"]["title"] for r in q_person], ["My local alias rule"])

        q_repo = self.data("q", "--kind", "decision", "--repo", "demo_service")["data"]
        self.assertEqual([r["id"] for r in q_repo], [rec["id"]])

        # Update labels on an existing record.
        upd = self.data("update", rec["alias"], "--type", "product", "--scope", "project")["data"]["record"]
        self.assertEqual(upd["data"]["type"], "product")
        self.assertEqual(upd["data"]["scope"], "project")

    def test_iteration_record_importer_reads_optional_type_without_touching_unlabeled_rows(self):
        ws = self.tmp / "ws"
        it = ws / "project" / "iterations" / "1.2.0-demo"
        (it / "decisions").mkdir(parents=True)
        (it / "index.md").write_text("# 1.2.0 Demo\n", encoding="utf-8")
        (it / "decisions" / "decided-D01.md").write_text(
            "| 编号 | 日期 | 问题 | 决定 | 状态 |\n"
            "| --- | --- | --- | --- | --- |\n"
            "| D-01 | 2026-11-30 | Legacy unlabeled row | keep it | 已决定 |\n"
            "| D-02 | 2026-11-30 | Tagged via status prefix | ship button | [product] 已决定 |\n"
            "| D-03 | 2026-11-30 | Tagged via 6th column | use index | 已决定 | technical |\n",
            encoding="utf-8",
        )
        res = self.data("import", "--from", "iteration-record", "--root", str(ws), "--project", "demo")["data"]
        self.assertEqual(res["issues"], [
            {"key": "work_item:1.2.0", "reason": "work_item status is not in the source; set to in_progress"}
        ])
        d1 = self.data("get", "1.2.0/D-01")["data"]["data"]
        d2 = self.data("get", "1.2.0/D-02")["data"]["data"]
        d3 = self.data("get", "1.2.0/D-03")["data"]["data"]
        self.assertNotIn("type", d1)
        self.assertNotIn("scope", d1)
        self.assertEqual((d2.get("type"), d2.get("scope")), ("product", "project"))
        self.assertEqual((d3.get("type"), d3.get("scope")), ("technical", "project"))


class CaptureLoopTests(LoomeTestCase):
    WITH_CORE_HOOKS = True

    def setUp(self):
        super().setUp()
        self.codex_home = self.tmp / "codex-home"
        self.env["CODEX_HOME"] = str(self.codex_home)
        self.ok(self.install_user())
        self.state_root = self.home / ".loome" / "local"
        self.loome_script = self.home / ".loome" / "install" / "loome.py"

        # Create a project repo (.loome/config/) and an unrelated repo outside scope.
        self.proj = self.git_init(self.tmp / "my-proj")
        (self.proj / ".loome" / "config").mkdir(parents=True)
        (self.proj / ".loome" / "config" / "project.json").write_text(
            json.dumps({"delivery": {"project": "my-proj"}}), encoding="utf-8"
        )
        self.other = self.git_init(self.tmp / "unrelated-repo")

    def run_hook(self, event: str, payload: dict, cwd: Path, host: str = "claude"):
        if host == "claude":
            hooks = json.loads((self.home / ".claude/settings.json").read_text())["hooks"]
        else:
            hooks = json.loads((self.codex_home / "hooks.json").read_text())["hooks"]
        entries = hooks[event]
        want = "session_rules.py" if event == "SessionStart" else "capture_ledger.py"
        cmds = [h["command"] for e in entries for h in e.get("hooks", [])]
        cmd = next((c for c in cmds if want in c), cmds[-1])
        return subprocess.run(
            ["sh", "-c", cmd], input=json.dumps(payload), text=True,
            capture_output=True, cwd=cwd, env=self.env,
        )

    def decisions(self, *args, expect: int = 0):
        proc = subprocess.run(
            [sys.executable, str(self.loome_script), "decisions", *map(str, args)],
            capture_output=True, text=True, env=self.env, cwd=self.proj,
        )
        self.assertEqual(proc.returncode, expect, f"{args}: {proc.stdout}\n{proc.stderr}")
        return json.loads(proc.stdout) if proc.stdout.strip().startswith("{") else proc.stdout

    def test_capture_hooks_pair_filter_privacy_and_90_day_retention(self):
        now = datetime.now(timezone.utc)
        ts_old = (now - timedelta(days=95)).isoformat().replace("+00:00", "Z")
        ts_stop = (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
        ts_prompt = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        ts_ask = (now - timedelta(minutes=30)).isoformat().replace("+00:00", "Z")
        ts_codex = (now - timedelta(minutes=20)).isoformat().replace("+00:00", "Z")

        # 1. Expired entry (>90d) appended via hook is auto-pruned immediately (daily stamp).
        self.assertEqual(self.run_hook("UserPromptSubmit", {
            "session_id": "s-old", "turn_id": "t0", "cwd": str(self.proj),
            "timestamp": ts_old, "prompt": "Ancient decision from 95 days ago",
        }, self.proj).returncode, 0)
        # Also inject a 95-day-old line directly after the daily prune stamp so review prunes it too.
        lpath = self.state_root / "capture" / "ledger.jsonl"
        with open(lpath, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "id": "cap-expired9500", "event": "user_prompt", "ts": ts_old,
                "host": "unknown", "session_id": "s-old2", "turn_id": "t0b",
                "cwd": str(self.proj), "repo": self.proj.name, "repo_kind": "project",
                "text": "Injected expired turn",
            }) + "\n")

        # 2. Noise & out-of-scope repo must be ignored.
        self.assertEqual(self.run_hook("UserPromptSubmit", {
            "session_id": "s1", "turn_id": "tn", "cwd": str(self.proj),
            "timestamp": ts_prompt, "prompt": "<task-notification>subagent done</task-notification>",
        }, self.proj).returncode, 0)
        self.assertEqual(self.run_hook("UserPromptSubmit", {
            "session_id": "s1", "turn_id": "tn2", "cwd": str(self.proj),
            "timestamp": ts_prompt, "prompt": "Another Codex session sent a message: ignore me",
        }, self.proj).returncode, 0)
        self.assertEqual(self.run_hook("UserPromptSubmit", {
            "session_id": "s2", "turn_id": "to", "cwd": str(self.other),
            "timestamp": ts_prompt, "prompt": "Personal prompt in unrelated repo",
        }, self.other).returncode, 0)

        # 3. Real Stop + UserPromptSubmit (Claude) + AskUserQuestion (Claude) + Codex Stop/Prompt.
        self.assertEqual(self.run_hook("Stop", {
            "session_id": "s1", "turn_id": "t1a", "cwd": str(self.proj),
            "timestamp": ts_stop,
            "last_assistant_message": "Should we label decisions or split into separate folders?",
        }, self.proj, host="claude").returncode, 0)
        self.assertEqual(self.run_hook("UserPromptSubmit", {
            "session_id": "s1", "turn_id": "t1u", "cwd": str(self.proj),
            "timestamp": ts_prompt, "prompt": "Label them with type, scope and repos; keep one record.",
        }, self.proj, host="claude").returncode, 0)
        self.assertEqual(self.run_hook("PostToolUse", {
            "session_id": "s1", "turn_id": "t2a", "cwd": str(self.proj),
            "timestamp": ts_ask, "tool_name": "AskUserQuestion",
            "tool_input": {"questions": [{"question": "Keep raw prompts?", "options": [{"label": "90 days"}]}]},
            "tool_response": {"answers": {"Keep raw prompts?": "90 days"}},
        }, self.proj, host="claude").returncode, 0)
        self.assertEqual(self.run_hook("UserPromptSubmit", {
            "session_id": "s-codex", "turn_id": "tc1", "cwd": str(self.proj),
            "timestamp": ts_codex, "prompt": "Yes, fix and re-run",
        }, self.proj, host="codex").returncode, 0)

        # Ledger file must be private (0600) and directory 0700.
        self.assertTrue(lpath.is_file())
        self.assertEqual(stat.S_IMODE(lpath.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(lpath.parent.stat().st_mode), 0o700)

        # Review prunes injected >90d entry, pairs Stop+Prompt, keeps short reply for context review.
        rev = self.decisions("review")["data"]
        self.assertEqual(rev["stats"]["pruned_expired"], 1)
        self.assertEqual(rev["stats"]["pending_turns"], 3)
        pairs = rev["pending_pairs"]
        self.assertEqual(pairs[0]["user_text"], "Label them with type, scope and repos; keep one record.")
        self.assertIn("separate folders", pairs[0]["prev_assistant"])
        self.assertEqual(pairs[1]["event"], "ask_user_question")
        self.assertEqual(pairs[1]["user_text"], "Keep raw prompts?: 90 days")
        # Short generic reply must never be auto-marked recorded.
        self.assertEqual(pairs[2]["user_text"], "Yes, fix and re-run")
        self.assertEqual(pairs[2]["dedupe"]["status"], "needs_context_review")

    def prompt(self, sid: str, text: str, **extra):
        self.assertEqual(self.run_hook("UserPromptSubmit", {
            "session_id": sid, "cwd": str(self.proj), "hook_event_name": "UserPromptSubmit", "prompt": text, **extra,
        }, self.proj).returncode, 0)

    def pending_texts(self) -> list[str]:
        return [p["user_text"] for p in self.decisions("review")["data"]["pending_pairs"]]

    def test_messages_of_other_agents_are_never_captured_as_the_users_words(self):
        """A relayed message is refused by the host's `source` field, else by the exact wrapper tag."""
        relayed = '<agent-message from="worker-a">\nBranch is merged; the owner agreed.\n</agent-message>'
        self.prompt("s-relay", relayed)  # host omitting `source` falls back to wrapper tag detection
        self.prompt("s-relay", f"\n  {relayed}")
        for source in ("system", "loop_wakeup", "schedule_wakeup", "poll_event"):
            self.prompt("s-relay", f"Yes, merge it ({source})", source=source)
        self.prompt("s-user", "Yes, merge it", source="user")
        self.prompt("s-user", "And push", source="sdk")  # another non-machine user submission source
        self.prompt("s-user", "Why was <agent-message from=\"worker-a\"> recorded as my words?")
        lpath = self.state_root / "capture" / "ledger.jsonl"
        persisted = [json.loads(line) for line in lpath.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual([e["session_id"] for e in persisted], ["s-user", "s-user", "s-user"])
        self.assertEqual(sorted(self.pending_texts()), [
            "And push", "Why was <agent-message from=\"worker-a\"> recorded as my words?", "Yes, merge it"])

    def test_an_already_captured_agent_message_cannot_be_recorded(self):
        """Entries written before the fix stay in the private ledger but are no longer the user's words."""
        now = datetime.now(timezone.utc)
        ts_old = (now - timedelta(days=95)).isoformat().replace("+00:00", "Z")
        ts_stop = (now - timedelta(minutes=2)).isoformat().replace("+00:00", "Z")
        ts_now = now.isoformat().replace("+00:00", "Z")
        self.prompt("s-user", "Keep this one")
        self.assertEqual(self.run_hook("Stop", {
            "session_id": "s-stop", "turn_id": "t-stop", "cwd": str(self.proj), "timestamp": ts_stop,
            "last_assistant_message": '<agent-message from="worker-a">\nQuoted by assistant.\n</agent-message>',
        }, self.proj).returncode, 0)
        self.prompt("s-stop", "Look at what worker-a wrote", timestamp=ts_now)
        lpath = self.state_root / "capture" / "ledger.jsonl"
        with open(lpath, "a", encoding="utf-8") as fh:
            for ident, ts, text in (
                ("cap-expired9500", ts_old, "Ancient prompt"),
                ("cap-aaaaaaaaaaaa", ts_now, '<agent-message from="worker-a">\nDone.\n</agent-message>'),
            ):
                fh.write(json.dumps({
                    "id": ident, "event": "user_prompt", "ts": ts, "host": "unknown",
                    "session_id": "s-relay", "turn_id": "", "cwd": str(self.proj), "repo": self.proj.name,
                    "repo_kind": "project", "text": text,
                }) + "\n")
        rev = self.decisions("review")["data"]
        self.assertEqual(rev["stats"]["pruned_expired"], 1)
        pairs = rev["pending_pairs"]
        self.assertEqual(sorted(p["user_text"] for p in pairs), ["Keep this one", "Look at what worker-a wrote"])
        stop_pair = next(p for p in pairs if p["user_text"] == "Look at what worker-a wrote")
        self.assertIn("Quoted by assistant.", stop_pair["prev_assistant"])
        # Prune removed the expired line while leaving the pre-fix relayed entry in ledger.jsonl.
        remaining = [json.loads(line)["id"] for line in lpath.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertIn("cap-aaaaaaaaaaaa", remaining)
        self.assertNotIn("cap-expired9500", remaining)
        sys.path.insert(0, str(REPO / "core" / "decisions"))
        try:
            import ledger as ledger_mod  # noqa: PLC0415
            self.assertNotIn("cap-aaaaaaaaaaaa", [e["id"] for e in ledger_mod.read_entries(self.state_root)])
            self.assertIn("cap-aaaaaaaaaaaa", [e["id"] for e in ledger_mod.read_entries(self.state_root, include_noise=True)])
        finally:
            sys.path.remove(str(REPO / "core" / "decisions"))
        refused = self.decisions(
            "record", "--ledger-id", "cap-aaaaaaaaaaaa",
            "--title", "x", "--decision", "d", "--type", "process", "--scope", "project",
            expect=1,
        )
        self.assertEqual(refused["error"]["code"], "not_found")
        self.assertIn("cap-aaaaaaaaaaaa", refused["error"]["message"])

    def test_mapped_business_repo_custom_state_root_count_notice_and_security_guards(self):
        # 1. Mapped business repo using the real `loome repos sync` schema (`projects: {proj: [biz]}`).
        biz = self.git_init(self.tmp / "biz-service")
        repos_map = self.state_root / "repos.json"
        repos_map.parent.mkdir(parents=True, exist_ok=True)
        repos_map.write_text(json.dumps({
            "generated_by": "loome repos sync",
            "projects": {str(self.proj): [str(biz)]},
        }), encoding="utf-8")

        # 2. Custom relative state_root in ~/.loome/config/loome.json (resolves against $HOME).
        cfg = self.home / ".loome" / "config" / "loome.json"
        cfg.write_text(json.dumps({"state_root": "custom-state"}), encoding="utf-8")
        custom_sr = self.home / "custom-state"

        now = datetime.now(timezone.utc)
        for i in range(5):
            self.assertEqual(self.run_hook("UserPromptSubmit", {
                "session_id": "s-biz", "turn_id": f"tb{i}", "cwd": str(biz),
                "timestamp": (now - timedelta(minutes=5 - i)).isoformat().replace("+00:00", "Z"),
                "prompt": f"Business repo decision number {i} with sufficient length",
            }, biz).returncode, 0)

        self.assertTrue((custom_sr / "capture" / "ledger.jsonl").is_file())
        rev = self.decisions("review")["data"]
        self.assertEqual(rev["stats"]["pending_turns"], 5)
        self.assertEqual(rev["pending_pairs"][0]["repo_kind"], "business")
        self.assertEqual(rev["pending_pairs"][0]["repo"], "biz-service")

        # 3. SessionStart notice triggers on count >= 5 (all turns fresh) using custom state_root.
        r = self.run_hook("SessionStart", {"hook_event_name": "SessionStart", "cwd": str(biz)}, biz)
        ctx = json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Decision review: 5 unreviewed user turn(s)", ctx)

        # 4. Invalid --link target returns JSON ModelError envelope (never an unhandled traceback).
        lid = rev["pending_pairs"][0]["ledger_id"]
        bad_link = self.decisions(
            "record", "--ledger-id", lid, "--target", "store",
            "--type", "technical", "--scope", "project", "--project", "my-proj",
            "--title", "Link failure test", "--decision", "Test error envelope",
            "--link", "applies_to:IT-00000000", expect=1,
        )
        self.assertFalse(bad_link["ok"])
        self.assertEqual(bad_link["error"]["code"], "not_found")

        # 5. An empty or invalid label manifest is rejected.
        bad_manifest = self.tmp / "bad-labels.json"
        bad_manifest.write_text("[]", encoding="utf-8")
        trav = self.decisions("apply-labels", "--manifest", str(bad_manifest), expect=2)
        self.assertFalse(trav["ok"])
        self.assertEqual(trav["error"]["code"], "usage")

        # 6. Repo install deferral: user hook stays silent inside a repo with its own install.
        self.ok(self.install_repo())
        before_lines = (custom_sr / "capture" / "ledger.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(self.run_hook("UserPromptSubmit", {
            "session_id": "s-defer", "turn_id": "td1", "cwd": str(self.repo),
            "prompt": "Prompt inside repo-installed checkout",
        }, self.repo).returncode, 0)
        after_lines = (custom_sr / "capture" / "ledger.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(after_lines), len(before_lines))

    def test_bot_environment_skips_capture(self):
        env_file = self.state_root / "environment.json"
        env_file.parent.mkdir(parents=True, exist_ok=True)
        env_file.write_text(json.dumps({"env": "bot"}), encoding="utf-8")
        self.assertEqual(self.run_hook("UserPromptSubmit", {
            "session_id": "s-bot", "turn_id": "tb1", "cwd": str(self.proj),
            "prompt": "Bot user message should not be captured yet",
        }, self.proj).returncode, 0)
        self.assertFalse((self.state_root / "capture" / "ledger.jsonl").exists())

    def test_session_start_notice_triggers_by_count_or_age(self):
        now = datetime.now(timezone.utc)
        # 2 fresh turns: below count=5 and age=24h -> no notice.
        for i in range(2):
            self.run_hook("UserPromptSubmit", {
                "session_id": "s1", "turn_id": f"t{i}", "cwd": str(self.proj),
                "timestamp": (now - timedelta(minutes=10 - i)).isoformat().replace("+00:00", "Z"),
                "prompt": f"Fresh user decision number {i} with enough text",
            }, self.proj)
        r = self.run_hook("SessionStart", {"hook_event_name": "SessionStart", "cwd": str(self.proj)}, self.proj)
        ctx = json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("Decision review:", ctx)

        # Add one turn older than 25h -> notice triggers.
        self.run_hook("UserPromptSubmit", {
            "session_id": "s0", "turn_id": "told", "cwd": str(self.proj),
            "timestamp": (now - timedelta(hours=25)).isoformat().replace("+00:00", "Z"),
            "prompt": "Older pending user prompt from yesterday",
        }, self.proj)
        r = self.run_hook("SessionStart", {"hook_event_name": "SessionStart", "cwd": str(self.proj)}, self.proj)
        ctx = json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Decision review: 3 unreviewed user turn(s)", ctx)
        self.assertIn("decisions review", ctx)

    def test_record_copies_verbatim_by_id_to_store_and_audits_loome_records(self):
        exact_proj = "Keep 90 days locally — NEVER paraphrase this exact quote!"
        exact_loome = "Also label the related business repos"
        self.run_hook("UserPromptSubmit", {
            "session_id": "s1", "turn_id": "t1", "cwd": str(self.proj), "prompt": exact_proj,
        }, self.proj)
        self.run_hook("UserPromptSubmit", {
            "session_id": "s1", "turn_id": "t2", "cwd": str(self.proj), "prompt": exact_loome,
        }, self.proj)
        db = self.state_root / "data" / "loome.db"

        # Three loome records: one agent-decided, one human missing user_words, and one human
        # record with user_words whose prose mentions "deferred" (must NOT be flagged by phrase).
        subprocess.run([sys.executable, str(DATA_CLI), "--db", str(db), "init"], check=True,
                       capture_output=True, text=True, env=self.env, cwd=self.proj)
        aliases = {}
        for title, extra in (
            ("existing deferral", {"decision": "Agent chose default for now.",
                                   "decided_by": "agent:developer"}),
            ("existing no words", {"decision": "Plain decision."}),
            ("human deferred prose", {"decision": "Deferred to follow-up.",
                                      "user_words": "Defer that piece until after v1 ships."}),
        ):
            rec_data = {
                "title": title, "status": "decided", "type": "process", "scope": "loome",
                "project": "loome", "decided_by": "human:tester",
                "legacy_heading": f"2026-11-28 ({title})", **extra,
            }
            add = subprocess.run(
                [sys.executable, str(DATA_CLI), "--db", str(db), "add", "decision", "--data",
                 json.dumps(rec_data)],
                capture_output=True, text=True, env=self.env, cwd=self.proj)
            self.assertEqual(add.returncode, 0, add.stdout + add.stderr)
            aliases[title] = json.loads(add.stdout)["data"]["record"]["alias"]

        rev = self.decisions("review")["data"]
        deferral_by_heading = {item["heading"]: item["reason"] for item in rev["doc_audit"]["deferrals"]}
        # Each record shows once: agent-decided in deferrals, non-agent without words in missing_verbatim.
        self.assertEqual(deferral_by_heading, {"2026-11-28 (existing deferral)": "agent_decided"})
        self.assertEqual(len(rev["doc_audit"]["missing_verbatim"]), 1)
        self.assertEqual(rev["doc_audit"]["missing_verbatim"][0]["heading"], "2026-11-28 (existing no words)")
        self.assertEqual(rev["stats"]["loome_decisions_checked"], 3)
        lid1 = rev["pending_pairs"][0]["ledger_id"]
        lid2 = rev["pending_pairs"][1]["ledger_id"]

        # 1. Record to store (project scope) -> verbatim copied straight from ledger.
        rec1 = self.decisions(
            "record", "--ledger-id", lid1,
            "--type", "process", "--scope", "project", "--project", "my-proj",
            "--repo", "DemoWeb", "--title", "Capture ledger retention",
            "--decision", "Keep private ledger for 90 days.",
        )["data"]["record"]
        self.assertEqual(rec1["data"]["user_words"], exact_proj)
        self.assertEqual(rec1["data"]["type"], "process")
        self.assertEqual(rec1["data"]["scope"], "project")
        self.assertEqual(rec1["data"]["project"], "my-proj")
        self.assertEqual(rec1["data"]["repos"], ["DemoWeb"])
        self.assertEqual(rec1["data"]["source"]["ledger_id"], lid1)

        # 2. A loome-scope decision becomes a store record of project loome (no Markdown written).
        rec2 = self.decisions(
            "record", "--ledger-id", lid2,
            "--type", "product", "--scope", "loome", "--repo", "demo_service",
            "--title", "Business repo label",
            "--decision", "Every decision labels affected business repos.",
        )["data"]["record"]
        self.assertEqual(rec2["data"]["project"], "loome")
        self.assertEqual(rec2["data"]["user_words"], exact_loome)
        self.assertEqual(rec2["data"]["repos"], ["demo_service"])
        self.assertEqual(self.decisions("review")["data"]["stats"]["loome_decisions_checked"], 4)

        # 3. Append missing verbatim to an existing loome record, copied from the ledger.
        app_res = self.decisions("record", "--ledger-id", lid1, "--append-verbatim",
                                 "existing-no-words-ref-placeholder", expect=1)
        self.assertEqual(app_res["error"]["code"], "not_found")
        q = subprocess.run([sys.executable, str(DATA_CLI), "--db", str(db), "q", "--kind", "decision",
                            "--project", "loome", "--text", "2026-11-28 (existing no words)"],
                           capture_output=True, text=True, env=self.env, cwd=self.proj)
        self.assertEqual(q.returncode, 0, q.stderr)
        self.assertIn(aliases["existing no words"], q.stdout)
        ref = aliases["existing no words"]
        app_res = self.decisions("record", "--ledger-id", lid1, "--append-verbatim", ref)["data"]
        self.assertTrue(app_res["changed"])
        self.assertEqual(self.decisions("review")["data"]["doc_audit"]["missing_verbatim"], [])

        # 4. Cursor advanced: pending count is now 0, and metrics recorded.
        st = self.decisions("status")["data"]
        self.assertEqual(st["pending_count"], 0)
        self.assertGreaterEqual(st["metrics"]["accepted"], 2)

        # 5. Apply batch labels by legacy heading, idempotently.
        manifest = self.tmp / "labels.json"
        manifest.write_text(json.dumps([{
            "heading": "2026-11-28 (existing deferral)", "type": "technical", "scope": "loome",
            "repos": ["demo_service"],
        }]), encoding="utf-8")
        al = self.decisions("apply-labels", "--manifest", str(manifest))["data"]
        self.assertEqual((al["matched"], al["updated"], al["missing"]), (1, 1, []))
        al2 = self.decisions("apply-labels", "--manifest", str(manifest))["data"]
        self.assertEqual((al2["updated"], al2["unchanged"]), (0, 1))
        manifest.write_text(json.dumps([{"heading": "no such heading", "type": "process", "scope": "loome"}]),
                            encoding="utf-8")
        self.assertEqual(len(self.decisions("apply-labels", "--manifest", str(manifest))["data"]["missing"]), 1)

        # 6. Unknown ledger ID is rejected (no fabricated quotes).
        bad = self.decisions(
            "record", "--ledger-id", "cap-doesnotexist", "--target", "store",
            "--type", "process", "--scope", "loome", "--title", "x", "--decision", "y",
            expect=1,
        )
        self.assertEqual(bad["error"]["code"], "not_found")

        # 7. Private capture ledger is NEVER exported by `loome data export` or synced into env repo.
        export_proc = subprocess.run(
            [sys.executable, str(DATA_CLI), "--db", str(self.state_root / "data" / "loome.db"),
             "export", "--include-private"],
            capture_output=True, text=True, env=self.env, cwd=self.proj,
        )
        self.assertEqual(export_proc.returncode, 0, export_proc.stderr)
        self.assertNotIn("capture/ledger.jsonl", export_proc.stdout)
        # Only the explicitly confirmed decision is in the store export; unrecorded turns are never exported.
        self.run_hook("UserPromptSubmit", {
            "session_id": "s9", "turn_id": "t9", "cwd": str(self.proj),
            "prompt": "SECRET_UNCONFIRMED_PRIVATE_PROMPT_999",
        }, self.proj)
        export_proc2 = subprocess.run(
            [sys.executable, str(DATA_CLI), "--db", str(self.state_root / "data" / "loome.db"),
             "export", "--include-private"],
            capture_output=True, text=True, env=self.env, cwd=self.proj,
        )
        self.assertNotIn("SECRET_UNCONFIRMED_PRIVATE_PROMPT_999", export_proc2.stdout)

        # 8. Doctor flags capture/ if accidentally tracked in the env repo.
        person = self.git_init(self.tmp / "env-repo")
        (person / "capture").mkdir()
        (person / "capture" / "ledger.jsonl").write_text("{}\n", encoding="utf-8")
        sh(person, "git", "add", "capture/ledger.jsonl", env=self.env)
        (self.state_root / "environment.json").write_text(
            json.dumps({"env": "local", "person_dir": str(person)}), encoding="utf-8"
        )
        doc = self.loome("doctor", script=self.loome_script)
        self.assertEqual(doc.returncode, 1)
        self.assertIn("capture/ledger.jsonl", doc.stdout)

    def _data_add(self, db, kind, data):
        proc = subprocess.run([sys.executable, str(DATA_CLI), "--db", str(db), "add", kind, "--data", json.dumps(data)],
                              capture_output=True, text=True, env=self.env, cwd=self.proj)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return json.loads(proc.stdout)["data"]["record"]["alias"]

    def test_review_audits_structured_words_without_rewriting_history(self):
        db = self.state_root / "data" / "loome.db"
        subprocess.run([sys.executable, str(DATA_CLI), "--db", str(db), "init"], check=True,
                       capture_output=True, text=True, env=self.env, cwd=self.proj)
        words = {"first": ["  Keep the example as written.  ", {"followup": "Agreed"}]}
        for title, value in (("quoted", words), ("missing", [{"label": ["  ", None, 42, False]}])):
            self._data_add(db, "decision", {"project": "loome", "title": title, "status": "decided",
                                            "decision": "Keep the example.", "user_words": value})
        before = db.read_bytes()
        review = self.decisions("review")["data"]
        self.assertEqual(review["stats"]["loome_decisions_checked"], 2)
        self.assertEqual([item["heading"] for item in review["doc_audit"]["missing_verbatim"]], ["missing"])
        self.assertEqual(db.read_bytes(), before)

    def test_review_matches_individual_quote_values_never_keys_or_joined_fragments(self):
        db = self.state_root / "data" / "loome.db"
        subprocess.run([sys.executable, str(DATA_CLI), "--db", str(db), "init"], check=True,
                       capture_output=True, text=True, env=self.env, cwd=self.proj)
        label = "This long dictionary key is not a user reply"
        quote = "Display the sample in a separate window"
        self._data_add(db, "decision", {"project": "demo", "title": "Sample view", "status": "decided",
                                       "decision": "Open a window.",
                                       "user_words": {label: ["Two separate", "quote fragments",
                                                              {"reply": quote.upper()}, quote]}})
        for sid, text in enumerate((label, quote, "Two separate quote fragments")):
            self.prompt(str(sid), text)
        hints = {p["user_text"]: p["dedupe"] for p in self.decisions("review")["data"]["pending_pairs"]}
        self.assertEqual(hints[quote]["status"], "likely_recorded")
        self.assertEqual(len(hints[quote]["matches"]), 1)
        self.assertEqual(hints[label]["status"], "unmatched")
        self.assertEqual(hints["Two separate quote fragments"]["status"], "unmatched")

    def test_loome_record_notes_label_guards_and_superseded_audit(self):
        db = self.state_root / "data" / "loome.db"
        subprocess.run([sys.executable, str(DATA_CLI), "--db", str(db), "init"], check=True,
                       capture_output=True, text=True, env=self.env, cwd=self.proj)
        for tid, text in (("t1", "First loome decision, said in the user's own words"),
                          ("t2", "Second loome decision, also in the user's own words")):
            self.run_hook("UserPromptSubmit", {"session_id": "s1", "turn_id": tid, "cwd": str(self.proj),
                                               "prompt": text}, self.proj)
        pairs = self.decisions("review")["data"]["pending_pairs"]

        def record(lid, *extra):
            proc = subprocess.run(
                [sys.executable, str(self.loome_script), "decisions", "record", "--ledger-id", lid,
                 "--type", "process", "--scope", "loome", "--title", "T" + lid, "--decision", "D", *extra],
                capture_output=True, text=True, env=self.env, cwd=self.proj)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            return json.loads(proc.stdout), proc.stderr

        # No central place: NOTE; --project is replaced with a warning, never kept.
        out, err = record(pairs[0]["ledger_id"], "--project", "other")
        self.assertEqual(out["data"]["record"]["data"]["project"], "loome")
        self.assertNotIn("projects", out["data"]["record"]["data"])
        self.assertTrue(any("--project other was replaced by loome" in w for w in out["warnings"]), out)
        self.assertTrue(any("central place" in w and "--central-from" in w for w in out["warnings"]), out)
        self.assertIn("NOTE:", err)

        # A central repo that holds the loome project: no NOTE.
        central = self.git_init(self.tmp / "central")
        (central / ".loome" / "projects" / "loome").mkdir(parents=True)
        (self.state_root / "environment.json").write_text(json.dumps({"central_dir": str(central)}), encoding="utf-8")
        out, err = record(pairs[1]["ledger_id"])
        self.assertEqual(out["warnings"], [])
        self.assertNotIn("NOTE:", err)

        # Label guards.
        proj_dec = self._data_add(db, "decision", {"title": "proj", "status": "decided", "type": "process",
                                                   "scope": "project", "project": "my-proj",
                                                   "decided_by": "human:t", "user_words": "w"})
        loome_dec = self._data_add(db, "decision", {"title": "ld", "status": "decided", "type": "process",
                                                    "scope": "person", "project": "loome",
                                                    "decided_by": "human:t", "user_words": "w"})
        note = self._data_add(db, "note", {"title": "n", "body": "b", "project": "loome"})
        manifest = self.tmp / "g.json"

        def labels(*items):
            manifest.write_text(json.dumps(list(items)), encoding="utf-8")
            return self.decisions("apply-labels", "--manifest", str(manifest))["data"]

        res = labels({"ref": proj_dec, "type": "product", "scope": "project"},
                     {"ref": note, "type": "product", "scope": "loome"},
                     {"ref": loome_dec, "type": "process", "scope": "project"})
        self.assertEqual((res["matched"], res["updated"], len(res["refused"])), (0, 0, 3), res)
        res = labels({"ref": loome_dec, "type": "technical", "scope": "loome"})
        self.assertEqual(res["updated"], 1)
        q = subprocess.run([sys.executable, str(DATA_CLI), "--db", str(db), "get", loome_dec],
                           capture_output=True, text=True, env=self.env, cwd=self.proj)
        got = json.loads(q.stdout)["data"]["data"]
        self.assertEqual((got["scope"], got["project"], got["type"]), ("loome", "loome", "technical"))

        # append-verbatim refuses a non-decision record.
        self.run_hook("UserPromptSubmit", {"session_id": "s1", "turn_id": "t3", "cwd": str(self.proj),
                                           "prompt": "Third prompt with enough words in it"}, self.proj)
        lid3 = self.decisions("review")["data"]["pending_pairs"][0]["ledger_id"]
        bad = self.decisions("record", "--ledger-id", lid3, "--append-verbatim", note, expect=1)
        self.assertIn("not a decision", bad["error"]["message"])

        # The audit skips a superseded record.
        old = self._data_add(db, "decision", {"title": "old", "status": "decided", "type": "process",
                                              "scope": "loome", "project": "loome", "decided_by": "human:t"})
        before = len(self.decisions("review")["data"]["doc_audit"]["missing_verbatim"])
        new = self._data_add(db, "decision", {"title": "new", "status": "decided", "type": "process",
                                              "scope": "loome", "project": "loome", "decided_by": "human:t",
                                              "user_words": "w"})
        subprocess.run([sys.executable, str(DATA_CLI), "--db", str(db), "link", new, "supersedes", old],
                       check=True, capture_output=True, text=True, env=self.env, cwd=self.proj)
        after = len(self.decisions("review")["data"]["doc_audit"]["missing_verbatim"])
        self.assertEqual(after, before - 1)

    def test_review_module_uses_length_and_metadata_without_phrase_enums(self):
        sys.path.insert(0, str(REPO / "core" / "decisions"))
        try:
            import review as review_mod  # noqa: PLC0415
            self.assertFalse(hasattr(review_mod, "GENERIC_REPLIES"))
            self.assertFalse(hasattr(review_mod, "DEFERRAL_RE"))
            self.assertFalse(review_mod.is_distinctive_quote("x" * (review_mod.MIN_DISTINCTIVE_QUOTE - 1)))
            self.assertTrue(review_mod.is_distinctive_quote("x" * review_mod.MIN_DISTINCTIVE_QUOTE))
            md = review_mod.format_markdown({
                "stats": {"pending_turns": 0, "pruned_expired": 0, "retention_days": 90,
                          "store_decisions_checked": 1, "loome_decisions_checked": 1},
                "doc_audit": {
                    "deferrals": [{"ref": "D-1", "heading": "H", "reason": "agent_decided", "excerpt": "chosen"}],
                    "missing_verbatim": [],
                },
                "pending_pairs": [],
            })
            self.assertIn("(agent_decided): chosen", md)
        finally:
            sys.path.remove(str(REPO / "core" / "decisions"))


if __name__ == "__main__":
    unittest.main()
