"""Tests for decision ledger and feedback/telemetry denoising (WI-89f2817d).

Uses isolated temporary directories, fake HOME/CODEX_HOME, and temp git repos only.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
for _p in (
    REPO,
    REPO / "core" / "decisions",
    REPO / "core" / "hooks",
    REPO / "core" / "delivery-workflow",
    REPO / "adapters" / "antigravity",
):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import capture_ledger  # noqa: E402
import data as data_mod  # noqa: E402
import feedback as feedback_mod  # noqa: E402
import feedback_trigger  # noqa: E402
import hook_bridge  # noqa: E402
import ledger as ledger_mod  # noqa: E402
import loome_decisions  # noqa: E402
import session_rules  # noqa: E402
import signals as signals_mod  # noqa: E402
import telemetry_triage  # noqa: E402
import work_items as work_items_mod  # noqa: E402


def _git_init(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=path, check=True)
    (path / "README.md").write_text("# demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True)
    return path


class DecisionLedgerDenoisingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-wi89f-ledger-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.codex_home = self.home / ".codex"
        self.codex_home.mkdir()
        self.sr = self.tmp / "state"
        self.sr.mkdir()
        patcher = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "CODEX_HOME": str(self.codex_home),
                "LOOME_STATE_ROOT": str(self.sr),
            },
            clear=False,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.proj = _git_init(self.tmp / "proj")
        (self.proj / ".loome" / "config").mkdir(parents=True)
        (self.proj / ".loome" / "config" / "project.json").write_text(
            json.dumps({"delivery": {"project": "demo"}}), encoding="utf-8"
        )
        self.wt = self.tmp / "autopilot" / "worktrees" / "proj-WI-12345678"
        _git_init(self.wt)
        (self.wt / ".loome" / "config").mkdir(parents=True)
        (self.wt / ".loome" / "config" / "project.json").write_text(
            json.dumps({"delivery": {"project": "demo"}}), encoding="utf-8"
        )

    def test_capture_persists_source_and_filters_machine_and_autopilot_prompts(self) -> None:
        ok = capture_ledger.handle(
            "prompt",
            {
                "cwd": str(self.proj),
                "session_id": "s1",
                "turn_id": "t1",
                "source": "user",
                "prompt": "Keep the existing API contract unchanged.",
            },
            state_root=self.sr,
        )
        self.assertTrue(ok)

        for src in ("system", "loop_wakeup", "schedule_wakeup", "poll_event", "autopilot", "auto_continue", "subagent"):
            self.assertFalse(
                capture_ledger.handle(
                    "prompt",
                    {"cwd": str(self.proj), "session_id": "s1", "source": src, "prompt": "Proceed automatically."},
                    state_root=self.sr,
                ),
                src,
            )

        for text in (
            "<t3_code_instructions>\ninternal\n</t3_code_instructions>",
            'Implement this ready work item up to "branch ready, not pushed".\n\nItem: WI-1',
            "Reproduce this reported bug. Do not fix it.\n\nItem: WI-2",
            "Your previous process stopped unexpectedly. Run `git status`.",
            "Automatic continuation (1/3): this run is not being sent for H4 acceptance yet.",
            '<USER_REQUEST>\nImplement this ready work item up to "branch ready, not pushed".\n</USER_REQUEST>',
        ):
            self.assertFalse(
                capture_ledger.handle(
                    "prompt",
                    {"cwd": str(self.proj), "session_id": "s1", "prompt": text},
                    state_root=self.sr,
                ),
                text[:40],
            )

        self.assertFalse(
            capture_ledger.handle(
                "prompt",
                {"cwd": str(self.wt), "session_id": "s-wt", "prompt": "Fix the bug in module X."},
                state_root=self.sr,
            )
        )

        entries = ledger_mod.read_entries(self.sr, include_noise=True)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["source"], "user")
        self.assertEqual(entries[0]["text"], "Keep the existing API contract unchanged.")

    def test_antigravity_hook_bridge_forwards_source_to_capture_ledger(self) -> None:
        user_inner, _ = hook_bridge.to_loome_input(
            "user_prompt_submit",
            {
                "cwd": str(self.proj),
                "conversationId": "c1",
                "source": "user",
                "invocationNum": 0,
                "executionNum": 0,
                "continuationActive": False,
                "lastUserInput": "<USER_REQUEST>Use WAL mode for SQLite.</USER_REQUEST>",
            },
        )
        self.assertEqual(user_inner.get("source"), "user")
        self.assertTrue(capture_ledger.handle("prompt", user_inner, state_root=self.sr))

        mach_inner, _ = hook_bridge.to_loome_input(
            "user_prompt_submit",
            {
                "cwd": str(self.proj),
                "conversationId": "c2",
                "source": "autopilot",
                "invocationNum": 0,
                "executionNum": 0,
                "continuationActive": False,
                "lastUserInput": "<USER_REQUEST>Proceed automatically.</USER_REQUEST>",
            },
        )
        self.assertEqual(mach_inner.get("source"), "autopilot")
        self.assertFalse(capture_ledger.handle("prompt", mach_inner, state_root=self.sr))

        entries = ledger_mod.read_entries(self.sr, include_noise=True)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["source"], "user")
        self.assertEqual(entries[0]["text"], "Use WAL mode for SQLite.")

    def test_mark_noise_reviewed_dry_run_and_apply_preserve_real_turns(self) -> None:
        now = ledger_mod.iso_now()
        rows = [
            {"id": "cap-real0001", "event": "user_prompt", "ts": now, "cwd": str(self.proj),
             "repo": "proj", "repo_kind": "project", "source": "user", "text": "Use SQLite WAL mode."},
            {"id": "cap-mach0001", "event": "user_prompt", "ts": now, "cwd": str(self.proj),
             "repo": "proj", "repo_kind": "project", "source": "autopilot", "text": "Run next task."},
            {"id": "cap-wt000001", "event": "user_prompt", "ts": now, "cwd": str(self.wt),
             "repo": "proj-WI-1", "repo_kind": "project", "text": "Do the work item."},
            {"id": "cap-pref0001", "event": "user_prompt", "ts": now, "cwd": str(self.proj),
             "repo": "proj", "repo_kind": "project", "text": "<t3_code_instructions>x</t3_code_instructions>"},
        ]
        for row in rows:
            ledger_mod.append_entry(self.sr, row)

        dry = ledger_mod.mark_noise_reviewed(self.sr, dry_run=True)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["matched"], 3)
        self.assertEqual(dry["marked_count"], 0)
        self.assertEqual(dry["reasons"], {"machine_source": 1, "autopilot_worktree": 1, "noise_prefix": 1})
        self.assertEqual(ledger_mod.load_cursor(self.sr)["reviewed_ids"], [])

        applied = ledger_mod.mark_noise_reviewed(self.sr, dry_run=False)
        self.assertFalse(applied["dry_run"])
        self.assertEqual(applied["marked_count"], 3)
        reviewed = set(ledger_mod.load_cursor(self.sr)["reviewed_ids"])
        self.assertEqual(reviewed, {"cap-mach0001", "cap-wt000001", "cap-pref0001"})

        self.assertEqual(len(ledger_mod.read_entries(self.sr, include_noise=True)), 4)
        self.assertEqual([e["id"] for e in ledger_mod.read_entries(self.sr, include_noise=False)], ["cap-real0001"])
        self.assertEqual(loome_decisions.main(["mark-noise", "--state-root", str(self.sr), "--dry-run"]), 0)

    def test_ask_user_question_machine_source_and_worktree_are_filtered(self) -> None:
        self.assertFalse(
            capture_ledger.handle(
                "ask",
                {
                    "cwd": str(self.proj),
                    "session_id": "s-ask",
                    "tool_name": "AskUserQuestion",
                    "source": "autopilot",
                    "tool_response": {"answers": {"Proceed?": "Yes"}},
                },
                state_root=self.sr,
            )
        )
        self.assertTrue(
            capture_ledger.handle(
                "ask",
                {
                    "cwd": str(self.proj),
                    "session_id": "s-ask",
                    "tool_name": "AskUserQuestion",
                    "source": "user",
                    "tool_response": {"answers": {"Keep?": "Yes"}},
                },
                state_root=self.sr,
            )
        )
        now = ledger_mod.iso_now()
        ledger_mod.append_entry(self.sr, {
            "id": "cap-askwt001", "event": "ask_user_question", "ts": now, "cwd": str(self.wt),
            "repo": "proj-WI-1", "repo_kind": "project", "text": "Proceed?: Yes",
        })
        ledger_mod.append_entry(self.sr, {
            "id": "cap-asksrc01", "event": "ask_user_question", "ts": now, "cwd": str(self.proj),
            "repo": "proj", "repo_kind": "project", "source": "system", "text": "Continue?: Yes",
        })
        ledger_mod.append_entry(self.sr, {
            "id": "cap-asknoi01", "event": "ask_user_question", "ts": now, "cwd": str(self.proj),
            "repo": "proj", "repo_kind": "project", "text": "<task-notification>done</task-notification>",
        })
        kept = ledger_mod.read_entries(self.sr, include_noise=False)
        self.assertEqual([e["event"] for e in kept], ["ask_user_question"])
        self.assertEqual([e["text"] for e in kept], ["Keep?: Yes"])


class FeedbackAndTelemetryDenoisingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-wi89f-fb-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.sr = self.tmp / "state"
        self.sr.mkdir()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.codex_home = self.home / ".codex"
        self.codex_home.mkdir()
        patcher = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "CODEX_HOME": str(self.codex_home),
                "LOOME_STATE_ROOT": str(self.sr),
            },
            clear=False,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.user_root = self.home / ".loome"
        (self.user_root / "local").mkdir(parents=True)
        (self.user_root / "local" / "environment.json").write_text(
            json.dumps({"delivery": {"pipeline": {"sessions": True}}}), encoding="utf-8"
        )
        self.main_repo = _git_init(self.tmp / "main-repo")
        (self.main_repo / ".loome" / "config").mkdir(parents=True)
        (self.main_repo / ".loome" / "config" / "project.json").write_text(
            json.dumps({"delivery": {"project": "demo", "pipeline": {"preset": "full@1"}}}),
            encoding="utf-8",
        )
        self.linked_wt = self.tmp / "linked-wt"
        subprocess.run(
            ["git", "-C", str(self.main_repo), "worktree", "add", "-q", "-b", "feat/wt", str(self.linked_wt), "main"],
            check=True,
        )
        (self.linked_wt / ".loome" / "config").mkdir(parents=True, exist_ok=True)
        (self.linked_wt / ".loome" / "config" / "project.json").write_text(
            json.dumps({"delivery": {"project": "demo", "pipeline": {"preset": "full@1"}}}),
            encoding="utf-8",
        )
        self.db_path = self.tmp / "store"
        self.db = data_mod.Data(str(self.db_path))
        self.db.ensure()

    def test_canonical_project_key_and_linked_worktree_trigger_chain(self) -> None:
        self.assertEqual(
            signals_mod.resolve_canonical_repo_root(self.linked_wt),
            self.main_repo.resolve(),
        )
        conf_wt = SimpleNamespace(root=self.linked_wt, project="demo")
        conf_main = SimpleNamespace(root=self.main_repo, project="demo")
        self.assertEqual(feedback_mod._project_key(conf_wt), feedback_mod._project_key(conf_main))

        auto_wt = self.tmp / "autopilot" / "worktrees" / "demo-WI-99"
        _git_init(auto_wt)
        self.assertEqual(feedback_mod._project_key(SimpleNamespace(root=auto_wt, project="demo")), "project:demo")
        self.assertIsNone(feedback_trigger.decide(str(auto_wt), core=REPO / "core", user_root=self.user_root))

        # Full chain: decide() -> start_if_due() -> _spawn() hashes canonical main repo root for .status.json.
        plan = feedback_trigger.decide(str(self.linked_wt), core=REPO / "core", user_root=self.user_root)
        self.assertIsNotNone(plan)
        self.assertEqual(plan["project"], str(self.main_repo.resolve()))
        want_tag = hashlib.sha256(str(self.main_repo.resolve()).encode("utf-8")).hexdigest()[:16]
        with mock.patch.object(feedback_trigger.subprocess, "Popen") as popen:
            res = feedback_trigger.start_if_due(plan, self.sr, now=1_000_000.0)
        self.assertEqual(res, "started")
        popen.assert_called_once()
        cmd = popen.call_args.args[0]
        status_arg = cmd[cmd.index("--run") + 1]
        self.assertEqual(Path(status_arg).name, f"trigger-{want_tag}.status.json")
        self.assertTrue((self.sr / "feedback" / f"trigger-{want_tag}.lock").is_file())
        self.assertTrue((self.sr / "feedback" / f"trigger-{want_tag}.json").is_file())

    def test_prune_trigger_files_removes_stale_unlocked_only_and_skips_symlinks(self) -> None:
        fdir = self.sr / "feedback"
        fdir.mkdir(parents=True, mode=0o700)
        now_dt = dt.datetime.now(dt.timezone.utc)
        now = now_dt.timestamp()
        old = now - 10 * 86_400

        stale_files = [
            fdir / "trigger-0000000000000001.lock",
            fdir / "trigger-0000000000000001.json",
            fdir / "trigger-0000000000000001.status.json",
        ]
        fresh_files = [
            fdir / "trigger-0000000000000002.lock",
            fdir / "trigger-0000000000000002.json",
        ]
        locked_files = [
            fdir / "trigger-0000000000000003.lock",
            fdir / "trigger-0000000000000003.json",
        ]
        sym_target = self.tmp / "target.json"
        sym_target.write_text("{}\n", encoding="utf-8")
        sym_file = fdir / "trigger-0000000000000004.json"
        sym_file.symlink_to(sym_target)

        for p in stale_files + locked_files:
            p.write_text("{}\n", encoding="utf-8")
            os.utime(p, (old, old))
        for p in fresh_files:
            p.write_text("{}\n", encoding="utf-8")
            os.utime(p, (now, now))

        fd = os.open(str(locked_files[0]), os.O_RDWR)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        res = signals_mod.prune_trigger_files(self.sr, max_age_days=7, now_dt=now_dt)
        self.assertEqual(res["removed_files"], 3)
        self.assertTrue(all(not p.exists() for p in stale_files))
        self.assertTrue(all(p.exists() for p in fresh_files))
        self.assertTrue(all(p.exists() for p in locked_files))
        self.assertTrue(sym_target.exists())

    def test_tool_error_strips_created_at_timestamp_preserving_redaction(self) -> None:
        a = signals_mod.validate_event({
            "at": "2026-12-25T00:00:00Z",
            "kind": "tool_error",
            "session": "s1",
            "features": {"tool": "Bash", "error_class": "tool_error", "command_head": "python3 foo.py"},
            "detail": "Bash: Exit code 1 Created At: 2026-12-25T01:02:03Z boom",
        })
        b = signals_mod.validate_event({
            "at": "2026-12-25T00:01:00Z",
            "kind": "tool_error",
            "session": "s2",
            "features": {"tool": "Bash", "error_class": "tool_error", "command_head": "python3 foo.py"},
            "detail": "Bash: Exit code 1 Created At: 2026-12-25T09:08:07.123+08:00 boom",
        })
        self.assertNotIn("Created At", a["detail"])
        self.assertEqual(a["detail"], b["detail"])
        self.assertEqual(a["fingerprint"], b["fingerprint"])

        # Multi-line credential redaction must preserve line boundaries after `Created At: <ts>\n`.
        multi = signals_mod.strip_ephemeral_tool_error_meta(
            "Created At: 2026-12-25T01:02:03Z\nCookie: sid=supersecret\n  folded=moresecret\nnext line"
        )
        self.assertEqual(multi, "\nCookie: sid=supersecret\n  folded=moresecret\nnext line")
        redacted = signals_mod.redact(multi, 200)
        self.assertNotIn("supersecret", redacted)
        self.assertNotIn("moresecret", redacted)
        self.assertIn("next line", redacted)

    def test_reconcile_probe_exit1_dismissed_vs_active_checks_backlog_and_keep_gate(self) -> None:
        now = dt.datetime(2026, 12, 25, 6, 0, 0, tzinfo=dt.timezone.utc)
        old_ts = (now - dt.timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        new_ts = (now - dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

        # Historical decision without a check -> backlog only.
        self.db.add("decision", data={"title": "Legacy decision", "status": "decided", "project": "demo"})

        # Non-error probe command (`grep`) exiting 1 on harness repo (`loome`) -> filtered from intake AND report_candidates.
        grep_fp = signals_mod.fingerprint(
            "tool_error", {"tool": "Bash", "error_class": "exit_1", "command_head": "grep foo"}
        )
        for i, sess in enumerate(("s1", "s2", "s3")):
            signals_mod.append_event(self.sr, {
                "at": old_ts if i == 0 else new_ts,
                "host": "claude",
                "session": sess,
                "repo": "loome",
                "kind": "tool_error",
                "features": {"tool": "Bash", "error_class": "tool_error", "command_head": "grep foo"},
                "detail": "Bash: Exit code 1 no matches",
            }, now_dt=now)

        # Real Bash failure (`python3`) exiting 1 -> MUST still be promoted to intake.
        real_py_fp = signals_mod.fingerprint(
            "tool_error", {"tool": "Bash", "error_class": "exit_1", "command_head": "python3 app.py"}
        )
        for sess in ("s1", "s2", "s3"):
            signals_mod.append_event(self.sr, {
                "at": new_ts,
                "host": "claude",
                "session": sess,
                "repo": "main-repo",
                "kind": "tool_error",
                "features": {"tool": "Bash", "error_class": "tool_error", "command_head": "python3 app.py"},
                "detail": "Bash: Exit code 1 Traceback",
            }, now_dt=now)

        # Draft check on real_py_fp must NOT suppress intake creation.
        self.db.add("check", data={
            "kind": "rubric", "title": "Draft check", "statement": "passes when ok",
            "status": "draft", "derived_from": [f"fp:{real_py_fp}"],
        })

        # Non-audit `tool_error` with a retired `expected:` check MUST suppress intake AND report_candidates.
        exp_fp = signals_mod.fingerprint(
            "tool_error", {"tool": "Read", "error_class": "no_such_file"}
        )
        for sess in ("s1", "s2", "s3"):
            signals_mod.append_event(self.sr, {
                "at": new_ts,
                "host": "claude",
                "session": sess,
                "repo": "loome",
                "kind": "tool_error",
                "features": {"tool": "Read", "error_class": "tool_error"},
                "detail": "Read: file does not exist",
            }, now_dt=now)
        self.db.add("check", data={
            "kind": "rubric", "title": "Expected missing file", "statement": "passes when handled",
            "status": "retired", "retired_reason": "expected: probe for optional file",
            "derived_from": [f"fp:{exp_fp}"],
        })

        # Non-audit `tool_error` archived with reason_code="keep_gate" MUST stay archived on recurrence.
        keep_fp = signals_mod.fingerprint("tool_error", {"tool": "Edit", "error_class": "modified_since_read"})
        for sess in ("s1", "s2", "s3"):
            signals_mod.append_event(self.sr, {
                "at": new_ts,
                "host": "claude",
                "session": sess,
                "repo": "loome",
                "kind": "tool_error",
                "features": {"tool": "Edit", "error_class": "tool_error"},
                "detail": "Edit: <tool_use_error>File has been modified since read</tool_use_error>",
            }, now_dt=now)

        q = work_items_mod.WorkItems(self.db, "demo", None)
        keep_item = q.add(SimpleNamespace(
            source="telemetry", ref=f"fp:{keep_fp}", title="[tool_error] Edit: modified since read",
            summary="Signal group", requester="reconcile", assignee=None, type="bug",
            bucket="telemetry", visibility="private", status="intake", repo=["loome"],
            priority=None, link=[], received_at=old_ts, due=None, trigger=None,
            derived_from=[], depends_on=[], subject_version=None, by="reconcile",
        ))
        q.archive(keep_item["id"], by="owner", reason="intentional human gate", reason_code="keep_gate",
                  now_dt=now - dt.timedelta(hours=3))

        re_add = q.add(SimpleNamespace(
            source="telemetry", ref=f"fp:{keep_fp}", title="[tool_error] Edit: modified since read",
            summary="recurred", requester="reconcile", assignee=None, type="bug",
            bucket="telemetry", visibility="private", status="intake", repo=["loome"],
            priority=None, link=[], received_at=new_ts, due=None, trigger=None,
            derived_from=[], depends_on=[], subject_version=None, by="reconcile",
        ))
        self.assertEqual(re_add["status"], "archived")
        self.assertFalse(re_add.get("reopened", False))

        # Seed a stale trigger file to verify reconcile()'s trigger_files_pruned / triggers_gc_removed wiring.
        fdir = self.sr / "feedback"
        fdir.mkdir(parents=True, exist_ok=True, mode=0o700)
        stale_trig = fdir / "trigger-aaaaaaaaaaaaaaaa.json"
        stale_trig.write_text("{}", encoding="utf-8")
        old_mtime = now.timestamp() - 10 * 86_400
        os.utime(stale_trig, (old_mtime, old_mtime))

        rec_path = feedback_mod.last_reconcile_path(self.sr)
        rec_path.parent.mkdir(parents=True, exist_ok=True)
        rec_path.write_text(json.dumps({
            "at": old_ts,
            "projects": {
                "/tmp/x/.loome/local/autopilot/worktrees/old-WI-1": {"at": old_ts, "pending_review_count": 99},
                "/tmp/keep-other-project": {"at": old_ts, "pending_review_count": 1},
            },
        }), encoding="utf-8")

        conf = SimpleNamespace(
            root=self.main_repo,
            path=None,
            project="demo",
            workdir=self.sr / "requirements",
            rules_path=None,
            delivery={"project": "demo", "pipeline": {"preset": "full@1"}},
        )
        (self.user_root / "local" / "environment.json").write_text(
            json.dumps({"delivery": {"pipeline": {"sessions": False}}}), encoding="utf-8"
        )
        res = feedback_mod.reconcile(
            conf, self.db, self.sr,
            user_root=self.user_root,
            env={"HOME": str(self.home)},
            now_dt=now,
        )

        # Only real python3 exit_1 was created (not grep, not keep_gate, not expected:).
        created_refs = {q.load(item["id"])[0]["ref"] for item in res["intake"]["created"]}
        self.assertEqual(created_refs, {f"fp:{real_py_fp}"})
        self.assertEqual(q.load(keep_item["id"])[0]["status"], "archived")
        # Harness report_candidates must exclude grep exit_1, expected:, and keep_gate fingerprints.
        report_fps = {c["fingerprint"] for c in res["report_candidates"]}
        self.assertNotIn(grep_fp, report_fps)
        self.assertNotIn(exp_fp, report_fps)
        self.assertNotIn(keep_fp, report_fps)
        # Reconcile's trigger_files_pruned and triggers_gc_removed stay in sync.
        self.assertFalse(stale_trig.exists())
        self.assertEqual(res["trigger_files_pruned"]["removed_files"], 1)
        self.assertEqual(res["triggers_gc_removed"], 1)
        act_map = {a["action"]: a for a in res["next_actions"]}
        self.assertEqual(res["backlog_review_count"], 1)
        self.assertEqual(res["backlog_counts"], {"derive_checks_for_decisions": 1})
        self.assertTrue(act_map["derive_checks_for_decisions"]["backlog"])
        # Active review count excludes backlog (`derive_checks_for_decisions`), includes draft check + intake item.
        self.assertEqual(res["pending_review_count"], 2)

        saved = json.loads(rec_path.read_text(encoding="utf-8"))
        self.assertNotIn("/tmp/x/.loome/local/autopilot/worktrees/old-WI-1", saved["projects"])
        self.assertIn("/tmp/keep-other-project", saved["projects"])
        self.assertIn(str(self.main_repo.resolve()), saved["projects"])

        # session_rules from a LINKED WORKTREE resolves main repo entry and shows backlog suffix.
        notice_wt, _ = session_rules.feedback_notice(str(self.linked_wt), core=REPO / "core")
        self.assertIn("Feedback review: 2 item(s) awaiting review (+1 historical backlog).", notice_wt or "")

        # When only backlog exists, session_rules stays quiet.
        saved["projects"][str(self.main_repo.resolve())]["next_actions_summary"] = [
            {"action": "derive_checks_for_decisions", "stage": "checks", "count": 5, "backlog": True}
        ]
        rec_path.write_text(json.dumps(saved), encoding="utf-8")
        notice_quiet, _ = session_rules.feedback_notice(str(self.main_repo), core=REPO / "core")
        self.assertNotIn("Feedback review:", notice_quiet or "")

    def test_declining_permission_proposal_archives_with_keep_gate(self) -> None:
        now = dt.datetime(2026, 12, 25, 6, 0, 0, tzinfo=dt.timezone.utc)
        old_ts = (now - dt.timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        new_ts = (now - dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

        declined_fp = signals_mod.fingerprint(
            "permission", {"tool": "Bash", "mech": "permission", "command_head": "git push"}
        )
        control_fp = signals_mod.fingerprint(
            "permission", {"tool": "Bash", "mech": "permission", "command_head": "ssh prod"}
        )
        for sess in ("s1", "s2", "s3"):
            signals_mod.append_event(self.sr, {
                "at": new_ts, "host": "claude", "session": sess, "repo": "loome",
                "kind": "permission",
                "features": {"tool": "Bash", "mech": "permission", "command_head": "git push"},
                "detail": "permission requested for Bash (git push)",
            }, now_dt=now)
            signals_mod.append_event(self.sr, {
                "at": new_ts, "host": "claude", "session": sess, "repo": "loome",
                "kind": "permission",
                "features": {"tool": "Bash", "mech": "permission", "command_head": "ssh prod"},
                "detail": "permission requested for Bash (ssh prod)",
            }, now_dt=now)

        q = work_items_mod.WorkItems(self.db, "demo", None)
        item = q.add(SimpleNamespace(
            source="telemetry", ref=f"fp:{declined_fp}", title="[permission] Bash: git push",
            summary=f"Signal group fp:{declined_fp}: 3 events across 3 session(s) (hosts: claude).",
            requester="reconcile", assignee=None, type="bug", bucket="telemetry",
            visibility="private", status="intake", repo=["loome"], priority=None, link=[],
            received_at=old_ts, due=None, trigger=None,
            derived_from=[], depends_on=[], subject_version=None, by="reconcile",
        ))
        res = telemetry_triage.apply_proposal_answer(
            q,
            {"cluster_key": "permission:bash:loome", "cluster_ref": "telemetry-cluster:aaa",
             "member_ids": [item["id"]]},
            "decline",
            by="owner",
            text="Keep gate",
            now_dt=now - dt.timedelta(hours=3),
        )
        self.assertEqual(res["archived_ids"], [item["id"]])
        loaded = q.load(item["id"])[0]
        self.assertEqual(loaded["status"], "archived")
        self.assertEqual(loaded["reason_code"], "keep_gate")

        # End-to-end reconcile check: declined keep_gate permission is suppressed while control appears.
        conf = SimpleNamespace(
            root=self.main_repo,
            path=None,
            project="demo",
            workdir=self.sr / "requirements",
            rules_path=None,
            delivery={"project": "demo", "pipeline": {"preset": "full@1"}},
        )
        (self.user_root / "local" / "environment.json").write_text(
            json.dumps({"delivery": {"pipeline": {"sessions": False}}}), encoding="utf-8"
        )
        rec = feedback_mod.reconcile(
            conf, self.db, self.sr,
            user_root=self.user_root,
            env={"HOME": str(self.home)},
            now_dt=now,
        )
        self.assertEqual(q.load(item["id"])[0]["status"], "archived")
        act_map = {a["action"]: a for a in rec["next_actions"]}
        audit_fps = {it["fingerprint"] for it in act_map["audit_permission_prompts"]["items"]}
        derive_fps = {it["fingerprint"] for it in act_map["derive_checks_from_signals"]["items"]}
        self.assertNotIn(declined_fp, audit_fps)
        self.assertNotIn(declined_fp, derive_fps)
        self.assertIn(control_fp, audit_fps)
        self.assertIn(control_fp, derive_fps)


if __name__ == "__main__":
    unittest.main()
