"""Tests for PR 2: persistent goal-style stop control, checkpoints, dirty-git/unbound checks,
LOOME_HOST, SessionStart/UserPromptSubmit recovery, and Antigravity hook_bridge multi-continue.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
DELIVERY = REPO / "core" / "delivery-workflow" / "delivery.py"
HOOK = REPO / "core" / "hooks" / "stop_judge.py"
BRIDGE = REPO / "adapters" / "antigravity" / "hook_bridge.py"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO / "core" / "hooks"))

import stop_judge  # noqa: E402
from core.handoff import hitl  # noqa: E402
from core.workflow import stops, wake, worktree_state  # noqa: E402

GIT_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True, text=True, check=True, env={**os.environ, **GIT_ENV},
    ).stdout


def _init_repo(path: Path, branch: str = "main") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", branch)
    (path / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(path, "add", "app.py")
    _git(path, "commit", "-q", "-m", "init")
    return path


def _load_bridge():
    spec = importlib.util.spec_from_file_location("test_ps_hook_bridge", BRIDGE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class PersistentStopsCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-pstops-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.sr = self.tmp / "state"
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.work = _init_repo(self.tmp / "repo")
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "CODEX_HOME": str(self.home / ".codex"),
            "LOOME_STATE_ROOT": str(self.sr),
            "LOOME_DATA_DB": str(self.tmp / "test.db"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        self.env.pop("LOOME_HOST", None)
        for name in ("CLAUDE_CODE_HOST_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"):
            self.env.pop(name, None)
            patcher = mock.patch.dict(os.environ)
            patcher.start()
            self.addCleanup(patcher.stop)
            os.environ.pop(name, None)

    def cli(self, *args: str, ok: bool = True, cwd: Path | None = None):
        proc = subprocess.run(
            [sys.executable, "-B", str(DELIVERY), "stops", *args],
            capture_output=True, text=True, env=self.env, cwd=cwd or self.work,
        )
        out = json.loads(proc.stdout)
        if ok:
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            return out["data"]
        self.assertNotEqual(proc.returncode, 0)
        return out["error"]

    def delivery(self, *args: str):
        proc = subprocess.run(
            [sys.executable, "-B", str(DELIVERY), *args],
            capture_output=True, text=True, env=self.env, cwd=self.work,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return json.loads(proc.stdout)["data"]

    def hook(self, mode: str, payload: dict, cwd: Path | None = None):
        return subprocess.run(
            [sys.executable, "-B", str(HOOK), mode],
            input=json.dumps(payload), capture_output=True, text=True, env=self.env, cwd=cwd or self.work,
        )

    def judge(self, mode: str, payload: dict):
        return stop_judge.handle(mode, payload, state_root=self.sr)

    def enable_persistent(self, **overrides):
        cfg = stops.config_path(self.sr)
        cfg.parent.mkdir(parents=True, exist_ok=True)
        persistent = {"enabled": True, "max_reminders": 4, "no_progress_limit": 2,
                      "max_total_reminders_per_issue": 12, "max_replans": 2, **overrides}
        data = {"modes": {c: "enforce" for c in stops.CAUSES}, "persistent": persistent}
        cfg.write_text(json.dumps(data, indent=2), encoding="utf-8")

    def bind_ready(self, ref: str = "IT-P1", session: str = "s1"):
        stops.mark_ready(self.sr, ref, stops.normalize_criteria(["tests pass", "clean diff"]))
        stops.bind(self.sr, ref, session=session)
        return ref

    def stop_payload(self, session: str = "s1", cwd: Path | None = None, **kw) -> dict:
        return {
            "session_id": session,
            "cwd": str(cwd or self.work),
            "hook_event_name": "Stop",
            "last_assistant_message": "Finished step.",
            **kw,
        }


class WorktreeInspectTests(PersistentStopsCase):
    def test_inspect_worktree_state_clean_dirty_linked_and_symlinks(self):
        outside = self.tmp / "not-git"
        outside.mkdir()
        self.assertIsNone(worktree_state.inspect_worktree_state(outside))

        sub = self.work / "pkg"
        sub.mkdir()
        clean = worktree_state.inspect_worktree_state(sub)
        self.assertEqual(clean["repo"], str(self.work))
        self.assertEqual(clean["worktree"], str(self.work))
        self.assertEqual(clean["branch"], "main")
        self.assertEqual(clean["dirty_files"], [])
        self.assertIsNone(clean["diff_stat_sha"])
        self.assertIsNone(clean["error"])

        # Dirty tracked + untracked files produce diff_stat_sha that changes when content changes.
        (self.work / "app.py").write_text("x = 2\n", encoding="utf-8")
        (self.work / "new.txt").write_text("hello\n", encoding="utf-8")
        d1 = worktree_state.inspect_worktree_state(self.work)
        self.assertEqual(d1["dirty_files"], ["app.py", "new.txt"])
        self.assertTrue(d1["diff_stat_sha"].startswith("sha256:"))

        (self.work / "new.txt").write_text("hello world\n", encoding="utf-8")
        d2 = worktree_state.inspect_worktree_state(self.work)
        self.assertNotEqual(d1["diff_stat_sha"], d2["diff_stat_sha"])

        # Linked worktree resolves repo -> main checkout, worktree -> linked checkout.
        wt = self.tmp / "wt-1"
        _git(self.work, "worktree", "add", "-q", "-b", "feat/wt-1", str(wt))
        wstate = worktree_state.inspect_worktree_state(wt)
        self.assertEqual(wstate["repo"], str(self.work))
        self.assertEqual(wstate["worktree"], str(wt))
        self.assertEqual(wstate["branch"], "feat/wt-1")
        self.assertEqual(wstate["dirty_files"], [])

        # Symlinked worktree root is refused.
        sym_wt = self.tmp / "sym-wt"
        os.symlink(self.work, sym_wt)
        sym_state = worktree_state.inspect_worktree_state(sym_wt)
        self.assertEqual(sym_state["error"], "git_symlink")


class CheckpointStoreAndCLITests(PersistentStopsCase):
    def test_checkpoint_cli_perms_g1_redaction_and_freshness(self):
        ref = self.bind_ready()
        (self.work / "app.py").write_text("x = 99\n", encoding="utf-8")
        secret_tok = "ghp_" + "A" * 36
        out = self.cli(
            "checkpoint", "--work-item", ref, "--session", "s1",
            "--summary", f"Edited app.py with token {secret_tok} at {self.home}/secret",
            "--done", f"Updated {self.home}/file",
            "--remaining", "Run full test suite",
            "--follow-up", "Clean helper",
            "--next", "pytest tests/",
        )
        cp_path = Path(out["path"])
        self.assertTrue(cp_path.is_file())
        self.assertEqual(stat.S_IMODE(cp_path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(cp_path.parent.stat().st_mode), 0o700)

        raw = cp_path.read_text(encoding="utf-8")
        self.assertNotIn(secret_tok, raw)
        self.assertNotIn(str(self.home), raw)
        self.assertIn("<redacted>", raw)

        cp = out["checkpoint"]
        self.assertEqual(cp["state"], "active")
        self.assertFalse(cp["incomplete"])
        self.assertEqual(cp["git"]["dirty_files"], ["app.py"])
        self.assertTrue(stops.checkpoint_is_fresh(cp, worktree_state.inspect_worktree_state(self.work)))

        # Editing the dirty file or adding a new dirty file invalidates freshness.
        (self.work / "app.py").write_text("x = 100\n", encoding="utf-8")
        self.assertFalse(stops.checkpoint_is_fresh(cp, worktree_state.inspect_worktree_state(self.work)))

        # Restoring exact file makes it fresh; committing changes HEAD -> stale.
        (self.work / "app.py").write_text("x = 99\n", encoding="utf-8")
        self.assertTrue(stops.checkpoint_is_fresh(cp, worktree_state.inspect_worktree_state(self.work)))
        _git(self.work, "add", "app.py")
        _git(self.work, "commit", "-q", "-m", "commit change")
        self.assertFalse(stops.checkpoint_is_fresh(cp, worktree_state.inspect_worktree_state(self.work)))

        # --show, --list, report count, and --resolve.
        self.assertEqual(self.cli("checkpoint", "--work-item", ref, "--show")["checkpoint"]["ref"], ref)
        listed = self.cli("checkpoint", "--list")
        self.assertEqual(listed["count"], 1)
        rep = self.cli("report")
        self.assertEqual(rep["checkpoints"]["open"], 1)
        self.assertIn("checkpoints: 1 open", rep["text"])
        self.cli("checkpoint", "--work-item", ref, "--resolve")
        self.assertEqual(self.cli("checkpoint", "--list")["count"], 0)
        self.assertEqual(self.cli("checkpoint", "--list", "--all")["count"], 1)

    def test_checkpoint_refuses_symlinks_and_handles_move_work(self):
        cdir = stops.checkpoints_dir(self.sr)
        cdir.parent.mkdir(parents=True, exist_ok=True)
        evil = self.tmp / "evil"
        evil.mkdir()
        os.symlink(evil, cdir)
        with self.assertRaises(stops.StopsError):
            stops.write_checkpoint(self.sr, "IT-SYM", summary="blocked")
        cdir.unlink()

        # Renumbering via move_work renames checkpoint and stall files.
        stops.write_checkpoint(self.sr, "WI-OLD", summary="in flight")
        stops.write_stall_escalation(
            self.sr, "WI-OLD", session="s1", host="codex", stall_reason="reminder_cap",
            mode="enforce", git_state=None, fingerprint="fp", reminder_count=4, no_progress_streak=0,
        )
        issues = {"WI-OLD": {"ref": "WI-OLD", "status": "ready", "criteria": [], "paused": False,
                             "sessions": [], "work": {"id": "1", "previous_refs": []}}}
        stops.move_work(issues, "WI-OLD", "1.2.3/WI-NEW", sr=self.sr)
        self.assertFalse(stops.checkpoint_path(self.sr, "WI-OLD").exists())
        self.assertFalse(stops.stall_path(self.sr, "WI-OLD").exists())
        self.assertEqual(stops.read_checkpoint(self.sr, "1.2.3/WI-NEW")["ref"], "1.2.3/WI-NEW")
        self.assertTrue(stops.stall_path(self.sr, "1.2.3/WI-NEW").is_file())

    def test_structured_handoff_flags_and_backwards_compatibility(self):
        ref = self.cli("track", "--session", "owner", "--title", "Handoff", "--criterion", "Works")["ref"]
        # Legacy call without --handle/--retry-condition still works.
        self.cli("progress", ref, "--session", "owner", "--stage", "delegated", "--evidence", "dispatched legacy")
        # Structured handoff with --handle and --retry-condition updates work + checkpoint handles.
        self.cli(
            "progress", ref, "--session", "owner", "--stage", "delegated",
            "--evidence", "dispatched worker", "--handle", "run-abc123",
        )
        self.cli(
            "progress", ref, "--session", "owner", "--stage", "pending_dispatch",
            "--evidence", "queued", "--retry-condition", "after review", "--queued-ref", "WI-Q1",
        )
        work = stops.load_issues(self.sr)[ref]["work"]
        self.assertTrue(work["structured_handoff"])
        self.assertEqual(work["retry_condition"], "after review")
        self.assertEqual(work["queued_ref"], "WI-Q1")
        cp = stops.read_checkpoint(self.sr, ref)
        self.assertEqual(len(cp["handles"]), 2)
        self.assertEqual(cp["handles"][0]["handle"], "run-abc123")
        self.assertEqual(cp["handles"][1]["retry_condition"], "after review")


class PersistentLoopAndGatesTests(PersistentStopsCase):
    def test_progressing_turn_continues_to_max_reminders_then_stalls(self):
        self.enable_persistent(max_reminders=4, no_progress_limit=2)
        ref = self.bind_ready("IT-PROG", "s1")

        # 3 progressing stops + 4th checkpoint_only reminder, then 5th exhausts.
        for idx in range(1, 5):
            (self.work / "app.py").write_text(f"x = {idx}\n", encoding="utf-8")
            out = self.judge("stop", self.stop_payload("s1"))
            self.assertIsNotNone(out, f"reminder {idx} should block")
            self.assertEqual(out["decision"], "block")
            self.assertIn(f"reminder {idx} of 4", out["reason"])
            if idx < 4:
                self.assertNotIn("checkpoint_only", out["reason"])
            else:
                self.assertIn("checkpoint_only", out["reason"])

        # 5th stop hits reminder_cap -> emergency stall checkpoint + stall file + wake + allows stop.
        (self.work / "app.py").write_text("x = 5\n", encoding="utf-8")
        self.assertIsNone(self.judge("stop", self.stop_payload("s1")))
        cp = stops.read_checkpoint(self.sr, ref)
        self.assertEqual((cp["state"], cp["incomplete"], cp["needs_replan"], cp["stall_reason"]),
                         ("stalled", True, True, "reminder_cap"))
        self.assertTrue(stops.stall_path(self.sr, ref).is_file())
        self.assertIn(f"stall-{ref}", wake.pending_wake_names(self.sr))
        self.assertEqual(stops.read_records(self.sr)[-1]["class"], "escalated:stalled")

    def test_stuck_turn_fast_forwards_at_no_progress_limit_then_stalls(self):
        self.enable_persistent(max_reminders=4, no_progress_limit=2)
        ref = self.bind_ready("IT-STUCK", "s1")

        # Stop 1: reminder 1 (streak=0); Stop 2: reminder 2 (streak=1);
        # Stop 3: streak=2 >= no_progress_limit -> fast-forward to checkpoint_only;
        # Stop 4: checkpoint_only ignored -> exhausts with no_progress_cap.
        r1 = self.judge("stop", self.stop_payload("s1"))
        r2 = self.judge("stop", self.stop_payload("s1"))
        r3 = self.judge("stop", self.stop_payload("s1"))
        self.assertNotIn("checkpoint_only", r1["reason"])
        self.assertNotIn("checkpoint_only", r2["reason"])
        self.assertIn("checkpoint_only", r3["reason"])

        self.assertIsNone(self.judge("stop", self.stop_payload("s1")))
        cp = stops.read_checkpoint(self.sr, ref)
        self.assertEqual((cp["state"], cp["incomplete"], cp["stall_reason"]), ("stalled", True, "no_progress_cap"))

    def test_issue_total_reminder_cap_across_turns(self):
        self.enable_persistent(max_reminders=4, no_progress_limit=2, max_total_reminders_per_issue=3)
        ref = self.bind_ready("IT-CAP", "s1")

        # Turn 1: 2 reminders.
        for i in range(2):
            (self.work / "app.py").write_text(f"turn1 = {i}\n", encoding="utf-8")
            self.assertEqual(self.judge("stop", self.stop_payload("s1"))["decision"], "block")

        # Turn 2: fresh prompt resets per-turn counter, 1 more reminder hits total=3, next hits issue_reminder_cap.
        self.judge("prompt", {"session_id": "s1", "hook_event_name": "UserPromptSubmit", "prompt": "continue"})
        # Re-bind/clear awaiting_work by marking criteria or simulate non-work-tracked ready issue via end_turn/clear
        turns = stops._turns(self.sr)
        turns["s1"].pop("awaiting_work", None)
        stops._write_private(stops._work_dir(self.sr) / stops.TURNS_FILE, json.dumps(turns))

        (self.work / "app.py").write_text("turn2 = 1\n", encoding="utf-8")
        self.assertEqual(self.judge("stop", self.stop_payload("s1"))["decision"], "block")
        (self.work / "app.py").write_text("turn2 = 2\n", encoding="utf-8")
        self.assertIsNone(self.judge("stop", self.stop_payload("s1")))
        self.assertEqual(stops.read_checkpoint(self.sr, ref)["stall_reason"], "issue_reminder_cap")

    def test_hard_gates_always_pass_under_persistent_mode(self):
        self.enable_persistent()
        ref = self.bind_ready("IT-GATE", "s1")

        # 1. Declared [hitl:deploy] passes.
        self.assertIsNone(self.judge("stop", self.stop_payload("s1", last_assistant_message="[hitl:deploy] Ship?")))
        # 2. Paused issue passes.
        stops.end_turn(self.sr, "s1")
        stops.set_paused(self.sr, ref, True)
        self.assertIsNone(self.judge("stop", self.stop_payload("s1")))
        stops.set_paused(self.sr, ref, False)
        # 3. Open HITL item passes.
        stops.end_turn(self.sr, "s1")
        item = hitl.open_item(self.sr, hitl_type="clarification", title="Clarify",
                              origin={"kind": hitl.ORIGIN_RECORD, "record_kind": "work_item", "ref": ref})
        self.assertIsNone(self.judge("stop", self.stop_payload("s1")))
        hitl.close_item(self.sr, item["id"], reason="done")
        # 4. asked_this_turn passes.
        stops.end_turn(self.sr, "s1")
        self.assertIsNone(self.judge("ask", {
            "session_id": "s1", "cwd": str(self.work),
            "tool_input": {"recap": "r", "ask": "[hitl:outbound] Post?", "actions": [{"label": "Yes"}]},
        }))
        self.assertIsNone(self.judge("stop", self.stop_payload("s1")))

    def test_done_with_dirty_git_blocked_unless_checkpointed(self):
        # Even with persistent.enabled=False (default), DONE dirty-git check and CHECKPOINTED work out of the box.
        stops.set_mode(self.sr, "idle", "enforce")
        ref = self.bind_ready("IT-DIRTY", "s1")
        stops.mark_criteria(self.sr, ref, met=["AC1", "AC2"])

        (self.work / "app.py").write_text("x = 42\n", encoding="utf-8")
        out = self.judge("stop", self.stop_payload("s1"))
        self.assertEqual(out["decision"], "block")
        self.assertIn("dirty_worktree", out["reason"])
        self.assertIn("app.py", out["reason"])
        self.assertEqual(stops.read_records(self.sr)[-1]["rule"], "dirty_worktree")

        # Explicitly checkpointing the dirty file authorizes stopping cleanly (class="done" when ACs met).
        stops.end_turn(self.sr, "s1")
        self.cli("checkpoint", "--work-item", ref, "--session", "s1", "--summary", "WIP app.py", "--cwd", str(self.work))
        self.assertIsNone(self.judge("stop", self.stop_payload("s1")))
        self.assertEqual(stops.read_records(self.sr)[-1]["class"], "done")

        # When ACs are NOT met, a fresh checkpoint authorizes stopping as class="checkpointed".
        stops.mark_criteria(self.sr, ref, unmet=["AC2"])
        self.assertIsNone(self.judge("stop", self.stop_payload("s1")))
        self.assertEqual(stops.read_records(self.sr)[-1]["class"], "checkpointed")
        stops.mark_criteria(self.sr, ref, met=["AC2"])

        # Modifying the file invalidates the checkpoint and blocks again.
        (self.work / "app.py").write_text("x = 43\n", encoding="utf-8")
        out2 = self.judge("stop", self.stop_payload("s1"))
        self.assertEqual(out2["decision"], "block")
        self.assertIn("dirty_worktree", out2["reason"])

    def test_unbound_edits_blocked_while_readonly_qa_passes(self):
        self.enable_persistent()

        # Read-only Q&A turn in clean repo passes unchecked.
        self.assertIsNone(self.judge("stop", self.stop_payload("s-qa")))
        self.assertEqual(stops.read_records(self.sr)[-1]["class"], "uncertain:unbound")

        # Read-only Q&A turn in an ALREADY-dirty linked worktree also passes unchecked.
        wt = self.tmp / "wt-dirty-qa"
        _git(self.work, "worktree", "add", "-q", "-b", "feat/qa", str(wt))
        (wt / "app.py").write_text("preexisting = 1\n", encoding="utf-8")
        self.judge("prompt", {"session_id": "s-wt-qa", "cwd": str(wt), "hook_event_name": "UserPromptSubmit",
                              "prompt": "Explain app.py", "turn_id": "t-qa"})
        self.assertIsNone(self.judge("stop", self.stop_payload("s-wt-qa", cwd=wt, turn_id="t-qa")))
        self.assertEqual(stops.read_records(self.sr)[-1]["class"], "uncertain:unbound")

        # Unbound turn with PostToolUse edit hook is blocked until bound or checkpointed.
        self.judge("edit", {"session_id": "s-edit", "cwd": str(self.work),
                            "tool_input": {"file_path": str(self.work / "app.py")}})
        out = self.judge("stop", self.stop_payload("s-edit"))
        self.assertEqual(out["decision"], "block")
        self.assertIn("unbound_edits", out["reason"])

        # Saving a session-<id> checkpoint authorizes stopping.
        self.cli("checkpoint", "--session", "s-edit", "--summary", "Saved unbound edits", "--cwd", str(self.work))
        self.assertIsNone(self.judge("stop", self.stop_payload("s-edit")))
        self.assertEqual(stops.read_records(self.sr)[-1]["class"], "checkpointed")


class RecoveryBannerAndBridgeTests(PersistentStopsCase):
    def test_session_start_and_prompt_recovery_banner(self):
        ref = self.bind_ready("IT-REC", "s1")
        stops.write_checkpoint(
            self.sr, ref, session="s1", state="replanning", incomplete=True, needs_replan=True,
            summary="Need new angle",
            remaining=[{"id": "R1", "action": "Fix edge case", "kind": "fix", "ref": None}],
            next_command_or_prompt="Run pytest tests/test_edge.py",
            diagnosis={"plan_adjustment": {"new_approach": "Use state machine parser"}},
        )

        # Fires on startup, resume, AND compact, <= 3 lines and <= 300 chars.
        for source in ("startup", "resume", "compact"):
            res = self.judge("bind", {"session_id": "s1", "cwd": str(self.work),
                                      "hook_event_name": "SessionStart", "source": source})
            ctx = res["hookSpecificOutput"]["additionalContext"]
            self.assertLessEqual(len(ctx.splitlines()), 3)
            self.assertLessEqual(len(ctx), 300)
            self.assertIn("replanning", ctx)
            self.assertIn("Use state machine parser", ctx)
            self.assertIn("Run pytest tests/test_edge.py", ctx)

        # Immediately following prompt does not duplicate the banner SessionStart just showed.
        p1 = self.judge("prompt", {"session_id": "s1", "cwd": str(self.work),
                                   "hook_event_name": "UserPromptSubmit", "prompt": "go", "turn_id": "t1"})
        self.assertNotIn("loome checkpoint (", p1["hookSpecificOutput"]["additionalContext"])

        # A subsequent prompt where SessionStart did NOT re-fire (e.g. post-compact) shows 1-line pointer once.
        p2 = self.judge("prompt", {"session_id": "s1", "cwd": str(self.work),
                                   "hook_event_name": "UserPromptSubmit", "prompt": "next", "turn_id": "t2"})
        first_line = p2["hookSpecificOutput"]["additionalContext"].splitlines()[0]
        self.assertIn("loome checkpoint (replanning)", first_line)

    def test_antigravity_hook_bridge_multi_continue_and_host_limit_hit(self):
        bridge = _load_bridge()
        base = {
            "hookEventName": "Stop",
            "conversationId": "conv-root",
            "rootConversationId": "conv-root",
            "cwd": str(self.work),
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "lastAssistantMessage": "Done step.",
        }
        inner, _ = bridge.to_loome_input("stop", {**base, "executionNum": 2, "continuationActive": True})
        self.assertEqual(inner["execution_num"], 2)
        self.assertIs(inner["continuation_active"], True)
        self.assertFalse(inner.get("host_limit_hit"))

        limit_inner, _ = bridge.to_loome_input("stop", {
            **base, "executionNum": 10, "continuationActive": True,
            "terminationReason": "MAX_FORCED_INVOCATIONS",
        })
        self.assertIs(limit_inner["host_limit_hit"], True)
        self.assertIs(limit_inner["stop_ineligible"], True)

        # Subagent MAX_FORCED_INVOCATIONS never sets host_limit_hit.
        sub_inner, _ = bridge.to_loome_input("stop", {
            **base, "conversationId": "conv-child", "terminationReason": "MAX_FORCED_INVOCATIONS",
        })
        self.assertFalse(sub_inner.get("host_limit_hit"))

        # End-to-end through hook_bridge.main with persistent.enabled=True: continues on exec 0, 1, 2;
        # then MAX_FORCED_INVOCATIONS writes emergency stall checkpoint and returns {"decision": "stop"}.
        self.enable_persistent(max_reminders=4, no_progress_limit=2)
        ref = self.bind_ready("IT-AG", "conv-root")
        cmd = f'python3 -B "{HOOK}" stop'

        def run_bridge(payload: dict) -> dict:
            proc = subprocess.run(
                [sys.executable, "-B", str(BRIDGE), "stop-judge", "--", cmd],
                input=json.dumps(payload), capture_output=True, text=True, env=self.env, cwd=self.work,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return json.loads(proc.stdout)

        for exec_num in (0, 1, 2):
            (self.work / "app.py").write_text(f"ag = {exec_num}\n", encoding="utf-8")
            res = run_bridge({**base, "executionNum": exec_num, "continuationActive": exec_num > 0})
            self.assertEqual(res["decision"], "continue", (exec_num, res))
            self.assertIn(f"reminder {exec_num + 1} of 4", res["reason"])

        # Host hits MAX_FORCED_INVOCATIONS -> emergency stall checkpoint written, decision is "stop".
        res_limit = run_bridge({**base, "executionNum": 3, "continuationActive": True,
                                "terminationReason": "MAX_FORCED_INVOCATIONS"})
        self.assertEqual(res_limit, {"decision": "stop"})
        cp = stops.read_checkpoint(self.sr, ref)
        self.assertEqual((cp["state"], cp["incomplete"], cp["stall_reason"]), ("stalled", True, "host_limit_hit"))
        self.assertEqual(stops.read_records(self.sr)[-1]["host"], "antigravity")

    def test_loome_host_populated_in_rendered_hooks_and_records(self):
        # Verify core/hooks/pointers.json prefixes LOOME_HOST={host} before exec python3 and records host.
        pointers = {p["id"]: p for p in json.loads((REPO / "core/hooks/pointers.json").read_text())["pointers"]}
        self.assertIn("stop-track-edit", pointers)
        for hid in ("stop-judge", "stop-judge-ask", "stop-bind", "stop-bind-prompt", "stop-track-edit"):
            self.assertIn("LOOME_HOST={host} exec python3", pointers[hid]["command"], hid)

        for host in ("claude-code", "codex"):
            cmd = (
                pointers["stop-judge"]["command"]
                .replace("{loome}", str(REPO))
                .replace("{host}", host)
            )
            proc = subprocess.run(
                ["sh", "-c", cmd],
                input=json.dumps({"session_id": f"s-{host}", "cwd": str(self.work),
                                  "last_assistant_message": "Done."}),
                capture_output=True, text=True, env=self.env, cwd=self.work,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(stops.read_records(self.sr)[-1]["host"], host)


if __name__ == "__main__":
    unittest.main()
