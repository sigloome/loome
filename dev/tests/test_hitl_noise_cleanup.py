"""Tests for WI-a61cc431: stop misrouting internal errors and non-human reviews into HITL."""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

LOOME_ROOT = Path(__file__).resolve().parents[2]
DW_DIR = LOOME_ROOT / "core" / "delivery-workflow"
for _p in (str(LOOME_ROOT), str(DW_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import autopilot  # noqa: E402
import config as delivery_config  # noqa: E402
from core.handoff import hitl  # noqa: E402
from core.workflow.run_store import RunStore  # noqa: E402
from core.workflow import failure_triage  # noqa: E402

NOW = dt.datetime(2026, 12, 24, 16, 0, tzinfo=dt.timezone.utc)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, check=True, env=env,
    )


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "initial")
    return path


from _legacy_hitl_helper import open_legacy_hitl as _open_legacy_hitl


class TestHitlNoiseCleanup(unittest.TestCase):
    """WI-a61cc431 regression suite."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir(parents=True, exist_ok=True)
        self.sr = self.root / "state"
        self.sr.mkdir(parents=True, exist_ok=True)
        env = mock.patch.dict(os.environ, {
            "HOME": str(self.home),
            "CODEX_HOME": str(self.home / ".codex"),
            "LOOME_STATE_ROOT": str(self.sr),
        })
        env.start()
        self.addCleanup(env.stop)
        self.store = RunStore(autopilot.default_db_path(self.sr))

    def test_failure_triage_title_never_redacts_uuid_to_literal_id(self) -> None:
        """WI-a61cc431: raw wi-UUID in failure_triage never renders as literal `<id>`."""
        raw_id = "wi-bf30c8b1-f001-51a0-8732-d7d4a61cc431"
        rec = failure_triage.upsert_failure(
            self.sr,
            source="prep_failed",
            primary_id=raw_id,
            episode="ep-1",
            code="some_error",
            work_item=raw_id,
            run_id="run-123",
            error_code="some_error",
            error_detail="boom",
            now=NOW,
        )
        item = failure_triage.open_escalation_hitl(self.sr, rec, reason="boom", now=NOW)
        self.assertNotIn("<id>", item["title"])
        self.assertIn("run-123", item["title"])

        rec_with_ref = failure_triage.upsert_failure(
            self.sr,
            source="prep_failed",
            primary_id=raw_id,
            episode="ep-2",
            code="some_error",
            work_item=raw_id,
            run_id="run-456",
            error_code="some_error",
            error_detail="boom",
            meta={"ref": "WI-a61cc431"},
            now=NOW,
        )
        item2 = failure_triage.open_escalation_hitl(self.sr, rec_with_ref, reason="boom", now=NOW)
        self.assertNotIn("<id>", item2["title"])
        self.assertIn("WI-a61cc431", item2["title"])

    def test_auto_accept_recovery_handles_recoverable_codes_and_escalates_conflicts(self) -> None:
        """WI-a61cc431 / D-da97443c: recoverable review/sync/check/conflict codes recover; main_not_synced escalates."""
        policy = dict(delivery_config.AUTO_ACCEPT_DEFAULTS)
        policy["enabled"] = True

        act_conflict, info_conflict = autopilot._auto_accept_recovery(
            policy, {}, {"ok": False, "code": "rebase_conflict", "detail": "CONFLICT"}, None, NOW,
        )
        self.assertEqual(act_conflict, "continue_run")
        self.assertEqual(info_conflict["attempt"], 1)
        self.assertEqual(info_conflict["limit"], policy["max_retries"])

        act_sync, info_sync = autopilot._auto_accept_recovery(
            policy, {}, {"ok": False, "code": "main_not_synced", "detail": "differ"}, None, NOW,
        )
        # D-a7075474 / WI-cd882558: main_not_synced is decoupled as a retryable env transient.
        self.assertEqual(act_sync, "retry_backoff")
        self.assertTrue(info_sync.get("env_transient"))

        act_moved, _ = autopilot._auto_accept_recovery(
            policy, {}, {"ok": False, "code": "main_moved", "detail": "moved"}, None, NOW,
        )
        self.assertEqual(act_moved, "retry_rebase")

        for code in ("review_malformed", "review_empty", "review_quota", "review_unavailable",
                     "review_timeout", "review_failed", "fetch_failed"):
            act, _ = autopilot._auto_accept_recovery(
                policy, {}, {"ok": False, "code": code, "detail": code}, None, NOW,
            )
            self.assertEqual(act, "retry_backoff", f"expected retry_backoff for {code}")

        for code in ("check_failed", "check_timeout", "review_must_fix", "rebase_conflict"):
            act, _ = autopilot._auto_accept_recovery(
                policy, {}, {"ok": False, "code": code, "detail": code}, None, NOW,
            )
            self.assertEqual(act, "continue_run", f"expected continue_run for {code}")

        prompt_timeout = autopilot._auto_accept_continue_prompt(
            {"code": "check_failed", "detail": "TimeoutExpired after 1800s"}, 1, 3,
        )
        self.assertIn("timed out", prompt_timeout)
        self.assertIn("do NOT amend or rebase earlier commits", prompt_timeout)

    def test_auto_accept_policy_many_enables_when_all_repos_enabled(self) -> None:
        """WI-a61cc431: multi-repo branches resolve auto_accept across every changed repo."""
        enabled = {
            **delivery_config.AUTO_ACCEPT_DEFAULTS,
            "enabled": True,
            "max_retries": 3,
            "rebase_retries": 2,
            "fetch_retries": 3,
        }
        stricter = {
            **delivery_config.AUTO_ACCEPT_DEFAULTS,
            "enabled": True,
            "max_retries": 2,
            "rebase_retries": 1,
            "fetch_retries": 2,
        }
        disabled = dict(delivery_config.AUTO_ACCEPT_DEFAULTS)

        with mock.patch.object(autopilot, "_auto_accept_policy", side_effect=[enabled, stricter]):
            merged = autopilot._auto_accept_policy_many([{"repo": "/a"}, {"repo": "/b"}])
            self.assertTrue(merged["enabled"])
            self.assertEqual(merged["max_retries"], 2)
            self.assertEqual(merged["rebase_retries"], 1)

        with mock.patch.object(autopilot, "_auto_accept_policy", side_effect=[enabled, disabled]):
            merged = autopilot._auto_accept_policy_many([{"repo": "/a"}, {"repo": "/b"}])
            self.assertFalse(merged["enabled"])

    def test_suppress_not_reproduced_and_transient_prep_errors(self) -> None:
        """WI-a61cc431: not_reproduced and transient prep errors never open HITL escalation."""
        out: dict = {"failure_hitl_opened": []}

        rec_nr = failure_triage.upsert_failure(
            self.sr,
            source="repro_not_reproduced",
            primary_id="WI-1",
            episode="r-1",
            code="not_reproduced",
            work_item="WI-1",
            run_id="r-1",
            error_code="not_reproduced",
            error_detail="not reproduced",
            now=NOW,
        )
        res = autopilot._open_or_suppress_escalation(
            self.sr, rec_nr, reason="wait cap", out=out, now=NOW, store=self.store,
        )
        self.assertIsNone(res)
        self.assertEqual(out["failure_hitl_opened"], [])
        self.assertEqual(failure_triage.load_failure(self.sr, rec_nr["failure_key"])["state"], "resolved")

        # Prep transient error clears prep-attempts.json for automatic retry.
        prep_path = autopilot._prep_attempts_path(self.sr)
        autopilot._write_private(prep_path, json.dumps({"WI-2": {"run_id": "r-2", "basis": "b"}}))
        autopilot._record_prep_failure(self.sr, {"run_id": "r-2"}, {"id": "WI-2", "alias": "WI-2"},
                                       "malformed_json", "bad json")
        after = json.loads(prep_path.read_text(encoding="utf-8"))
        self.assertNotIn("WI-2", after)

    def test_manual_timeout_runner_empty_auto_cleans_and_commits_resume(self) -> None:
        """WI-a61cc431: empty timeout/runner auto-cleans+retries; timeout with commits resumes."""
        repo = _init_repo(self.root / "repo")
        wt_empty = self.sr / "autopilot" / "worktrees" / "empty-run"
        _git(repo, "clone", str(repo), str(wt_empty))
        prompt_file = self.sr / "prompt.md"
        prompt_file.write_text("do task\n", encoding="utf-8")

        sa_empty = {
            "prompt_file": str(prompt_file),
            "autopilot": {
                "item": {"id": "WI-e", "title": "empty"},
                "repo": str(repo),
                "branch": "autopilot/WI-e",
                "base": "main",
            },
        }
        self.store.create_run(
            "run-empty", kind="background", status="manual",
            work_item_ref="WI-e", worktree=str(wt_empty),
            branch="autopilot/WI-e", error_code="runner",
            start_args=sa_empty,
        )
        row_e = self.store.get_run("run-empty")
        out_e: dict = {"cleaned": [], "requeued": []}
        handled = autopilot._handle_manual_timeout_or_runner(
            self.sr, self.store, row_e, sa_empty, sa_empty["autopilot"], "runner", out_e, NOW,
        )
        self.assertTrue(handled)
        self.assertFalse(wt_empty.exists())
        self.assertEqual(self.store.get_run("run-empty")["status"], "queued")

        wt_commits = self.sr / "autopilot" / "worktrees" / "commit-run"
        _git(repo, "clone", str(repo), str(wt_commits))
        _git(wt_commits, "checkout", "-b", "autopilot/WI-c")
        (wt_commits / "work.txt").write_text("wip\n", encoding="utf-8")
        _git(wt_commits, "add", "work.txt")
        _git(wt_commits, "commit", "-m", "wip commit")

        sa_commits = {
            "cwd": str(wt_commits),
            "prompt_file": str(prompt_file),
            "autopilot": {
                "item": {"id": "WI-c", "title": "commits"},
                "repo": str(repo),
                "branch": "autopilot/WI-c",
                "base": "main",
            },
        }
        self.store.create_run(
            "run-commits", kind="background", status="manual",
            work_item_ref="WI-c", worktree=str(wt_commits),
            branch="autopilot/WI-c", error_code="timeout",
            start_args=sa_commits,
        )
        row_c = self.store.get_run("run-commits")
        out_c: dict = {"cleaned": [], "requeued": []}
        ap_commits = sa_commits["autopilot"]
        handled_c = autopilot._handle_manual_timeout_or_runner(
            self.sr, self.store, row_c, sa_commits, ap_commits, "timeout", out_c, NOW,
        )
        self.assertTrue(handled_c)
        self.assertIs(sa_commits["autopilot"], ap_commits)
        self.assertEqual(self.store.get_run("run-commits")["status"], "queued")
        self.assertEqual(out_c["requeued"][0]["reason"], "timeout_with_commits_resume")

    def test_close_obsolete_dedupes_h4_closes_merged_and_requeues_recoverable(self) -> None:
        """WI-a61cc431: _close_obsolete closes duplicate/merged H4, stale triage, empty H6, and requeues."""
        repo = _init_repo(self.root / "repo-obsolete")
        # Merged branch
        _git(repo, "branch", "autopilot/merged-br", "main")
        # Unmerged recoverable branch
        _git(repo, "checkout", "-b", "autopilot/rec-br")
        (repo / "f.txt").write_text("x\n", encoding="utf-8")
        _git(repo, "add", "f.txt")
        _git(repo, "commit", "-m", "feature")
        _git(repo, "checkout", "main")

        self.store.create_run(
            "run-dup-1", kind="background", status="ready",
            work_item_ref="WI-dup", branch="autopilot/rec-br",
            start_args={"autopilot": {"repo": str(repo), "base": "main", "processed": "ready"}},
        )
        self.store.create_run(
            "run-dup-2", kind="background", status="ready",
            work_item_ref="WI-dup", branch="autopilot/rec-br",
            start_args={"autopilot": {"repo": str(repo), "base": "main", "processed": "ready"}},
        )
        self.store.create_run(
            "run-merged", kind="background", status="ready",
            work_item_ref="WI-merged", branch="autopilot/merged-br",
            start_args={"autopilot": {"repo": str(repo), "base": "main", "processed": "ready"}},
        )
        self.store.create_run(
            "run-new-impl", kind="background", status="done",
            work_item_ref="WI-progressed",
            start_args={"autopilot": {"item": {"id": "WI-progressed"}}},
        )
        self.store.create_run(
            "run-empty-h6", kind="background", status="manual",
            work_item_ref="WI-eh6", error_code="timeout",
            worktree=str(self.sr / "missing-wt"),
            start_args={"autopilot": {"item": {"id": "WI-eh6"}}},
        )

        h_old = _open_legacy_hitl(
            self.sr, hitl_type="acceptance_release", title="Branch ready for WI-dup",
            body="It was not applied automatically: review_malformed (bad).",
            choices=["accept", "rework"], gate="H4",
            origin={"kind": "run", "mode": "question", "run_id": "run-dup-1"},
            now=NOW - dt.timedelta(minutes=5),
        )
        h_new = _open_legacy_hitl(
            self.sr, hitl_type="acceptance_release", title="Branch ready for WI-dup",
            body="It was not applied automatically: review_malformed (bad).",
            choices=["accept", "rework"], gate="H4",
            origin={"kind": "run", "mode": "question", "run_id": "run-dup-2"},
            now=NOW,
        )
        h_merged = _open_legacy_hitl(
            self.sr, hitl_type="acceptance_release", title="Branch ready for WI-merged",
            body="It was not applied automatically: main_moved (moved).",
            choices=["accept", "rework"], gate="H4",
            origin={"kind": "run", "mode": "question", "run_id": "run-merged"},
            now=NOW,
        )
        h_nr = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="Failure escalation for WI-nr (not_reproduced)",
            body="not reproduced", choices=["retry", "cancel"], gate="failure_triage",
            origin={"kind": "record", "record_kind": "failure_triage", "ref": "ft-nr", "work_item": "WI-nr"},
            now=NOW,
        )
        h_prog = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="Failure escalation for WI-progressed (malformed_json)",
            body="prep failed", choices=["retry", "cancel"], gate="failure_triage",
            origin={"kind": "record", "record_kind": "failure_triage", "ref": "ft-prog", "work_item": "WI-progressed"},
            now=NOW - dt.timedelta(minutes=10),
        )
        h_eh6 = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="Run WI-eh6 needs a person (timeout)",
            body="timeout", choices=["save and remove", "keep folder"], gate="H6",
            origin={"kind": "run", "mode": "question", "run_id": "run-empty-h6", "purpose": autopilot.NOTICE},
            outcome={"needs": []},
            now=NOW,
        )

        out: dict = {"closed_questions": [], "cleaned": [], "requeued": []}
        autopilot._close_obsolete(self.sr, self.store, out)

        self.assertEqual(hitl.get(self.sr, h_old["id"])["close_reason"], "superseded")
        self.assertEqual(hitl.get(self.sr, h_new["id"])["close_reason"], "requeued_auto_recovery")
        self.assertEqual(hitl.get(self.sr, h_merged["id"])["close_reason"], "already_merged")
        self.assertEqual(hitl.get(self.sr, h_nr["id"])["close_reason"], "not_reproduced_suppressed")
        self.assertEqual(hitl.get(self.sr, h_prog["id"])["close_reason"], "work_item_progressed")
        self.assertEqual(hitl.get(self.sr, h_eh6["id"])["close_reason"], "empty_worktree_cleaned")

        # Recoverable run had processed cleared so next tick re-enters auto-accept.
        self.assertNotIn("processed", autopilot._ap(autopilot._sa(self.store.get_run("run-dup-2"))))

    def test_d9b711ba7_layer1_allowlist_contract(self) -> None:
        """D-9b711ba7 Layer 1: hitl.open_item enforces structural allowlist contract."""
        # human_reply requires non-empty questions[] or outcome.needs[]
        with self.assertRaises(hitl.HitlError) as ctx:
            _open_legacy_hitl(
                self.sr, hitl_type="triage_decision", title="No questions",
                choices=["yes", "no"], admission_class="human_reply", now=NOW,
            )
        self.assertEqual(ctx.exception.code, "admission_denied")

        ok_reply = _open_legacy_hitl(
            self.sr, hitl_type="triage_decision", title="Real question",
            choices=["yes", "no"], admission_class="human_reply",
            questions=[{"id": "q1", "question": "Proceed with option A?"}],
            work_item_id="WI-q1", run_id="run-q1", branch_head="abc123",
            now=NOW,
        )
        self.assertEqual(ok_reply["admission_class"], "human_reply")
        self.assertEqual(ok_reply["binding"], {"work_item_id": "WI-q1", "run_id": "run-q1", "branch_head": "abc123"})

        # hard_gate requires hard_gate=True
        with self.assertRaises(hitl.HitlError) as ctx:
            _open_legacy_hitl(
                self.sr, hitl_type="permission_admin", title="Fake gate",
                choices=["ok"], admission_class="hard_gate", hard_gate=False, now=NOW,
            )
        self.assertEqual(ctx.exception.code, "admission_denied")

        # explicit_review requires human_review_required=True
        with self.assertRaises(hitl.HitlError) as ctx:
            _open_legacy_hitl(
                self.sr, hitl_type="acceptance_release", title="Unwanted review",
                choices=["accept", "rework"], gate="H4", admission_class="explicit_review",
                human_review_required=False, now=NOW,
            )
        self.assertEqual(ctx.exception.code, "admission_denied")

        ok_rev = _open_legacy_hitl(
            self.sr, hitl_type="acceptance_release", title="Explicit review",
            choices=["accept", "rework"], gate="H4", admission_class="explicit_review",
            human_review_required=True, now=NOW,
        )
        self.assertEqual(ok_rev["admission_class"], "explicit_review")

        # ops_recovery forbidden in human HITL inbox
        with self.assertRaises(hitl.HitlError) as ctx:
            _open_legacy_hitl(
                self.sr, hitl_type="permission_admin", title="Internal error",
                choices=["retry"], admission_class="ops_recovery", now=NOW,
            )
        self.assertEqual(ctx.exception.code, "admission_denied")

        # internal error_code rejected on non-hard-gate items
        with self.assertRaises(hitl.HitlError) as ctx:
            _open_legacy_hitl(
                self.sr, hitl_type="permission_admin", title="Check failed",
                choices=["retry"], error_code="check_failed", now=NOW,
            )
        self.assertEqual(ctx.exception.code, "admission_denied")

    def test_d9b711ba7_layer2_ops_recovery_dual_channel(self) -> None:
        """D-9b711ba7 Layer 2: ops_recovery is physically isolated from Human Inbox and deduped."""
        r1 = hitl.record_ops_recovery(
            self.sr, code="review_malformed", title="Reviewer malformed JSON",
            detail="attempt 1", source="self_apply", action="retry_backoff",
            work_item_id="WI-or1", run_id="run-or1", now=NOW,
        )
        r2 = hitl.record_ops_recovery(
            self.sr, code="review_malformed", title="Reviewer malformed JSON",
            detail="attempt 2", source="self_apply", action="retry_backoff",
            work_item_id="WI-or1", run_id="run-or1", now=NOW,
        )
        self.assertEqual(r1["id"], r2["id"])
        self.assertEqual(r2["count"], 2)
        self.assertEqual(hitl.list_items(self.sr, status="open"), [])
        self.assertEqual(len(hitl.list_ops_recovery(self.sr, status="open")), 1)
        resolved = hitl.resolve_ops_recovery(self.sr, r1["id"], reason="recovered", now=NOW)
        self.assertEqual(resolved["status"], "resolved")
        self.assertEqual(hitl.list_ops_recovery(self.sr, status="open"), [])

        # Suppressed failure_triage writes to ops_recovery instead of Human Inbox.
        out: dict = {"failure_hitl_opened": []}
        rec = failure_triage.upsert_failure(
            self.sr, source="repro_not_reproduced", primary_id="WI-nr2", episode="r-nr2",
            code="not_reproduced", work_item="WI-nr2", run_id="r-nr2",
            error_code="not_reproduced", error_detail="nope", now=NOW,
        )
        self.assertIsNone(autopilot._open_or_suppress_escalation(
            self.sr, rec, reason="suppressed", out=out, now=NOW, store=self.store,
        ))
        self.assertEqual(hitl.list_items(self.sr, status="open"), [])
        ops = hitl.list_ops_recovery(self.sr, status="open")
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0]["code"], "not_reproduced")

    def test_d9b711ba7_layer3_pre_hitl_guard(self) -> None:
        """D-9b711ba7 Layer 3: Pre-HITL Guard blocks merged, progressed, and empty while passing hard gates."""
        repo = _init_repo(self.root / "repo-guard")
        _git(repo, "branch", "autopilot/merged", "main")
        self.assertEqual(
            autopilot.pre_hitl_guard(self.sr, self.store, repo=repo, branch="autopilot/merged", base="main"),
            (False, "already_merged"),
        )
        self.assertEqual(
            autopilot.pre_hitl_guard(self.sr, self.store, repo=repo, branch="autopilot/merged", base="main", hard_gate=True),
            (True, None),
        )
        # Progressed work item
        self.store.create_run("run-old", kind="background", status="manual", work_item_ref="WI-pg")
        self.store.create_run("run-new", kind="background", status="running", work_item_ref="WI-pg")
        self.assertEqual(
            autopilot.pre_hitl_guard(self.sr, self.store, row=self.store.get_run("run-old")),
            (False, "work_item_progressed"),
        )
        # Empty worktree on timeout
        self.store.create_run(
            "run-empty-g", kind="background", status="manual", work_item_ref="WI-eg",
            error_code="timeout", worktree=str(self.sr / "no-such-wt"),
        )
        self.assertEqual(
            autopilot.pre_hitl_guard(self.sr, self.store, row=self.store.get_run("run-empty-g"), code="timeout"),
            (False, "empty_worktree"),
        )

    def test_d9b711ba7_layer4_stale_branch_head_and_count_separation(self) -> None:
        """D-9b711ba7 Layer 4: stale branch_head auto-supersedes; counts stay separated."""
        repo = _init_repo(self.root / "repo-head")
        _git(repo, "checkout", "-b", "autopilot/head-br")
        (repo / "a.txt").write_text("v1\n", encoding="utf-8")
        _git(repo, "add", "a.txt")
        _git(repo, "commit", "-m", "v1")
        old_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
        (repo / "a.txt").write_text("v2\n", encoding="utf-8")
        _git(repo, "add", "a.txt")
        _git(repo, "commit", "-m", "v2")
        _git(repo, "checkout", "main")

        self.store.create_run(
            "run-head", kind="background", status="ready", work_item_ref="WI-hd",
            branch="autopilot/head-br",
            start_args={"autopilot": {"repo": str(repo), "base": "main", "processed": "ready"}},
        )
        h_stale = _open_legacy_hitl(
            self.sr, hitl_type="acceptance_release", title="Branch ready for WI-hd",
            body="Explicit review", choices=["accept", "rework"], gate="H4",
            admission_class="explicit_review", human_review_required=True,
            origin={"kind": "run", "mode": "question", "run_id": "run-head"},
            work_item_id="WI-hd", run_id="run-head", branch_head=old_sha,
            now=NOW,
        )
        out: dict = {"closed_questions": [], "cleaned": [], "requeued": []}
        autopilot._close_obsolete(self.sr, self.store, out)
        self.assertEqual(hitl.get(self.sr, h_stale["id"])["close_reason"], "superseded")

        # Count separation across HITL, notices, and ops_recovery
        _open_legacy_hitl(
            self.sr, hitl_type="triage_decision", title="Info notice",
            choices=[], admission_class="notice", origin={"kind": "notice"}, now=NOW,
        )
        _open_legacy_hitl(
            self.sr, hitl_type="triage_decision", title="Real question",
            choices=["yes", "no"], admission_class="human_reply",
            questions=[{"id": "q1", "question": "Confirm?"}], now=NOW,
        )
        hitl.record_ops_recovery(
            self.sr, code="fetch_failed", title="Transient fetch", source="self_apply", now=NOW,
        )
        import landscape
        snap = landscape.snapshot(self.sr, now=NOW)
        self.assertEqual(snap["counts"], {"hitl_open": 1, "notices_open": 1, "ops_recovery_open": 1})
        self.assertEqual(len(snap["hitl"]), 1)
        self.assertEqual(len(snap["notices"]), 1)
        self.assertEqual(len(snap["ops_recovery"]), 1)

    def test_close_obsolete_same_second_preserves_newest_and_skips_just_opened(self) -> None:
        """WI-a61cc431: same-second H4 dedup preserves append order and never requeues just_opened H4."""
        repo = _init_repo(self.root / "repo-order")
        _git(repo, "checkout", "-b", "autopilot/order-br")
        (repo / "x.txt").write_text("1\n", encoding="utf-8")
        _git(repo, "add", "x.txt")
        _git(repo, "commit", "-m", "c1")
        _git(repo, "checkout", "main")

        for rid in ("run-ord-1", "run-ord-2"):
            self.store.create_run(
                rid, kind="background", status="ready", work_item_ref="WI-ord",
                branch="autopilot/order-br",
                start_args={"autopilot": {"repo": str(repo), "base": "main", "processed": "ready"}},
            )
        # Open two H4 items at the exact same timestamp; the second must always win regardless of UUID sort.
        h1 = _open_legacy_hitl(
            self.sr, hitl_type="acceptance_release", title="Branch ready for WI-ord",
            body="It was not applied automatically: check_failed (x).",
            choices=["accept", "rework"], gate="H4",
            origin={"kind": "run", "mode": "question", "run_id": "run-ord-1"},
            now=NOW,
        )
        h2 = _open_legacy_hitl(
            self.sr, hitl_type="acceptance_release", title="Branch ready for WI-ord",
            body="It was not applied automatically: check_failed (y).",
            choices=["accept", "rework"], gate="H4",
            origin={"kind": "run", "mode": "question", "run_id": "run-ord-2"},
            now=NOW,
        )
        out: dict = {"closed_questions": [], "cleaned": [], "requeued": []}
        autopilot._close_obsolete(self.sr, self.store, out, just_opened={h2["id"]})
        self.assertEqual(hitl.get(self.sr, h1["id"])["close_reason"], "superseded")
        self.assertEqual(hitl.get(self.sr, h2["id"])["status"], "open")
        self.assertEqual(out["requeued"], [])

    def test_undelivered_owner_answer_preserves_empty_runner_worktree_and_h6(self) -> None:
        """WI-a61cc431: empty runner/timeout cleanup never drops a run with an undelivered owner answer."""
        repo = _init_repo(self.root / "repo-undeliv")
        wt = self.sr / "autopilot" / "worktrees" / "undeliv-run"
        _git(repo, "clone", str(repo), str(wt))
        sa = {
            "autopilot": {
                "item": {"id": "WI-undeliv", "title": "answer preserved"},
                "repo": str(repo),
                "branch": "autopilot/WI-undeliv",
                "base": "main",
            },
        }
        self.store.create_run(
            "run-undeliv", kind="background", status="manual",
            work_item_ref="WI-undeliv", worktree=str(wt),
            branch="autopilot/WI-undeliv", error_code="runner",
            start_args=sa,
        )
        inbox = autopilot._inbox(self.sr, "run-undeliv")
        inbox.mkdir(parents=True, exist_ok=True)
        (inbox / f"{autopilot.ANSWER_FILE}H-1111.msg").write_text("use option A\n", encoding="utf-8")

        row = self.store.get_run("run-undeliv")
        out: dict = {"cleaned": [], "requeued": [], "closed_questions": []}
        # 1. _handle_manual_timeout_or_runner must NOT delete worktree or close as done.
        self.assertFalse(autopilot._handle_manual_timeout_or_runner(
            self.sr, self.store, row, sa, sa["autopilot"], "runner", out, NOW,
        ))
        self.assertTrue(wt.exists())
        self.assertEqual(self.store.get_run("run-undeliv")["status"], "manual")

        # 2. pre_hitl_guard must allow the H6 card through.
        self.assertEqual(
            autopilot.pre_hitl_guard(self.sr, self.store, row=row, code="runner"),
            (True, None),
        )

        # 3. _close_obsolete must NOT close the H6 card or delete the worktree.
        h6 = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="Run WI-undeliv needs a person (runner)",
            body="Your earlier answer is kept", choices=["save and remove", "keep folder"], gate="H6",
            origin={"kind": "run", "mode": "question", "run_id": "run-undeliv", "purpose": autopilot.NOTICE},
            outcome={"needs": []},
            now=NOW,
        )
        autopilot._close_obsolete(self.sr, self.store, out)
        self.assertEqual(hitl.get(self.sr, h6["id"])["status"], "open")
        self.assertTrue(wt.exists())
        self.assertEqual(out["cleaned"], [])

    def test_finished_async_self_apply_respects_auto_accept_false(self) -> None:
        """WI-a61cc431: _finished -> _should_run_self_apply_async honors auto_accept: false on loome checkouts."""
        import self_apply

        fake_loome = _init_repo(self.root / "fake-loome")
        (fake_loome / "install").mkdir(parents=True)
        (fake_loome / "core").mkdir(parents=True)
        (fake_loome / "install" / "loome.py").write_text("# stub\n", encoding="utf-8")
        (fake_loome / "core" / "router.md").write_text("# router\n", encoding="utf-8")
        cfg_file = fake_loome / ".loome" / "config" / "project.json"
        cfg_file.parent.mkdir(parents=True)
        cfg_file.write_text(json.dumps({
            "delivery": {
                "project": "fake-loome",
                "repositories": {"fake-loome": {"auto_accept": False}},
            },
        }), encoding="utf-8")
        _git(fake_loome, "add", ".")
        _git(fake_loome, "commit", "-m", "loome shape")
        base_sha = _git(fake_loome, "rev-parse", "main").stdout.strip()

        clone = self.sr / "autopilot" / "worktrees" / "r-async-off"
        _git(fake_loome, "clone", str(fake_loome), str(clone))
        _git(clone, "remote", "remove", "origin")
        _git(clone, "checkout", "-b", "autopilot/off")
        (clone / "change.txt").write_text("hi\n", encoding="utf-8")
        _git(clone, "add", "change.txt")
        _git(clone, "commit", "-m", "feat")

        self.store.create_run(
            "r-async-off", kind="background", status="ready",
            work_item_ref="WI-off", worktree=str(clone), branch="autopilot/off",
            start_args={"autopilot": {"item": {"id": "WI-off"}, "repo": str(fake_loome),
                                      "branch": "autopilot/off", "base": base_sha}},
        )
        out: dict = {"applied": [], "accepted": [], "manual": [], "cleaned": [],
                     "items_opened": [], "denials": [], "warnings": [], "skipped": []}
        items = autopilot._Items(self.sr, None, NOW, None)
        launched = []
        with mock.patch.dict(os.environ, {"LOOME_SYNC_SELF_APPLY": "", "LOOME_STATE_ROOT": str(self.sr)}), \
                mock.patch.object(autopilot, "_launch_self_apply_async",
                                  side_effect=lambda *a, **k: launched.append((a, k)) or {}):
            self.assertFalse(autopilot._should_run_self_apply_async(self_apply.for_tick, str(fake_loome)))
            autopilot._finished(self.sr, self.store, items, out, self_apply=self_apply.for_tick, now=NOW)
        self.assertEqual(launched, [])
        h4 = [i for i in hitl.list_items(self.sr, status="open") if i.get("gate") == "H4"]
        self.assertEqual(len(h4), 1)
        self.assertEqual(h4[0].get("admission_class"), "explicit_review")

    def test_escalate_empty_runner_requeue_and_launch_row_reprepares_cleanly(self) -> None:
        """WI-a61cc431: sessionless _escalate requeues empty runner/timeout and _launch_row clones a fresh cwd."""
        origin = self.root / "origin-relaunch.git"
        _git(self.root, "init", "--bare", str(origin))
        repo = _init_repo(self.root / "repo-relaunch")
        _git(repo, "remote", "add", "origin", str(origin))
        _git(repo, "push", "-q", "-u", "origin", "main")
        wt = self.sr / "autopilot" / "worktrees" / "r-relaunch"
        _git(repo, "clone", str(repo), str(wt))
        _git(wt, "remote", "remove", "origin")
        _git(wt, "checkout", "-b", "autopilot/WI-rl")
        prompt_file = self.sr / "orig-prompt.md"
        prompt_file.write_text("implement WI-rl\n", encoding="utf-8")

        sa = {
            "cwd": str(wt),
            "prompt_file": str(prompt_file),
            "autopilot": {
                "item": {"id": "WI-rl", "alias": "WI-rl", "title": "relaunch", "repos": ["repo-relaunch"]},
                "repo": str(repo),
                "branch": "autopilot/WI-rl",
                "base": _git(repo, "rev-parse", "main").stdout.strip(),
            },
        }
        self.store.create_run(
            "r-relaunch", kind="background", status="interrupted",
            host="claude-code", work_item_ref="WI-rl", worktree=str(wt),
            branch="autopilot/WI-rl", start_args=sa,
        )
        out: dict = {"manual": [], "cleaned": [], "requeued": [], "started": [], "skipped": [],
                     "warnings": [], "t2_exceptions": []}
        items = autopilot._Items(self.sr, None, NOW, None)
        autopilot._escalate(self.store, items, self.store.get_run("r-relaunch"), "runner", out)

        row_q = self.store.get_run("r-relaunch")
        self.assertEqual(row_q["status"], "queued")
        self.assertFalse(wt.exists())
        self.assertIsNone(row_q["worktree"])
        self.assertNotIn("cwd", row_q["start_args"])
        self.assertNotIn("cleaned", row_q["start_args"]["autopilot"])
        self.assertTrue(row_q["start_args"]["autopilot"]["already_linked"])
        self.assertEqual(hitl.list_items(self.sr, status="open"), [])

        # _launch_row on the requeued run must prepare a brand-new existing directory and pass it as --cwd.
        launched_argv: list[list[str]] = []
        ctx = autopilot._Ctx(
            sr=self.sr, store=self.store, cfg={"enabled": True}, items=items, ctx={},
            launcher=lambda argv, _rid: launched_argv.append(argv) or 43210,
            intake_start=None,
            resolve_repo=lambda name: repo if name == "repo-relaunch" else None,
            intake_ready=None, sched_cfg=None, now=NOW, out=out,
            project_root=repo,
        )
        res = autopilot._launch_row(ctx, row_q)
        self.assertEqual(res, "started")
        self.assertEqual(len(launched_argv), 1)
        cwd_idx = launched_argv[0].index("--cwd")
        new_cwd = Path(launched_argv[0][cwd_idx + 1])
        self.assertTrue(new_cwd.is_dir())
        self.assertNotEqual(str(new_cwd), str(wt))

        # Liveness guard: live process must never have its worktree deleted.
        wt_live = self.sr / "autopilot" / "worktrees" / "r-live"
        _git(repo, "clone", str(repo), str(wt_live))
        sa_live = {
            "cwd": str(wt_live),
            "prompt_file": str(prompt_file),
            "autopilot": {"item": {"id": "WI-live"}, "repo": str(repo), "branch": "autopilot/WI-live", "base": "main"},
        }
        self.store.create_run(
            "r-live", kind="background", status="manual", work_item_ref="WI-live",
            worktree=str(wt_live), branch="autopilot/WI-live", error_code="runner", start_args=sa_live,
        )
        with mock.patch.object(autopilot, "_effective_liveness", return_value="live"):
            self.assertFalse(autopilot._handle_manual_timeout_or_runner(
                self.sr, self.store, self.store.get_run("r-live"), sa_live, sa_live["autopilot"],
                "runner", {"cleaned": [], "requeued": []}, NOW,
            ))
        self.assertTrue(wt_live.exists())

    def test_close_obsolete_resolves_40_char_sha_base_and_protects_hard_gates(self) -> None:
        """WI-a61cc431: 40-char ap['base'] SHA detects merged branches; hard-gate/post-merge H4 & triage stay open."""
        repo = _init_repo(self.root / "repo-sha")
        base_sha = _git(repo, "rev-parse", "main").stdout.strip()
        self.assertEqual(len(base_sha), 40)

        # Create a feature branch, commit on it, then merge it into main.
        _git(repo, "checkout", "-b", "autopilot/sha-merged")
        (repo / "m.txt").write_text("merged\n", encoding="utf-8")
        _git(repo, "add", "m.txt")
        _git(repo, "commit", "-m", "merged feat")
        _git(repo, "checkout", "main")
        _git(repo, "merge", "--no-ff", "autopilot/sha-merged", "-m", "merge feat")

        # Create an unmerged branch from base_sha.
        _git(repo, "checkout", "-b", "autopilot/sha-open", base_sha)
        (repo / "u.txt").write_text("open\n", encoding="utf-8")
        _git(repo, "add", "u.txt")
        _git(repo, "commit", "-m", "unmerged feat")
        _git(repo, "checkout", "main")

        self.store.create_run(
            "run-sha-m", kind="background", status="ready", work_item_ref="WI-sha-m",
            branch="autopilot/sha-merged",
            start_args={"autopilot": {"repo": str(repo), "base": base_sha, "processed": "ready"}},
        )
        self.store.create_run(
            "run-sha-u", kind="background", status="ready", work_item_ref="WI-sha-u",
            branch="autopilot/sha-open",
            start_args={"autopilot": {"repo": str(repo), "base": base_sha, "processed": "ready"}},
        )
        h_m = _open_legacy_hitl(
            self.sr, hitl_type="acceptance_release", title="Branch ready for WI-sha-m",
            body="Waiting for review.", choices=["accept", "rework"], gate="H4",
            origin={"kind": "run", "mode": "question", "run_id": "run-sha-m"}, now=NOW,
        )
        h_u = _open_legacy_hitl(
            self.sr, hitl_type="acceptance_release", title="Branch ready for WI-sha-u",
            body="Waiting for review.", choices=["accept", "rework"], gate="H4",
            origin={"kind": "run", "mode": "question", "run_id": "run-sha-u"}, now=NOW,
        )

        # Older post-merge hard-gate H4 must NOT be superseded by a newer H4 for the same WI.
        self.store.create_run(
            "run-hg-old", kind="background", status="ready", work_item_ref="WI-hg",
            branch="autopilot/sha-open",
            start_args={"autopilot": {"repo": str(repo), "base": base_sha, "processed": "ready"}},
        )
        self.store.create_run(
            "run-hg-new", kind="background", status="ready", work_item_ref="WI-hg",
            branch="autopilot/sha-open",
            start_args={"autopilot": {"repo": str(repo), "base": base_sha, "processed": "ready"}},
        )
        h_hg_old = _open_legacy_hitl(
            self.sr, hitl_type="acceptance_release", title="Branch ready for WI-hg",
            body="Post-merge step stopped.", choices=["accept", "rework"], gate="H4",
            hard_gate=True, admission_class="hard_gate",
            origin={"kind": "run", "mode": "question", "run_id": "run-hg-old",
                    "failure_code": "sync_failed", "post_merge_sha": "deadbeef"},
            now=NOW - dt.timedelta(minutes=5),
        )
        h_hg_new = _open_legacy_hitl(
            self.sr, hitl_type="acceptance_release", title="Branch ready for WI-hg",
            body="Waiting for review.", choices=["accept", "rework"], gate="H4",
            origin={"kind": "run", "mode": "question", "run_id": "run-hg-new"},
            now=NOW,
        )

        # Failed/empty_worktree_cleaned and repro `done` runs must NOT count as work_item_progressed,
        # and hard_gate failure_triage items must never be auto-closed.
        self.store.create_run(
            "run-cleaned-done", kind="background", status="done", work_item_ref="WI-ft-fail",
            error_code="timeout", error_detail="empty_worktree_cleaned:timeout",
        )
        self.store.create_run(
            "run-repro-done", kind="background", status="done", work_item_ref="WI-ft-fail",
            start_args={"autopilot": {"repro": {"id": "WI-ft-fail"}}},
        )
        h_ft_keep = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="Failure escalation for WI-ft-fail",
            body="needs attention", choices=["retry", "cancel"], gate="failure_triage",
            origin={"kind": "record", "record_kind": "failure_triage", "ref": "ft-keep", "work_item": "WI-ft-fail"},
            now=NOW - dt.timedelta(minutes=10),
        )
        self.store.create_run(
            "run-real-done", kind="background", status="done", work_item_ref="WI-ft-hg",
        )
        h_ft_hg = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="Hard gate triage for WI-ft-hg",
            body="safety gate", choices=["retry", "cancel"], gate="failure_triage",
            hard_gate=True, admission_class="hard_gate",
            origin={"kind": "record", "record_kind": "failure_triage", "ref": "ft-hg", "work_item": "WI-ft-hg"},
            now=NOW - dt.timedelta(minutes=10),
        )

        out: dict = {"closed_questions": [], "cleaned": [], "requeued": []}
        autopilot._close_obsolete(self.sr, self.store, out)

        self.assertEqual(hitl.get(self.sr, h_m["id"])["close_reason"], "already_merged")
        self.assertEqual(hitl.get(self.sr, h_u["id"])["status"], "open")
        self.assertEqual(hitl.get(self.sr, h_hg_old["id"])["status"], "open")
        self.assertEqual(hitl.get(self.sr, h_hg_new["id"])["status"], "open")
        self.assertEqual(hitl.get(self.sr, h_ft_keep["id"])["status"], "open")
        self.assertEqual(hitl.get(self.sr, h_ft_hg["id"])["status"], "open")
        # pre_hitl_guard also excludes cleaned/repro done runs from work_item_progressed.
        self.assertEqual(
            autopilot.pre_hitl_guard(self.sr, self.store, work_item_id="WI-ft-fail"),
            (True, None),
        )

    def test_pre_hitl_guard_wired_in_production_paths(self) -> None:
        """WI-a61cc431: pre_hitl_guard blocks merged H4 and progressed failure_triage in real call paths."""
        repo = _init_repo(self.root / "repo-wired")
        base_sha = _git(repo, "rev-parse", "main").stdout.strip()
        _git(repo, "checkout", "-b", "autopilot/already-in-main")
        (repo / "z.txt").write_text("z\n", encoding="utf-8")
        _git(repo, "add", "z.txt")
        _git(repo, "commit", "-m", "z")
        _git(repo, "checkout", "main")
        _git(repo, "merge", "--no-ff", "autopilot/already-in-main", "-m", "merge z")

        self.store.create_run(
            "run-wired-h4", kind="background", status="ready", work_item_ref="WI-wired-h4",
            branch="autopilot/already-in-main",
            start_args={"autopilot": {"item": {"id": "WI-wired-h4"}, "repo": str(repo),
                                      "branch": "autopilot/already-in-main", "base": base_sha,
                                      "outcome": {"outcome": "done", "summary": "ok", "done": [], "left": [], "needs": [],
                                                  "evidence": "", "message": "", "error": None, "structured": True}}},
        )
        row = self.store.get_run("run-wired-h4")
        sa = autopilot._sa(row)
        ap = autopilot._ap(sa)
        out: dict = {"applied": [], "accepted": [], "manual": [], "cleaned": [], "warnings": []}
        items = autopilot._Items(self.sr, None, NOW, None)
        opened: list[str] = []
        pre_ops = hitl.record_ops_recovery(
            self.sr, code="review_malformed", title="Prior transient failure",
            detail="earlier attempt", source="self_apply", action="retry_backoff",
            work_item_id="WI-wired-h4", run_id="run-wired-h4", now=NOW,
        )
        autopilot._settle_self_apply_result(
            self.sr, self.store, items, row, sa, ap, None, out, NOW, None,
            {"repo": str(repo), "branch": "autopilot/already-in-main", "base": base_sha},
            [{"repo": str(repo), "branch": "autopilot/already-in-main", "base": base_sha}],
            None, None, opened, False,
        )
        self.assertEqual(opened, [])
        self.assertEqual(hitl.list_items(self.sr, status="open"), [])
        self.assertEqual(hitl.list_ops_recovery(self.sr, status="open"), [])
        resolved_ops = hitl.list_ops_recovery(self.sr, status="resolved")
        self.assertTrue(any(o["id"] == pre_ops["id"] and o.get("close_reason") == "already_merged" for o in resolved_ops))

        # Progressed work item blocks failure_triage escalation via _open_or_suppress_escalation.
        self.store.create_run("run-ft-src", kind="background", status="manual", work_item_ref="WI-wired-ft")
        self.store.create_run("run-ft-next", kind="background", status="running", work_item_ref="WI-wired-ft")
        rec = failure_triage.upsert_failure(
            self.sr, source="stop_stall", primary_id="WI-wired-ft", episode="ep1",
            code="stop_stall", work_item="WI-wired-ft", run_id="run-ft-src",
            error_code="stop_stall", error_detail="stalled", now=NOW,
        )
        out_ft: dict = {"failure_hitl_opened": []}
        self.assertIsNone(autopilot._open_or_suppress_escalation(
            self.sr, rec, reason="wait cap", out=out_ft, now=NOW, store=self.store,
        ))
        self.assertEqual(out_ft["failure_hitl_opened"], [])
        self.assertEqual(failure_triage.load_failure(self.sr, rec["failure_key"])["state"], "resolved")

    def test_non_resumable_continue_run_sets_escalated_reason_and_prevents_loop(self) -> None:
        """WI-a61cc431: non-resumable continue_run records escalated_reason so _close_obsolete never loops."""
        repo = _init_repo(self.root / "repo-nonres")
        base_sha = _git(repo, "rev-parse", "main").stdout.strip()
        _git(repo, "checkout", "-b", "autopilot/nonres")
        (repo / "a.txt").write_text("a\n", encoding="utf-8")
        _git(repo, "add", "a.txt")
        _git(repo, "commit", "-m", "feat")
        _git(repo, "checkout", "main")

        # No session and no prompt_file -> continue_run cannot resume.
        self.store.create_run(
            "run-nonres", kind="background", status="ready", work_item_ref="WI-nonres",
            branch="autopilot/nonres", worktree=str(self.sr / "missing-clone"),
            start_args={"autopilot": {"item": {"id": "WI-nonres"}, "repo": str(repo),
                                      "branch": "autopilot/nonres", "base": base_sha,
                                      "outcome": {"outcome": "done", "summary": "ok", "done": [], "left": [],
                                                  "needs": [], "evidence": "", "message": "", "error": None,
                                                  "structured": True}}},
        )
        row = self.store.get_run("run-nonres")
        sa = autopilot._sa(row)
        ap = autopilot._ap(sa)
        out: dict = {"applied": [], "accepted": [], "manual": [], "cleaned": [], "warnings": []}
        items = autopilot._Items(self.sr, None, NOW, None)
        opened: list[str] = []
        policy = {**delivery_config.AUTO_ACCEPT_DEFAULTS, "enabled": True}
        with mock.patch.object(autopilot, "_auto_accept_policy", return_value=policy):
            autopilot._settle_self_apply_result(
                self.sr, self.store, items, row, sa, ap, None, out, NOW, None,
                {"repo": str(repo), "branch": "autopilot/nonres", "base": base_sha},
                [{"repo": str(repo), "branch": "autopilot/nonres", "base": base_sha}],
                {"ok": False, "code": "check_failed", "detail": "1 test failed"},
                None, opened, gate_raised=True,
            )
        self.store.set_fields("run-nonres", start_args=sa)
        self.assertEqual(len(opened), 1)
        self.assertEqual(ap["auto_accept"]["escalated_reason"], "gate_raised")
        h4 = hitl.get(self.sr, opened[0])
        self.assertEqual(h4["origin"]["failure_code"], "check_failed")

        # Next tick _close_obsolete must NOT requeue it or close the H4 card.
        obs_out: dict = {"closed_questions": [], "cleaned": [], "requeued": []}
        autopilot._close_obsolete(self.sr, self.store, obs_out)
        self.assertEqual(obs_out["requeued"], [])
        self.assertEqual(hitl.get(self.sr, opened[0])["status"], "open")

    def test_hitl_open_item_questions_validation_redaction_and_notice_invariants(self) -> None:
        """WI-a61cc431: open_item validates/redacts questions and enforces notice invariants."""
        # Non-list / str / non-dict questions rejected cleanly
        for bad_q in ("not-a-list", ["str-elem"], [123]):
            with self.subTest(bad_q=bad_q), self.assertRaises(hitl.HitlError) as ctx:
                _open_legacy_hitl(
                    self.sr, hitl_type="triage_decision", title="Bad Q",
                    choices=["yes"], questions=bad_q, now=NOW,
                )
            self.assertEqual(ctx.exception.code, "usage")

        # G1 redaction applied to string fields inside questions
        secret_tok = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
        q_item = _open_legacy_hitl(
            self.sr, hitl_type="triage_decision", title="Redacted Q",
            choices=["yes", "no"], admission_class="human_reply",
            questions=[{"id": "q1", "question": f"Use {secret_tok} for alice@example.com?"}],
            now=NOW,
        )
        persisted = hitl.get(self.sr, q_item["id"])
        q_text = persisted["questions"][0]["question"]
        self.assertNotIn(secret_tok, q_text)
        self.assertNotIn("alice@example.com", q_text)

        # Notice invariants: admission_class='notice' must have origin.kind=='notice' and empty choices
        with self.assertRaises(hitl.HitlError) as ctx:
            _open_legacy_hitl(
                self.sr, hitl_type="triage_decision", title="Sneaky notice with choices",
                choices=["retry"], admission_class="notice", origin={"kind": "notice"},
                error_code="check_failed", now=NOW,
            )
        self.assertEqual(ctx.exception.code, "admission_denied")

        with self.assertRaises(hitl.HitlError) as ctx:
            _open_legacy_hitl(
                self.sr, hitl_type="triage_decision", title="Sneaky notice with run origin",
                choices=[], admission_class="notice", origin={"kind": "run"},
                error_code="check_failed", now=NOW,
            )
        self.assertEqual(ctx.exception.code, "admission_denied")

    def test_delivery_dashboard_and_workbench_ops_recovery_counts_and_badges(self) -> None:
        """WI-a61cc431: delivery.py, dashboard.py, and workbench_server.py expose separated channels & UI badge."""
        import argparse
        import dashboard
        import delivery
        import workbench_server

        _open_legacy_hitl(
            self.sr, hitl_type="triage_decision", title="Human decision",
            choices=["yes", "no"], admission_class="human_reply",
            questions=[{"id": "q1", "question": "Approve?"}],
            work_item_id="WI-ui1", run_id="run-ui1", branch_head="1234567", now=NOW,
        )
        _open_legacy_hitl(
            self.sr, hitl_type="triage_decision", title="Info digest",
            choices=[], admission_class="notice", origin={"kind": "notice"}, now=NOW,
        )
        hitl.record_ops_recovery(
            self.sr, code="review_quota", title="Quota backoff",
            source="self_apply", action="retry_backoff", work_item_id="WI-ui1", now=NOW,
        )

        # 1. delivery.py hitl list output
        args = argparse.Namespace(hitlcmd="list", all=False, include_notices=False, grouped=False, db=None)
        with mock.patch.dict(os.environ, {"LOOME_STATE_ROOT": str(self.sr)}), \
                mock.patch.object(delivery, "_hitl_ctx", return_value={}):
            res = delivery.run_hitl(args)
        self.assertEqual(res["counts"], {"hitl_open": 1, "notices_open": 1, "ops_recovery_open": 1})
        self.assertEqual(len(res["items"]), 1)
        self.assertEqual(res["items"][0]["admission_class"], "human_reply")
        self.assertEqual(res["items"][0]["binding"], {
            "work_item_id": "WI-ui1", "run_id": "run-ui1", "branch_head": "1234567",
        })
        self.assertEqual(len(res["ops_recovery"]), 1)

        # 2. dashboard.py build output
        dash = dashboard.build(self.sr)
        self.assertEqual(dash["fleet"]["counts"]["blocking_hitl"], 1)
        self.assertEqual(dash["fleet"]["counts"]["notices"], 1)
        self.assertEqual(dash["fleet"]["counts"]["ops_recovery"], 1)
        self.assertEqual(len(dash["ops_recovery"]), 1)

        # 3. workbench_server.py HTML includes Ops Recovery section and count > 1 badge guard
        self.assertIn("cnt-ops-recovery", workbench_server.INDEX_HTML)
        self.assertIn("view-ops-recovery", workbench_server.INDEX_HTML)
        self.assertIn("cnt > 1", workbench_server.INDEX_HTML)
        self.assertIn("parts.join(' · ')", workbench_server.INDEX_HTML)

    def test_close_obsolete_to_finished_requeues_already_cleaned_clone(self) -> None:
        """WI-a61cc431: _close_obsolete -> _finished retries already-brought-back branch when clone was removed."""
        repo = _init_repo(self.root / "repo-cleaned-requeue")
        base_sha = _git(repo, "rev-parse", "main").stdout.strip()
        _git(repo, "checkout", "-b", "autopilot/cleaned-rec")
        (repo / "feat.txt").write_text("done\n", encoding="utf-8")
        _git(repo, "add", "feat.txt")
        _git(repo, "commit", "-m", "feature commit")
        _git(repo, "checkout", "main")

        deleted_wt = self.sr / "autopilot" / "worktrees" / "already-deleted"
        self.assertFalse(deleted_wt.exists())

        self.store.create_run(
            "run-cleaned-rec", kind="background", status="ready",
            work_item_ref="WI-clean-rec", worktree=str(deleted_wt),
            branch="autopilot/cleaned-rec",
            start_args={
                "autopilot": {
                    "item": {"id": "WI-clean-rec", "title": "cleaned retry"},
                    "repo": str(repo),
                    "branch": "autopilot/cleaned-rec",
                    "base": base_sha,
                    "cleaned": True,
                    "processed": "ready",
                    "outcome": {"outcome": "done", "summary": "all tests pass", "done": ["feat"],
                                "left": [], "needs": [], "structured": True},
                },
            },
        )
        h_rec = _open_legacy_hitl(
            self.sr, hitl_type="acceptance_release", title="Branch ready for WI-clean-rec",
            body="It was not applied automatically: review_malformed (bad json).",
            choices=["accept", "rework"], gate="H4",
            origin={"kind": "run", "mode": "question", "run_id": "run-cleaned-rec",
                    "failure_code": "review_malformed"},
            now=NOW - dt.timedelta(minutes=2),
        )
        # Also verify _H4_CONTINUE_CODES (`check_failed`) on a deleted clone does NOT requeue.
        self.store.create_run(
            "run-cleaned-chk", kind="background", status="ready",
            work_item_ref="WI-clean-chk", worktree=str(deleted_wt),
            branch="autopilot/cleaned-rec",
            start_args={
                "autopilot": {
                    "item": {"id": "WI-clean-chk"},
                    "repo": str(repo),
                    "branch": "autopilot/cleaned-rec",
                    "base": base_sha,
                    "cleaned": True,
                    "processed": "ready",
                },
            },
        )
        h_chk = _open_legacy_hitl(
            self.sr, hitl_type="acceptance_release", title="Branch ready for WI-clean-chk",
            body="It was not applied automatically: check_failed (test failed).",
            choices=["accept", "rework"], gate="H4",
            origin={"kind": "run", "mode": "question", "run_id": "run-cleaned-chk",
                    "failure_code": "check_failed"},
            now=NOW - dt.timedelta(minutes=2),
        )

        obs_out: dict = {"closed_questions": [], "cleaned": [], "requeued": []}
        autopilot._close_obsolete(self.sr, self.store, obs_out)
        self.assertEqual(hitl.get(self.sr, h_rec["id"])["close_reason"], "requeued_auto_recovery")
        self.assertEqual(hitl.get(self.sr, h_chk["id"])["status"], "open")
        self.assertEqual(obs_out["requeued"], [{"run_id": "run-cleaned-rec", "reason": "h4_recovery:review_malformed"}])

        # Now run _finished on the requeued row whose clone is deleted: must invoke self_apply, NOT head_unreadable H6!
        seen_apply: list[tuple[str, str]] = []
        fin_out: dict = {"applied": [], "accepted": [], "manual": [], "cleaned": [],
                         "items_opened": [], "denials": [], "warnings": [], "skipped": []}
        items = autopilot._Items(self.sr, None, NOW, None)
        autopilot._finished(
            self.sr, self.store, items, fin_out,
            self_apply=lambda r, b: seen_apply.append((r, b)) or {"ok": True, "sha": "c" * 40},
            now=NOW,
        )
        self.assertEqual(seen_apply, [(str(repo), "autopilot/cleaned-rec")])
        self.assertEqual(fin_out["applied"], [{"run_id": "run-cleaned-rec", "sha": "c" * 40}])
        self.assertEqual(fin_out["manual"], [])
        self.assertEqual([i for i in hitl.list_items(self.sr, status="open") if i.get("gate") == "H6"], [])
        row_after = self.store.get_run("run-cleaned-rec")
        self.assertEqual(row_after["status"], "ready")
        self.assertEqual(row_after["start_args"]["autopilot"]["applied"], "c" * 40)

    def test_multi_repo_h4_merge_and_head_binding(self) -> None:
        """WI-a61cc431: multi-repo H4 is merged only when EVERY changed repo is merged and head binding is order-stable."""
        repo_a = _init_repo(self.root / "repo-multi-a")
        repo_b = _init_repo(self.root / "repo-multi-b")
        base_a = _git(repo_a, "rev-parse", "main").stdout.strip()
        base_b = _git(repo_b, "rev-parse", "main").stdout.strip()

        # Commit on branch in both repos; merge ONLY repo_a into main, leave repo_b unmerged.
        _git(repo_a, "checkout", "-b", "autopilot/WI-multi")
        (repo_a / "a.txt").write_text("a\n", encoding="utf-8")
        _git(repo_a, "add", "a.txt")
        _git(repo_a, "commit", "-m", "feat a")
        _git(repo_a, "checkout", "main")
        _git(repo_a, "merge", "--no-ff", "autopilot/WI-multi", "-m", "merge a")

        _git(repo_b, "checkout", "-b", "autopilot/WI-multi")
        (repo_b / "b.txt").write_text("b\n", encoding="utf-8")
        _git(repo_b, "add", "b.txt")
        _git(repo_b, "commit", "-m", "feat b")
        _git(repo_b, "checkout", "main")

        entry_a = {"name": "repo-a", "repo": str(repo_a), "branch": "autopilot/WI-multi", "base": base_a}
        entry_b = {"name": "repo-b", "repo": str(repo_b), "branch": "autopilot/WI-multi", "base": base_b}

        # pre_hitl_guard must NOT suppress as already_merged while repo_b is still unmerged.
        self.assertEqual(
            autopilot.pre_hitl_guard(self.sr, self.store, repos=[entry_a, entry_b]),
            (True, None),
        )

        # Open H4 via _settle_self_apply_result with changed=[entry_b, entry_a] (different order from ap["repos"]).
        self.store.create_run(
            "run-multi", kind="background", status="ready", work_item_ref="WI-multi",
            branch="autopilot/WI-multi",
            start_args={
                "autopilot": {
                    "item": {"id": "WI-multi", "repos": ["repo-a", "repo-b"]},
                    "repos": [entry_a, entry_b],
                    "outcome": {"outcome": "done", "summary": "ok", "done": [], "left": [], "needs": [],
                                "evidence": "", "message": "", "error": None, "structured": True},
                },
            },
        )
        row = self.store.get_run("run-multi")
        sa = autopilot._sa(row)
        ap = autopilot._ap(sa)
        out: dict = {"applied": [], "accepted": [], "manual": [], "cleaned": [], "warnings": []}
        items = autopilot._Items(self.sr, None, NOW, None)
        opened: list[str] = []
        autopilot._settle_self_apply_result(
            self.sr, self.store, items, row, sa, ap, None, out, NOW, None,
            entry_b, [entry_b, entry_a], None, None, opened, False,
        )
        self.store.set_fields("run-multi", start_args=sa)
        self.assertEqual(len(opened), 1)
        h4 = hitl.get(self.sr, opened[0])
        self.assertTrue(str((h4.get("binding") or {}).get("branch_head") or "").startswith("multi:"))

        # _close_obsolete must NOT close as already_merged or falsely supersede due to repo ordering.
        obs1: dict = {"closed_questions": [], "cleaned": [], "requeued": []}
        autopilot._close_obsolete(self.sr, self.store, obs1)
        self.assertEqual(hitl.get(self.sr, h4["id"])["status"], "open")

        # Merge repo_b into main too -> now BOTH repos are merged -> _close_obsolete closes as already_merged.
        _git(repo_b, "merge", "--no-ff", "autopilot/WI-multi", "-m", "merge b")
        obs2: dict = {"closed_questions": [], "cleaned": [], "requeued": []}
        autopilot._close_obsolete(self.sr, self.store, obs2)
        self.assertEqual(hitl.get(self.sr, h4["id"])["close_reason"], "already_merged")

    def test_open_or_suppress_escalation_diag_question_repro_settle_and_post_triage_codes(self) -> None:
        """WI-a61cc431: preserve diagnostician hitl_question, settle suppressed repro, and keep post-triage codes."""
        # 1. Explicit diagnostician hitl_question on repro_not_reproduced must NOT be suppressed.
        rec_q = failure_triage.upsert_failure(
            self.sr, source="repro_not_reproduced", primary_id="WI-diag-q", episode="r-dq",
            code="not_reproduced", work_item="WI-diag-q", run_id="r-dq",
            error_code="not_reproduced", error_detail="unclear env", now=NOW,
        )
        out_q: dict = {"failure_hitl_opened": []}
        item_q = autopilot._open_or_suppress_escalation(
            self.sr, rec_q, reason="diagnostician needs clarification", out=out_q, now=NOW, store=self.store,
            question="Which tenant config triggers this bug?",
            options=["staging", "prod-like"],
        )
        self.assertIsNotNone(item_q)
        self.assertEqual(item_q["admission_class"], "human_reply")
        self.assertEqual(out_q["failure_hitl_opened"], [item_q["id"]])

        # 2. Suppressed repro_not_reproduced (no question) STILL calls intake_repro so work item is settled.
        repro_res = {"outcome": "not_reproduced", "evidence": "passed on main", "run_id": "r-nr-settle"}
        self.store.create_run(
            "r-nr-settle", kind="background", status="done", work_item_ref="WI-nr-settle",
            start_args={"autopilot": {"repro": {"id": "WI-nr-settle"}, "repro_option_a_pending": True,
                                      "repro_outcome": repro_res}},
        )
        rec_nr = failure_triage.upsert_failure(
            self.sr, source="repro_not_reproduced", primary_id="WI-nr-settle", episode="r-nr-settle",
            code="not_reproduced", work_item="WI-nr-settle", run_id="r-nr-settle",
            error_code="not_reproduced", error_detail="passed on main",
            meta={"repro_result": repro_res}, now=NOW,
        )
        settled_calls: list[tuple[str, dict]] = []
        out_nr: dict = {"failure_hitl_opened": []}
        res_nr = autopilot._open_or_suppress_escalation(
            self.sr, rec_nr, reason="wait cap exceeded", out=out_nr, now=NOW, store=self.store,
            intake_repro=lambda wi, r: settled_calls.append((wi, r)) or {"status": "declined", "recorded": True},
        )
        self.assertIsNone(res_nr)
        self.assertEqual(len(settled_calls), 1)
        self.assertEqual(settled_calls[0][0], "WI-nr-settle")
        self.assertEqual(settled_calls[0][1]["outcome"], "not_reproduced")
        self.assertEqual(out_nr["auto_declined"], [{"run_id": "r-nr-settle", "item": "WI-nr-settle"}])

        # 3. Post-triage failure with fetch_failed / check_failed must NOT be suppressed by H4-only codes.
        for code in ("fetch_failed", "check_failed"):
            rec_pt = failure_triage.upsert_failure(
                self.sr, source="run_failed", primary_id=f"r-pt-{code}", episode="ep1",
                code=code, work_item=f"WI-pt-{code}", run_id=f"r-pt-{code}",
                error_code=code, error_detail=f"post-triage {code}", now=NOW,
            )
            out_pt: dict = {"failure_hitl_opened": [], "ops_recovery_opened": []}
            esc = autopilot._open_or_suppress_escalation(
                self.sr, rec_pt, reason="replan cap reached", out=out_pt, now=NOW, store=self.store,
            )
            self.assertIsNotNone(esc, f"post-triage {code} must not be silently dropped")
            self.assertEqual(out_pt["ops_recovery_opened"], [esc["id"]])

    def test_auto_accept_continue_run_respects_auto_continue_disabled_and_loop_detected(self) -> None:
        """WI-a61cc431: auto_accept continue_run honors auto_continue.enabled: false and loop_detected."""
        repo = _init_repo(self.root / "repo-ac-cont")
        base_sha = _git(repo, "rev-parse", "main").stdout.strip()
        clone = self.sr / "autopilot" / "worktrees" / "r-ac-loop"
        _git(repo, "clone", str(repo), str(clone))
        _git(clone, "remote", "remove", "origin")
        _git(clone, "checkout", "-b", "autopilot/ac-loop")
        (clone / "f.py").write_text("x = 1\n", encoding="utf-8")
        _git(clone, "add", "f.py")
        _git(clone, "commit", "-m", "initial change")

        policy = {**delivery_config.AUTO_ACCEPT_DEFAULTS, "enabled": True, "max_retries": 3}
        entry = {"repo": str(repo), "clone": str(clone), "branch": "autopilot/ac-loop", "base": base_sha}

        # Case A: auto_continue.enabled: false blocks continue_run and escalates cleanly to H4.
        self.store.create_run(
            "r-ac-off", kind="background", status="ready", work_item_ref="WI-ac-off",
            worktree=str(clone), branch="autopilot/ac-loop", session_id="sess-off",
            start_args={"autopilot": {"item": {"id": "WI-ac-off"}, "repo": str(repo),
                                      "branch": "autopilot/ac-loop", "base": base_sha,
                                      "outcome": {"outcome": "done", "summary": "ok", "done": [], "left": [], "needs": [],
                                                  "evidence": "", "message": "", "error": None, "structured": True}}},
        )
        row_off = self.store.get_run("r-ac-off")
        sa_off = autopilot._sa(row_off)
        ap_off = autopilot._ap(sa_off)
        opened_off: list[str] = []
        with mock.patch.object(autopilot, "_auto_accept_policy", return_value=policy):
            deferred = autopilot._settle_self_apply_result(
                self.sr, self.store, autopilot._Items(self.sr, None, NOW, None),
                row_off, sa_off, ap_off, {"auto_continue": {"enabled": False}},
                {"applied": [], "accepted": [], "manual": [], "cleaned": [], "warnings": []},
                NOW, None, entry, [entry],
                {"ok": False, "code": "check_failed", "detail": "1 test failed"},
                None, opened_off, False,
            )
        self.assertFalse(deferred)
        self.assertEqual(len(opened_off), 1)
        self.assertEqual(ap_off["auto_accept"]["escalated_reason"], "auto_continue_disabled")

        # Case B: loop_detected on unchanged HEAD + identical failure stops before max_retries.
        clone2 = self.sr / "autopilot" / "worktrees" / "r-ac-loop2"
        _git(repo, "clone", str(repo), str(clone2))
        _git(clone2, "remote", "remove", "origin")
        _git(clone2, "checkout", "-b", "autopilot/ac-loop2")
        (clone2 / "f2.py").write_text("y = 1\n", encoding="utf-8")
        _git(clone2, "add", "f2.py")
        _git(clone2, "commit", "-m", "feat 2")
        entry2 = {"repo": str(repo), "clone": str(clone2), "branch": "autopilot/ac-loop2", "base": base_sha}
        self.store.create_run(
            "r-ac-loop2", kind="background", status="ready", work_item_ref="WI-ac-loop2",
            worktree=str(clone2), branch="autopilot/ac-loop2", session_id="sess-loop",
            start_args={"autopilot": {"item": {"id": "WI-ac-loop2"}, "repo": str(repo),
                                      "branch": "autopilot/ac-loop2", "base": base_sha,
                                      "outcome": {"outcome": "done", "summary": "ok", "done": [], "left": [], "needs": [],
                                                  "evidence": "", "message": "", "error": None, "structured": True}}},
        )
        # Attempt 1: continues cleanly and records fingerprint.
        row1 = self.store.get_run("r-ac-loop2")
        sa1, ap1 = autopilot._sa(row1), None
        ap1 = autopilot._ap(sa1)
        out1: dict = {"applied": [], "accepted": [], "manual": [], "cleaned": [], "warnings": []}
        with mock.patch.object(autopilot, "_auto_accept_policy", return_value=policy):
            res1 = autopilot._settle_self_apply_result(
                self.sr, self.store, autopilot._Items(self.sr, None, NOW, None),
                row1, sa1, ap1, {"auto_continue": {"enabled": True, "max_attempts": 3}},
                out1, NOW, None, entry2, [entry2],
                {"ok": False, "code": "review_must_fix", "detail": "same bug"},
                None, [], False,
            )
        self.assertTrue(res1)
        self.assertEqual(self.store.get_run("r-ac-loop2")["status"], "queued")
        self.assertEqual(len(self.store.get_run("r-ac-loop2")["start_args"]["autopilot"]["auto_continue_history"]), 1)

        # Attempt 2: move back to ready with NO new commit and exact same failure -> loop_detected!
        self.store.transition("r-ac-loop2", ["queued"], "ready")
        row2 = self.store.get_run("r-ac-loop2")
        sa2 = autopilot._sa(row2)
        ap2 = autopilot._ap(sa2)
        opened2: list[str] = []
        with mock.patch.object(autopilot, "_auto_accept_policy", return_value=policy):
            res2 = autopilot._settle_self_apply_result(
                self.sr, self.store, autopilot._Items(self.sr, None, NOW, None),
                row2, sa2, ap2, {"auto_continue": {"enabled": True, "max_attempts": 3}},
                {"applied": [], "accepted": [], "manual": [], "cleaned": [], "warnings": []},
                NOW, None, entry2, [entry2],
                {"ok": False, "code": "review_must_fix", "detail": "same bug"},
                None, opened2, False,
            )
        self.assertFalse(res2)
        self.assertEqual(len(opened2), 1)
        self.assertEqual(ap2["auto_continue_stopped"], "loop_detected")
        self.assertEqual(ap2["auto_accept"]["escalated_reason"], "loop_detected")

    def test_empty_worktree_and_prep_retry_exhaustion_record_ops_recovery_and_clear_session(self) -> None:
        """WI-a61cc431: empty requeue clears session_id; empty & prep exhaustion record ops_recovery."""
        repo = _init_repo(self.root / "repo-empty-ops")
        prompt_file = self.sr / "prompt-ops.md"
        prompt_file.write_text("do work\n", encoding="utf-8")

        # 1. Requeue clears session_id on both row and start_args.
        wt1 = self.sr / "autopilot" / "worktrees" / "empty-sess"
        _git(repo, "clone", str(repo), str(wt1))
        sa1 = {
            "prompt_file": str(prompt_file),
            "session_id": "stale-sa-sess",
            "autopilot": {"item": {"id": "WI-es1"}, "repo": str(repo), "branch": "autopilot/es1", "base": "main"},
        }
        self.store.create_run(
            "run-es1", kind="background", status="manual", work_item_ref="WI-es1",
            worktree=str(wt1), branch="autopilot/es1", session_id="stale-row-sess",
            error_code="runner", start_args=sa1,
        )
        handled1 = autopilot._handle_manual_timeout_or_runner(
            self.sr, self.store, self.store.get_run("run-es1"), sa1, sa1["autopilot"],
            "runner", {"cleaned": [], "requeued": []}, NOW,
        )
        self.assertTrue(handled1)
        after1 = self.store.get_run("run-es1")
        self.assertEqual(after1["status"], "queued")
        self.assertIsNone(after1["session_id"])
        self.assertNotIn("session_id", after1["start_args"])

        # 2. Retry exhaustion (retries >= 2) records ops_recovery.
        wt2 = self.sr / "autopilot" / "worktrees" / "empty-exhaust"
        _git(repo, "clone", str(repo), str(wt2))
        sa2 = {
            "prompt_file": str(prompt_file),
            "autopilot": {"item": {"id": "WI-es2"}, "repo": str(repo), "branch": "autopilot/es2",
                          "base": "main", "auto_empty_retries": 2},
        }
        self.store.create_run(
            "run-es2", kind="background", status="manual", work_item_ref="WI-es2",
            worktree=str(wt2), branch="autopilot/es2", error_code="timeout", start_args=sa2,
        )
        handled2 = autopilot._handle_manual_timeout_or_runner(
            self.sr, self.store, self.store.get_run("run-es2"), sa2, sa2["autopilot"],
            "timeout", {"cleaned": [], "requeued": []}, NOW,
        )
        self.assertTrue(handled2)
        self.assertEqual(self.store.get_run("run-es2")["status"], "done")
        ops_empty = [o for o in hitl.list_ops_recovery(self.sr, status="open")
                     if o.get("source") == "empty_worktree_cleanup"]
        self.assertEqual(len(ops_empty), 1)
        self.assertEqual(ops_empty[0]["binding"]["run_id"], "run-es2")

        # 3. Prep transient retry exhaustion records ops_recovery.
        for _ in range(3):
            autopilot._record_prep_failure(
                self.sr, {"run_id": "run-prep-ex"},
                {"id": "WI-prep-ex", "alias": "WI-prep-ex", "basis": "b1"},
                "malformed_json", "bad json payload",
            )
        ops_prep = [o for o in hitl.list_ops_recovery(self.sr, status="open")
                    if o.get("source") == "prep_failed" and o.get("code") == "malformed_json"]
        self.assertEqual(len(ops_prep), 1)
        self.assertEqual(ops_prep[0]["action"], "retries_exhausted")

    def test_pre_hitl_guard_suppressed_h6_skipped_by_sweep_unhandled_failures(self) -> None:
        """WI-a61cc431: _sweep_unhandled_failures skips manual runs suppressed by pre_hitl_guard."""
        # Newer running sibling causes pre_hitl_guard to suppress H6 for run-old-sup with work_item_progressed.
        self.store.create_run(
            "run-old-sup", kind="background", status="interrupted", work_item_ref="WI-sup-h6",
            worktree=str(self.sr / "missing"), start_args={"autopilot": {"item": {"id": "WI-sup-h6"}}},
        )
        self.store.create_run(
            "run-new-sup", kind="background", status="running", work_item_ref="WI-sup-h6",
            start_args={"autopilot": {"item": {"id": "WI-sup-h6"}}},
        )
        esc_out: dict = {"manual": [], "cleaned": [], "requeued": []}
        items = autopilot._Items(self.sr, None, NOW, None)
        autopilot._escalate(self.store, items, self.store.get_run("run-old-sup"), "no_commits", esc_out)
        sup_row = self.store.get_run("run-old-sup")
        self.assertEqual(sup_row["status"], "manual")
        self.assertEqual(sup_row["start_args"]["autopilot"].get("hitl_suppressed"), "work_item_progressed")
        self.assertEqual(hitl.list_items(self.sr, status="open"), [])

        sweep_out: dict = {"failures_swept": [], "failure_hitl_opened": []}
        autopilot._sweep_unhandled_failures(self.sr, self.store, {}, sweep_out, NOW)
        self.assertFalse(any(f.get("work_item") == "WI-sup-h6" for f in sweep_out["failures_swept"]))
        self.assertEqual(failure_triage.list_failures(self.sr, work_item="WI-sup-h6", include_resolved=True), [])

    def test_record_ops_recovery_redacts_meta_binding_and_dedupe_key(self) -> None:
        """WI-a61cc431: record_ops_recovery G1-redacts meta, binding, and dedupe_key."""
        tok = "ghp_" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6L5k4J3i2"
        rec = hitl.record_ops_recovery(
            self.sr,
            code="fetch_failed",
            title=f"Failed with {tok}",
            detail=f"contact bob@example.com with {tok}",
            source="self_apply",
            work_item_id=f"WI-{tok}",
            run_id="run-red1",
            branch_head=f"head-{tok}",
            dedupe_key=f"custom:{tok}:bob@example.com",
            meta={"token": tok, "nested": {"email": "alice@example.com", "items": [tok]}},
            now=NOW,
        )
        # Update path also redacts new meta.
        tok2 = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
        rec2 = hitl.record_ops_recovery(
            self.sr,
            code="fetch_failed",
            title="update",
            source="self_apply",
            dedupe_key=f"custom:{tok}:bob@example.com",
            meta={"extra": tok2},
            now=NOW,
        )
        self.assertEqual(rec["id"], rec2["id"])
        raw_disk = hitl.ops_recovery_path(self.sr).read_text(encoding="utf-8")
        for secret in (tok, tok2, "bob@example.com", "alice@example.com"):
            self.assertNotIn(secret, raw_disk)
        listed = hitl.list_ops_recovery(self.sr, status="open")
        self.assertEqual(len(listed), 1)
        serialized = json.dumps(listed[0], ensure_ascii=False)
        for secret in (tok, tok2, "bob@example.com", "alice@example.com"):
            self.assertNotIn(secret, serialized)

    def test_production_callers_wire_error_code_through_hitl_open_item(self) -> None:
        """WI-a61cc431 / WI-45ba150e: _Items.h4, _Items.h6, and open_escalation_hitl route internal errors to ops_recovery."""
        items = autopilot._Items(self.sr, None, NOW, None)
        row = {"run_id": "run-l1", "work_item_ref": "WI-l1", "branch": "autopilot/l1"}

        # 1. _Items.h4 with internal OPS error_code routes to ops_recovery, not items.jsonl.
        ops_h4 = items.h4(row, "/tmp/repo", "main", applied={"ok": False, "code": "review_malformed", "detail": "bad"})
        self.assertEqual(ops_h4["channel"], "ops_recovery")

        # Hard-gate H4 succeeds with error_code wired.
        ok_h4 = items.h4(row, "/tmp/repo", "main", applied={"ok": False, "code": "safety_path_requires_human", "detail": "hook"})
        self.assertTrue(ok_h4["hard_gate"])
        self.assertEqual(ok_h4["admission_class"], "hard_gate")

        # 2. _Items.h6 with internal OPS error_code routes to ops_recovery; hard-gate H6 succeeds.
        ops_h6 = items.h6(row, "runner")
        self.assertEqual(ops_h6["channel"], "ops_recovery")

        # Hard-gate H6 succeeds with hard_gate=True.
        ok_h6 = items.h6(row, "save_failed")
        self.assertTrue(ok_h6["hard_gate"])
        self.assertEqual(ok_h6["admission_class"], "hard_gate")

        # 3. failure_triage.open_escalation_hitl without question routes to ops_recovery.
        rec_nr = failure_triage.upsert_failure(
            self.sr, source="repro_not_reproduced", primary_id="WI-l1-nr", episode="ep1",
            code="not_reproduced", work_item="WI-l1-nr", run_id="run-l1-nr",
            error_code="not_reproduced", error_detail="nope", now=NOW,
        )
        ops_ft = failure_triage.open_escalation_hitl(self.sr, rec_nr, reason="raw call", now=NOW)
        self.assertEqual(ops_ft["channel"], "ops_recovery")

        # With explicit question -> passes Layer 1 as human_reply.
        ok_ft = failure_triage.open_escalation_hitl(
            self.sr, rec_nr, reason="diag question", question="Which DB?", now=NOW,
        )
        self.assertEqual(ok_ft["admission_class"], "human_reply")

    def test_render_status_name_forwarding_prep_codes_and_ops_auto_resolve(self) -> None:
        """WI-a61cc431: render_status counts, name forwarding, core decoupling, and ops_recovery auto-resolve."""
        import self_apply

        # render_status shows notices/ops_recovery counts when non-zero, keeping `HITL open: <n>` prefix.
        base_status = {
            "enabled": True,
            "orchestration": {"backend": "local"},
            "admission": {"enabled": True, "admit": True, "reasons": []},
            "slots": {"background": {"used": 0, "limit": 2}},
            "runs": {},
            "hitl": {"open": 1, "notices": 2, "ops_recovery": 3, "first": []},
            "last_tick": None,
            "warnings": [],
        }
        rendered = autopilot.render_status(base_status)
        self.assertIn("HITL open: 1 (notices: 2, ops_recovery: 3)", rendered)
        base_status["hitl"]["notices"] = 0
        base_status["hitl"]["ops_recovery"] = 0
        self.assertIn("HITL open: 1\n", autopilot.render_status(base_status))

        # _should_run_self_apply_async and _self_apply forward logical repo `name`.
        fake_loome = _init_repo(self.root / "loome-alias-dir")
        (fake_loome / "install").mkdir(parents=True)
        (fake_loome / "core").mkdir(parents=True)
        (fake_loome / "install" / "loome.py").write_text("# stub\n", encoding="utf-8")
        (fake_loome / "core" / "router.md").write_text("# router\n", encoding="utf-8")
        seen_names: list[str | None] = []
        with mock.patch.dict(os.environ, {"LOOME_SYNC_SELF_APPLY": ""}), \
                mock.patch.object(self_apply, "auto_accept_policy",
                                  side_effect=lambda _r, name=None, conf=None: seen_names.append(name) or {"enabled": True}):
            self.assertTrue(autopilot._should_run_self_apply_async(self_apply.for_tick, str(fake_loome), name="loome"))
        self.assertEqual(seen_names, ["loome"])

        # failure_triage core omits delivery-workflow prep-specific codes; autopilot keeps them.
        for prep_code in ("prep_record_failed", "missing_summary", "malformed_json"):
            self.assertNotIn(prep_code, failure_triage.TRANSIENT_INTERNAL_ERROR_CODES)
            self.assertIn(prep_code, autopilot._PREP_TRANSIENT_INTERNAL_CODES)
        # WI-0f7878e7: transient_network prep failures auto-retry via prep-transient-retries.json.
        self.assertIn("transient_network", autopilot._PREP_TRANSIENT_INTERNAL_CODES)
        item_tn = {"id": "wi-tn-test", "alias": "WI-tntest", "basis": "basis-tn-1"}
        autopilot._write_private(
            autopilot._prep_attempts_path(self.sr),
            json.dumps({item_tn["id"]: {"basis": item_tn["basis"], "run_id": "run-tn-1"}}),
        )
        autopilot._record_prep_failure(
            self.sr, {"run_id": "run-tn-1"}, item_tn, "transient_network", "stream lost",
        )
        attempts_after = autopilot._load_prep_attempts(self.sr)
        self.assertNotIn(item_tn["id"], attempts_after)
        retry_counts = json.loads(autopilot._prep_transient_retries_path(self.sr).read_text(encoding="utf-8"))
        self.assertEqual(retry_counts.get(f"{item_tn['id']}:{item_tn['basis']}"), 1)
        # _transient_retries must skip prep rows so transient retries never stack across both mechanisms.
        self.store.create_run(
            "run-tn-skip", kind="background", status="manual", work_item_ref=item_tn["id"],
            error_code="transient_network", error_detail="transient_network",
            start_args={"autopilot": {"prep": item_tn}},
        )
        tr_out = {"requeued": []}
        autopilot._transient_retries(self.sr, self.store, {"resume": {"max_attempts": 3}}, NOW, tr_out)
        self.assertEqual(tr_out["requeued"], [])

        # Run succeeding via _settle_self_apply_result auto-resolves matching open ops_recovery records.
        repo = _init_repo(self.root / "repo-ops-res")
        base_sha = _git(repo, "rev-parse", "main").stdout.strip()
        or_rec = hitl.record_ops_recovery(
            self.sr, code="fetch_failed", title="Transient fetch", source="self_apply",
            work_item_id="WI-res1", run_id="run-res1", now=NOW,
        )
        self.assertEqual(len(hitl.list_ops_recovery(self.sr, status="open")), 1)
        self.store.create_run(
            "run-res1", kind="background", status="ready", work_item_ref="WI-res1",
            branch="autopilot/res1",
            start_args={"autopilot": {"item": {"id": "WI-res1"}, "repo": str(repo),
                                      "branch": "autopilot/res1", "base": base_sha,
                                      "outcome": {"outcome": "done", "summary": "ok", "done": [], "left": [], "needs": [],
                                                  "evidence": "", "message": "", "error": None, "structured": True}}},
        )
        row_r = self.store.get_run("run-res1")
        sa_r = autopilot._sa(row_r)
        ap_r = autopilot._ap(sa_r)
        entry_r = {"repo": str(repo), "branch": "autopilot/res1", "base": base_sha}
        autopilot._settle_self_apply_result(
            self.sr, self.store, autopilot._Items(self.sr, None, NOW, None),
            row_r, sa_r, ap_r, None,
            {"applied": [], "accepted": [], "manual": [], "cleaned": [], "warnings": []},
            NOW, None, entry_r, [entry_r], {"ok": True, "sha": "d" * 40}, None, [], False,
        )
        self.assertEqual(hitl.list_ops_recovery(self.sr, status="open"), [])
        all_ops = hitl.list_ops_recovery(self.sr, status=None)
        matched = next(o for o in all_ops if o["id"] == or_rec["id"])
        self.assertEqual(matched["status"], "resolved")
        self.assertEqual(matched["close_reason"], "applied")

    def test_h6_start_usage_and_admission_denied_never_wedge_finished_or_escalate(self) -> None:
        """WI-a61cc431: manual start_usage opens H6 cleanly; denied internal codes route to ops_recovery without wedging."""
        # 1. Non-prep manual run with start_usage opens H6 cleanly in _finished.
        self.store.create_run(
            "run-start-usage-fin", kind="background", status="manual", work_item_ref="WI-su1",
            error_code="start_usage", start_args={"autopilot": {"item": {"id": "WI-su1"}}},
        )
        # 2. A second manual run with an internal OPS code (runner) routes to ops_recovery,
        #    marked processed, and does not block other runs in the same _finished pass.
        self.store.create_run(
            "run-denied-fin", kind="background", status="manual", work_item_ref="WI-den1",
            error_code="malformed_json", start_args={"autopilot": {"item": {"id": "WI-den1"}}},
        )
        self.store.create_run(
            "run-after-denied", kind="background", status="manual", work_item_ref="WI-ok-after",
            error_code="no_commits", start_args={"autopilot": {"item": {"id": "WI-ok-after"}}},
        )
        out_fin: dict = {"applied": [], "accepted": [], "manual": [], "cleaned": [], "denials": [], "warnings": []}
        items = autopilot._Items(self.sr, None, NOW, None)
        autopilot._finished(self.sr, self.store, items, out_fin, now=NOW)

        su_row = self.store.get_run("run-start-usage-fin")
        self.assertEqual(su_row["start_args"]["autopilot"].get("processed"), "manual")
        ops_su = [o for o in hitl.list_ops_recovery(self.sr, status="open")
                  if (o.get("binding") or {}).get("run_id") == "run-start-usage-fin"]
        self.assertEqual(len(ops_su), 1)

        den_row = self.store.get_run("run-denied-fin")
        self.assertEqual(den_row["start_args"]["autopilot"].get("processed"), "manual")
        self.assertEqual(den_row["start_args"]["autopilot"].get("items") or [], [])
        ops_denied = [o for o in hitl.list_ops_recovery(self.sr, status="open")
                      if (o.get("binding") or {}).get("run_id") == "run-denied-fin"]
        self.assertEqual(len(ops_denied), 1)

        after_row = self.store.get_run("run-after-denied")
        self.assertEqual(after_row["start_args"]["autopilot"].get("processed"), "manual")
        self.assertEqual(len(after_row["start_args"]["autopilot"].get("items") or []), 1)

        # 3. Non-prep _escalate with start_usage opens H6 cleanly, and denied code in _escalate routes to ops_recovery.
        self.store.create_run(
            "run-start-usage-esc", kind="background", status="interrupted", work_item_ref="WI-su2",
            start_args={"autopilot": {"item": {"id": "WI-su2"}}},
        )
        out_esc: dict = {"manual": [], "cleaned": [], "requeued": []}
        autopilot._escalate(self.store, items, self.store.get_run("run-start-usage-esc"), "start_usage", out_esc)
        esc_row = self.store.get_run("run-start-usage-esc")
        self.assertEqual(esc_row["status"], "manual")
        self.assertEqual(esc_row["start_args"]["autopilot"].get("items") or [], [])
        self.assertTrue(any((o.get("binding") or {}).get("run_id") == "run-start-usage-esc"
                            for o in hitl.list_ops_recovery(self.sr, status="open")))
        self.assertEqual(out_esc["manual"], [{"run_id": "run-start-usage-esc", "code": "start_usage"}])

        self.store.create_run(
            "run-denied-esc", kind="background", status="interrupted", work_item_ref="WI-den2",
            start_args={"autopilot": {"item": {"id": "WI-den2"}}},
        )
        out_esc2: dict = {"manual": [], "cleaned": [], "requeued": []}
        autopilot._escalate(self.store, items, self.store.get_run("run-denied-esc"), "malformed_json", out_esc2)
        esc_den = self.store.get_run("run-denied-esc")
        self.assertEqual(esc_den["status"], "manual")
        self.assertTrue(any((o.get("binding") or {}).get("run_id") == "run-denied-esc"
                            for o in hitl.list_ops_recovery(self.sr, status="open")))

    def test_manual_already_linked_fetch_failed_opens_h6_without_deadlock(self) -> None:
        """WI-a61cc431: manual already_linked run with error_code=fetch_failed opens H6 instead of deadlocking."""
        self.store.create_run(
            "run-fetch-man", kind="background", status="manual", work_item_ref="WI-fetch-man",
            error_code="fetch_failed",
            start_args={"autopilot": {"item": {"id": "WI-fetch-man"}, "already_linked": True}},
        )
        out: dict = {"applied": [], "accepted": [], "manual": [], "cleaned": [], "denials": [], "warnings": []}
        items = autopilot._Items(self.sr, None, NOW, None)
        autopilot._finished(self.sr, self.store, items, out, now=NOW)

        row = self.store.get_run("run-fetch-man")
        ap = row["start_args"]["autopilot"]
        self.assertEqual(ap.get("processed"), "manual")
        self.assertIsNone(ap.get("hitl_suppressed"))
        ops_fetch = [o for o in hitl.list_ops_recovery(self.sr, status="open")
                     if (o.get("binding") or {}).get("run_id") == "run-fetch-man"]
        self.assertEqual(len(ops_fetch), 1)

    def test_pre_hitl_guard_excludes_scheduled_plain_workspace_and_internal_kinds_from_empty_worktree(self) -> None:
        """WI-a61cc431: scheduled, plain-workspace, repro, prep, and diagnose runs are excluded from empty_worktree suppression."""
        missing_wt = str(self.root / "nonexistent-dir")
        cases = [
            ("run-sched-wt", "scheduled", missing_wt, {"autopilot": {"item": {"id": "WI-sw"}}}),
            ("run-plain-wt", "background", missing_wt, {"plain_directory": True, "autopilot": {"item": {"id": "WI-pw"}}}),
            ("run-repro-wt", "background", missing_wt, {"autopilot": {"repro": {"id": "WI-rw"}}}),
            ("run-prep-wt", "background", missing_wt, {"autopilot": {"prep": {"id": "WI-prw"}}}),
            ("run-diag-wt", "background", missing_wt, {"autopilot": {"diagnose": {"failure_key": "ft-1"}}}),
        ]
        for rid, kind, wt, sa in cases:
            with self.subTest(run_id=rid):
                self.store.create_run(
                    rid, kind=kind, status="manual", worktree=wt, error_code="timeout", start_args=sa,
                )
                row = self.store.get_run(rid)
                self.assertEqual(
                    autopilot.pre_hitl_guard(self.sr, self.store, row=row, code="timeout"),
                    (True, None),
                )

        # Verify _finished opens H6 for the scheduled and plain-workspace runs instead of transitioning to done.
        out: dict = {"applied": [], "accepted": [], "manual": [], "cleaned": [], "denials": [], "warnings": []}
        items = autopilot._Items(self.sr, None, NOW, None)
        autopilot._finished(self.sr, self.store, items, out, now=NOW)
        for rid in ("run-sched-wt", "run-plain-wt"):
            after = self.store.get_run(rid)
            self.assertEqual(after["status"], "manual")
            self.assertIsNone(after["start_args"]["autopilot"].get("hitl_suppressed"))
            self.assertTrue(any((o.get("binding") or {}).get("run_id") == rid
                                for o in hitl.list_ops_recovery(self.sr, status="open")))

    def test_close_obsolete_requeue_checks_store_write_before_closing_h4_and_drops_wake(self) -> None:
        """WI-a61cc431: _close_obsolete updates store first (excluding all 4 custody states) and wakes on success."""
        from core.workflow import wake as wake_mod

        repo = _init_repo(self.root / "repo-obsolete-custody")
        base_sha = _git(repo, "rev-parse", "main").stdout.strip()
        _git(repo, "checkout", "-b", "autopilot/obs-c")
        (repo / "c.txt").write_text("c\n", encoding="utf-8")
        _git(repo, "add", "c.txt")
        _git(repo, "commit", "-m", "feat c")
        _git(repo, "checkout", "main")

        # Case 1: Concurrent custody flip to "abandoned" or "stopped" on ready/done row leaves H4 open.
        for idx, (status, custody) in enumerate((("ready", "abandoned"), ("ready", "stopped"), ("done", "abandoned"))):
            rid = f"run-obs-race-{idx}"
            wi = f"WI-obs-race-{idx}"
            self.store.create_run(
                rid, kind="background", status=status, work_item_ref=wi, branch="autopilot/obs-c",
                start_args={"autopilot": {"item": {"id": wi}, "repo": str(repo),
                                          "branch": "autopilot/obs-c", "base": base_sha, "processed": status}},
            )
            h4 = _open_legacy_hitl(
                self.sr, hitl_type="acceptance_release", title=f"Accept {wi}",
                body="It was not applied automatically: review_quota (limit)",
                choices=["accept", "rework"], gate="H4", human_review_required=True,
                origin={"kind": "run", "run_id": rid, "failure_code": "review_quota"},
                now=NOW,
            )
            # Simulate a concurrent custody write right before the store update executes.
            orig_set = self.store.set_fields_if_custody_not
            orig_trans = self.store.transition

            def _race_set(run_id, expected_status, excluded_custody, **fields):
                cur = self.store.get_run(run_id)
                cur_sa = autopilot._sa(cur)
                autopilot._ap(cur_sa)["custody"] = custody
                self.store.set_fields(run_id, start_args=cur_sa)
                return orig_set(run_id, expected_status, excluded_custody, **fields)

            def _race_trans(run_id, from_statuses, to_status, **kw):
                cur = self.store.get_run(run_id)
                cur_sa = autopilot._sa(cur)
                autopilot._ap(cur_sa)["custody"] = custody
                self.store.set_fields(run_id, start_args=cur_sa)
                return orig_trans(run_id, from_statuses, to_status, **kw)

            out_race: dict = {"closed_questions": [], "cleaned": [], "requeued": []}
            with mock.patch.object(self.store, "set_fields_if_custody_not", side_effect=_race_set), \
                    mock.patch.object(self.store, "transition", side_effect=_race_trans), \
                    mock.patch.object(wake_mod, "drop") as m_wake:
                autopilot._close_obsolete(self.sr, self.store, out_race)
            self.assertEqual(hitl.get(self.sr, h4["id"])["status"], "open")
            self.assertEqual(out_race["requeued"], [])
            self.assertEqual(out_race["closed_questions"], [])
            self.assertEqual(m_wake.call_count, 0)
            # Clean up this H4 before next subcase
            hitl.close_item(self.sr, h4["id"], reason="test_cleanup", by="test")

        # Case 2: Successful requeue closes H4 and calls wake.drop.
        self.store.create_run(
            "run-obs-ok", kind="background", status="ready", work_item_ref="WI-obs-ok", branch="autopilot/obs-c",
            start_args={"autopilot": {"item": {"id": "WI-obs-ok"}, "repo": str(repo),
                                      "branch": "autopilot/obs-c", "base": base_sha, "processed": "ready"}},
        )
        h4_ok = _open_legacy_hitl(
            self.sr, hitl_type="acceptance_release", title="Accept WI-obs-ok",
            body="It was not applied automatically: review_quota (limit)",
            choices=["accept", "rework"], gate="H4", human_review_required=True,
            origin={"kind": "run", "run_id": "run-obs-ok", "failure_code": "review_quota"},
            now=NOW,
        )
        out_ok: dict = {"closed_questions": [], "cleaned": [], "requeued": []}
        with mock.patch.object(wake_mod, "drop") as m_wake:
            autopilot._close_obsolete(self.sr, self.store, out_ok)
        self.assertEqual(hitl.get(self.sr, h4_ok["id"])["close_reason"], "requeued_auto_recovery")
        self.assertEqual(out_ok["requeued"], [{"run_id": "run-obs-ok", "reason": "h4_recovery:review_quota"}])
        self.assertEqual(m_wake.call_count, 1)

    def test_timeout_with_commits_transition_failure_leaves_caller_sa_untouched(self) -> None:
        """WI-a61cc431: failed store.transition during timeout-with-commits auto-resume does not mutate caller sa/ap."""
        repo = _init_repo(self.root / "repo-cow")
        base_sha = _git(repo, "rev-parse", "main").stdout.strip()
        wt = self.sr / "autopilot" / "worktrees" / "run-cow"
        _git(repo, "clone", str(repo), str(wt))
        _git(wt, "remote", "remove", "origin")
        _git(wt, "checkout", "-b", "autopilot/cow")
        (wt / "work.py").write_text("v = 1\n", encoding="utf-8")
        _git(wt, "add", "work.py")
        _git(wt, "commit", "-m", "partial commit")

        sa = {
            "autopilot": {
                "item": {"id": "WI-cow"},
                "repo": str(repo),
                "branch": "autopilot/cow",
                "base": base_sha,
                "processed": "manual",
                "hold_messages": True,
            },
        }
        self.store.create_run(
            "run-cow", kind="background", status="manual", work_item_ref="WI-cow",
            worktree=str(wt), branch="autopilot/cow", session_id="sess-cow", error_code="timeout",
            start_args=sa,
        )
        row = self.store.get_run("run-cow")
        caller_sa = autopilot._sa(row)
        caller_ap = autopilot._ap(caller_sa)
        snapshot_before = json.dumps(caller_sa, sort_keys=True)

        with mock.patch.object(self.store, "transition", return_value=False):
            handled = autopilot._handle_manual_timeout_or_runner(
                self.sr, self.store, row, caller_sa, caller_ap,
                "timeout", {"cleaned": [], "requeued": []}, NOW, ignore_hold_messages=True,
            )
        self.assertFalse(handled)
        self.assertEqual(json.dumps(caller_sa, sort_keys=True), snapshot_before)
        self.assertNotIn("resume", caller_ap)
        self.assertNotIn("auto_timeout_resumes", caller_ap)
        self.assertEqual(caller_ap.get("processed"), "manual")
        self.assertTrue(caller_ap.get("hold_messages"))

    def test_ops_recovery_and_hitl_binding_preserve_wi_uuid_and_redact_secrets(self) -> None:
        """WI-a61cc431: wi-<uuid> IDs never collide in ops_recovery, auto-resolve on new run_id, and open_item sanitizes binding."""
        wi_a = "wi-11111111-2222-3333-4444-555555555555"
        wi_b = "wi-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

        rec_a = hitl.record_ops_recovery(
            self.sr, code="malformed_json", title="Prep failed A", source="prep_failed",
            work_item_id=wi_a, now=NOW,
        )
        rec_b = hitl.record_ops_recovery(
            self.sr, code="malformed_json", title="Prep failed B", source="prep_failed",
            work_item_id=wi_b, now=NOW,
        )
        # Distinct wi-<uuid> items must NOT collide on dedupe_key.
        self.assertNotEqual(rec_a["id"], rec_b["id"])
        self.assertNotEqual(rec_a["dedupe_key"], rec_b["dedupe_key"])
        self.assertEqual(rec_a["binding"]["work_item_id"], wi_a)
        self.assertEqual(rec_b["binding"]["work_item_id"], wi_b)
        self.assertIn(wi_a, rec_a["dedupe_key"])
        self.assertIn(wi_b, rec_b["dedupe_key"])

        # _resolve_ops_recovery_for_run with a new run_id auto-resolves wi_a while leaving wi_b open.
        resolved = autopilot._resolve_ops_recovery_for_run(
            self.sr, run_id="run-20261224160000-abcdef", work_item_id=wi_a, reason="prep_succeeded", now=NOW,
        )
        self.assertEqual(resolved, [rec_a["id"]])
        open_after = hitl.list_ops_recovery(self.sr, status="open")
        self.assertEqual([r["id"] for r in open_after], [rec_b["id"]])

        # resolve_ops_recovery also matches dedupe_key containing wi-<uuid>.
        res_b = hitl.resolve_ops_recovery(
            self.sr, f"prep_failed:malformed_json:{wi_b}:", reason="manual", now=NOW,
        )
        self.assertIsNotNone(res_b)
        self.assertEqual(res_b["status"], "resolved")

        # open_item sanitizes binding (redacts tokens/emails/home paths, bounds length) while preserving wi-<uuid> & SHAs.
        tok = "ghp_" + "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6L5k4J3i2"
        sha = "0123456789abcdef0123456789abcdef01234567"
        item_ok = _open_legacy_hitl(
            self.sr, hitl_type="acceptance_release", title="Review", body="ok",
            choices=["accept", "rework"], gate="H4", human_review_required=True,
            work_item_id=wi_a, run_id="run-20261224160000-123456", branch_head=sha, now=NOW,
        )
        self.assertEqual(item_ok["binding"], {
            "work_item_id": wi_a,
            "run_id": "run-20261224160000-123456",
            "branch_head": sha,
        })

        item_multi = _open_legacy_hitl(
            self.sr, hitl_type="acceptance_release", title="Review multi", body="ok",
            choices=["accept", "rework"], gate="H4", human_review_required=True,
            work_item_id=f"{self.home}/secret/alice@example.com/{tok}/" + "x" * 300,
            run_id=f"run-{tok}",
            branch_head="multi:0123456789abcdef",
            now=NOW,
        )
        b = item_multi["binding"]
        self.assertLessEqual(len(b["work_item_id"]), 200)
        self.assertNotIn(tok, b["work_item_id"])
        self.assertNotIn("alice@example.com", b["work_item_id"])
        self.assertNotIn(str(self.home), b["work_item_id"])
        self.assertNotIn(tok, b["run_id"])
        self.assertEqual(b["branch_head"], "multi:0123456789abcdef")

    def test_close_obsolete_preserves_diagnostician_repro_not_reproduced_hitl_cards(self) -> None:
        """WI-a61cc431: _open_or_suppress_escalation -> _close_obsolete keeps diagnostician human_reply/explicit-HITL cards open."""
        # 1. Diagnostician asked a hitl_question (`human_reply` + `questions`).
        rec_q = failure_triage.upsert_failure(
            self.sr, source="repro_not_reproduced", primary_id="WI-nr-q", episode="r-nr-q",
            code="not_reproduced", work_item="WI-nr-q", run_id="r-nr-q",
            error_code="not_reproduced", error_detail="missing env var", now=NOW,
        )
        out_q: dict = {"failure_hitl_opened": []}
        item_q = autopilot._open_or_suppress_escalation(
            self.sr, rec_q, reason="diagnostician needs env details", out=out_q, now=NOW, store=self.store,
            question="Which tenant flag reproduces this crash?", options=["flag_a", "flag_b"],
            diagnosis={"action": "hitl", "root_cause": "env dependent", "confidence": "medium",
                       "hitl_question": "Which tenant flag reproduces this crash?"},
        )
        self.assertIsNotNone(item_q)
        self.assertEqual(item_q["admission_class"], "human_reply")

        # 2. Diagnostician returned explicit action='hitl' without question -> routed to ops_recovery (no explicit_review backdoor).
        rec_exp = failure_triage.upsert_failure(
            self.sr, source="repro_not_reproduced", primary_id="WI-nr-exp", episode="r-nr-exp",
            code="not_reproduced", work_item="WI-nr-exp", run_id="r-nr-exp",
            error_code="not_reproduced", error_detail="ambiguous logs", now=NOW,
        )
        out_exp: dict = {"failure_hitl_opened": []}
        item_exp = autopilot._open_or_suppress_escalation(
            self.sr, rec_exp, reason="diagnostician explicitly requested human review", out=out_exp, now=NOW,
            store=self.store,
            diagnosis={"action": "hitl", "root_cause": "requires owner review", "confidence": "medium"},
        )
        self.assertIsNotNone(item_exp)
        self.assertEqual(item_exp["channel"], "ops_recovery")

        # 3. Legacy non-question not_reproduced card (no questions, no explicit diag hitl) still closes.
        h_legacy = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="Failure escalation for WI-nr-leg (not_reproduced)",
            body="legacy", choices=["retry", "cancel"], gate="failure_triage",
            origin={"kind": "record", "record_kind": "failure_triage", "ref": "ft-nr-leg", "work_item": "WI-nr-leg"},
            now=NOW,
        )

        obs_out: dict = {"closed_questions": [], "cleaned": [], "requeued": []}
        autopilot._close_obsolete(self.sr, self.store, obs_out)

        self.assertEqual(hitl.get(self.sr, item_q["id"])["status"], "open")
        self.assertEqual(failure_triage.load_failure(self.sr, rec_q["failure_key"])["state"], "escalated_hitl")
        self.assertEqual(failure_triage.load_failure(self.sr, rec_exp["failure_key"])["state"], "resolved")
        self.assertEqual(hitl.get(self.sr, h_legacy["id"])["close_reason"], "not_reproduced_suppressed")

    def test_repro_not_reproduced_suppression_defers_when_no_hook_and_diagnose_finished_forwards(self) -> None:
        """WI-a61cc431: intake_repro=None clears repro_option_a_pending for _settle_repro; _diagnose_finished forwards intake_repro."""
        # 1. _open_or_suppress_escalation with intake_repro=None must NOT mark repro_option_a_settled='suppressed'
        #    and must clear repro_option_a_pending so _settle_repro retries on the next tick.
        repro_res = {"outcome": "not_reproduced", "evidence": "clean run", "run_id": "r-nr-defer"}
        self.store.create_run(
            "r-nr-defer", kind="background", status="done", work_item_ref="WI-nr-defer",
            start_args={"autopilot": {"repro": {"id": "WI-nr-defer"}, "repro_option_a_pending": True,
                                      "repro_outcome": repro_res, "repro_done": True}},
        )
        autopilot._write_private(
            autopilot._attempts_path(self.sr),
            json.dumps({"WI-nr-defer": {"run_id": "r-nr-defer", "at": autopilot._iso(NOW)}}),
        )
        rec_defer = failure_triage.upsert_failure(
            self.sr, source="repro_not_reproduced", primary_id="WI-nr-defer", episode="r-nr-defer",
            code="not_reproduced", work_item="WI-nr-defer", run_id="r-nr-defer",
            error_code="not_reproduced", error_detail="clean run", meta={"repro_result": repro_res}, now=NOW,
        )
        out_defer: dict = {"failure_hitl_opened": []}
        res_defer = autopilot._open_or_suppress_escalation(
            self.sr, rec_defer, reason="wait cap", out=out_defer, now=NOW, store=self.store, intake_repro=None,
        )
        self.assertIsNone(res_defer)
        ap_after = self.store.get_run("r-nr-defer")["start_args"]["autopilot"]
        self.assertNotIn("repro_option_a_pending", ap_after)
        self.assertNotIn("repro_option_a_settled", ap_after)

        # Next tick: _settle_repro picks up the cleared row and settles the bug intake item.
        settled: list[tuple[str, dict]] = []
        settle_out: dict = {"warnings": []}
        items = autopilot._Items(self.sr, None, NOW, None)
        autopilot._settle_repro(
            self.sr, self.store, items, settle_out,
            pending=lambda: [{"id": "WI-nr-defer", "alias": "WI-nr-defer"}],
            intake_repro=lambda wi, r: settled.append((wi, r)) or {"status": "declined", "recorded": True},
        )
        self.assertEqual(len(settled), 1)
        self.assertEqual(settled[0][0], "WI-nr-defer")
        self.assertEqual(settled[0][1]["outcome"], "not_reproduced")

        # 2. _diagnose_finished forwards intake_repro on confirm_cannot_reproduce fallback (missing meta.repro_result)
        #    and on split fallback (intake_split=None).
        for tag, diag_payload in (
            ("ccr-fb", {"action": "confirm_cannot_reproduce", "confidence": "high",
                        "root_cause": "verified clean", "evidence": ["test passed on main"]}),
            ("split-fb", {"action": "split", "confidence": "high", "root_cause": "too broad",
                          "subtasks": [{"title": "part 1"}]}),
        ):
            wi_id = f"WI-df-{tag}"
            src_rid = f"r-src-{tag}"
            diag_rid = f"diag-{tag}"
            self.store.create_run(
                src_rid, kind="background", status="done", work_item_ref=wi_id,
                start_args={"autopilot": {"repro": {"id": wi_id}, "repro_option_a_pending": True,
                                          "repro_outcome": {"outcome": "not_reproduced", "evidence": f"ev-{tag}"}}},
            )
            ft = failure_triage.upsert_failure(
                self.sr, source="repro_not_reproduced", primary_id=wi_id, episode=src_rid,
                code="not_reproduced", work_item=wi_id, run_id=src_rid,
                error_code="not_reproduced", error_detail=f"ev-{tag}",
                meta={}, now=NOW,
            )
            failure_triage.update_failure(self.sr, ft["failure_key"], state="diagnosing", diagnose_run_id=diag_rid, now=NOW)
            self.store.create_run(
                diag_rid, kind="background", status="ready", work_item_ref=wi_id,
                start_args={
                    "autopilot": {"diagnose": {"failure_key": ft["failure_key"], "source": "repro_not_reproduced",
                                               "source_run_id": src_rid, "work_item": wi_id}},
                    "last_result": {"text": json.dumps(diag_payload)},
                },
            )
            df_calls: list[tuple[str, dict]] = []
            df_out: dict = {"diagnose_finished": [], "failure_hitl_opened": []}
            autopilot._diagnose_finished(
                self.sr, self.store, items, {}, df_out, NOW,
                intake_repro=lambda wi, r: df_calls.append((wi, r)) or {"status": "declined", "recorded": True},
                intake_split=None,
            )
            self.assertEqual(len(df_calls), 1, f"expected intake_repro call for {tag}")
            self.assertEqual(df_calls[0][0], wi_id)
            self.assertEqual(
                self.store.get_run(src_rid)["start_args"]["autopilot"].get("repro_option_a_settled"),
                "suppressed",
            )

    def test_apply_h6_guard_suppression_custody_race_preserves_caller_and_db(self) -> None:
        """WI-a61cc431: concurrent custody race in _apply_h6_guard_suppression leaves caller sa/ap and DB custody clean."""
        for custody in ("abandoned", "stopped"):
            for persist in (True, False):
                tag = f"{custody}-p{int(persist)}"
                rid = f"run-h6-race-{tag}"
                wt = self.sr / "autopilot" / "worktrees" / rid
                wt.mkdir(parents=True, exist_ok=True)
                (wt / "marker.txt").write_text("keep\n", encoding="utf-8")
                init_sa = {"autopilot": {"item": {"id": f"WI-{tag}"}}}
                self.store.create_run(
                    rid, kind="background", status="manual", work_item_ref=f"WI-{tag}",
                    worktree=str(wt), error_code="timeout", start_args=init_sa,
                )
                # Caller loaded row BEFORE concurrent custody flip.
                stale_row = self.store.get_run(rid)
                caller_sa = autopilot._sa(stale_row)
                caller_ap = autopilot._ap(caller_sa)
                snapshot_before = json.dumps(caller_sa, sort_keys=True)

                # Simulate concurrent custody flip in DB to abandoned/stopped.
                db_sa = autopilot._sa(self.store.get_run(rid))
                autopilot._ap(db_sa)["custody"] = custody
                self.store.set_fields(rid, start_args=db_sa)

                out_race: dict = {"cleaned": []}
                final = autopilot._apply_h6_guard_suppression(
                    self.sr, self.store, stale_row, caller_sa, caller_ap,
                    "timeout", "empty_worktree", out_race, NOW, persist=persist,
                )
                self.assertEqual(final, "manual")
                self.assertEqual(out_race["cleaned"], [])
                self.assertTrue(wt.exists())
                # Caller sa/ap untouched (no cleaned=True, no processed='done').
                self.assertEqual(json.dumps(caller_sa, sort_keys=True), snapshot_before)
                self.assertNotIn("cleaned", caller_ap)
                self.assertNotIn("processed", caller_ap)
                # DB row still holds concurrent custody and status='manual' with cleaned unset.
                db_after = self.store.get_run(rid)
                self.assertEqual(db_after["status"], "manual")
                self.assertEqual(db_after["start_args"]["autopilot"].get("custody"), custody)
                self.assertNotIn("cleaned", db_after["start_args"]["autopilot"])

    def test_finished_prep_failure_keeps_ops_recovery_open_until_prep_succeeds(self) -> None:
        """WI-a61cc431: _finished must not resolve prep_failed ops_recovery when _prep_finished failed."""
        wi = "WI-prep-ops"
        autopilot._write_private(
            autopilot._prep_transient_retries_path(self.sr),
            json.dumps({f"{wi}:b1": 2}),
        )
        self.store.create_run(
            "run-prep-bad", kind="background", status="ready", work_item_ref=wi,
            start_args={
                "autopilot": {"prep": {"id": wi, "alias": wi, "basis": "b1"}},
                "last_result": {"text": "not valid json"},
            },
        )
        out_bad: dict = {"applied": [], "accepted": [], "manual": [], "cleaned": [],
                         "denials": [], "warnings": [], "prepped": []}
        items = autopilot._Items(self.sr, None, NOW, None)
        autopilot._finished(
            self.sr, self.store, items, out_bad,
            intake_prep_record=lambda _id, _data: None, now=NOW,
        )
        open_ops = [
            o for o in hitl.list_ops_recovery(self.sr, status="open")
            if o.get("source") == "prep_failed" and (o.get("binding") or {}).get("work_item_id") == wi
        ]
        self.assertEqual(len(open_ops), 1)
        self.assertEqual(open_ops[0]["code"], "malformed_json")
        self.assertEqual(open_ops[0]["action"], "retries_exhausted")

        # prep_record_failed (hook exception) must also keep ops_recovery open.
        self.store.create_run(
            "run-prep-hook-err", kind="background", status="ready", work_item_ref=wi,
            start_args={
                "autopilot": {"prep": {"id": wi, "alias": wi, "basis": "b1"}},
                "last_result": {"text": json.dumps({
                    "type": "task", "summary": "Valid summary", "confidence": "high",
                })},
            },
        )
        out_err: dict = {"applied": [], "accepted": [], "manual": [], "cleaned": [],
                         "denials": [], "warnings": [], "prepped": []}
        def _boom(_id, _data):
            raise RuntimeError("store down")
        autopilot._finished(
            self.sr, self.store, items, out_err,
            intake_prep_record=_boom, now=NOW,
        )
        open_ops_after_err = [
            o for o in hitl.list_ops_recovery(self.sr, status="open")
            if o.get("source") == "prep_failed" and (o.get("binding") or {}).get("work_item_id") == wi
        ]
        self.assertEqual(len(open_ops_after_err), 2)

        # A subsequent prep run whose intake_prep_record succeeds resolves the open prep_failed ops_recovery items.
        recorded: list[tuple[str, dict]] = []
        self.store.create_run(
            "run-prep-good", kind="background", status="ready", work_item_ref=wi,
            start_args={
                "autopilot": {"prep": {"id": wi, "alias": wi, "basis": "b1"}},
                "last_result": {"text": json.dumps({
                    "type": "task", "summary": "Good summary", "confidence": "high",
                })},
            },
        )
        out_good: dict = {"applied": [], "accepted": [], "manual": [], "cleaned": [],
                          "denials": [], "warnings": [], "prepped": []}
        autopilot._finished(
            self.sr, self.store, items, out_good,
            intake_prep_record=lambda iid, data: recorded.append((iid, data)), now=NOW,
        )
        self.assertEqual(len(recorded), 1)
        self.assertEqual(
            [o for o in hitl.list_ops_recovery(self.sr, status="open")
             if o.get("source") == "prep_failed" and (o.get("binding") or {}).get("work_item_id") == wi],
            [],
        )

    def test_pre_hitl_guard_stop_stall_without_run_id_and_missing_timestamp(self) -> None:
        """WI-a61cc431: stop_stall triage record without run_id is not falsely suppressed by a prior done run."""
        wi = "WI-stall-guard"
        self.store.create_run(
            "run-prior-done", kind="background", status="done", work_item_ref=wi,
            start_args={"autopilot": {"item": {"id": wi}}},
        )
        prior_row = self.store.get_run("run-prior-done")
        prior_ts = dt.datetime.fromisoformat(prior_row["created_at"].replace("Z", "+00:00"))
        later_ts = prior_ts + dt.timedelta(minutes=5)
        earlier_ts = prior_ts - dt.timedelta(minutes=5)

        # Without any source timestamp, pre_hitl_guard skips work_item_progressed suppression.
        self.assertEqual(
            autopilot.pre_hitl_guard(self.sr, self.store, row=None, work_item_id=wi),
            (True, None),
        )

        # stop_stall created AFTER the prior done run (no run_id) must open HITL escalation.
        rec_new = failure_triage.upsert_failure(
            self.sr, source="stop_stall", primary_id=wi, episode="ep-after",
            code="stop_stall", work_item=wi, run_id=None,
            error_code="stop_stall", error_detail="stalled later", now=later_ts,
        )
        out_new: dict = {"failure_hitl_opened": [], "ops_recovery_opened": []}
        opened = autopilot._open_or_suppress_escalation(
            self.sr, rec_new, reason="stop stalled", out=out_new, now=later_ts, store=self.store,
        )
        self.assertIsNotNone(opened)
        self.assertEqual(out_new["ops_recovery_opened"], [opened["id"]])

        # stop_stall created BEFORE the prior done run IS suppressed as work_item_progressed.
        rec_old = failure_triage.upsert_failure(
            self.sr, source="stop_stall", primary_id=wi, episode="ep-before",
            code="stop_stall", work_item=wi, run_id=None,
            error_code="stop_stall", error_detail="stalled earlier", now=earlier_ts,
        )
        out_old: dict = {"failure_hitl_opened": []}
        suppressed = autopilot._open_or_suppress_escalation(
            self.sr, rec_old, reason="old stall", out=out_old, now=later_ts, store=self.store,
        )
        self.assertIsNone(suppressed)
        self.assertEqual(out_old["failure_hitl_opened"], [])
        self.assertEqual(failure_triage.load_failure(self.sr, rec_old["failure_key"])["state"], "resolved")

    def test_finished_and_helpers_respect_terminal_custody_races(self) -> None:
        """WI-a61cc431: _finished, pre_hitl_guard, and _open_h6_safe never overwrite abandoned/stopped custody."""
        # 1. pre_hitl_guard excludes terminal custody from empty_worktree suppression.
        for custody in ("abandoned", "releasing", "released", "stopped"):
            rid = f"run-guard-cust-{custody}"
            self.store.create_run(
                rid, kind="background", status="manual", work_item_ref=f"WI-gc-{custody}",
                worktree=str(self.sr / "missing-wt"), error_code="timeout",
                start_args={"autopilot": {"item": {"id": f"WI-gc-{custody}"}, "custody": custody}},
            )
            self.assertEqual(
                autopilot.pre_hitl_guard(self.sr, self.store, row=self.store.get_run(rid), code="timeout"),
                (True, None),
            )

        # 2. Concurrent abandoned/stopped custody race through _finished does not overwrite DB custody.
        for custody in ("abandoned", "stopped"):
            rid = f"run-fin-race-{custody}"
            wt = self.sr / "autopilot" / "worktrees" / rid
            wt.mkdir(parents=True, exist_ok=True)
            (wt / "keep.txt").write_text("keep\n", encoding="utf-8")
            self.store.create_run(
                rid, kind="background", status="manual", work_item_ref=f"WI-fr-{custody}",
                worktree=str(wt), error_code="timeout",
                start_args={"autopilot": {"item": {"id": f"WI-fr-{custody}"}}},
            )
            orig_guard = autopilot.pre_hitl_guard
            flipped = {"done": False}

            def _racy_guard(*args, _rid=rid, _custody=custody, _flipped=flipped, **kwargs):
                res = orig_guard(*args, **kwargs)
                if not _flipped["done"] and (kwargs.get("row") or {}).get("run_id") == _rid:
                    _flipped["done"] = True
                    db_sa = autopilot._sa(self.store.get_run(_rid))
                    autopilot._ap(db_sa)["custody"] = _custody
                    self.store.set_fields(_rid, start_args=db_sa)
                return res

            out_fin: dict = {"applied": [], "accepted": [], "manual": [], "cleaned": [],
                             "denials": [], "warnings": []}
            items = autopilot._Items(self.sr, None, NOW, None)
            with mock.patch.object(autopilot, "_handle_manual_timeout_or_runner", return_value=False), \
                    mock.patch.object(autopilot, "pre_hitl_guard", side_effect=_racy_guard):
                autopilot._finished(self.sr, self.store, items, out_fin, now=NOW)

            db_after = self.store.get_run(rid)
            self.assertEqual(db_after["status"], "manual")
            self.assertEqual(db_after["start_args"]["autopilot"].get("custody"), custody)
            self.assertNotIn("cleaned", db_after["start_args"]["autopilot"])
            self.assertNotIn("processed", db_after["start_args"]["autopilot"])
            self.assertTrue(wt.exists())

        # 3. _open_h6_safe(persist=True) losing a custody race to abandoned/stopped preserves DB custody.
        for custody in ("abandoned", "stopped"):
            rid = f"run-h6safe-race-{custody}"
            self.store.create_run(
                rid, kind="background", status="manual", work_item_ref=f"WI-hs-{custody}",
                error_code="check_failed",
                start_args={"autopilot": {"item": {"id": f"WI-hs-{custody}"}}},
            )
            stale_row = self.store.get_run(rid)
            caller_sa = autopilot._sa(stale_row)
            caller_ap = autopilot._ap(caller_sa)
            db_sa = autopilot._sa(self.store.get_run(rid))
            autopilot._ap(db_sa)["custody"] = custody
            self.store.set_fields(rid, start_args=db_sa)

            items = autopilot._Items(self.sr, None, NOW, None)
            res = autopilot._open_h6_safe(
                self.sr, self.store, items, stale_row, caller_sa, caller_ap, "check_failed", NOW, persist=True,
            )
            self.assertIsNone(res)
            self.assertNotIn("hitl_suppressed", caller_ap)
            db_after = self.store.get_run(rid)
            self.assertEqual(db_after["start_args"]["autopilot"].get("custody"), custody)
            self.assertNotIn("hitl_suppressed", db_after["start_args"]["autopilot"])

    def test_record_prep_failure_empty_basis_exhausts_after_two_retries(self) -> None:
        """WI-a61cc431: empty/absent basis uses stable retry key so transient prep retries cap at 2."""
        wi = "WI-empty-basis"
        attempts_path = autopilot._prep_attempts_path(self.sr)
        for attempt_idx, (rid, item_payload) in enumerate([
            ("r-eb-1", {"id": wi, "alias": wi}),
            ("r-eb-2", {"id": wi, "alias": wi, "basis": ""}),
            ("r-eb-3", {"id": wi, "alias": wi}),
        ], 1):
            autopilot._write_private(attempts_path, json.dumps({wi: {"run_id": rid, "basis": ""}}))
            autopilot._record_prep_failure(self.sr, {"run_id": rid}, item_payload, "malformed_json", "bad json")
            attempts_after = json.loads(attempts_path.read_text(encoding="utf-8"))
            open_ops = [
                o for o in hitl.list_ops_recovery(self.sr, status="open")
                if (o.get("binding") or {}).get("work_item_id") == wi
            ]
            if attempt_idx <= 2:
                self.assertNotIn(wi, attempts_after, f"attempt {attempt_idx} should clear prep-attempts for retry")
                self.assertEqual(open_ops, [], f"attempt {attempt_idx} should not exhaust retries")
            else:
                self.assertIn(wi, attempts_after, "3rd attempt must exhaust retries without clearing prep-attempts")
                self.assertEqual(len(open_ops), 1)
                self.assertEqual(open_ops[0]["source"], "prep_failed")
                self.assertEqual(open_ops[0]["action"], "retries_exhausted")
                self.assertEqual(open_ops[0]["meta"]["attempts"], 2)

    def test_open_escalation_hitl_allows_non_prep_start_usage_and_inferred_admission(self) -> None:
        """WI-a61cc431: non-prep run_failed/run_manual start_usage/no_result escalate cleanly; prep_failed stays denied."""
        for src, err in (("run_failed", "start_usage"), ("run_manual", "no_result")):
            wi = f"WI-esc-{src}-{err}"
            rec = failure_triage.upsert_failure(
                self.sr, source=src, primary_id=wi, episode="ep-1",
                code=err, work_item=wi, run_id=f"r-{src}",
                error_code=err, error_detail="cli flag error", now=NOW,
            )
            out: dict = {"failure_hitl_opened": [], "ops_recovery_opened": []}
            item = autopilot._open_or_suppress_escalation(
                self.sr, rec, reason="needs operator", out=out, now=NOW, store=self.store,
            )
            self.assertIsNotNone(item, f"expected escalation ops_recovery for {src}/{err}")
            self.assertEqual(item["channel"], "ops_recovery")
            self.assertEqual(out["ops_recovery_opened"], [item["id"]])

        # prep_failed with start_usage routes to ops_recovery on direct open_escalation_hitl (no explicit_review backdoor).
        rec_prep = failure_triage.upsert_failure(
            self.sr, source="prep_failed", primary_id="WI-prep-su", episode="ep-1",
            code="start_usage", work_item="WI-prep-su", run_id="r-prep-su",
            error_code="start_usage", error_detail="usage", now=NOW,
        )
        ops_prep = failure_triage.open_escalation_hitl(self.sr, rec_prep, reason="raw prep", now=NOW)
        self.assertEqual(ops_prep["channel"], "ops_recovery")

        # explicit_review with error_code is denied by fail-closed _open_item (backdoor closed).
        with self.assertRaises(hitl.HitlError) as ctx_rev:
            hitl.open_item(
                self.sr, hitl_type="permission_admin", title="Explicit review with error_code",
                choices=["retry", "cancel"], error_code="start_usage", human_review_required=True, now=NOW,
            )
        self.assertEqual(ctx_rev.exception.code, "admission_denied")
        inferred_rev = hitl.open_item(
            self.sr, hitl_type="permission_admin", title="Hard gate with error_code",
            choices=["retry", "cancel"], error_code="start_usage", hard_gate=True, gate="H6", now=NOW,
        )
        self.assertEqual(inferred_rev["admission_class"], "hard_gate")
        # question with error_code is denied by fail-closed _open_item; without error_code it infers human_reply.
        with self.assertRaises(hitl.HitlError) as ctx_q:
            hitl.open_item(
                self.sr, hitl_type="triage_decision", title="Question with error_code",
                choices=["yes", "no"], error_code="start_usage",
                questions=[{"question": "Proceed?"}], now=NOW,
            )
        self.assertEqual(ctx_q.exception.code, "admission_denied")
        inferred_q = hitl.open_item(
            self.sr, hitl_type="triage_decision", title="Question without error_code",
            choices=["yes", "no"],
            questions=[{"question": "Proceed?"}], now=NOW,
        )
        self.assertEqual(inferred_q["admission_class"], "human_reply")

    def test_sessionless_timeout_with_commits_restart_through_launch_row_two_attempts(self) -> None:
        """WI-a61cc431: sessionless timeout-with-commits checks cwd, preserves orig_prompt_file, and never double-wraps."""
        import run_outcome

        repo = _init_repo(self.root / "repo-to-restart")
        base_sha = _git(repo, "rev-parse", "main").stdout.strip()
        wt = self.sr / "autopilot" / "worktrees" / "run-to-restart"
        _git(repo, "clone", str(repo), str(wt))
        _git(wt, "remote", "remove", "origin")
        _git(wt, "checkout", "-b", "autopilot/WI-to-restart")
        (wt / "feat.py").write_text("x = 1\n", encoding="utf-8")
        _git(wt, "add", "feat.py")
        _git(wt, "commit", "-m", "partial progress")

        other_dir = self.root / "other-cwd"
        other_dir.mkdir(parents=True, exist_ok=True)
        orig_prompt = self.sr / "orig-task-prompt.md"
        orig_prompt.write_text("UNIQUE_ORIGINAL_TASK_BODY\n", encoding="utf-8")

        # 1. Missing or mismatched cwd fails closed and does NOT queue a restart.
        for tag, bad_cwd in (("missing", None), ("mismatch", str(other_dir)), ("nonexistent", str(self.root / "nope"))):
            rid = f"run-to-badcwd-{tag}"
            bad_sa: dict = {
                "prompt_file": str(orig_prompt),
                "autopilot": {
                    "item": {"id": f"WI-bad-{tag}", "title": "bad cwd"},
                    "repo": str(repo),
                    "branch": "autopilot/WI-to-restart",
                    "base": base_sha,
                },
            }
            if bad_cwd is not None:
                bad_sa["cwd"] = bad_cwd
            self.store.create_run(
                rid, kind="background", status="manual", host="claude-code",
                work_item_ref=f"WI-bad-{tag}", worktree=str(wt),
                branch="autopilot/WI-to-restart", error_code="timeout", start_args=bad_sa,
            )
            bad_row = self.store.get_run(rid)
            bad_out: dict = {"cleaned": [], "requeued": []}
            self.assertFalse(
                autopilot._handle_manual_timeout_or_runner(
                    self.sr, self.store, bad_row, bad_sa, bad_sa["autopilot"], "timeout", bad_out, NOW,
                ),
                f"expected fail-closed for cwd={tag}",
            )
            self.assertEqual(self.store.get_run(rid)["status"], "manual")
            self.assertEqual(bad_out["requeued"], [])

        # 2. Valid cwd == worktree: run attempt 1 AND attempt 2 end-to-end through _launch_row.
        rid = "run-to-e2e"
        sa = {
            "cwd": str(wt),
            "prompt_file": str(orig_prompt),
            "autopilot": {
                "item": {"id": "WI-to-e2e", "alias": "WI-to-e2e", "title": "timeout restart e2e"},
                "repo": str(repo),
                "branch": "autopilot/WI-to-restart",
                "base": base_sha,
            },
        }
        self.store.create_run(
            rid, kind="background", status="manual", host="claude-code",
            work_item_ref="WI-to-e2e", worktree=str(wt),
            branch="autopilot/WI-to-restart", error_code="timeout", start_args=sa,
        )
        items = autopilot._Items(self.sr, None, NOW, None)
        launched_prompts: list[Path] = []

        def _fake_launcher(argv: list[str], _run_id: str) -> int:
            pf_idx = argv.index("--prompt-file")
            launched_prompts.append(Path(argv[pf_idx + 1]))
            return 54321

        for attempt in (1, 2):
            row = self.store.get_run(rid)
            cur_sa = autopilot._sa(row)
            cur_ap = autopilot._ap(cur_sa)
            out_h: dict = {"cleaned": [], "requeued": []}
            handled = autopilot._handle_manual_timeout_or_runner(
                self.sr, self.store, row, cur_sa, cur_ap, "timeout", out_h, NOW,
            )
            self.assertTrue(handled, f"attempt {attempt} should requeue")
            self.assertIs(cur_sa["autopilot"], cur_ap)
            self.assertEqual(cur_ap["auto_timeout_resumes"], attempt)
            self.assertEqual(cur_ap["orig_prompt_file"], str(orig_prompt))
            self.assertTrue(cur_ap["resume"].get("auto_continue"))
            self.assertEqual(cur_ap["resume"]["reason"], "restart")

            row_q = self.store.get_run(rid)
            self.assertEqual(row_q["status"], "queued")
            launch_out: dict = {"started": [], "skipped": [], "manual": [], "warnings": [], "t2_exceptions": []}
            ctx = autopilot._Ctx(
                sr=self.sr, store=self.store, cfg={"enabled": True}, items=items, ctx={},
                launcher=_fake_launcher, intake_start=None, resolve_repo=None,
                intake_ready=None, sched_cfg=None, now=NOW, out=launch_out, project_root=repo,
            )
            self.assertEqual(autopilot._launch_row(ctx, row_q), "started")

            row_running = self.store.get_run(rid)
            run_ap = autopilot._ap(autopilot._sa(row_running))
            self.assertNotIn("restart_attempt", run_ap)
            self.assertEqual(run_ap.get("orig_prompt_file"), str(orig_prompt))

            prompt_text = launched_prompts[-1].read_text(encoding="utf-8")
            self.assertEqual(prompt_text.count(autopilot.RESUME_PREAMBLE), 1)
            self.assertEqual(prompt_text.count("UNIQUE_ORIGINAL_TASK_BODY"), 1)
            self.assertEqual(prompt_text.count(run_outcome.RULES), 1)
            self.assertIn(f"(auto-resume {attempt}/2)", prompt_text)
            if attempt == 2:
                self.assertNotIn("(auto-resume 1/2)", prompt_text)

            # Simulate timeout before next attempt.
            if attempt == 1:
                self.assertTrue(self.store.transition(rid, ["running"], "manual", error_code="timeout"))

        # 3. After 2 attempts, a 3rd timeout does not auto-restart again.
        self.assertTrue(self.store.transition(rid, ["running"], "manual", error_code="timeout"))
        row3 = self.store.get_run(rid)
        sa3 = autopilot._sa(row3)
        self.assertFalse(autopilot._handle_manual_timeout_or_runner(
            self.sr, self.store, row3, sa3, autopilot._ap(sa3), "timeout", {"cleaned": [], "requeued": []}, NOW,
        ))

    def test_close_obsolete_preserves_diag_human_question_empty_ts_unprocessed_ready_and_h4_cwd(self) -> None:
        """WI-a61cc431: _close_obsolete preserves diag human questions, skips empty src_created / unprocessed ready, and checks H4 cwd."""
        # 1. Diagnostician human-question cards stay open even with running/ready/done siblings for the same WI.
        wi_diag = "WI-diag-prog"
        self.store.create_run(
            "run-diag-src", kind="background", status="manual", work_item_ref=wi_diag,
            start_args={"autopilot": {"item": {"id": wi_diag}}},
        )
        self.store.create_run(
            "run-diag-running", kind="background", status="running", work_item_ref=wi_diag,
            start_args={"autopilot": {"item": {"id": wi_diag}}},
        )
        self.store.create_run(
            "run-diag-done", kind="background", status="done", work_item_ref=wi_diag,
            start_args={"autopilot": {"item": {"id": wi_diag}}},
        )

        # (a) human_reply with questions
        rec_hr = failure_triage.upsert_failure(
            self.sr, source="run_failed", primary_id=wi_diag, episode="ep-hr",
            code="test_fail", work_item=wi_diag, run_id="run-diag-src",
            error_code="test_fail", error_detail="ambiguous spec", now=NOW - dt.timedelta(minutes=5),
        )
        h_hr = autopilot._open_or_suppress_escalation(
            self.sr, rec_hr, reason="need owner decision", out={"failure_hitl_opened": []},
            now=NOW - dt.timedelta(minutes=5), store=self.store,
            question="Should we preserve legacy format?", options=["yes", "no"],
            diagnosis={"action": "hitl", "root_cause": "spec gap", "confidence": "medium",
                       "hitl_question": "Should we preserve legacy format?"},
        )
        self.assertIsNotNone(h_hr)

        # (b) explicit diagnostician action=='hitl' without rail_reason (no hitl_question)
        rec_exp = failure_triage.upsert_failure(
            self.sr, source="run_failed", primary_id=wi_diag, episode="ep-exp",
            code="test_fail", work_item=wi_diag, run_id="run-diag-src",
            error_code="test_fail", error_detail="risky migration", now=NOW - dt.timedelta(minutes=5),
        )
        h_exp = autopilot._open_or_suppress_escalation(
            self.sr, rec_exp, reason="diag explicit hitl", out={"failure_hitl_opened": []},
            now=NOW - dt.timedelta(minutes=5), store=self.store,
            diagnosis={"action": "hitl", "root_cause": "needs review", "confidence": "medium"},
        )
        self.assertIsNotNone(h_exp)

        # 2. failure_triage item with empty src_created is NOT closed by a prior/existing done run.
        wi_empty_ts = "WI-ft-empty-ts"
        self.store.create_run(
            "run-empty-ts-done", kind="background", status="done", work_item_ref=wi_empty_ts,
            start_args={"autopilot": {"item": {"id": wi_empty_ts}}},
        )
        h_empty_ts = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="Failure escalation for WI-ft-empty-ts",
            body="missing created_at", choices=["retry", "cancel"], gate="failure_triage",
            origin={"kind": "record", "record_kind": "failure_triage", "ref": "ft-empty-ts",
                    "work_item": wi_empty_ts},
            now=NOW - dt.timedelta(minutes=5),
        )
        # Clear created_at on disk to simulate a legacy/empty timestamp record.
        items_path = hitl.items_path(self.sr)
        raw_lines = []
        for line in items_path.read_text(encoding="utf-8").splitlines():
            obj = json.loads(line)
            if obj.get("id") == h_empty_ts["id"] and isinstance(obj.get("set"), dict):
                obj["set"]["created_at"] = ""
            raw_lines.append(json.dumps(obj))
        items_path.write_text("\n".join(raw_lines) + "\n", encoding="utf-8")
        self.assertEqual(hitl.get(self.sr, h_empty_ts["id"])["created_at"], "")

        # 3. failure_triage item with only an unprocessed `ready` sibling stays open; closes once processed.
        wi_unproc = "WI-ft-unproc-ready"
        self.store.create_run(
            "run-unproc-ready", kind="background", status="ready", work_item_ref=wi_unproc,
            start_args={"autopilot": {"item": {"id": wi_unproc}}},
        )
        h_unproc = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="Failure escalation for WI-ft-unproc-ready",
            body="waiting", choices=["retry", "cancel"], gate="failure_triage",
            origin={"kind": "record", "record_kind": "failure_triage", "ref": "ft-unproc",
                    "work_item": wi_unproc},
            now=NOW - dt.timedelta(minutes=10),
        )

        # 4. Sessionless _H4_CONTINUE_CODES checks orig_prompt_file and cwd == worktree.
        repo = _init_repo(self.root / "repo-h4-cwd")
        base_sha = _git(repo, "rev-parse", "main").stdout.strip()
        wt_bad = self.sr / "autopilot" / "worktrees" / "h4-bad-cwd"
        _git(repo, "clone", str(repo), str(wt_bad))
        _git(wt_bad, "remote", "remove", "origin")
        _git(wt_bad, "checkout", "-b", "autopilot/h4-cwd")
        (wt_bad / "w.txt").write_text("w\n", encoding="utf-8")
        _git(wt_bad, "add", "w.txt")
        _git(wt_bad, "commit", "-m", "feat w")
        _git(repo, "fetch", str(wt_bad), "autopilot/h4-cwd:autopilot/h4-cwd")

        wt_ok = self.sr / "autopilot" / "worktrees" / "h4-ok-cwd"
        _git(repo, "clone", str(repo), str(wt_ok))
        _git(wt_ok, "remote", "remove", "origin")
        _git(wt_ok, "checkout", "-b", "autopilot/h4-cwd-ok")
        (wt_ok / "ok.txt").write_text("ok\n", encoding="utf-8")
        _git(wt_ok, "add", "ok.txt")
        _git(wt_ok, "commit", "-m", "feat ok")
        _git(repo, "fetch", str(wt_ok), "autopilot/h4-cwd-ok:autopilot/h4-cwd-ok")

        orig_pf = self.sr / "h4-orig-prompt.md"
        orig_pf.write_text("fix check_failed\n", encoding="utf-8")
        wrong_dir = self.root / "wrong-h4-cwd"
        wrong_dir.mkdir(parents=True, exist_ok=True)

        self.store.create_run(
            "run-h4-badcwd", kind="background", status="ready", work_item_ref="WI-h4-badcwd",
            worktree=str(wt_bad), branch="autopilot/h4-cwd",
            start_args={
                "cwd": str(wrong_dir),
                "prompt_file": str(orig_pf),
                "autopilot": {"item": {"id": "WI-h4-badcwd"}, "repo": str(repo),
                              "branch": "autopilot/h4-cwd", "base": base_sha, "processed": "ready"},
            },
        )
        h_badcwd = _open_legacy_hitl(
            self.sr, hitl_type="acceptance_release", title="Branch ready for WI-h4-badcwd",
            body="It was not applied automatically: check_failed (err).",
            choices=["accept", "rework"], gate="H4", human_review_required=True,
            origin={"kind": "run", "mode": "question", "run_id": "run-h4-badcwd",
                    "failure_code": "check_failed"},
            now=NOW - dt.timedelta(minutes=2),
        )
        self.store.create_run(
            "run-h4-origpf", kind="background", status="ready", work_item_ref="WI-h4-origpf",
            worktree=str(wt_ok), branch="autopilot/h4-cwd-ok",
            start_args={
                "cwd": str(wt_ok),
                "prompt_file": str(self.sr / "deleted-attempt1.md"),
                "autopilot": {"item": {"id": "WI-h4-origpf"}, "repo": str(repo),
                              "branch": "autopilot/h4-cwd-ok", "base": base_sha, "processed": "ready",
                              "orig_prompt_file": str(orig_pf)},
            },
        )
        h_origpf = _open_legacy_hitl(
            self.sr, hitl_type="acceptance_release", title="Branch ready for WI-h4-origpf",
            body="It was not applied automatically: check_failed (err).",
            choices=["accept", "rework"], gate="H4", human_review_required=True,
            origin={"kind": "run", "mode": "question", "run_id": "run-h4-origpf",
                    "failure_code": "check_failed"},
            now=NOW - dt.timedelta(minutes=2),
        )

        aa_enabled = {**delivery_config.AUTO_ACCEPT_DEFAULTS, "enabled": True}
        obs_out: dict = {"closed_questions": [], "cleaned": [], "requeued": []}
        with mock.patch.object(autopilot, "_auto_accept_policy_many", return_value=aa_enabled):
            autopilot._close_obsolete(self.sr, self.store, obs_out)

        self.assertEqual(hitl.get(self.sr, h_hr["id"])["status"], "open")
        self.assertEqual(h_exp["channel"], "ops_recovery")
        self.assertEqual(failure_triage.load_failure(self.sr, rec_hr["failure_key"])["state"], "escalated_hitl")
        self.assertEqual(failure_triage.load_failure(self.sr, rec_exp["failure_key"])["state"], "resolved")
        self.assertEqual(hitl.get(self.sr, h_empty_ts["id"])["status"], "open")
        self.assertEqual(hitl.get(self.sr, h_unproc["id"])["status"], "open")
        self.assertEqual(hitl.get(self.sr, h_badcwd["id"])["status"], "open")
        self.assertEqual(hitl.get(self.sr, h_origpf["id"])["close_reason"], "requeued_auto_recovery")
        self.assertEqual(obs_out["requeued"], [{"run_id": "run-h4-origpf", "reason": "h4_recovery:check_failed"}])

        # Once the sibling `ready` run is processed, the non-question failure_triage card closes as work_item_progressed.
        unproc_row = self.store.get_run("run-unproc-ready")
        unproc_sa = autopilot._sa(unproc_row)
        autopilot._ap(unproc_sa)["processed"] = "ready"
        self.store.set_fields("run-unproc-ready", start_args=unproc_sa)
        obs_out2: dict = {"closed_questions": [], "cleaned": [], "requeued": []}
        with mock.patch.object(autopilot, "_auto_accept_policy_many", return_value=aa_enabled):
            autopilot._close_obsolete(self.sr, self.store, obs_out2)
        self.assertEqual(hitl.get(self.sr, h_unproc["id"])["close_reason"], "work_item_progressed")

    def test_missing_worktree_timeout_and_runner_retries_twice_before_closing_done(self) -> None:
        """WI-a61cc431: missing-worktree timeout/runner failures get retries 1 & 2 before closing as done."""
        repo = _init_repo(self.root / "repo-missing-wt")
        prompt_file = self.sr / "missing-wt-prompt.md"
        prompt_file.write_text("do task\n", encoding="utf-8")

        for code in ("timeout", "runner"):
            rid = f"run-missing-{code}"
            wi = f"WI-missing-{code}"
            missing_wt = self.sr / "autopilot" / "worktrees" / f"gone-{code}"
            self.assertFalse(missing_wt.exists())

            sa = {
                "prompt_file": str(prompt_file),
                "autopilot": {
                    "item": {"id": wi, "title": f"missing {code}"},
                    "repo": str(repo),
                    "branch": f"autopilot/{wi}",
                    "base": "main",
                },
            }
            self.store.create_run(
                rid, kind="background", status="manual",
                work_item_ref=wi, worktree=str(missing_wt),
                branch=f"autopilot/{wi}", error_code=code,
                start_args=sa,
            )

            # Attempts 1 and 2 must requeue via `_handle_manual_timeout_or_runner`, not skip straight to done.
            for attempt in (1, 2):
                row = self.store.get_run(rid)
                cur_sa = autopilot._sa(row)
                cur_ap = autopilot._ap(cur_sa)
                out: dict = {"cleaned": [], "requeued": []}
                handled = autopilot._handle_manual_timeout_or_runner(
                    self.sr, self.store, row, cur_sa, cur_ap, code, out, NOW,
                )
                self.assertTrue(handled)
                updated = self.store.get_run(rid)
                self.assertEqual(updated["status"], "queued")
                self.assertEqual(autopilot._ap(autopilot._sa(updated))["auto_empty_retries"], attempt)
                self.assertEqual(out["requeued"], [{"run_id": rid, "reason": f"empty_{code}_retry", "attempt": attempt}])
                # Simulate the retry failing again with a missing worktree (None on attempt 2 to cover both cases).
                next_wt = None if attempt == 2 else str(missing_wt)
                self.assertTrue(self.store.transition(
                    rid, ["queued"], "manual", error_code=code, worktree=next_wt,
                ))

            # Attempt 3 (retries == 2 exhausted) closes the run as done and records ops_recovery (no H6).
            row3 = self.store.get_run(rid)
            sa3 = autopilot._sa(row3)
            ap3 = autopilot._ap(sa3)
            out3: dict = {"cleaned": [], "requeued": []}
            self.assertTrue(autopilot._handle_manual_timeout_or_runner(
                self.sr, self.store, row3, sa3, ap3, code, out3, NOW,
            ))
            done_row = self.store.get_run(rid)
            self.assertEqual(done_row["status"], "done")
            self.assertEqual(done_row["error_detail"], f"empty_worktree_cleaned:{code}")
            self.assertEqual(out3["requeued"], [])
            self.assertEqual(out3["cleaned"], [rid])
            ops = hitl.list_ops_recovery(self.sr, status="open")
            self.assertTrue(any(
                o.get("code") == f"empty_worktree_{code}"
                and o.get("action") == "retries_exhausted"
                and (o.get("binding") or {}).get("run_id") == rid
                for o in ops
            ))
            self.assertEqual(hitl.list_items(self.sr, status="open"), [])

    def test_close_obsolete_preserves_empty_h6_with_questions_human_reply_or_run_outcome(self) -> None:
        """WI-a61cc431: _close_obsolete preserves empty timeout/runner H6 when questions, human_reply, or ap/disk outcome asks."""
        repo = _init_repo(self.root / "repo-h6-preserve")

        def _make_empty_wt(name: str) -> Path:
            wt = self.sr / "autopilot" / "worktrees" / name
            _git(repo, "clone", str(repo), str(wt))
            return wt

        # (a) H6 card carries `questions[]` without `item["outcome"]`.
        wt_q = _make_empty_wt("empty-h6-questions")
        self.store.create_run(
            "run-h6-q", kind="background", status="manual", work_item_ref="WI-h6-q",
            worktree=str(wt_q), branch="autopilot/WI-h6-q", error_code="timeout",
            start_args={"autopilot": {"item": {"id": "WI-h6-q"}, "repo": str(repo), "base": "main"}},
        )
        h_q = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="Run WI-h6-q needs answer",
            body="timeout", choices=["answer and continue", "keep folder"], gate="H6",
            questions=[{"id": "q1", "question": "Which target should we pick?"}],
            origin={"kind": "run", "mode": "question", "run_id": "run-h6-q", "purpose": autopilot.NOTICE},
            now=NOW,
        )

        # (b) H6 card has `admission_class == "human_reply"`.
        wt_hr = _make_empty_wt("empty-h6-human-reply")
        self.store.create_run(
            "run-h6-hr", kind="background", status="manual", work_item_ref="WI-h6-hr",
            worktree=str(wt_hr), branch="autopilot/WI-h6-hr", error_code="runner",
            start_args={"autopilot": {"item": {"id": "WI-h6-hr"}, "repo": str(repo), "base": "main"}},
        )
        h_hr = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="Run WI-h6-hr needs human reply",
            body="runner", choices=["answer and continue", "keep folder"], gate="H6",
            admission_class="human_reply",
            questions=[{"id": "q1", "question": "Approve scope?"}],
            origin={"kind": "run", "mode": "question", "run_id": "run-h6-hr", "purpose": autopilot.NOTICE},
            now=NOW,
        )
        # Strip questions on disk to isolate the `admission_class == "human_reply"` guard itself.
        items_path = hitl.items_path(self.sr)
        rewritten = []
        for line in items_path.read_text(encoding="utf-8").splitlines():
            ev = json.loads(line)
            if ev.get("id") == h_hr["id"] and isinstance(ev.get("set"), dict):
                ev["set"]["questions"] = []
            rewritten.append(json.dumps(ev))
        items_path.write_text("\n".join(rewritten) + "\n", encoding="utf-8")

        # (c) H6 card has empty `item["outcome"] = {"needs": []}` while `ap["outcome"]` carries `needs`.
        wt_ap = _make_empty_wt("empty-h6-ap-outcome")
        self.store.create_run(
            "run-h6-ap", kind="background", status="manual", work_item_ref="WI-h6-ap",
            worktree=str(wt_ap), branch="autopilot/WI-h6-ap", error_code="timeout",
            start_args={"autopilot": {
                "item": {"id": "WI-h6-ap"}, "repo": str(repo), "base": "main",
                "outcome": {"outcome": "needs_decision", "needs": [{"id": "q1", "question": "Keep legacy API?"}]},
            }},
        )
        h_ap = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="Run WI-h6-ap needs decision",
            body="timeout", choices=["answer and continue", "keep folder"], gate="H6",
            outcome={"needs": []},
            origin={"kind": "run", "mode": "question", "run_id": "run-h6-ap", "purpose": autopilot.NOTICE},
            now=NOW,
        )

        # (d) Neither `item["outcome"]` nor `ap["outcome"]` is set, while `.loome-result.json` on disk asks.
        wt_disk = _make_empty_wt("empty-h6-disk-outcome")
        (wt_disk / autopilot.run_outcome.RESULT_FILE).write_text(json.dumps({
            "outcome": "blocked",
            "summary": "Need clarification before editing",
            "needs": [{"kind": "decision", "question": "Use v1 or v2 schema?"}],
        }), encoding="utf-8")
        self.store.create_run(
            "run-h6-disk", kind="background", status="manual", work_item_ref="WI-h6-disk",
            worktree=str(wt_disk), branch="autopilot/WI-h6-disk", error_code="runner",
            start_args={"autopilot": {"item": {"id": "WI-h6-disk"}, "repo": str(repo), "base": "main"}},
        )
        h_disk = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="Run WI-h6-disk blocked",
            body="runner", choices=["answer and continue", "keep folder"], gate="H6",
            origin={"kind": "run", "mode": "question", "run_id": "run-h6-disk", "purpose": autopilot.NOTICE},
            now=NOW,
        )

        out: dict = {"closed_questions": [], "cleaned": [], "requeued": []}
        autopilot._close_obsolete(self.sr, self.store, out)

        for item_id, rid, wt in (
            (h_q["id"], "run-h6-q", wt_q),
            (h_hr["id"], "run-h6-hr", wt_hr),
            (h_ap["id"], "run-h6-ap", wt_ap),
            (h_disk["id"], "run-h6-disk", wt_disk),
        ):
            self.assertEqual(hitl.get(self.sr, item_id)["status"], "open", f"expected {item_id} to stay open")
            self.assertEqual(self.store.get_run(rid)["status"], "manual", f"expected {rid} to stay manual")
            self.assertTrue(wt.exists(), f"expected worktree {wt} to be preserved")
        self.assertEqual(out["cleaned"], [])
        self.assertEqual(out["closed_questions"], [])

    def test_ops_recovery_redaction_policy_deepcopy_and_orig_prompt_prune(self) -> None:
        """WI-a61cc431: deep-copy auto_accept defaults, resolve_ops_recovery validation/redaction, and _prune orig_prompt_file."""
        # 1. _auto_accept_policy_many returns deep copies of AUTO_ACCEPT_DEFAULTS.
        orig_backoff = list(delivery_config.AUTO_ACCEPT_DEFAULTS["backoff_on"])
        p_empty = autopilot._auto_accept_policy_many([])
        p_empty["backoff_on"].append("mutated_empty")
        self.assertEqual(delivery_config.AUTO_ACCEPT_DEFAULTS["backoff_on"], orig_backoff)

        with mock.patch.object(autopilot, "_auto_accept_policy", side_effect=[
            {**delivery_config.AUTO_ACCEPT_DEFAULTS, "enabled": True},
            {**delivery_config.AUTO_ACCEPT_DEFAULTS, "enabled": False},
        ]):
            p_mixed = autopilot._auto_accept_policy_many([{"repo": "/a"}, {"repo": "/b"}])
        p_mixed["backoff_on"].append("mutated_mixed")
        self.assertEqual(delivery_config.AUTO_ACCEPT_DEFAULTS["backoff_on"], orig_backoff)

        # 2. resolve_ops_recovery validates non-empty reason/by and redacts secrets/emails.
        rec = hitl.record_ops_recovery(
            self.sr, code="review_timeout", title="Timeout", detail="d",
            source="self_apply", work_item_id="WI-red", run_id="run-red", now=NOW,
        )
        with self.assertRaises(hitl.HitlError) as ctx_r:
            hitl.resolve_ops_recovery(self.sr, rec["id"], reason="   ", by="autopilot", now=NOW)
        self.assertEqual(ctx_r.exception.code, "usage")
        with self.assertRaises(hitl.HitlError) as ctx_b:
            hitl.resolve_ops_recovery(self.sr, rec["id"], reason="ok", by="", now=NOW)
        self.assertEqual(ctx_b.exception.code, "usage")
        resolved = hitl.resolve_ops_recovery(
            self.sr, rec["id"],
            reason="fixed by alice@example.com with sk-1234567890123456789012345",
            by="alice@example.com",
            now=NOW,
        )
        self.assertIsNotNone(resolved)
        self.assertNotIn("alice@example.com", resolved["close_reason"])
        self.assertNotIn("sk-1234567890123456789012345", resolved["close_reason"])
        self.assertNotIn("alice@example.com", resolved["resolved_by"])

        # 3. _prune protects ap["orig_prompt_file"] for open runs older than KEEP_DAYS.
        prompts_dir = autopilot.ap_dir(self.sr) / "prompts"
        prompts_dir.mkdir(parents=True, exist_ok=True)
        orig_pf = prompts_dir / "orig-sessionless.md"
        cur_pf = prompts_dir / "attempt-1.md"
        stale_pf = prompts_dir / "orphan-old.md"
        for pf in (orig_pf, cur_pf, stale_pf):
            pf.write_text("prompt\n", encoding="utf-8")
            old_ts = (NOW - dt.timedelta(days=autopilot.KEEP_DAYS + 5)).timestamp()
            os.utime(pf, (old_ts, old_ts))
        self.store.create_run(
            "run-prune-orig", kind="background", status="manual", work_item_ref="WI-prune",
            start_args={
                "prompt_file": str(cur_pf),
                "autopilot": {"orig_prompt_file": str(orig_pf)},
            },
        )
        autopilot._prune(self.sr, self.store, NOW)
        self.assertTrue(orig_pf.exists())
        self.assertTrue(cur_pf.exists())
        self.assertFalse(stale_pf.exists())

    def test_progressed_sibling_utc_timestamp_comparison(self) -> None:
        """WI-a61cc431: _is_progressed_sibling compares parsed UTC datetimes across +00:00, Z, offsets, and rejects invalid/naive."""
        def _row(rid: str, status: str, created_at: object, ap: dict | None = None) -> dict:
            return {
                "run_id": rid,
                "status": status,
                "created_at": created_at,
                "start_args": {"autopilot": ap or {}},
            }

        # Same-second `+00:00` vs `Z` (previously '+' < 'Z' made r_created < src_created True).
        self.assertTrue(autopilot._is_progressed_sibling(
            _row("run-2", "running", "2026-12-25T01:00:00+00:00"),
            src_run_id="run-1", src_created="2026-12-25T01:00:00Z",
        ))
        self.assertTrue(autopilot._is_progressed_sibling(
            _row("run-2", "ready", "2026-12-25T01:00:00+00:00", {"processed": "ready", "applied": True}),
            src_run_id="run-1", src_created="2026-12-25T01:00:00Z",
        ))
        # Same-second ready sibling that is only processed (not applied/accepted) must NOT suppress in either order.
        self.assertFalse(autopilot._is_progressed_sibling(
            _row("run-2", "ready", "2026-12-25T01:00:00+00:00", {"processed": "ready"}),
            src_run_id="run-1", src_created="2026-12-25T01:00:00Z",
        ))
        self.assertFalse(autopilot._is_progressed_sibling(
            _row("run-2", "ready", "2026-12-25T01:00:00Z", {"processed": "ready"}),
            src_run_id="run-1", src_created="2026-12-25T01:00:00+00:00",
        ))
        self.assertTrue(autopilot._is_progressed_sibling(
            _row("run-2", "ready", "2026-12-25T01:00:00Z", {"processed": "ready", "accepted": True}),
            src_run_id="run-1", src_created="2026-12-25T01:00:00+00:00",
        ))

        # Mixed timezone offsets: +08:00 compared accurately in UTC.
        self.assertTrue(autopilot._is_progressed_sibling(
            _row("run-2", "ready", "2026-12-25T09:00:01+08:00", {"processed": "ready"}),
            src_run_id="run-1", src_created="2026-12-25T01:00:00Z",
        ))
        self.assertFalse(autopilot._is_progressed_sibling(
            _row("run-2", "running", "2026-12-25T08:59:59+08:00"),
            src_run_id="run-1", src_created="2026-12-25T01:00:00Z",
        ))
        self.assertFalse(autopilot._is_progressed_sibling(
            _row("run-2", "ready", "2026-12-25T09:00:00+08:00", {"processed": "ready"}),
            src_run_id="run-1", src_created="2026-12-25T01:00:00Z",
        ))

        # Naive or unparseable timestamps fail closed.
        for bad in ("", None, "not-a-timestamp", "2026-12-25T01:00:00", "2026-12-25"):
            self.assertFalse(autopilot._is_progressed_sibling(
                _row("run-2", "running", bad),
                src_run_id="run-1", src_created="2026-12-25T01:00:00Z",
            ), f"expected fail-closed for r.created_at={bad!r}")
        for bad in ("", "not-a-timestamp", "2026-12-25T01:00:00", "2026-12-25"):
            self.assertFalse(autopilot._is_progressed_sibling(
                _row("run-2", "running", "2026-12-25T02:00:00Z"),
                src_run_id="run-1", src_created=bad,
            ), f"expected fail-closed for src_created={bad!r}")

    def test_prep_suppression_corrupt_retry_count_and_ops_recovery_none_source(self) -> None:
        """WI-a61cc431: non-transient prep suppression preserves prep-attempts, corrupt retry count falls back to 0, None source normalizes in dedupe_key."""
        # 1. _open_or_suppress_escalation only pops prep-attempts.json on transient_internal:* suppression.
        attempts_path = autopilot._prep_attempts_path(self.sr)
        attempts_path.parent.mkdir(parents=True, exist_ok=True)
        attempts_path.write_text(json.dumps({"WI-prog": 2, "WI-trans": 2}), encoding="utf-8")

        self.store.create_run(
            "run-prog-active", kind="background", status="running", work_item_ref="WI-prog",
            start_args={"autopilot": {"item": {"id": "WI-prog"}}},
        )
        rec_prog = {
            "failure_key": "prep_failed:WI-prog:b1",
            "source": "prep_failed",
            "work_item": "WI-prog",
            "error_code": "prep_blocked",
            "created_at": "2020-01-01T00:00:00Z",
        }
        self.assertIsNone(autopilot._open_or_suppress_escalation(
            self.sr, rec_prog, reason="progressed", out={}, now=NOW, store=self.store,
        ))
        self.assertIn("WI-prog", json.loads(attempts_path.read_text(encoding="utf-8")))

        rec_trans = {
            "failure_key": "prep_failed:WI-trans:b1",
            "source": "prep_failed",
            "work_item": "WI-trans",
            "error_code": "missing_summary",
            "created_at": "2026-12-25T01:00:00Z",
        }
        self.assertIsNone(autopilot._open_or_suppress_escalation(
            self.sr, rec_trans, reason="transient", out={}, now=NOW, store=self.store,
        ))
        self.assertNotIn("WI-trans", json.loads(attempts_path.read_text(encoding="utf-8")))

        # 2. _record_prep_failure tolerates a corrupted non-integer entry in prep-transient-retries.json.
        rpath = autopilot._prep_transient_retries_path(self.sr)
        rpath.write_text(json.dumps({"WI-corrupt:b1": "not-an-int"}), encoding="utf-8")
        autopilot._record_prep_failure(
            self.sr,
            {"run_id": "run-prep-corrupt"},
            {"id": "WI-corrupt", "basis": "b1"},
            "missing_summary",
            "corrupted count test",
        )
        self.assertEqual(json.loads(rpath.read_text(encoding="utf-8"))["WI-corrupt:b1"], 1)

        # 3. record_ops_recovery normalizes source=None to "" in the default dedupe_key.
        rec = hitl.record_ops_recovery(
            self.sr, code="review_timeout", title="Timeout", source=None,  # type: ignore[arg-type]
            work_item_id="WI-none-src", run_id="run-none-src", now=NOW,
        )
        self.assertTrue(rec["dedupe_key"].startswith(":review_timeout:"))
        self.assertFalse(rec["dedupe_key"].startswith("None:"))


if __name__ == "__main__":
    unittest.main()
