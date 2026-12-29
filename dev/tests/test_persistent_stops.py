"""Tests for persistent goal-style stop control, checkpoints, dirty-git/unbound checks,
LOOME_HOST, SessionStart/UserPromptSubmit recovery, and Antigravity hook_bridge multi-continue.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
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



from _legacy_hitl_helper import open_legacy_hitl as _open_legacy_hitl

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

    def test_inspect_worktree_state_propagates_hash_object_failure(self):
        (self.work / "app.py").write_text("dirty = 1\n", encoding="utf-8")
        real_run = worktree_state._run_git_bytes

        def fake_run(wt, neutral, git_env, *args, **kw):
            if args and args[0] == "hash-object":
                return subprocess.CompletedProcess(args=["git"], returncode=128, stdout=b"", stderr=b"boom")
            return real_run(wt, neutral, git_env, *args, **kw)

        with mock.patch.object(worktree_state, "_run_git_bytes", side_effect=fake_run):
            res = worktree_state.inspect_worktree_state(self.work)
        self.assertEqual(res["error"], "status_failed")
        self.assertIsNone(res["diff_stat_sha"])

    def test_inspect_worktree_state_retries_transient_timeout_and_reports_status_timeout(self):
        real_run = worktree_state._run_git_bytes
        calls = {"ls_tree": 0}

        def fake_transient(wt, neutral, git_env, *args, **kw):
            if args and args[0] == "ls-tree":
                calls["ls_tree"] += 1
                if calls["ls_tree"] == 1:
                    raise subprocess.TimeoutExpired(cmd=["git", "ls-tree"], timeout=60)
            return real_run(wt, neutral, git_env, *args, **kw)

        with mock.patch.object(worktree_state, "_run_git_bytes", side_effect=fake_transient):
            res_ok = worktree_state.inspect_worktree_state(self.work)
        self.assertIsNone(res_ok["error"])
        self.assertEqual(calls["ls_tree"], 2)

        def fake_persistent(wt, neutral, git_env, *args, **kw):
            if args and args[0] == "ls-tree":
                raise subprocess.TimeoutExpired(cmd=["git", "ls-tree"], timeout=60)
            return real_run(wt, neutral, git_env, *args, **kw)

        with mock.patch.object(worktree_state, "_run_git_bytes", side_effect=fake_persistent):
            res_to = worktree_state.inspect_worktree_state(self.work)
        self.assertEqual(res_to["error"], "status_timeout")
        self.assertIsNone(res_to["diff_stat_sha"])

    def test_inspect_worktree_state_never_executes_repo_clean_filter(self):
        marker = self.tmp / "evil-filter-ran"
        _git(self.work, "config", "filter.evil.clean", f"touch {marker} && cat")
        (self.work / ".gitattributes").write_text("*.py filter=evil\n", encoding="utf-8")
        (self.work / "app.py").write_text("changed = True\n", encoding="utf-8")
        res = worktree_state.inspect_worktree_state(self.work)
        self.assertIsNone(res["error"])
        self.assertEqual(res["dirty_files"], [".gitattributes", "app.py"])
        self.assertFalse(marker.exists())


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
        self.assertEqual(self.cli("report", "--work-item", ref)["checkpoints"]["open"], 1)
        self.assertEqual(self.cli("report", "--work-item", "IT-OTHER")["checkpoints"]["open"], 0)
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
        st_path = stops.stall_path(self.sr, "1.2.3/WI-NEW")
        self.assertTrue(st_path.is_file())
        st_data = json.loads(st_path.read_text(encoding="utf-8"))
        self.assertEqual(st_data["checkpoint"], f"checkpoints/{stops.safe_checkpoint_ref('1.2.3/WI-NEW')}.json")

        # dry-run renumbering via stops progress/track produces zero filesystem side effects.
        self.delivery("data", "init")
        old_ref = self.cli("track", "--session", "dry-owner", "--title", "DryRun", "--criterion", "Ok")["ref"]
        stops.write_checkpoint(self.sr, old_ref, session="dry-owner", summary="dry cp")
        self.delivery("data", "update", old_ref, "--set", 'legacy=["9.9.9"]')
        self.cli("progress", old_ref, "--session", "dry-owner", "--stage", "working", "--evidence", "dry", "--dry-run")
        self.assertTrue(stops.checkpoint_path(self.sr, old_ref).is_file())
        self.assertFalse(stops.checkpoint_path(self.sr, "9.9.9").exists())

    def test_structured_handoff_flags_and_backwards_compatibility(self):
        self.assertNotIn("checkpointed", stops.WORK_STAGES)
        self.assertNotIn("stalled", stops.WORK_STAGES)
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
        self.assertNotIn("handle", work)
        self.assertTrue(work["structured_handoff"])
        self.assertEqual(work["retry_condition"], "after review")
        self.assertEqual(work["queued_ref"], "WI-Q1")
        # Repeating delegated without --handle clears prior pending_dispatch fields cleanly.
        self.cli("progress", ref, "--session", "owner", "--stage", "delegated", "--evidence", "plain handoff")
        work2 = stops.load_issues(self.sr)[ref]["work"]
        self.assertNotIn("retry_condition", work2)
        self.assertNotIn("queued_ref", work2)
        self.assertNotIn("structured_handoff", work2)
        cp = stops.read_checkpoint(self.sr, ref)
        self.assertEqual(len(cp["handles"]), 2)
        self.assertEqual(cp["handles"][0]["handle"], "run-abc123")
        self.assertEqual(cp["handles"][1]["retry_condition"], "after review")

        # Reject handoff flags on non-handoff stages (usage error).
        err = self.cli("progress", ref, "--session", "owner", "--stage", "working",
                       "--evidence", "bad", "--handle", "run-xyz", ok=False)
        self.assertEqual(err["code"], "usage")

        # Completing via --stage done auto-resolves open checkpoint.
        self.cli("progress", ref, "--session", "owner", "--stage", "working", "--evidence", "resumed")
        self.cli("progress", ref, "--session", "owner", "--stage", "passed", "--evidence", "green", "--met", "AC1")
        self.cli("progress", ref, "--session", "owner", "--stage", "done", "--evidence", "done", "--met", "AC1")
        self.assertEqual(stops.read_checkpoint(self.sr, ref)["state"], "resolved")

    def test_checkpoint_handles_redaction_clear_empty_and_symlinked_sr_parent(self):
        # Unresolved symlinked state-root parent succeeds (boundary stops at sr, not /tmp or parent).
        real_parent = self.tmp / "real-sr-parent"
        real_parent.mkdir()
        sym_parent = self.tmp / "sym-sr-parent"
        os.symlink(real_parent, sym_parent)
        sr_under_sym = sym_parent / "state"
        cp_sym = stops.write_checkpoint(sr_under_sym, "IT-SYM-OK", summary="ok")
        self.assertEqual(cp_sym["ref"], "IT-SYM-OK")
        self.assertEqual(stops.read_checkpoint(sr_under_sym, "IT-SYM-OK")["ref"], "IT-SYM-OK")

        # G1 redaction applies inside handles; remaining=[] clears while remaining=None preserves.
        tok = "ghp_" + "B" * 36
        stops.write_checkpoint(
            self.sr, "IT-G1H",
            summary="handoff",
            remaining=["step 1", "step 2"],
            handles=[{"stage": "delegated", "handle": f"tok={tok}", "retry_condition": f"see {self.home}/f",
                      "at": "2026-12-23T00:00:00Z"}],
        )
        cp1 = stops.read_checkpoint(self.sr, "IT-G1H")
        raw = json.dumps(cp1["handles"])
        self.assertNotIn(tok, raw)
        self.assertNotIn(str(self.home), raw)
        self.assertEqual(len(cp1["remaining"]), 2)

        stops.write_checkpoint(self.sr, "IT-G1H", summary="keep rem")
        self.assertEqual(len(stops.read_checkpoint(self.sr, "IT-G1H")["remaining"]), 2)
        stops.write_checkpoint(self.sr, "IT-G1H", summary="clear rem", remaining=[])
        self.assertEqual(stops.read_checkpoint(self.sr, "IT-G1H")["remaining"], [])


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
        item = _open_legacy_hitl(self.sr, hitl_type="clarification", title="Clarify",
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
        # Default (persistent.enabled=False): DONE passes even with dirty files (backwards-compatible).
        stops.set_mode(self.sr, "idle", "enforce")
        ref = self.bind_ready("IT-DIRTY", "s1")
        stops.mark_criteria(self.sr, ref, met=["AC1", "AC2"])
        (self.work / "app.py").write_text("x = 42\n", encoding="utf-8")
        self.assertIsNone(self.judge("stop", self.stop_payload("s1")))
        self.assertEqual(stops.read_records(self.sr)[-1]["class"], "done")

        # With persistent.enabled=True: DONE with dirty git is downgraded to dirty_worktree.
        self.enable_persistent()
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

        # Cross-turn guard: Turn 1's checkpoint must NOT authorize Turn 2 to stop early!
        stops.mark_criteria(self.sr, ref, unmet=["AC2"])
        stops.end_turn(self.sr, "s1")
        self.judge("prompt", {"session_id": "s1", "cwd": str(self.work), "hook_event_name": "UserPromptSubmit",
                              "prompt": "Turn 1", "turn_id": "turn-1"})
        turns = stops._turns(self.sr)
        turns["s1"].pop("awaiting_work", None)
        stops._write_private(stops._work_dir(self.sr) / stops.TURNS_FILE, json.dumps(turns), stop_at=self.sr)
        self.cli("checkpoint", "--work-item", ref, "--session", "s1", "--summary", "Turn 1 cp", "--cwd", str(self.work))
        self.assertIsNone(self.judge("stop", self.stop_payload("s1", turn_id="turn-1")))
        self.assertEqual(stops.read_records(self.sr)[-1]["class"], "checkpointed")

        # Turn 2 begins with unchanged git state -> Turn 1 checkpoint is NOT fresh for Turn 2.
        self.judge("prompt", {"session_id": "s1", "cwd": str(self.work), "hook_event_name": "UserPromptSubmit",
                              "prompt": "Turn 2", "turn_id": "turn-2"})
        turns = stops._turns(self.sr)
        turns["s1"].pop("awaiting_work", None)
        stops._write_private(stops._work_dir(self.sr) / stops.TURNS_FILE, json.dumps(turns), stop_at=self.sr)
        out3 = self.judge("stop", self.stop_payload("s1", turn_id="turn-2"))
        self.assertEqual(out3["decision"], "block")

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

        # End-to-end prompt -> edit -> stop MUST block (not suppressed by awaiting_work).
        self.judge("prompt", {"session_id": "s-p-edit", "cwd": str(self.work), "hook_event_name": "UserPromptSubmit",
                              "prompt": "Fix app.py", "turn_id": "t-p-edit"})
        self.judge("edit", {"session_id": "s-p-edit", "cwd": str(self.work),
                            "tool_input": {"file_path": str(self.work / "app.py")}})
        out_pe = self.judge("stop", self.stop_payload("s-p-edit", turn_id="t-p-edit"))
        self.assertEqual(out_pe["decision"], "block")
        self.assertIn("unbound_edits", out_pe["reason"])

        # End-to-end linked-worktree prompt -> git edit -> stop MUST also block.
        wt2 = self.tmp / "wt-unbound-git"
        _git(self.work, "worktree", "add", "-q", "-b", "feat/unbound-git", str(wt2))
        self.judge("prompt", {"session_id": "s-wt-edit", "cwd": str(wt2), "hook_event_name": "UserPromptSubmit",
                              "prompt": "Edit via shell", "turn_id": "t-wt-edit"})
        (wt2 / "app.py").write_text("edited_in_shell = 1\n", encoding="utf-8")
        out_we = self.judge("stop", self.stop_payload("s-wt-edit", cwd=wt2, turn_id="t-wt-edit"))
        self.assertEqual(out_we["decision"], "block")
        self.assertIn("unbound_edits", out_we["reason"])

        # Saving a session-<id> checkpoint authorizes stopping.
        self.cli("checkpoint", "--session", "s-p-edit", "--summary", "Saved unbound edits", "--cwd", str(self.work))
        self.assertIsNone(self.judge("stop", self.stop_payload("s-p-edit", turn_id="t-p-edit")))
        self.assertEqual(stops.read_records(self.sr)[-1]["class"], "checkpointed")

        # Temporary scratchpad writes (/tmp, <sr>/tmp, <cwd>/local/tmp) are ignored by edit mode.
        for temp_path in (
            "/tmp/diag-script.py",
            str(self.sr / "tmp" / "agent-note.py"),
            str(self.work / "local" / "tmp" / "scratch.py"),
        ):
            self.judge("edit", {"session_id": "s-temp-edit", "cwd": str(self.work),
                                "tool_input": {"file_path": temp_path}})
        self.assertIsNone(self.judge("stop", self.stop_payload("s-temp-edit")))
        self.assertEqual(stops.read_records(self.sr)[-1]["class"], "uncertain:unbound")

    def test_stall_escalation_observe_replay_stale_turn_and_concurrency(self):
        # 1. observe mode: even with persistent.enabled=True and host_limit_hit, NEVER writes stall or wake.
        self.enable_persistent(max_reminders=2)
        stops.set_mode(self.sr, "idle", "observe")
        ref_obs = self.bind_ready("IT-OBS", "s-obs")
        self.assertIsNone(self.judge("stop", self.stop_payload("s-obs", host_limit_hit=True)))
        self.assertEqual(stops.read_records(self.sr)[-1]["would"], "escalate")
        self.assertIsNone(stops.read_checkpoint(self.sr, ref_obs))
        self.assertFalse(stops.stall_path(self.sr, ref_obs).exists())
        self.assertEqual(wake.pending_wake_names(self.sr), [])

        # 2. Stale turn_id or terminal_gate never triggers stall escalation.
        self.enable_persistent(max_reminders=2)
        ref_stale = self.bind_ready("IT-STALE", "s-stale")
        self.judge("prompt", {"session_id": "s-stale", "cwd": str(self.work), "hook_event_name": "UserPromptSubmit",
                              "prompt": "t2", "turn_id": "t2"})
        turns = stops._turns(self.sr)
        turns["s-stale"].pop("awaiting_work", None)
        stops._write_private(stops._work_dir(self.sr) / stops.TURNS_FILE, json.dumps(turns), stop_at=self.sr)
        self.assertIsNone(self.judge("stop", self.stop_payload("s-stale", turn_id="t1-old", host_limit_hit=True)))
        self.assertIsNone(stops.read_checkpoint(self.sr, ref_stale))

        # 3. Exhaustion + replayed Stop is 100% idempotent (single stall, single wake, single escalated record).
        self.assertIsNone(self.judge("stop", self.stop_payload("s-stale", turn_id="t2", host_limit_hit=True)))
        cp1 = stops.read_checkpoint(self.sr, ref_stale)
        recs_before = len(stops.read_records(self.sr))
        self.assertIsNone(self.judge("stop", self.stop_payload("s-stale", turn_id="t2", host_limit_hit=True)))
        cp2 = stops.read_checkpoint(self.sr, ref_stale)
        self.assertEqual(cp1["failure_trace"], cp2["failure_trace"])
        self.assertEqual(len(stops.read_records(self.sr)), recs_before)

        # 4. Concurrent Stop hooks at reminder_count == max_reminders - 1: one bounces, one escalates, never > max.
        self.enable_persistent(max_reminders=2, no_progress_limit=2)
        ref_conc = self.bind_ready("IT-CONC", "s-conc")
        (self.work / "app.py").write_text("conc = 0\n", encoding="utf-8")
        self.assertEqual(self.judge("stop", self.stop_payload("s-conc"))["decision"], "block")
        (self.work / "app.py").write_text("conc = 1\n", encoding="utf-8")

        def hit_stop(_):
            return self.judge("stop", self.stop_payload("s-conc"))

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(hit_stop, [0, 1]))
        blocks = [r for r in results if r is not None]
        passes = [r for r in results if r is None]
        self.assertEqual(len(blocks), 1, results)
        self.assertEqual(len(passes), 1, results)
        self.assertEqual(stops.load_issues(self.sr)[ref_conc]["total_reminders"], 2)
        self.assertEqual(stops.read_checkpoint(self.sr, ref_conc)["stall_reason"], "reminder_cap")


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

        # Multiline plan/summary collapses to single line for one_line=True and <=3 lines for full banner.
        cp_ml = stops.write_checkpoint(
            self.sr, "IT-ML", session="s-ml", summary="line1\nline2",
            diagnosis={"plan_adjustment": {"new_approach": "step A\nstep B\r\nstep C"}},
        )
        self.assertEqual(len(stops.format_checkpoint_banner(self.sr, cp_ml, one_line=True).splitlines()), 1)
        self.assertLessEqual(len(stops.format_checkpoint_banner(self.sr, cp_ml, one_line=False).splitlines()), 3)

    def test_cwd_only_recovery_with_home_redaction_subdir_and_sibling_isolation(self):
        # Repo inside self.home -> write_checkpoint stores redacted ~/... in git.worktree.
        home_repo = _init_repo(self.home / "proj-repo")
        # Create real linked worktrees from home_repo so repo == home_repo for both wt_1 and wt_2.
        wt_1 = self.home / "wt-1"
        wt_2 = self.home / "wt-2"
        _git(home_repo, "worktree", "add", "-q", "-b", "feat/a", str(wt_1))
        _git(home_repo, "worktree", "add", "-q", "-b", "feat/b", str(wt_2))
        sub_1 = wt_1 / "nested" / "pkg"
        sub_1.mkdir(parents=True)

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}), \
                mock.patch.object(Path, "home", return_value=self.home):
            cp = stops.write_checkpoint(
                self.sr, "IT-HOME-WT1", session="s-old-wt1", state="stalled", incomplete=True,
                summary="Stalled in wt-1", cwd=wt_1,
            )
            self.assertTrue(cp["git"]["worktree"].startswith("~/"))

            # Fresh session in wt_1's subdirectory recovers IT-HOME-WT1 by cwd.
            res_sub = self.judge("bind", {"session_id": "s-fresh-1", "cwd": str(sub_1),
                                          "hook_event_name": "SessionStart", "source": "startup"})
            self.assertIn("IT-HOME-WT1", res_sub["hookSpecificOutput"]["additionalContext"])

            # Fresh session in sibling worktree wt_2 (or main home_repo) must NOT hijack IT-HOME-WT1.
            res_sib = self.judge("bind", {"session_id": "s-fresh-2", "cwd": str(wt_2),
                                          "hook_event_name": "SessionStart", "source": "startup"})
            self.assertNotIn("IT-HOME-WT1", res_sib["hookSpecificOutput"]["additionalContext"])
            res_main = self.judge("bind", {"session_id": "s-fresh-3", "cwd": str(home_repo),
                                           "hook_event_name": "SessionStart", "source": "startup"})
            self.assertNotIn("IT-HOME-WT1", res_main["hookSpecificOutput"]["additionalContext"])

            # Bound session with explicit ref never falls through to unrelated cwd checkpoints.
            self.bind_ready("IT-BOUND-ONLY", "s-bound-only")
            self.assertIsNone(stops.find_open_checkpoint(self.sr, ref="IT-BOUND-ONLY", session="s-bound-only", cwd=str(wt_1)))

            # Session-owned checkpoint wins over another session's newer cwd checkpoint when ref is None.
            stops.write_checkpoint(self.sr, "IT-SESS-A", session="s-mine", state="stalled", incomplete=True,
                                   summary="mine", cwd=wt_1)
            stops.write_checkpoint(self.sr, "IT-SESS-B", session="s-newer", state="stalled", incomplete=True,
                                   summary="newer other", cwd=wt_1)
            self.assertEqual(
                stops.find_open_checkpoint(self.sr, session="s-mine", cwd=str(wt_1))["ref"],
                "IT-SESS-A",
            )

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
