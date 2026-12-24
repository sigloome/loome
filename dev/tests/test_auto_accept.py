"""Per-repo AI auto-accept policy, validation, and recovery loop tests (WI-d69febf5, D-332f350e).

Tests use isolated temp directories, fake HOME/LOOME_STATE_ROOT, and synthetic git repos only.
"""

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

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO))

import autopilot  # noqa: E402
import config as cfg_mod  # noqa: E402
import self_apply  # noqa: E402
from core.handoff import hitl  # noqa: E402
from core.workflow.run_store import RunStore  # noqa: E402

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.test",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.test",
}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class ConfigValidationTests(unittest.TestCase):
    def test_wi_d69febf5_defaults_and_bool_shorthand(self):
        self.assertFalse(cfg_mod.validate_auto_accept(None)["enabled"])
        self.assertFalse(cfg_mod.validate_auto_accept(False)["enabled"])
        enabled = cfg_mod.validate_auto_accept(True)
        self.assertTrue(enabled["enabled"])
        self.assertEqual(enabled["max_retries"], 3)
        self.assertEqual(enabled["rebase_retries"], 2)
        self.assertEqual(enabled["fetch_retries"], 3)
        self.assertEqual(enabled["continue_on"], ["check_failed", "review_must_fix"])
        self.assertEqual(enabled["rebase_on"], ["main_moved"])
        self.assertEqual(enabled["backoff_on"], ["fetch_failed"])

    def test_wi_d69febf5_object_override_and_errors(self):
        custom = cfg_mod.validate_auto_accept({
            "enabled": True,
            "max_retries": 5,
            "retry_backoff_seconds": 10,
            "max_backoff_seconds": 120,
            "backoff_on": ["fetch_failed", "network_error"],
        })
        self.assertEqual(custom["max_retries"], 5)
        self.assertEqual(custom["backoff_on"], ["fetch_failed", "network_error"])

        bad_values = [
            "yes",
            {"unknown": True},
            {"enabled": "true"},
            {"max_retries": -1},
            {"max_retries": True},
            {"fetch_retries": 1.5},
            {"continue_on": "check_failed"},
            {"continue_on": [""]},
            {"retry_backoff_seconds": 100, "max_backoff_seconds": 50},
        ]
        for bad in bad_values:
            with self.subTest(bad=bad), self.assertRaises(cfg_mod.ConfigError):
                cfg_mod.validate_auto_accept(bad)

    def test_wi_d69febf5_loome_project_json_enables_auto_accept(self):
        conf = cfg_mod.load(explicit=str(REPO / "dev" / "loome-project.json"), cwd=REPO)
        policy = conf.repo_auto_accept(REPO, name="loome")
        self.assertTrue(policy["enabled"])
        resolved = cfg_mod.resolve_repo_auto_accept(REPO)
        self.assertTrue(resolved["enabled"])

    def test_wi_d69febf5_project_json_validation_and_explicit_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "fake-loome"
            (root / "install").mkdir(parents=True)
            (root / "core").mkdir(parents=True)
            (root / "install" / "loome.py").write_text("# stub\n", encoding="utf-8")
            (root / "core" / "router.md").write_text("# router\n", encoding="utf-8")
            cfg_file = root / ".loome" / "config" / "project.json"
            cfg_file.parent.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)

            # Invalid auto_accept fails config.load
            cfg_file.write_text(json.dumps({
                "delivery": {
                    "project": "fake-loome",
                    "repositories": {"fake-loome": {"auto_accept": {"bad": 1}}},
                },
            }), encoding="utf-8")
            with self.assertRaises(cfg_mod.ConfigError):
                cfg_mod.load(explicit=str(cfg_file), cwd=root)

            # Explicit false overrides even for a loome-shaped checkout
            cfg_file.write_text(json.dumps({
                "delivery": {
                    "project": "fake-loome",
                    "repositories": {"fake-loome": {"auto_accept": False}},
                },
            }), encoding="utf-8")
            with mock.patch.dict(os.environ, {"LOOME_STATE_ROOT": str(Path(tmp) / "state")}):
                self.assertFalse(cfg_mod.resolve_repo_auto_accept(root)["enabled"])
                self.assertIsNone(self_apply.for_tick(str(root), "autopilot/x"))

    def test_wi_d69febf5_for_tick_gates_on_auto_accept_and_loome_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            biz = Path(tmp) / "biz-repo"
            biz.mkdir()
            with mock.patch.object(self_apply, "auto_accept_policy", lambda *_a, **_k: {"enabled": True}), \
                    mock.patch.object(self_apply, "apply", lambda *_a, **_k: {"ok": True, "sha": "abc"}):
                # Non-loome repo does not invoke loome self-reinstall path
                self.assertIsNone(self_apply.for_tick(str(biz), "autopilot/x"))
            with mock.patch.object(self_apply, "auto_accept_policy", lambda *_a, **_k: {"enabled": False}), \
                    mock.patch.object(self_apply, "is_loome_checkout", lambda _p: True), \
                    mock.patch.object(self_apply, "apply", lambda *_a, **_k: {"ok": True, "sha": "abc"}):
                self.assertIsNone(self_apply.for_tick(str(biz), "autopilot/x"))
            with mock.patch.object(self_apply, "auto_accept_policy", lambda *_a, **_k: {"enabled": True}), \
                    mock.patch.object(self_apply, "is_loome_checkout", lambda _p: True), \
                    mock.patch.object(self_apply, "apply", lambda *_a, **_k: {"ok": True, "sha": "abc"}):
                self.assertEqual(self_apply.for_tick(str(biz), "autopilot/x"), {"ok": True, "sha": "abc"})


class RecoveryDecisionTests(unittest.TestCase):
    def setUp(self):
        self.now = dt.datetime(2026, 12, 24, 2, 0, 0, tzinfo=dt.timezone.utc)
        self.policy = cfg_mod.validate_auto_accept({
            "enabled": True,
            "max_retries": 2,
            "rebase_retries": 2,
            "fetch_retries": 3,
            "retry_backoff_seconds": 60,
            "max_backoff_seconds": 180,
        })

    def test_wi_d69febf5_continue_rebase_backoff_and_caps(self):
        state: dict = {}
        action, info = autopilot._auto_accept_recovery(
            self.policy, state, {"ok": False, "code": "check_failed"}, None, self.now,
        )
        self.assertEqual((action, info["attempt"], info["limit"]), ("continue_run", 1, 2))
        action, info = autopilot._auto_accept_recovery(
            self.policy, state, {"ok": False, "code": "review_must_fix"}, None, self.now,
        )
        self.assertEqual((action, info["attempt"], info["limit"]), ("continue_run", 2, 2))
        action, info = autopilot._auto_accept_recovery(
            self.policy, state, {"ok": False, "code": "check_failed"}, None, self.now,
        )
        self.assertEqual((action, info["reason"]), ("hitl", "max_retries_exhausted"))

        r_state: dict = {}
        for expected in (1, 2):
            action, info = autopilot._auto_accept_recovery(
                self.policy, r_state, {"ok": False, "code": "main_moved"}, None, self.now,
            )
            self.assertEqual((action, info["attempt"]), ("retry_rebase", expected))
        action, info = autopilot._auto_accept_recovery(
            self.policy, r_state, {"ok": False, "code": "main_moved"}, None, self.now,
        )
        self.assertEqual((action, info["reason"]), ("hitl", "rebase_retries_exhausted"))

        f_state: dict = {}
        delays = []
        for _ in range(3):
            action, info = autopilot._auto_accept_recovery(
                self.policy, f_state, {"ok": False, "code": "fetch_failed"}, None, self.now,
            )
            self.assertEqual(action, "retry_backoff")
            delays.append(info["delay_seconds"])
        self.assertEqual(delays, [60, 120, 180])
        action, info = autopilot._auto_accept_recovery(
            self.policy, f_state, {"ok": False, "code": "fetch_failed"}, None, self.now,
        )
        self.assertEqual((action, info["reason"]), ("hitl", "fetch_retries_exhausted"))

    def test_wi_d69febf5_hard_gates_escalate_immediately(self):
        cases = [
            ({"ok": False, "code": "sync_failed", "sha": "a" * 40}, None, "post_merge_sha"),
            ({"ok": False, "code": "safety_path_requires_human"}, None, "hard_gate:safety_path_requires_human"),
            ({"ok": False, "code": "rebase_conflict"}, None, "non_retryable:rebase_conflict"),
            ({"ok": False, "code": "main_dirty"}, None, "non_retryable:main_dirty"),
            ({"ok": False, "code": "check_failed"}, {"outcome": "needs_decision", "needs": [{"question": "Q"}]},
             "outcome_asks:needs_decision"),
            ({"ok": False, "code": "check_failed"}, {"outcome": "blocked", "summary": "blocked"},
             "outcome_asks:blocked"),
        ]
        for failure, outcome, expected_reason in cases:
            with self.subTest(expected_reason=expected_reason):
                action, info = autopilot._auto_accept_recovery(
                    self.policy, {}, failure, outcome, self.now,
                )
                self.assertEqual(action, "hitl")
                self.assertEqual(info["reason"], expected_reason)


class FinishedLoopTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.sr = self.tmp / "state"
        self.sr.mkdir()
        env = mock.patch.dict(os.environ, {
            "HOME": str(self.home),
            "CODEX_HOME": str(self.home / ".codex"),
            "LOOME_STATE_ROOT": str(self.sr),
            **GIT_ENV,
        })
        env.start()
        self.addCleanup(env.stop)
        self.store = RunStore(autopilot.default_db_path(self.sr))
        self.now = dt.datetime(2026, 12, 24, 2, 0, 0, tzinfo=dt.timezone.utc)
        self.repo, self.clone, self.base = self._make_repo()
        self.policy = cfg_mod.validate_auto_accept({
            "enabled": True,
            "max_retries": 2,
            "rebase_retries": 1,
            "fetch_retries": 1,
            "retry_backoff_seconds": 60,
            "max_backoff_seconds": 300,
        })

    def _make_repo(self) -> tuple[Path, Path, str]:
        repo = self.tmp / "repo"
        repo.mkdir()
        (repo / "README.md").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "init")
        base = _git(repo, "rev-parse", "main")
        wt_root = autopilot.ap_dir(self.sr) / "worktrees"
        wt_root.mkdir(parents=True, exist_ok=True)
        clone = wt_root / "r1"
        subprocess.run(["git", "clone", "-q", str(repo), str(clone)], check=True)
        _git(clone, "remote", "remove", "origin")
        _git(clone, "checkout", "-q", "-b", "autopilot/x")
        (clone / "feature.py").write_text("x = 1\n", encoding="utf-8")
        _git(clone, "add", ".")
        _git(clone, "commit", "-q", "-m", "feat")
        return repo, clone, base

    def _make_row(self, run_id: str = "r1") -> dict:
        prompt = self.tmp / "orig-prompt.txt"
        prompt.write_text("Implement WI-d69febf5\n", encoding="utf-8")
        sa = {
            "prompt_file": str(prompt),
            "autopilot": {
                "item": {"id": "wi-1"},
                "repo": str(self.repo),
                "branch": "autopilot/x",
                "base": self.base,
            },
        }
        self.store.create_run(
            run_id=run_id,
            kind="background",
            status="ready",
            worktree=str(self.clone),
            branch="autopilot/x",
            session_id="sess-1",
            work_item_ref="WI-d69febf5",
            start_args=sa,
        )
        return self.store.get_run(run_id)

    def _run_finished(self, self_apply_fn, now=None) -> dict:
        out = {
            "applied": [], "accepted": [], "manual": [], "cleaned": [],
            "items_opened": [], "denials": [], "warnings": [],
        }
        items = autopilot._Items(self.sr, None, now or self.now, None)
        with mock.patch.object(autopilot, "_auto_accept_policy", lambda _target: dict(self.policy)):
            autopilot._finished(
                self.sr, self.store, items, out,
                self_apply=self_apply_fn, now=now or self.now,
            )
        return out

    def _open_h4(self) -> list[dict]:
        return [i for i in hitl.list_items(self.sr, status="open") if i.get("gate") == "H4"]

    def test_wi_d69febf5_check_failed_and_review_must_fix_auto_continue_without_h4(self):
        self._make_row("r1")
        out = self._run_finished(lambda _r, _b: {
            "ok": False, "code": "review_must_fix", "detail": "1 must-fix: missing test",
            "review": "autopilot/reviews/r1.json",
        })
        row = self.store.get_run("r1")
        self.assertEqual(row["status"], "queued")
        self.assertEqual(self._open_h4(), [])
        self.assertEqual(out["auto_accept_retries"][0]["action"], "continue_run")
        self.assertEqual(out["auto_accept_retries"][0]["code"], "review_must_fix")
        self.assertTrue(self.clone.is_dir())
        resume_file = Path(row["start_args"]["autopilot"]["resume"]["prompt_file"])
        content = resume_file.read_text(encoding="utf-8")
        self.assertIn("review_must_fix", content)
        self.assertIn("autopilot/reviews/r1.json", content)

    def test_wi_d69febf5_main_moved_retries_without_h4_then_applies(self):
        self._make_row("r1")
        out1 = self._run_finished(lambda _r, _b: {"ok": False, "code": "main_moved", "detail": "moved"})
        self.assertEqual(self._open_h4(), [])
        self.assertEqual(out1["auto_accept_retries"][0]["action"], "retry_rebase")
        self.assertEqual(self.store.get_run("r1")["status"], "ready")

        out2 = self._run_finished(lambda _r, _b: {"ok": True, "sha": "b" * 40})
        self.assertEqual(self._open_h4(), [])
        self.assertEqual(out2["applied"], [{"run_id": "r1", "sha": "b" * 40}])

    def test_wi_d69febf5_fetch_failed_backs_off_then_escalates_on_exhaustion(self):
        self._make_row("r1")
        out1 = self._run_finished(lambda _r, _b: {"ok": False, "code": "fetch_failed", "detail": "timeout"})
        self.assertEqual(self._open_h4(), [])
        self.assertEqual(out1["auto_accept_retries"][0]["action"], "retry_backoff")
        self.assertEqual(out1["auto_accept_retries"][0]["delay_seconds"], 60)

        # Within backoff window: does not call self_apply again, does not open H4
        called = []
        out2 = self._run_finished(
            lambda _r, _b: called.append(True) or {"ok": False, "code": "fetch_failed", "detail": "timeout"},
            now=self.now + dt.timedelta(seconds=30),
        )
        self.assertEqual(called, [])
        self.assertEqual(self._open_h4(), [])
        self.assertEqual(len(out2["auto_accept_waiting"]), 1)

        # After backoff expires: retries and hits limit -> opens H4
        self._run_finished(
            lambda _r, _b: {"ok": False, "code": "fetch_failed", "detail": "still down"},
            now=self.now + dt.timedelta(seconds=61),
        )
        self.assertEqual(len(self._open_h4()), 1)
        row = self.store.get_run("r1")
        self.assertEqual(row["start_args"]["autopilot"]["auto_accept"]["escalated_reason"], "fetch_retries_exhausted")

    def test_wi_d69febf5_hard_gate_escalates_immediately_to_h4(self):
        self._make_row("r1")
        out = self._run_finished(lambda _r, _b: {
            "ok": False, "code": "safety_path_requires_human", "detail": "touches hook",
        })
        h4 = self._open_h4()
        self.assertEqual(len(h4), 1)
        self.assertNotIn("auto_accept_retries", out)
        self.assertIn("hard_gate:safety_path_requires_human", h4[0]["body"])

    def test_wi_d69febf5_continue_run_blocked_by_gate_raised_preserves_attempt_and_reason(self):
        self._make_row("r1")
        sa = dict(self.store.get_run("r1")["start_args"])
        sa["denials"] = [{"tool": "Bash", "class": "GATE", "kind": "network", "source": "hook"}]
        self.store.set_fields("r1", start_args=sa)
        out = self._run_finished(lambda _r, _b: {
            "ok": False, "code": "check_failed", "detail": "test failed",
        })
        self.assertEqual(self.store.get_run("r1")["status"], "ready")
        h4 = self._open_h4()
        self.assertEqual(len(h4), 1)
        self.assertNotIn("auto_accept_retries", out)
        aa = self.store.get_run("r1")["start_args"]["autopilot"]["auto_accept"]
        self.assertEqual(aa["escalated_reason"], "gate_raised")
        self.assertEqual(int(aa.get("continue_attempts") or 0), 0)
        self.assertIn("gate_raised", h4[0]["body"])

    def test_wi_d69febf5_non_session_restart_valid_and_missing_prompt_file(self):
        self._make_row("r_valid")
        self.store.set_fields("r_valid", session_id=None)
        out1 = self._run_finished(lambda _r, _b: {
            "ok": False, "code": "check_failed", "detail": "AssertionError in test_x",
        })
        row1 = self.store.get_run("r_valid")
        self.assertEqual(row1["status"], "queued")
        self.assertEqual(row1["start_args"]["autopilot"]["resume"]["reason"], "restart")
        self.assertEqual(out1["auto_accept_retries"][0]["action"], "continue_run")
        prompt_text = Path(row1["start_args"]["autopilot"]["resume"]["prompt_file"]).read_text(encoding="utf-8")
        self.assertIn("Implement WI-d69febf5", prompt_text)
        self.assertIn("AssertionError in test_x", prompt_text)
        self.assertIn("do not push, merge, deploy, or send anything outside this worktree", prompt_text)

        # Missing prompt_file escalates to H4 with concrete escalated_reason
        self._make_row("r_missing")
        sa = dict(self.store.get_run("r_missing")["start_args"])
        sa["prompt_file"] = str(self.tmp / "does-not-exist.txt")
        self.store.set_fields("r_missing", session_id=None, start_args=sa)
        out2 = self._run_finished(lambda _r, _b: {
            "ok": False, "code": "check_failed", "detail": "AssertionError",
        })
        h4 = self._open_h4()
        self.assertEqual(len(h4), 1)
        self.assertNotIn("auto_accept_retries", out2)
        aa = self.store.get_run("r_missing")["start_args"]["autopilot"]["auto_accept"]
        self.assertEqual(aa["escalated_reason"], "missing_prompt_file")
        self.assertIn("missing_prompt_file", h4[0]["body"])

    def test_wi_d69febf5_disallowed_custody_blocks_continue_run(self):
        self._make_row("r_custody")
        sa = dict(self.store.get_run("r_custody")["start_args"])
        sa["autopilot"] = {**sa["autopilot"], "custody": "stopped"}
        self.store.set_fields("r_custody", start_args=sa)
        self._run_finished(lambda _r, _b: {"ok": False, "code": "check_failed", "detail": "fail"})
        h4 = self._open_h4()
        self.assertEqual(len(h4), 1)
        aa = self.store.get_run("r_custody")["start_args"]["autopilot"]["auto_accept"]
        self.assertEqual(aa["escalated_reason"], "custody:stopped")
        self.assertIn("custody:stopped", h4[0]["body"])

    def test_wi_d69febf5_head_code_blocks_continue_run(self):
        self._make_row("r_head")
        with mock.patch.object(autopilot, "_head_code", side_effect=[None, "dirty_worktree"]):
            self._run_finished(lambda _r, _b: {"ok": False, "code": "check_failed", "detail": "fail"})
        h4_all = self._open_h4()
        self.assertEqual(len(h4_all), 1)
        aa_head = self.store.get_run("r_head")["start_args"]["autopilot"]["auto_accept"]
        self.assertEqual(aa_head["escalated_reason"], "head_code:dirty_worktree")
        self.assertIn("head_code:dirty_worktree", h4_all[0]["body"])

    def test_wi_d69febf5_retry_rebase_preserves_gate_denials_across_ticks(self):
        self._make_row("r_rebase")
        sa_r = dict(self.store.get_run("r_rebase")["start_args"])
        sa_r["denials"] = [{"tool": "Bash", "class": "GATE", "kind": "push", "source": "hook"}]
        self.store.set_fields("r_rebase", start_args=sa_r)
        out1 = self._run_finished(lambda _r, _b: {"ok": False, "code": "main_moved", "detail": "moved"})
        self.assertEqual(out1["auto_accept_retries"][0]["action"], "retry_rebase")
        row1 = self.store.get_run("r_rebase")
        ap1 = row1["start_args"]["autopilot"]
        self.assertTrue(ap1["denials_gate_raised"])
        self.assertEqual(len([i for i in ap1["items"] if i]), 1)

        # Next tick hits check_failed: preserved denials_gate_raised must still block continue_run!
        out2 = self._run_finished(lambda _r, _b: {"ok": False, "code": "check_failed", "detail": "fail"})
        self.assertNotIn("auto_accept_retries", out2)
        self.assertEqual(self.store.get_run("r_rebase")["start_args"]["autopilot"]["auto_accept"]["escalated_reason"], "gate_raised")
        self.assertEqual(len(self._open_h4()), 1)

    def test_wi_d69febf5_retry_backoff_and_waiting_preserve_gate_denials_across_ticks(self):
        self._make_row("r_backoff")
        sa_b = dict(self.store.get_run("r_backoff")["start_args"])
        sa_b["denials"] = [{"tool": "Bash", "class": "GATE", "kind": "network", "source": "hook"}]
        self.store.set_fields("r_backoff", start_args=sa_b)
        out_b1 = self._run_finished(lambda _r, _b: {"ok": False, "code": "fetch_failed", "detail": "timeout"})
        self.assertEqual(out_b1["auto_accept_retries"][0]["action"], "retry_backoff")
        ap_b1 = self.store.get_run("r_backoff")["start_args"]["autopilot"]
        self.assertTrue(ap_b1["denials_gate_raised"])
        self.assertEqual(len(ap_b1["items"]), 1)

        # Subsequent tick in backoff window preserves denials_gate_raised and items
        self._run_finished(
            lambda _r, _b: {"ok": False, "code": "fetch_failed", "detail": "timeout"},
            now=self.now + dt.timedelta(seconds=30),
        )
        ap_b2 = self.store.get_run("r_backoff")["start_args"]["autopilot"]
        self.assertTrue(ap_b2["denials_gate_raised"])
        self.assertEqual(len(ap_b2["items"]), 1)


class SociableChainTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.sr = self.tmp / "state"
        self.sr.mkdir()
        env = mock.patch.dict(os.environ, {
            "HOME": str(self.home),
            "CODEX_HOME": str(self.home / ".codex"),
            "LOOME_STATE_ROOT": str(self.sr),
            **GIT_ENV,
        })
        env.start()
        self.addCleanup(env.stop)
        self.store = RunStore(autopilot.default_db_path(self.sr))
        self.now = dt.datetime(2026, 12, 24, 2, 0, 0, tzinfo=dt.timezone.utc)

    def _make_loome_checkout(self, *, project_json: str | None = None, dev_json: str | None = None) -> tuple[Path, Path, str]:
        repo = self.tmp / "loome-checkout"
        (repo / "install").mkdir(parents=True)
        (repo / "core").mkdir(parents=True)
        (repo / "install" / "loome.py").write_text("# stub\n", encoding="utf-8")
        (repo / "core" / "router.md").write_text("# router\n", encoding="utf-8")
        if project_json is not None:
            p = repo / ".loome" / "config" / "project.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(project_json, encoding="utf-8")
        if dev_json is not None:
            p = repo / "dev" / "loome-project.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(dev_json, encoding="utf-8")
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "init")
        base = _git(repo, "rev-parse", "main")
        wt_root = autopilot.ap_dir(self.sr) / "worktrees"
        wt_root.mkdir(parents=True, exist_ok=True)
        clone = wt_root / "r1"
        subprocess.run(["git", "clone", "-q", str(repo), str(clone)], check=True)
        _git(clone, "remote", "remove", "origin")
        _git(clone, "checkout", "-q", "-b", "autopilot/x")
        (clone / "feature.py").write_text("x = 1\n", encoding="utf-8")
        _git(clone, "add", ".")
        _git(clone, "commit", "-q", "-m", "feat")
        return repo, clone, base

    def _create_ready_run(self, repo: Path, clone: Path, base: str, run_id: str = "r1") -> None:
        sa = {
            "autopilot": {
                "item": {"id": "wi-1"},
                "repo": str(repo),
                "branch": "autopilot/x",
                "base": base,
            },
        }
        self.store.create_run(
            run_id=run_id,
            kind="background",
            status="ready",
            worktree=str(clone),
            branch="autopilot/x",
            session_id="sess-1",
            work_item_ref="WI-d69febf5",
            start_args=sa,
        )

    def test_wi_d69febf5_malformed_project_json_fails_closed_even_with_dev_loome_project_json(self):
        repo, _clone, _base = self._make_loome_checkout(
            project_json="{not valid json",
            dev_json=json.dumps({
                "delivery": {
                    "project": "loome-checkout",
                    "repositories": {"loome-checkout": {"auto_accept": True}},
                },
            }),
        )
        policy = cfg_mod.resolve_repo_auto_accept(repo)
        self.assertFalse(policy["enabled"])
        self.assertFalse(autopilot._auto_accept_policy({"repo": str(repo)})["enabled"])

    def test_wi_d69febf5_real_finished_chain_skips_async_when_auto_accept_false(self):
        repo, clone, base = self._make_loome_checkout(
            project_json=json.dumps({
                "delivery": {
                    "project": "loome-checkout",
                    "repositories": {"loome-checkout": {"auto_accept": False}},
                },
            }),
        )
        self._create_ready_run(repo, clone, base)
        out = {
            "applied": [], "accepted": [], "manual": [], "cleaned": [],
            "items_opened": [], "denials": [], "warnings": [],
        }
        items = autopilot._Items(self.sr, None, self.now, None)
        with mock.patch.dict(os.environ, {"LOOME_SYNC_SELF_APPLY": ""}), \
                mock.patch.object(autopilot, "_launch_self_apply_async", side_effect=AssertionError("must not launch async")), \
                mock.patch.object(self_apply, "apply", side_effect=AssertionError("must not call apply")):
            autopilot._finished(
                self.sr, self.store, items, out,
                self_apply=self_apply.for_tick, now=self.now,
            )
        self.assertEqual(out["applied"], [])
        self.assertNotIn("active_maintenance", out)
        h4 = [i for i in hitl.list_items(self.sr, status="open") if i.get("gate") == "H4"]
        self.assertEqual(len(h4), 1)

    def test_wi_d69febf5_run_self_apply_exec_refuses_when_auto_accept_false(self):
        repo, _clone, base = self._make_loome_checkout(
            project_json=json.dumps({
                "delivery": {
                    "project": "loome-checkout",
                    "repositories": {"loome-checkout": {"auto_accept": False}},
                },
            }),
        )
        spec_path = self.tmp / "spec.json"
        out_path = self.tmp / "staging.json"
        spec_path.write_text(json.dumps({
            "state_root": str(self.sr),
            "repo": str(repo),
            "branch": "autopilot/x",
            "base_head": base,
            "staging_path": str(out_path),
            "result_path": str(self.tmp / "result.json"),
        }), encoding="utf-8")
        with mock.patch.object(self_apply, "apply", side_effect=AssertionError("must not call apply")):
            rc = autopilot._run_self_apply_exec(str(spec_path))
        self.assertEqual(rc, 1)
        res = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "auto_accept_disabled")

    def test_wi_d69febf5_real_finished_chain_runs_self_apply_and_recovers_when_enabled(self):
        repo, clone, base = self._make_loome_checkout(
            dev_json=json.dumps({
                "delivery": {
                    "project": "loome-checkout",
                    "repositories": {"loome-checkout": {"auto_accept": True}},
                },
            }),
        )
        self._create_ready_run(repo, clone, base)
        out = {
            "applied": [], "accepted": [], "manual": [], "cleaned": [],
            "items_opened": [], "denials": [], "warnings": [],
        }
        items = autopilot._Items(self.sr, None, self.now, None)
        with mock.patch.dict(os.environ, {"LOOME_SYNC_SELF_APPLY": "1"}), \
                mock.patch.object(self_apply, "apply", return_value={"ok": False, "code": "check_failed", "detail": "unit fail"}):
            autopilot._finished(
                self.sr, self.store, items, out,
                self_apply=self_apply.for_tick, now=self.now,
            )
        self.assertEqual(self.store.get_run("r1")["status"], "queued")
        self.assertEqual(out["auto_accept_retries"][0]["action"], "continue_run")
        self.assertEqual(out["auto_accept_retries"][0]["code"], "check_failed")
        self.assertEqual([i for i in hitl.list_items(self.sr, status="open") if i.get("gate") == "H4"], [])


if __name__ == "__main__":
    unittest.main()
