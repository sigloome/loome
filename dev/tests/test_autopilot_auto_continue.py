"""Tests for WI-da774937: auto-continue unfinished autopilot runs instead of opening H4 early."""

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
for _p in (str(LOOME_ROOT / "core" / "delivery-workflow"), str(LOOME_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import autopilot  # noqa: E402
import run_outcome  # noqa: E402
from core.handoff import hitl  # noqa: E402
from core.workflow import autopilot_config, wake  # noqa: E402
from core.workflow.run_store import RunStore, default_db_path  # noqa: E402

GIB = 1024 ** 3
NOW = dt.datetime(2026, 12, 23, 12, 0, 0, tzinfo=dt.timezone.utc)
SCHED = {"auto_continue": {"enabled": True, "max_attempts": 3}, "kind_task_type": {"feature": "implement"}}



from _legacy_hitl_helper import open_legacy_hitl as _open_legacy_hitl

class _Reader:
    def read(self) -> dict:
        return {
            "disk_free": 500 * GIB, "disk_total": 1000 * GIB, "compressed": 0,
            "ram": 32 * GIB, "swap_used": 0, "pressure": "normal",
        }

    def boot_time(self) -> str:
        return "boot-1"


def git(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    return subprocess.run(
        ["git", *args], cwd=str(cwd) if cwd else None, capture_output=True, text=True, check=True, env=env,
    )


class AutopilotAutoContinueTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.sr = self.root / "state"
        self.sr.mkdir(parents=True)
        self.store = RunStore(default_db_path(self.sr))
        self.reader = _Reader()
        self.write_cfg({"enabled": True, "auto_continue": {"enabled": True, "max_attempts": 2}})
        self._env_patch = mock.patch.dict(os.environ, {"HOME": str(self.home), "LOOME_STATE_ROOT": str(self.sr)})
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def write_cfg(self, data: dict) -> None:
        cfg_dir = self.sr / "config"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "autopilot.json").write_text(json.dumps(data), encoding="utf-8")

    def make_repo(self, name: str = "loome") -> Path:
        repo = self.root / "repos" / name
        repo.mkdir(parents=True)
        git("init", "-q", "-b", "main", cwd=repo)
        (repo / "a.txt").write_text("base\n", encoding="utf-8")
        git("add", ".", cwd=repo)
        git("commit", "-q", "-m", "init", cwd=repo)
        return repo

    def make_item_run(
        self,
        run_id: str = "r1",
        *,
        branch: str = "autopilot/WI-da774937",
        session_id: str | None = "sess-1",
        outcome: dict | None = None,
        extra_ap: dict | None = None,
        denials: list[dict] | None = None,
        status: str = "ready",
    ) -> tuple[Path, Path, str]:
        repo = self.make_repo(name=f"repo-{run_id}")
        clone = self.sr / "autopilot" / "worktrees" / f"clone-{run_id}"
        clone.parent.mkdir(parents=True, exist_ok=True)
        git("clone", "-q", "--local", "--no-hardlinks", str(repo), str(clone))
        git("checkout", "-q", "-b", branch, cwd=clone)
        base = git("rev-parse", "HEAD", cwd=clone).stdout.strip()
        git("remote", "remove", "origin", cwd=clone)
        (clone / "f1.txt").write_text("change 1\n", encoding="utf-8")
        git("add", ".", cwd=clone)
        git("commit", "-q", "-m", "c1", cwd=clone)
        if outcome is not None:
            (clone / run_outcome.RESULT_FILE).write_text(json.dumps(outcome), encoding="utf-8")
        ap = {"item": {"id": "wi-1", "alias": "WI-1"}, "base": base, "repo": str(repo), **(extra_ap or {})}
        sa: dict = {"autopilot": ap}
        if denials is not None:
            sa["denials"] = denials
        self.store.create_run(
            run_id,
            kind="background",
            status=status,
            work_item_ref="wi-1",
            worktree=str(clone),
            branch=branch,
            session_id=session_id,
            start_args=sa,
        )
        return repo, clone, base

    def tick(self, *, self_apply=None, accept=None) -> dict:
        return autopilot.tick(
            self.sr,
            now=NOW,
            reader=self.reader,
            sched_cfg=SCHED,
            hitl_ctx={"outlets": []},
            launcher=lambda _argv, _rid: 0,
            self_apply=self_apply,
            accept=accept,
        )

    def open_items(self, gate: str | None = None) -> list[dict]:
        return [
            i for i in hitl.list_items(self.sr, status="open")
            if gate is None or i.get("gate") == gate
        ]

    def row(self, run_id: str = "r1") -> dict:
        got = self.store.get_run(run_id)
        assert got is not None
        return got

    def test_left_non_empty_auto_continues_without_h4_or_self_apply(self) -> None:
        _, clone, _ = self.make_item_run(
            outcome={
                "outcome": "done",
                "summary": "Core edit done, tests still missing.",
                "done": ["edited handler"],
                "left": ["add unit test for retry path"],
                "needs": [],
            }
        )
        called = []
        out = self.tick(self_apply=lambda r, b: called.append((r, b)) or {"ok": True, "sha": "abc"})
        self.assertEqual(called, [])
        self.assertEqual(self.open_items("H4"), [])
        self.assertTrue(clone.exists())
        self.assertEqual(len(out["auto_continued"]), 1)
        self.assertEqual(out["auto_continued"][0]["reason"], "left")
        r = self.row()
        self.assertEqual(r["status"], "queued")
        ap = r["start_args"]["autopilot"]
        self.assertEqual(ap["auto_continue_attempts"], 1)
        self.assertEqual(ap["resume"]["reason"], "auto_continue")
        prompt = Path(ap["resume"]["prompt_file"]).read_text(encoding="utf-8")
        self.assertIn("add unit test for retry path", prompt)
        self.assertIn("left: []", prompt)
        self.assertIn("auto-continue-r1", wake.pending_wake_names(self.sr))

    def test_check_failed_auto_continues_and_records_brought_back_sha(self) -> None:
        repo, clone, _ = self.make_item_run(
            outcome={"outcome": "done", "summary": "implemented", "done": ["code"], "left": [], "needs": []}
        )
        head1 = git("rev-parse", "HEAD", cwd=clone).stdout.strip()
        out = self.tick(
            self_apply=lambda _r, _b: {"ok": False, "code": "check_failed", "detail": "FAILED test_foo.py::test_bar"}
        )
        self.assertEqual(self.open_items("H4"), [])
        self.assertTrue(clone.exists())
        self.assertEqual(out["auto_continued"][0]["reason"], "check_failed")
        r = self.row()
        self.assertEqual(r["status"], "queued")
        ap = r["start_args"]["autopilot"]
        self.assertEqual(ap["brought_back_shas"][str(repo)], head1)
        prompt = Path(ap["resume"]["prompt_file"]).read_text(encoding="utf-8")
        self.assertIn("FAILED test_foo.py::test_bar", prompt)
        self.assertIn("check_failed", prompt)

    def test_review_must_fix_injects_full_kept_review_findings(self) -> None:
        self.make_item_run(
            outcome={"outcome": "done", "summary": "implemented", "done": ["code"], "left": [], "needs": []}
        )
        rel = "autopilot/reviews/r1.json"
        review_path = self.sr / rel
        review_path.parent.mkdir(parents=True, exist_ok=True)
        review_path.write_text(
            json.dumps({
                "verdict": {
                    "must_fix": [
                        {"location": "core/foo.py:42", "issue": "handle empty list before indexing"},
                        {"location": "dev/tests/test_foo.py:10", "issue": "add regression test"},
                    ]
                }
            }),
            encoding="utf-8",
        )
        out = self.tick(
            self_apply=lambda _r, _b: {
                "ok": False, "code": "review_must_fix", "detail": "summary only", "review": rel,
            }
        )
        self.assertEqual(self.open_items("H4"), [])
        self.assertEqual(out["auto_continued"][0]["reason"], "review_must_fix")
        prompt = Path(self.row()["start_args"]["autopilot"]["resume"]["prompt_file"]).read_text(encoding="utf-8")
        self.assertIn("core/foo.py:42: handle empty list before indexing", prompt)
        self.assertIn("dev/tests/test_foo.py:10: add regression test", prompt)

    def test_accept_review_must_fix_auto_continues(self) -> None:
        _, clone, _ = self.make_item_run()
        out = self.tick(
            self_apply=lambda _r, _b: None,
            accept=lambda _i, _r, _b, _base: {
                "ok": False, "code": "review_must_fix", "detail": "1 must-fix: missing AC-2",
            },
        )
        self.assertEqual(self.open_items("H4"), [])
        self.assertTrue(clone.exists())
        self.assertEqual(out["auto_continued"][0]["reason"], "accept_review_must_fix")
        prompt = Path(self.row()["start_args"]["autopilot"]["resume"]["prompt_file"]).read_text(encoding="utf-8")
        self.assertIn("missing AC-2", prompt)

    def test_second_round_fast_forwards_brought_back_branch_and_applies(self) -> None:
        repo, clone, _ = self.make_item_run()
        # Round 1: check_failed triggers auto-continue.
        self.tick(self_apply=lambda _r, _b: {"ok": False, "code": "check_failed", "detail": "boom"})
        self.assertEqual(self.row()["status"], "queued")
        # Simulate resumed agent fixing the bug and committing on top.
        (clone / "f2.txt").write_text("fix\n", encoding="utf-8")
        git("add", ".", cwd=clone)
        git("commit", "-q", "-m", "fix", cwd=clone)
        head2 = git("rev-parse", "HEAD", cwd=clone).stdout.strip()
        self.store.transition("r1", ["queued"], "ready")
        # Round 2: self_apply succeeds after fast-forwarding the brought-back ref.
        out = self.tick(self_apply=lambda _r, _b: {"ok": True, "sha": head2})
        self.assertEqual(out["applied"], [{"run_id": "r1", "sha": head2}])
        self.assertEqual(self.open_items("H4"), [])
        self.assertEqual(self.open_items("H6"), [])
        self.assertFalse(clone.exists())
        got = git("rev-parse", "refs/heads/autopilot/WI-da774937", cwd=repo).stdout.strip()
        self.assertEqual(got, head2)

    def test_unrelated_repo_branch_move_still_fails_with_branch_exists(self) -> None:
        repo, clone, _ = self.make_item_run()
        self.tick(self_apply=lambda _r, _b: {"ok": False, "code": "check_failed", "detail": "boom"})
        # Move the branch ref in the real repo to an unrelated commit.
        git("checkout", "-q", "-b", "other-tmp", cwd=repo)
        (repo / "other.txt").write_text("unrelated\n", encoding="utf-8")
        git("add", ".", cwd=repo)
        git("commit", "-q", "-m", "unrelated", cwd=repo)
        other_sha = git("rev-parse", "HEAD", cwd=repo).stdout.strip()
        git("checkout", "-q", "main", cwd=repo)
        git("update-ref", "refs/heads/autopilot/WI-da774937", other_sha, cwd=repo)
        # Clone adds a new commit and becomes ready again.
        (clone / "f2.txt").write_text("fix\n", encoding="utf-8")
        git("add", ".", cwd=clone)
        git("commit", "-q", "-m", "fix", cwd=clone)
        self.store.transition("r1", ["queued"], "ready")
        self.tick(self_apply=lambda _r, _b: {"ok": True, "sha": "unused"})
        self.assertEqual((self.row()["status"], self.row()["error_code"]), ("manual", "branch_exists"))

    def test_max_attempts_escalates_to_h4(self) -> None:
        self.write_cfg({"enabled": True, "auto_continue": {"enabled": True, "max_attempts": 1}})
        _, clone, _ = self.make_item_run()
        # First failure: auto-continues (attempt 1/1).
        self.tick(self_apply=lambda _r, _b: {"ok": False, "code": "check_failed", "detail": "fail 1"})
        self.assertEqual(self.row()["status"], "queued")
        self.assertEqual(self.open_items("H4"), [])
        # Second failure after a new commit: exhausted -> H4.
        (clone / "f2.txt").write_text("attempt 2\n", encoding="utf-8")
        git("add", ".", cwd=clone)
        git("commit", "-q", "-m", "c2", cwd=clone)
        self.store.transition("r1", ["queued"], "ready")
        self.tick(self_apply=lambda _r, _b: {"ok": False, "code": "check_failed", "detail": "fail 2"})
        h4 = self.open_items("H4")
        self.assertEqual(len(h4), 1)
        self.assertIn("Auto-continue stopped after 1 attempt(s).", h4[0]["body"])
        self.assertIn("check_failed (fail 2)", h4[0]["body"])

    def test_loop_detection_stops_immediately_without_progress(self) -> None:
        self.make_item_run(
            outcome={"outcome": "done", "summary": "done", "done": [], "left": ["fix X"], "needs": []}
        )
        # Round 1: auto-continues.
        self.tick()
        self.assertEqual(self.row()["status"], "queued")
        # Round 2: identical HEAD and identical left -> loop_detected -> H4.
        self.store.transition("r1", ["queued"], "ready")
        self.tick(self_apply=lambda _r, _b: {"ok": False, "code": "check_failed", "detail": "x"})
        h4 = self.open_items("H4")
        self.assertEqual(len(h4), 1)
        self.assertIn("same state repeated with no new progress", h4[0]["body"])

    def test_hard_gates_and_non_retryable_failures_do_not_auto_continue(self) -> None:
        cases = [
            ("r_need", {"outcome": "needs_decision", "summary": "need input", "done": [], "left": ["x"], "needs": [{"kind": "decision", "question": "A or B?"}]}, None, None, "H6"),
            ("r_gate", {"outcome": "done", "summary": "done", "done": [], "left": ["x"], "needs": []}, None, [{"tool": "Bash", "kind": "push", "source": "hook"}], "H4"),
            ("r_merged", {"outcome": "done", "summary": "done", "done": [], "left": [], "needs": []}, {"ok": False, "code": "sync_failed", "detail": "NEEDS YOU", "sha": "deadbeef"}, None, "H4"),
        ]
        for rid, outcome, sa_res, denials, expected_gate in cases:
            with self.subTest(rid=rid):
                self.make_item_run(run_id=rid, outcome=outcome, denials=denials)
                self.tick(self_apply=(lambda _r, _b, res=sa_res: res) if sa_res is not None else None)
                self.assertNotEqual(self.row(rid)["status"], "queued")
                self.assertTrue(
                    any(i.get("gate") == expected_gate and (i.get("origin") or {}).get("run_id") == rid
                        for i in self.open_items()),
                    f"expected {expected_gate} for {rid}",
                )
        # WI-a61cc431: review_quota and main_moved retry/rebase automatically instead of opening H4.
        for rid, sa_res, expected_action in (
            ("r_quota", {"ok": False, "code": "review_quota", "detail": "no quota"}, "retry_backoff"),
            ("r_main_moved", {"ok": False, "code": "main_moved", "detail": "moved"}, "retry_rebase"),
        ):
            with self.subTest(rid=rid):
                self.make_item_run(run_id=rid, outcome={"outcome": "done", "summary": "done", "done": [], "left": [], "needs": []})
                out = self.tick(self_apply=lambda _r, _b, res=sa_res: res)
                self.assertFalse(any((i.get("origin") or {}).get("run_id") == rid for i in self.open_items("H4")))
                self.assertTrue(
                    any(r.get("run_id") == rid and r.get("action") == expected_action
                        for r in (out.get("auto_accept_retries") or [])),
                    f"expected {expected_action} for {rid}, got {out.get('auto_accept_retries')}",
                )

    def test_config_validation_and_disabled_auto_continue(self) -> None:
        self.write_cfg({"enabled": True, "auto_continue": {"enabled": False, "max_attempts": 2}})
        cfg = autopilot_config.load(self.sr)
        self.assertFalse(cfg["auto_continue"]["enabled"])
        self.make_item_run(
            outcome={"outcome": "done", "summary": "done", "done": [], "left": ["leftover"], "needs": []}
        )
        self.tick(self_apply=lambda _r, _b: {"ok": False, "code": "check_failed", "detail": "fail"})
        self.assertEqual(len(self.open_items("H4")), 1)
        self.write_cfg({"auto_continue": {"max_attempts": -1}})
        with self.assertRaises(autopilot_config.AutopilotConfigError):
            autopilot_config.load(self.sr)
        self.write_cfg({"auto_continue": {"enabled": "yes"}})
        with self.assertRaises(autopilot_config.AutopilotConfigError):
            autopilot_config.load(self.sr)

    def test_run_outcome_rules_clarify_left_scope(self) -> None:
        self.assertIn("`left` is only for unfinished local work", run_outcome.RULES)
        self.assertIn("set `left: []`", run_outcome.RULES)

    def test_left_stop_skips_self_apply_and_accept_and_opens_h4(self) -> None:
        self.write_cfg({"enabled": True, "auto_continue": {"enabled": True, "max_attempts": 1}})
        _, clone, _ = self.make_item_run(
            outcome={"outcome": "done", "summary": "partial", "done": ["a"], "left": ["finish b"], "needs": []}
        )
        # Round 1: auto-continues (attempt 1/1).
        self.tick()
        self.assertEqual(self.row()["status"], "queued")
        # Round 2: new commit still has non-empty `left`; max_attempts reached -> must NOT call self_apply/accept.
        (clone / "f2.txt").write_text("more\n", encoding="utf-8")
        git("add", ".", cwd=clone)
        git("commit", "-q", "-m", "c2", cwd=clone)
        self.store.transition("r1", ["queued"], "ready")
        sa_called = []
        acc_called = []
        out = self.tick(
            self_apply=lambda r, b: sa_called.append((r, b)) or {"ok": True, "sha": "deadbeef"},
            accept=lambda i, r, b, base: acc_called.append((i, r, b, base)) or {"ok": True},
        )
        self.assertEqual(sa_called, [])
        self.assertEqual(acc_called, [])
        self.assertEqual(out["applied"], [])
        self.assertEqual(out["accepted"], [])
        h4 = self.open_items("H4")
        self.assertEqual(len(h4), 1)
        self.assertIn("Auto-continue stopped after 1 attempt(s).", h4[0]["body"])

    def test_custody_releasing_race_during_auto_continue_skips_cleanup_and_h4(self) -> None:
        _, clone, _ = self.make_item_run(
            outcome={"outcome": "done", "summary": "partial", "done": ["a"], "left": ["finish b"], "needs": []}
        )
        orig_transition = RunStore.transition

        def racing_transition(store_self, run_id, expected_from, to_status, **kwargs):
            if run_id == "r1" and expected_from == ["ready"] and to_status == "queued":
                # Simulate concurrent `delivery.py run release` claiming custody='releasing'.
                row = store_self.get_run(run_id)
                sa = dict(row["start_args"])
                sa["autopilot"] = {**sa["autopilot"], "custody": "releasing"}
                store_self.set_fields(run_id, start_args=sa)
                return orig_transition(store_self, run_id, expected_from, to_status, **kwargs)
            return orig_transition(store_self, run_id, expected_from, to_status, **kwargs)

        with mock.patch.object(RunStore, "transition", racing_transition):
            out = self.tick(self_apply=lambda _r, _b: {"ok": False, "code": "check_failed", "detail": "boom"})

        self.assertEqual(out.get("auto_continued", []), [])
        self.assertEqual(self.open_items("H4"), [])
        self.assertTrue(clone.exists())
        r = self.row()
        self.assertEqual(r["status"], "ready")
        ap = r["start_args"]["autopilot"]
        self.assertEqual(ap["custody"], "releasing")
        self.assertNotIn("resume", ap)
        self.assertNotIn("auto_continue_attempts", ap)
        self.assertNotIn("auto_continue_history", ap)

    def test_clean_completion_after_prior_auto_continue_stop_clears_stale_message(self) -> None:
        self.make_item_run(
            outcome={"outcome": "done", "summary": "all done", "done": ["everything"], "left": [], "needs": []},
            extra_ap={"auto_continue_stopped": "max_attempts", "auto_continue_attempts": 2},
        )
        out = self.tick(self_apply=lambda _r, _b: None, accept=lambda _i, _r, _b, _base: None)
        self.assertEqual(out.get("auto_continued", []), [])
        h4 = self.open_items("H4")
        self.assertEqual(len(h4), 1)
        self.assertNotIn("Auto-continue stopped", h4[0]["body"])
        self.assertIsNone(self.row()["start_args"]["autopilot"].get("auto_continue_stopped"))

    def test_read_review_must_fix_rejects_absolute_and_symlinked_paths(self) -> None:
        real_file = self.root / "secret.json"
        real_file.write_text(json.dumps({"verdict": {"must_fix": [{"issue": "leak"}]}}), encoding="utf-8")
        self.assertEqual(autopilot._read_review_must_fix(self.sr, str(real_file)), "")
        reviews_dir = self.sr / "autopilot" / "reviews"
        reviews_dir.mkdir(parents=True, exist_ok=True)
        link = reviews_dir / "sym.json"
        link.symlink_to(real_file)
        self.assertEqual(autopilot._read_review_must_fix(self.sr, "autopilot/reviews/sym.json"), "")

    def test_auto_continue_prompt_forbids_amend_and_rebase(self) -> None:
        prompt = autopilot._auto_continue_prompt(
            "check_failed", 1, 3, {"outcome": "done"}, detail="fail"
        )
        self.assertIn("do NOT amend or rebase earlier commits", prompt)

    def _add_clone_commit(self, clone: Path, filename: str, content: str, msg: str) -> str:
        (clone / filename).write_text(content, encoding="utf-8")
        git("add", ".", cwd=clone)
        git("commit", "-q", "-m", msg, cwd=clone)
        return git("rev-parse", "HEAD", cwd=clone).stdout.strip()

    def _bring_back_once_no_autocont(self, run_id: str = "r1", branch: str = "autopilot/WI-9a1627ab"):
        repo, clone, base = self.make_item_run(run_id=run_id, branch=branch)
        head1 = git("rev-parse", "HEAD", cwd=clone).stdout.strip()
        row = self.row(run_id)
        sa = row["start_args"]
        ap = sa["autopilot"]
        self.assertIsNone(autopilot._branch_ready(row, ap))
        self.assertIsNone(autopilot._bring_back(row, ap))
        self.assertEqual(ap["brought_back_shas"][str(repo)], head1)
        self.store.set_fields(run_id, start_args=sa)
        self.assertEqual(git("rev-parse", f"refs/heads/{branch}", cwd=repo).stdout.strip(), head1)
        return repo, clone, base, head1

    def _clear_inbox(self, run_id: str) -> None:
        inbox = autopilot._inbox(self.sr, run_id)
        if inbox.is_dir():
            for p in inbox.iterdir():
                if p.is_file():
                    p.unlink()

    def test_wi_9a1627ab_ready_run_send_follow_up_fast_forwards_brought_branch(self) -> None:
        branch = "autopilot/WI-9a1627ab"
        repo, clone, _base, head1 = self._bring_back_once_no_autocont(branch=branch)
        # Simulate a settled ready run whose clone is still present (e.g. kept after review/H4).
        sa = self.row()["start_args"]
        sa["autopilot"]["processed"] = "ready"
        self.store.set_fields("r1", start_args=sa)
        res = autopilot.send(self.sr, "r1", "please add regression test")
        self.assertEqual((res["status"], res["mode"]), ("ready", "follow_up"))
        # Next tick delivers follow-up message and launches it (running); brought_back_shas is preserved.
        self.tick(self_apply=lambda _r, _b: {"ok": True, "sha": "unused"})
        self.assertIn(self.row()["status"], ("queued", "running"))
        self.assertEqual(self.row()["start_args"]["autopilot"]["brought_back_shas"][str(repo)], head1)
        # Simulate the resumed agent consuming the message, committing head2, and finishing ready.
        self._clear_inbox("r1")
        head2 = self._add_clone_commit(clone, "f2.txt", "change 2\n", "c2")
        self.store.transition("r1", ["queued", "running"], "ready")
        out = self.tick(self_apply=lambda _r, _b: {"ok": True, "sha": head2})
        self.assertEqual(out["applied"], [{"run_id": "r1", "sha": head2}])
        self.assertEqual(self.row()["start_args"]["autopilot"]["brought_back_shas"][str(repo)], head2)
        self.assertEqual(git("rev-parse", f"refs/heads/{branch}", cwd=repo).stdout.strip(), head2)

    def test_wi_9a1627ab_done_run_send_follow_up_fast_forwards_brought_branch(self) -> None:
        branch = "autopilot/WI-9a1627ab"
        repo, clone, _base, head1 = self._bring_back_once_no_autocont(branch=branch)
        self.store.transition("r1", ["ready"], "done")
        res = autopilot.send(self.sr, "r1", "follow up after done")
        self.assertEqual((res["status"], res["from"], res["mode"]), ("queued", "done", "follow_up"))
        self.assertEqual(self.row()["start_args"]["autopilot"]["brought_back_shas"][str(repo)], head1)
        self._clear_inbox("r1")
        head2 = self._add_clone_commit(clone, "f2.txt", "done follow-up\n", "c2")
        self.store.transition("r1", ["queued"], "ready")
        out = self.tick(self_apply=lambda _r, _b: {"ok": True, "sha": head2})
        self.assertEqual(out["applied"], [{"run_id": "r1", "sha": head2}])
        self.assertEqual(self.row()["start_args"]["autopilot"]["brought_back_shas"][str(repo)], head2)
        self.assertEqual(git("rev-parse", f"refs/heads/{branch}", cwd=repo).stdout.strip(), head2)

    def test_wi_9a1627ab_manual_retry_and_answer_and_continue_fast_forward(self) -> None:
        # Case 1: manual -> retry
        branch = "autopilot/WI-9a1627ab"
        repo, clone, _base, head1 = self._bring_back_once_no_autocont(run_id="r_retry", branch=branch)
        self.store.transition("r_retry", ["ready"], "manual", error_code="runner", error_detail="stopped")
        res = autopilot.retry(self.sr, "r_retry")
        self.assertEqual(res["status"], "queued")
        self.assertEqual(self.row("r_retry")["start_args"]["autopilot"]["brought_back_shas"][str(repo)], head1)
        head2 = self._add_clone_commit(clone, "f2.txt", "retry fix\n", "c2")
        self.store.transition("r_retry", ["queued"], "ready")
        out = self.tick(self_apply=lambda _r, _b: {"ok": True, "sha": head2})
        self.assertEqual(out["applied"], [{"run_id": "r_retry", "sha": head2}])
        self.assertEqual(self.row("r_retry")["start_args"]["autopilot"]["brought_back_shas"][str(repo)], head2)
        self.assertEqual(git("rev-parse", f"refs/heads/{branch}", cwd=repo).stdout.strip(), head2)

        # Case 2: manual -> answer and continue
        repo2, clone2, _base2, head2a = self._bring_back_once_no_autocont(run_id="r_ans", branch=branch)
        item = _open_legacy_hitl(
            self.sr,
            gate="H6",
            hitl_type="permission_admin",
            title="manual question",
            body="body",
            choices=[run_outcome.ANSWER_AND_CONTINUE, "keep folder"],
            origin=autopilot._item_origin("r_ans"),
        )
        sa = self.row("r_ans")["start_args"]
        sa["autopilot"]["items"] = [item["id"]]
        self.store.transition("r_ans", ["ready"], "manual", error_code="needs_decision", start_args=sa)
        hitl.answer(self.sr, item["id"], run_outcome.ANSWER_AND_CONTINUE, by="owner", text="continue")
        self.tick(self_apply=lambda _r, _b: {"ok": True, "sha": "unused"})
        self.assertIn(self.row("r_ans")["status"], ("queued", "running"))
        self.assertEqual(self.row("r_ans")["start_args"]["autopilot"]["brought_back_shas"][str(repo2)], head2a)
        self._clear_inbox("r_ans")
        head2b = self._add_clone_commit(clone2, "f2.txt", "answered fix\n", "c2")
        self.store.transition("r_ans", ["queued", "running"], "ready")
        out2 = self.tick(self_apply=lambda _r, _b: {"ok": True, "sha": head2b})
        self.assertEqual(out2["applied"], [{"run_id": "r_ans", "sha": head2b}])
        self.assertEqual(self.row("r_ans")["start_args"]["autopilot"]["brought_back_shas"][str(repo2)], head2b)
        self.assertEqual(git("rev-parse", f"refs/heads/{branch}", cwd=repo2).stdout.strip(), head2b)

    def test_wi_9a1627ab_diverged_clone_and_partial_multi_repo_bring_back(self) -> None:
        branch = "autopilot/WI-9a1627ab"
        # Diverged clone (amended/rebased) must still fail with branch_exists.
        repo, clone, base, head1 = self._bring_back_once_no_autocont(run_id="r_div", branch=branch)
        git("reset", "--hard", base, cwd=clone)
        self._add_clone_commit(clone, "alt.txt", "diverged\n", "diverged")
        row = self.row("r_div")
        ap = row["start_args"]["autopilot"]
        self.assertEqual(autopilot._branch_ready(row, ap), "branch_exists")
        self.assertEqual(autopilot._bring_back(row, ap), "branch_exists")
        self.assertEqual(ap["brought_back_shas"][str(repo)], head1)
        self.assertEqual(git("rev-parse", f"refs/heads/{branch}", cwd=repo).stdout.strip(), head1)

        # Multi-repo partial bring-back: repo1 succeeds and is recorded even when repo2 returns branch_exists.
        r1 = self.make_repo("mr-a")
        r2 = self.make_repo("mr-b")
        c1 = self.sr / "autopilot" / "worktrees" / "mr-c1"
        c2 = self.sr / "autopilot" / "worktrees" / "mr-c2"
        for r, c in ((r1, c1), (r2, c2)):
            git("clone", "-q", "--local", "--no-hardlinks", str(r), str(c))
            git("checkout", "-q", "-b", branch, cwd=c)
            git("remote", "remove", "origin", cwd=c)
        b1 = git("rev-parse", "HEAD", cwd=c1).stdout.strip()
        b2 = git("rev-parse", "HEAD", cwd=c2).stdout.strip()
        h1 = self._add_clone_commit(c1, "m1.txt", "one\n", "m1")
        self._add_clone_commit(c2, "m2.txt", "two\n", "m2")
        # Create conflicting branch in r2.
        git("checkout", "-q", "-b", branch, cwd=r2)
        self._add_clone_commit(r2, "conflict.txt", "other\n", "other")
        git("checkout", "-q", "main", cwd=r2)
        sa = {"autopilot": {
            "item": {"id": "wi-mr", "alias": "WI-MR"},
            "repo": str(r1),
            "base": b1,
            "repos": [
                {"name": "mr-a", "repo": str(r1), "clone": str(c1), "base": b1, "branch": branch},
                {"name": "mr-b", "repo": str(r2), "clone": str(c2), "base": b2, "branch": branch},
            ],
        }}
        self.store.create_run(
            "r_mr", kind="background", status="ready", work_item_ref="wi-mr",
            worktree=str(c1), branch=branch, session_id="s-mr", start_args=sa,
        )
        ap_mr = self.row("r_mr")["start_args"]["autopilot"]
        self.assertEqual(autopilot._branch_ready(self.row("r_mr"), ap_mr), "branch_exists")
        self.assertEqual(autopilot._bring_back(self.row("r_mr"), ap_mr), "branch_exists")
        self.assertEqual(ap_mr["brought_back_shas"], {str(r1): h1})
        self.assertEqual(git("rev-parse", f"refs/heads/{branch}", cwd=r1).stdout.strip(), h1)


if __name__ == "__main__":
    unittest.main()
