"""Regression tests for autopilot anomalies fixed in WI-9a2e0099 (Slice B)."""

from __future__ import annotations

import datetime as dt
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO))

import autopilot  # noqa: E402
import quota_runs  # noqa: E402
import run_outcome  # noqa: E402
from core.handoff import hitl  # noqa: E402
from core.workflow import admission, failure_triage, starvation  # noqa: E402
from quota_runs import RunStore  # noqa: E402


NOW = dt.datetime(2026, 12, 26, 12, 0, tzinfo=dt.timezone.utc)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
        capture_output=True, text=True, check=True,
    )


def _init_repo(path: Path, branch: str = "main") -> str:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", branch)
    (path / "README.md").write_text("init\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "init")
    return _git(path, "rev-parse", "HEAD").stdout.strip()


class AutopilotAnomaliesTests(unittest.TestCase):
    """[WI-9a2e0099] Slice B regression tests (fake HOME and temp dirs only)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.sr = self.tmp / "state"
        self.sr.mkdir()
        self.codex_home = self.tmp / "codex_home"
        self.codex_home.mkdir()
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "LOOME_STATE_ROOT": str(self.sr),
                "CODEX_HOME": str(self.codex_home),
            },
            clear=False,
        )
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    # 1. Batched full-suite worker logging & LOOME_TEST_JOBS scaling
    def test_batched_test_jobs_scaling_and_overrides(self):
        with mock.patch.dict(os.environ, {"LOOME_TEST_JOBS": "4"}, clear=False):
            os.environ.pop("LOOME_BATCHED_TEST_JOBS", None)
            with mock.patch("os.cpu_count", return_value=18):
                self.assertEqual(autopilot._batched_test_jobs(), "8")
            with mock.patch("os.cpu_count", return_value=8):
                self.assertEqual(autopilot._batched_test_jobs(), "4")
            with mock.patch("os.cpu_count", return_value=2):
                self.assertEqual(autopilot._batched_test_jobs(), "2")
            self.assertEqual(autopilot._batched_test_jobs(6), "6")
        with mock.patch.dict(os.environ, {"LOOME_TEST_JOBS": "4", "LOOME_BATCHED_TEST_JOBS": "7"}, clear=False):
            self.assertEqual(autopilot._batched_test_jobs(), "7")
            self.assertEqual(autopilot._batched_test_jobs(5), "5")

    def test_run_batched_full_suite_cmd_streams_output_and_overrides_jobs(self):
        repo = self.tmp / "repo"
        sha = _init_repo(repo)
        buf = io.StringIO()
        cmd = f"{sys.executable} -c \"import os, sys; print('JOBS=' + os.environ.get('LOOME_TEST_JOBS', '')); print('ERR_LINE', file=sys.stderr)\""
        with mock.patch.dict(os.environ, {"LOOME_TEST_JOBS": "4"}, clear=False):
            os.environ.pop("LOOME_BATCHED_TEST_JOBS", None)
            with mock.patch("os.cpu_count", return_value=18):
                with redirect_stdout(buf):
                    outcome, _dur, tail = autopilot._run_batched_full_suite_cmd(
                        repo, sha, cmd, timeout_s=30,
                    )
        self.assertEqual(outcome, "passed")
        logged = buf.getvalue()
        self.assertIn("[batched-full-suite] start", logged)
        self.assertIn("[batched-full-suite] finish outcome=passed", logged)
        self.assertIn("JOBS=8", logged)
        self.assertIn("ERR_LINE", logged)
        self.assertIn("JOBS=8", tail)

    def test_run_batched_full_suite_cmd_timeout_logs_header(self):
        repo = self.tmp / "repo-to"
        sha = _init_repo(repo)
        buf = io.StringIO()
        cmd = f"{sys.executable} -c \"import time; print('BEFORE_SLEEP', flush=True); time.sleep(10)\""
        with redirect_stdout(buf):
            outcome, _dur, tail = autopilot._run_batched_full_suite_cmd(
                repo, sha, cmd, timeout_s=1,
            )
        self.assertEqual(outcome, "error")
        self.assertIn("timed out after 1s", tail)
        logged = buf.getvalue()
        self.assertIn("[batched-full-suite] start", logged)
        self.assertIn("[batched-full-suite] timeout after 1s", logged)

    # 2. branch_exists on auto_accept_continue timeout + silent empty no_commits retry
    def test_timeout_with_brought_back_shas_resumes_instead_of_wiping(self):
        repo = self.tmp / "repo-bb"
        _init_repo(repo, branch="main")
        clone = autopilot.ensure_worktrees_dir(self.sr) / "wt-bb"
        _git(self.tmp, "clone", str(repo), str(clone))
        _git(clone, "checkout", "-b", "feat/test")
        (clone / "a.txt").write_text("work\n", encoding="utf-8")
        _git(clone, "add", "a.txt")
        _git(clone, "commit", "-m", "attempt 1")
        sha = _git(clone, "rev-parse", "HEAD").stdout.strip()
        # Simulate Attempt 1 already brought back commit to repo.
        _git(repo, "fetch", str(clone), "feat/test:feat/test")

        prompt = self.tmp / "prompt.md"
        prompt.write_text("task\n", encoding="utf-8")
        store = RunStore(quota_runs.db_path(self.sr))
        sa = {
            "cwd": str(clone),
            "directory_id": autopilot._directory_id(clone),
            "prompt_file": str(prompt),
            "autopilot": {
                "item": {"id": "WI-1"},
                "repo": str(repo),
                "base": "main",
                "brought_back_shas": {str(repo): sha},
            },
        }
        store.create_run(
            "run-bb", kind="background", status="manual",
            work_item_ref="WI-1", worktree=str(clone), branch="feat/test",
            error_code="timeout", start_args=sa,
        )
        row = store.get_run("run-bb")
        ap = autopilot._ap(sa)
        out = {"cleaned": [], "requeued": [], "manual": []}
        with mock.patch.object(autopilot, "_effective_liveness", return_value="exited"):
            handled = autopilot._handle_manual_timeout_or_runner(
                self.sr, store, row, sa, ap, "timeout", out, NOW,
            )
        self.assertTrue(handled)
        self.assertEqual(out["cleaned"], [])
        self.assertEqual(out["requeued"][0]["reason"], "timeout_with_commits_resume")
        self.assertTrue(clone.exists())
        updated = store.get_run("run-bb")
        self.assertEqual(updated["status"], "queued")
        self.assertEqual(updated["worktree"], str(clone))

    def test_no_commits_silent_empty_retries_once_only(self):
        repo = self.tmp / "repo-nc"
        _init_repo(repo, branch="main")
        clone = autopilot.ensure_worktrees_dir(self.sr) / "wt-nc"
        _git(self.tmp, "clone", str(repo), str(clone))
        _git(clone, "checkout", "-b", "feat/nc")

        prompt = self.tmp / "prompt-nc.md"
        prompt.write_text("task\n", encoding="utf-8")
        store = RunStore(quota_runs.db_path(self.sr))
        sa = {
            "cwd": str(clone),
            "directory_id": autopilot._directory_id(clone),
            "prompt_file": str(prompt),
            "autopilot": {"item": {"id": "WI-2"}, "repo": str(repo), "base": "main"},
        }
        store.create_run(
            "run-nc", kind="background", status="manual",
            work_item_ref="WI-2", worktree=str(clone), branch="feat/nc",
            error_code="no_commits", start_args=sa,
        )
        row = store.get_run("run-nc")
        ap = autopilot._ap(sa)
        out = {"cleaned": [], "requeued": [], "manual": []}
        with mock.patch.object(autopilot, "_effective_liveness", return_value="exited"):
            handled_1 = autopilot._handle_manual_timeout_or_runner(
                self.sr, store, row, sa, ap, "no_commits", out, NOW,
            )
        self.assertTrue(handled_1)
        self.assertEqual(out["requeued"][0]["reason"], "empty_no_commits_retry")
        self.assertEqual(out["requeued"][0]["attempt"], 1)

        # Second silent empty no_commits must NOT retry again; escalates to manual.
        store.transition("run-nc", ["queued"], "manual", error_code="no_commits")
        row2 = store.get_run("run-nc")
        sa2 = autopilot._sa(row2)
        ap2 = autopilot._ap(sa2)
        with mock.patch.object(autopilot, "_effective_liveness", return_value="exited"):
            handled_2 = autopilot._handle_manual_timeout_or_runner(
                self.sr, store, row2, sa2, ap2, "no_commits", out, NOW,
            )
        self.assertFalse(handled_2)

    def test_no_commits_with_non_empty_outcome_does_not_retry(self):
        repo = self.tmp / "repo-nc2"
        _init_repo(repo, branch="main")
        clone = autopilot.ensure_worktrees_dir(self.sr) / "wt-nc2"
        _git(self.tmp, "clone", str(repo), str(clone))
        _git(clone, "checkout", "-b", "feat/nc2")
        prompt = self.tmp / "prompt-nc2.md"
        prompt.write_text("task\n", encoding="utf-8")
        store = RunStore(quota_runs.db_path(self.sr))
        sa = {
            "cwd": str(clone),
            "directory_id": autopilot._directory_id(clone),
            "prompt_file": str(prompt),
            "last_result": {"text": "I investigated and found nothing to change."},
            "autopilot": {"item": {"id": "WI-3"}, "repo": str(repo), "base": "main"},
        }
        store.create_run(
            "run-nc2", kind="background", status="manual",
            work_item_ref="WI-3", worktree=str(clone), branch="feat/nc2",
            error_code="no_commits", start_args=sa,
        )
        row = store.get_run("run-nc2")
        out = {"cleaned": [], "requeued": [], "manual": []}
        with mock.patch.object(autopilot, "_effective_liveness", return_value="exited"):
            handled = autopilot._handle_manual_timeout_or_runner(
                self.sr, store, row, sa, autopilot._ap(sa), "no_commits", out, NOW,
            )
        self.assertFalse(handled)

    # 3. diag-* runs pass _workspace_code
    def test_new_diagnose_sets_valid_workspace_metadata(self):
        store = RunStore(quota_runs.db_path(self.sr))
        repo_dir = self.tmp / "diag-repo"
        _init_repo(repo_dir, branch="main")
        plain_dir = self.tmp / "diag-plain"
        plain_dir.mkdir()
        detached_dir = self.tmp / "diag-detached"
        _init_repo(detached_dir, branch="main")
        _git(detached_dir, "checkout", "--detach")

        for label, target_dir, expect_branch in (
            ("git-branch", repo_dir, "main"),
            ("plain", plain_dir, None),
            ("detached", detached_dir, None),
        ):
            with self.subTest(label=label):
                created_rec = failure_triage.upsert_failure(
                    self.sr,
                    source="run_manual",
                    primary_id=f"src-{label}",
                    episode="ep1",
                    code="timeout",
                    work_item=f"WI-{label}",
                    run_id=f"src-{label}",
                    error_code="timeout",
                    error_detail="timeout",
                    meta={"worktree": str(target_dir)},
                )
                out = {"diagnose_started": [], "warnings": [], "skipped": [], "manual": []}
                ctx = autopilot._Ctx(
                    self.sr, store,
                    {"diagnose_max_concurrent": 5, "slots": {"background": 5}},
                    autopilot._Items(self.sr, {}, NOW),
                    {}, lambda *_a, **_kw: "started", None, None, None, {}, NOW, out,
                )
                with mock.patch.object(autopilot, "_launch_row", return_value="started"):
                    autopilot._new_diagnose(ctx)
                self.assertEqual(len(out["diagnose_started"]), 1)
                diag_id = out["diagnose_started"][0]["run_id"]
                diag_row = store.get_run(diag_id)
                self.assertIsNotNone(diag_row)
                self.assertIsNone(quota_runs._workspace_code(diag_row))
                self.assertEqual(diag_row["branch"], expect_branch)
                # Clean up pending failure record for next subtest
                failure_triage.update_failure(self.sr, created_rec["failure_key"], state="resolved", now=NOW)

    # 4. _git_branch direct HEAD read, _git timeout retry, and quota_runs error_code propagation
    def test_git_branch_reads_head_directly_and_refuses_symlinks(self):
        repo = self.tmp / "direct-repo"
        _init_repo(repo, branch="feat/direct")
        with mock.patch.object(autopilot, "_git", side_effect=AssertionError("should not spawn git")):
            self.assertEqual(autopilot._git_branch(str(repo)), "feat/direct")

        # Detached HEAD returns None without spawning git.
        _git(repo, "checkout", "--detach")
        with mock.patch.object(autopilot, "_git", side_effect=AssertionError("should not spawn git")):
            self.assertIsNone(autopilot._git_branch(str(repo)))

        # Worktree .git file (gitdir: ...)
        wt = self.tmp / "wt-linked"
        _git(repo, "worktree", "add", "-b", "feat/wt", str(wt))
        with mock.patch.object(autopilot, "_git", side_effect=AssertionError("should not spawn git")):
            self.assertEqual(autopilot._git_branch(str(wt)), "feat/wt")

        # Symlinked .git/HEAD must refuse direct read and fall back safely.
        sym_repo = self.tmp / "sym-repo"
        sym_repo.mkdir()
        (sym_repo / ".git").mkdir()
        (sym_repo / ".git" / "objects").mkdir()
        (sym_repo / ".git" / "HEAD").symlink_to(repo / ".git" / "HEAD")
        handled, _ = autopilot._read_git_head_branch(sym_repo)
        self.assertFalse(handled)

        # Intermediate symlink in relative gitdir: must refuse direct read.
        real_gitdir = self.tmp / "real-gitdir"
        real_gitdir.mkdir()
        (real_gitdir / "objects").mkdir()
        (real_gitdir / "HEAD").write_text("ref: refs/heads/feat/sym\n", encoding="utf-8")
        inter_wt = self.tmp / "inter-wt"
        inter_wt.mkdir()
        (inter_wt / "link_sub").symlink_to(real_gitdir)
        (inter_wt / ".git").write_text("gitdir: link_sub\n", encoding="utf-8")
        handled, _ = autopilot._read_git_head_branch(inter_wt)
        self.assertFalse(handled)

        # Multiline HEAD must fall back to git.
        multi_repo = self.tmp / "multi-repo"
        multi_repo.mkdir()
        (multi_repo / ".git" / "objects").mkdir(parents=True)
        (multi_repo / ".git" / "HEAD").write_text("ref: refs/heads/main\nextra\n", encoding="utf-8")
        handled, _ = autopilot._read_git_head_branch(multi_repo)
        self.assertFalse(handled)

        # Non-hex garbage HEAD must fall back to git.
        garbage_repo = self.tmp / "garbage-repo"
        garbage_repo.mkdir()
        (garbage_repo / ".git" / "objects").mkdir(parents=True)
        (garbage_repo / ".git" / "HEAD").write_text("not-a-valid-sha\n", encoding="utf-8")
        handled, _ = autopilot._read_git_head_branch(garbage_repo)
        self.assertFalse(handled)

        # Non-regular file (e.g., directory) must close its fd without leaking.
        non_reg_dir = self.tmp / "non-reg-dir"
        non_reg_dir.mkdir()
        opened_fds: list[int] = []
        closed_fds: list[int] = []
        real_open = os.open
        real_close = os.close

        def spy_open(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            opened_fds.append(fd)
            return fd

        def spy_close(fd):
            closed_fds.append(fd)
            return real_close(fd)

        with mock.patch("autopilot.os.open", side_effect=spy_open), \
             mock.patch("autopilot.os.close", side_effect=spy_close):
            ok, line = autopilot._read_regular_single_line(non_reg_dir)
        self.assertFalse(ok)
        self.assertEqual(line, "")
        self.assertEqual(len(opened_fds), 1)
        self.assertEqual(closed_fds, opened_fds)

    def test_git_retries_once_on_timeout_expired(self):
        ok_proc = subprocess.CompletedProcess(["git"], 0, stdout="ok\n", stderr="")
        with mock.patch("subprocess.run", side_effect=[
            subprocess.TimeoutExpired(["git"], 20),
            ok_proc,
        ]) as run_mock:
            res = autopilot._git(self.tmp, "status", timeout=20)
        self.assertIs(res, ok_proc)
        self.assertEqual(run_mock.call_count, 2)
        self.assertEqual(run_mock.call_args_list[1].kwargs["timeout"], 30)

    def test_quota_runs_propagates_head_unreadable_instead_of_start_usage(self):
        work = (self.tmp / "bg-work").resolve()
        work.mkdir()
        prompt = (self.tmp / "p.md").resolve()
        prompt.write_text("hi\n", encoding="utf-8")
        store = RunStore(quota_runs.db_path(self.sr))
        nonce = "nonce-1"
        store.create_run(
            "run-bg", kind="background", status="running",
            worktree=str(work), branch="main",
            start_args={"cwd": str(work), "autopilot": {"nonce": nonce}},
        )
        cfg = {
            "task_types": {"research": {"pools": ["p1"]}},
            "pools": {"p1": {"host": "codex", "models": ["m1"]}},
        }
        with mock.patch.object(quota_runs.scheduling, "model_for_pool", return_value="m1"), \
             mock.patch.object(quota_runs, "_workspace_code", return_value="head_unreadable"):
            with self.assertRaises(quota_runs.QuotaRunsError) as ctx:
                quota_runs.start_run(
                    self.sr, cfg, task_type="research", cwd=str(work),
                    prompt_file=str(prompt), run_id="run-bg", nonce=nonce,
                    pool="p1", write_access=False, now=NOW,
                )
        self.assertEqual(ctx.exception.extra.get("error_code"), "head_unreadable")
        row = store.get_run("run-bg")
        self.assertEqual(row["status"], "manual")
        self.assertEqual(row["error_code"], "head_unreadable")

    # 5. prep malformed_json / empty_response / research read_only_dirs / PREP_PROMPT
    def test_prep_research_read_only_dir_and_empty_response_classification(self):
        self.assertIn("[PREP-SINGLE-SHOT]", autopilot.PREP_PROMPT)
        self.assertIn("invoke_subagent", autopilot.PREP_PROMPT)

        research_dir = self.sr / "research"
        research_dir.mkdir()
        store = RunStore(quota_runs.db_path(self.sr))
        plain_ws = self.tmp / "prep-ws"
        plain_ws.mkdir()
        sa = {"autopilot": {"prep": {"id": "WI-P1", "alias": "WI-P1", "title": "Test", "repos": []}}}
        store.create_run("run-prep", kind="background", status="queued", work_item_ref="WI-P1", start_args=sa)
        row = store.get_run("run-prep")
        ctx = autopilot._Ctx(
            self.sr, store, {"slots": {"background": 1}},
            autopilot._Items(self.sr, {}, NOW),
            {}, lambda *_a, **_kw: "started", None, None, None, {}, NOW,
            {"warnings": [], "skipped": []},
        )
        with mock.patch.object(autopilot, "_prepare_workspace", return_value={"cwd": plain_ws, "branch": None, "entries": []}):
            autopilot._prepare_prep_row(ctx, row, sa)
        self.assertIn(str(research_dir.resolve()), sa.get("read_only_dirs") or [])

        # Empty last_result.text -> empty_response (not malformed_json)
        out = {"warnings": [], "prepped": []}
        row_empty = {
            "run_id": "run-prep",
            "start_args": {"last_result": {"text": "   \n"}, "autopilot": {"prep": {"id": "WI-P1", "alias": "WI-P1", "basis": "b1"}}},
        }
        with mock.patch.object(autopilot, "_record_prep_failure") as rec_mock:
            ok = autopilot._prep_finished(self.sr, row_empty, "ready", lambda *_a: None, out)
        self.assertFalse(ok)
        self.assertEqual(rec_mock.call_args[0][3], "empty_response")

    # 6. _check_starvation dedupe & auto-close
    def test_check_starvation_dedupes_and_auto_closes(self):
        store = RunStore(quota_runs.db_path(self.sr))
        items = autopilot._Items(self.sr, {}, NOW)
        cfg = {"admission": {"starvation_threshold_min": 10, "starvation_cooldown_min": 0}}
        dec = admission.Decision(admit=True, reasons=[], readings={})
        ready = [{"id": "WI-S1", "auto_start": True}]

        # Pre-seed an older open starvation notice.
        old_notice = hitl.open_item(
            self.sr, now=NOW - dt.timedelta(minutes=20),
            hitl_type="triage_decision", title="Old starvation", body="old",
            origin={"kind": "notice", "source": "autopilot:queue_starvation"},
        )

        # First tick starts starvation timer; second tick 15m later emits event and supersedes old notice.
        out1 = {"skipped": [], "closed_questions": []}
        autopilot._check_starvation(self.sr, store, items, cfg, dec, None, None, None, NOW - dt.timedelta(minutes=15), out1, cached_ready=ready)
        out2 = {"skipped": [], "closed_questions": []}
        autopilot._check_starvation(self.sr, store, items, cfg, dec, None, None, None, NOW, out2, cached_ready=ready)

        open_notices = [
            i for i in hitl.list_items(self.sr, status="open", include_notices=True)
            if (i.get("origin") or {}).get("source") == "autopilot:queue_starvation"
        ]
        self.assertEqual(len(open_notices), 1)
        self.assertNotEqual(open_notices[0]["id"], old_notice["id"])

        # repo_not_resolvable has no HITL card and MUST still count as starvation (WI-55bbcdff).
        out3 = {"skipped": [{"item": "WI-S1", "reason": "repo_not_resolvable"}], "closed_questions": []}
        autopilot._check_starvation(self.sr, store, items, cfg, dec, None, None, None, NOW + dt.timedelta(minutes=1), out3, cached_ready=ready)
        open_still = [
            i for i in hitl.list_items(self.sr, status="open", include_notices=True)
            if (i.get("origin") or {}).get("source") == "autopilot:queue_starvation"
        ]
        self.assertEqual(len(open_still), 1)
        self.assertFalse(any(c["reason"] == "no_startable_items" for c in out3["closed_questions"]))

        # When all ready items are blocked_by_manual_run, starvation clears and auto-closes open notice.
        out4 = {"skipped": [{"item": "WI-S1", "reason": "blocked_by_manual_run"}], "closed_questions": []}
        autopilot._check_starvation(self.sr, store, items, cfg, dec, None, None, None, NOW + dt.timedelta(minutes=2), out4, cached_ready=ready)
        open_after = [
            i for i in hitl.list_items(self.sr, status="open", include_notices=True)
            if (i.get("origin") or {}).get("source") == "autopilot:queue_starvation"
        ]
        self.assertEqual(open_after, [])
        self.assertTrue(any(c["reason"] == "no_startable_items" for c in out4["closed_questions"]))

    def test_check_starvation_preserves_cooldown_and_notice_when_admission_closed(self):
        store = RunStore(quota_runs.db_path(self.sr))
        items = autopilot._Items(self.sr, {}, NOW)
        cfg = {"admission": {"starvation_threshold_min": 10, "starvation_cooldown_min": 60}}
        dec_open = admission.Decision(admit=True, reasons=[], readings={})
        dec_closed = admission.Decision(admit=False, reasons=["cpu_high"], readings={})
        ready = [{"id": "WI-S2", "auto_start": True}]

        # Trigger initial starvation notice at T=0 -> T+15m.
        autopilot._check_starvation(
            self.sr, store, items, cfg, dec_open, None, None, None,
            NOW - dt.timedelta(minutes=15), {"skipped": [], "closed_questions": []}, cached_ready=ready,
        )
        autopilot._check_starvation(
            self.sr, store, items, cfg, dec_open, None, None, None,
            NOW, {"skipped": [], "closed_questions": []}, cached_ready=ready,
        )

        # Admission closes and cached_ready is None (even with a blocked_by_manual_run skip):
        # cooldown and open notice must both be preserved.
        out_closed = {"skipped": [{"item": "WI-OTHER", "reason": "blocked_by_manual_run"}], "closed_questions": []}
        autopilot._check_starvation(
            self.sr, store, items, cfg, dec_closed, None, None, None,
            NOW + dt.timedelta(minutes=5), out_closed, cached_ready=None,
        )
        open_notices = [
            i for i in hitl.list_items(self.sr, status="open", include_notices=True)
            if (i.get("origin") or {}).get("source") == "autopilot:queue_starvation"
        ]
        self.assertEqual(len(open_notices), 1)
        self.assertEqual(out_closed["closed_questions"], [])
        st = json.loads(starvation.state_path(self.sr).read_text(encoding="utf-8"))
        self.assertIsNotNone(st["last_emitted_t"])

    def test_finished_silent_empty_no_commits_retries_once_then_escalates(self):
        repo = self.tmp / "repo-fin-nc"
        _init_repo(repo, branch="main")
        clone = autopilot.ensure_worktrees_dir(self.sr) / "wt-fin-nc"
        _git(self.tmp, "clone", str(repo), str(clone))
        _git(clone, "checkout", "-b", "feat/fin-nc")
        prompt = self.tmp / "prompt-fin-nc.md"
        prompt.write_text("task\n", encoding="utf-8")

        store = RunStore(quota_runs.db_path(self.sr))
        sa = {
            "cwd": str(clone),
            "directory_id": autopilot._directory_id(clone),
            "prompt_file": str(prompt),
            "autopilot": {"item": {"id": "WI-FIN-NC"}, "repo": str(repo), "base": "main"},
        }
        store.create_run(
            "run-fin-nc", kind="background", status="ready",
            work_item_ref="WI-FIN-NC", worktree=str(clone), branch="feat/fin-nc",
            start_args=sa,
        )
        items = autopilot._Items(self.sr, {}, NOW)
        out1 = {
            "cleaned": [], "requeued": [], "manual": [], "warnings": [], "denials": [],
            "auto_continued": [], "closed_questions": [],
            "items_opened": [], "t2_exceptions": [], "active_self_applies": [],
        }
        with mock.patch.object(autopilot, "_effective_liveness", return_value="exited"):
            autopilot._finished(self.sr, store, items, out1, now=NOW)
        self.assertEqual(out1["manual"], [])
        self.assertEqual(len(out1["requeued"]), 1)
        self.assertEqual(out1["requeued"][0]["reason"], "empty_no_commits_retry")
        self.assertEqual(hitl.list_items(self.sr, status="open"), [])
        self.assertEqual(store.get_run("run-fin-nc")["status"], "queued")

        # 2nd consecutive silent-empty ready run must escalate to manual/H6.
        clone2 = autopilot.ensure_worktrees_dir(self.sr) / "wt-fin-nc-2"
        _git(self.tmp, "clone", str(repo), str(clone2))
        _git(clone2, "checkout", "-b", "feat/fin-nc")
        store.transition("run-fin-nc", ["queued"], "ready", worktree=str(clone2))
        out2 = {
            "cleaned": [], "requeued": [], "manual": [], "warnings": [], "denials": [],
            "auto_continued": [], "closed_questions": [],
            "items_opened": [], "t2_exceptions": [], "active_self_applies": [],
        }
        with mock.patch.object(autopilot, "_effective_liveness", return_value="exited"):
            autopilot._finished(self.sr, store, items, out2, now=NOW + dt.timedelta(minutes=5))
        self.assertEqual(len(out2["manual"]), 1)
        self.assertEqual(out2["manual"][0]["code"], "no_commits")
        self.assertEqual(store.get_run("run-fin-nc")["status"], "manual")
        self.assertTrue(len(hitl.list_items(self.sr, status="open")) >= 1)

    def test_pre_hitl_guard_and_close_obsolete_preserve_brought_back_shas_when_unsaved_zero(self):
        repo = self.tmp / "repo-bb-guard"
        _init_repo(repo, branch="main")
        clone = autopilot.ensure_worktrees_dir(self.sr) / "wt-bb-guard"
        _git(self.tmp, "clone", str(repo), str(clone))
        _git(clone, "checkout", "-b", "feat/bb-guard")
        (clone / "a.txt").write_text("work\n", encoding="utf-8")
        _git(clone, "add", "a.txt")
        _git(clone, "commit", "-m", "attempt 1")
        sha = _git(clone, "rev-parse", "HEAD").stdout.strip()
        _git(repo, "fetch", str(clone), "feat/bb-guard:feat/bb-guard")

        store = RunStore(quota_runs.db_path(self.sr))
        sa = {
            "cwd": str(clone),
            "autopilot": {
                "item": {"id": "WI-BBG"},
                "repo": str(repo),
                "base": "main",
                "brought_back_shas": {str(repo): sha},
            },
        }
        store.create_run(
            "run-bbg", kind="background", status="manual",
            work_item_ref="WI-BBG", worktree=str(clone), branch="feat/bb-guard",
            error_code="timeout", start_args=sa,
        )
        h6 = hitl.open_item(
            self.sr, now=NOW, hitl_type="triage_decision", title="Timeout", body="timeout",
            origin={"kind": "notice", "purpose": autopilot.NOTICE, "run_id": "run-bbg"},
        )
        row = store.get_run("run-bbg")
        zero_report = {"commits": 0, "files": 0}
        with mock.patch.object(autopilot, "_work_report", return_value=zero_report), \
             mock.patch.object(autopilot, "_ahead_count", return_value=0), \
             mock.patch.object(autopilot, "_effective_liveness", return_value="exited"):
            allow, reason = autopilot.pre_hitl_guard(
                self.sr, store, row=row, work_item_id="WI-BBG", code="timeout",
            )
            self.assertTrue(allow)
            self.assertIsNone(reason)

            out = {"cleaned": [], "closed_questions": []}
            autopilot._close_obsolete(self.sr, store, out)
            self.assertEqual(out["cleaned"], [])
            self.assertEqual(out["closed_questions"], [])
            self.assertEqual(hitl.get(self.sr, h6["id"])["status"], "open")
            self.assertTrue(clone.exists())


if __name__ == "__main__":
    unittest.main()
