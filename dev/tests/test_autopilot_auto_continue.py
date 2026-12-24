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
            ("r_quota", {"outcome": "done", "summary": "done", "done": [], "left": [], "needs": []}, {"ok": False, "code": "review_quota", "detail": "no quota"}, None, "H4"),
            ("r_main_moved", {"outcome": "done", "summary": "done", "done": [], "left": [], "needs": []}, {"ok": False, "code": "main_moved", "detail": "moved"}, None, "H4"),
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


if __name__ == "__main__":
    unittest.main()
