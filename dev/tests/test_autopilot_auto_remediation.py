"""Regression tests for autopilot auto-remediation and batched regression dedup [WI-912fd3df]."""

from __future__ import annotations

import datetime as dt
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO))

import autopilot  # noqa: E402
import config as delivery_config  # noqa: E402
import data as data_mod  # noqa: E402
import quota_runs  # noqa: E402
import work_items as work_items_mod  # noqa: E402
from quota_runs import RunStore  # noqa: E402


NOW = dt.datetime(2026, 12, 28, 12, 0, tzinfo=dt.timezone.utc)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            "git",
            "-C",
            str(cwd),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            *args,
        ],
        capture_output=True,
        text=True,
        check=True,
    )


def _init_repo(path: Path, branch: str = "main") -> str:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", branch)
    (path / "README.md").write_text("init\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "init")
    return _git(path, "rev-parse", "HEAD").stdout.strip()


class AutopilotAutoRemediationTests(unittest.TestCase):
    """[WI-912fd3df] Slice 2 regression tests (fake HOME and temp dirs only)."""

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

    def _make_store_and_row(self, repo: Path, clone: Path, branch: str, base_sha: str) -> tuple[RunStore, dict]:
        store = RunStore(quota_runs.db_path(self.sr))
        run_id = "run-remed-1"
        sa = {
            "cwd": str(clone),
            "autopilot": {
                "base": base_sha,
                "base_branch": "main",
                "outcome": {"outcome": "done", "needs": [], "left": []},
                "repos": [
                    {
                        "name": "repo",
                        "repo": str(repo),
                        "clone": str(clone),
                        "branch": branch,
                        "base": base_sha,
                        "base_branch": "main",
                    }
                ],
            },
        }
        store.create_run(
            run_id,
            kind="background",
            status="ready",
            work_item_ref="WI-912fd3df",
            worktree=str(clone),
            branch=branch,
            start_args=sa,
            session_id="sess-1",
        )
        row = store.get_run(run_id)
        return store, row

    # 1. rebase_conflict routed to auto_continue with conflict context and no contradictory rule
    def test_rebase_conflict_routed_to_auto_continue_and_prompt_allows_rebase(self):
        self.assertNotIn("rebase_conflict", autopilot._AUTO_ACCEPT_NON_RETRYABLE)
        self.assertIn("rebase_conflict", autopilot._H4_CONTINUE_CODES)

        policy = delivery_config.copy.deepcopy(delivery_config.AUTO_ACCEPT_DEFAULTS)
        policy["enabled"] = True
        policy["continue_on"] = sorted(autopilot._H4_CONTINUE_CODES)

        action, info = autopilot._auto_accept_recovery(
            policy,
            {},
            {
                "ok": False,
                "code": "rebase_conflict",
                "detail": "CONFLICT (content): Merge conflict in foo.py",
                "conflicted_files": ["foo.py", "bar.py"],
                "base_sha": "11111111",
                "rebase_commit": "22222222",
            },
            None,
            NOW,
        )
        self.assertEqual(action, "continue_run")
        self.assertEqual(info["attempt"], 1)

        prompt = autopilot._auto_accept_continue_prompt(
            {
                "code": "rebase_conflict",
                "detail": "CONFLICT (content): Merge conflict in foo.py",
                "conflicted_files": ["foo.py", "bar.py"],
                "base_sha": "11111111",
                "rebase_commit": "22222222",
            },
            1,
            3,
        )
        self.assertIn("rebase_conflict", prompt)
        self.assertIn("foo.py", prompt)
        self.assertIn("bar.py", prompt)
        self.assertIn("11111111", prompt)
        self.assertIn("22222222", prompt)
        self.assertIn("git rebase", prompt)
        self.assertNotIn("do NOT amend or rebase", prompt)

        # Also verify end-to-end _settle_self_apply_result routes rebase_conflict to auto_continue
        repo = self.tmp / "repo-rc"
        base_sha = _init_repo(repo)
        clone = self.tmp / "clone-rc"
        _git(self.tmp, "clone", str(repo), str(clone))
        _git(clone, "checkout", "-b", "fix/rc")
        (clone / "a.txt").write_text("x\n", encoding="utf-8")
        _git(clone, "add", "a.txt")
        _git(clone, "commit", "-m", "work")

        store, row = self._make_store_and_row(repo, clone, "fix/rc", base_sha)
        sa = autopilot._sa(row)
        ap = autopilot._ap(sa)
        out: dict = {}
        changed = [
            {
                "name": "repo",
                "repo": str(repo),
                "clone": str(clone),
                "branch": "fix/rc",
                "base": base_sha,
                "base_branch": "main",
            }
        ]
        applied = {
            "ok": False,
            "code": "rebase_conflict",
            "detail": "CONFLICT in a.txt",
            "conflicted_files": ["a.txt"],
            "base_sha": base_sha,
            "rebase_commit": "deadbeef",
        }
        handled = autopilot._settle_self_apply_result(
            self.sr,
            store,
            autopilot._Items(self.sr, {}, NOW),
            row,
            sa,
            ap,
            {"auto_continue": {"enabled": True, "max_attempts": 3}},
            out,
            NOW,
            None,
            {"repo": str(repo)},
            changed,
            applied,
            None,
            [],
            False,
        )
        self.assertTrue(handled)
        self.assertEqual(len(out.get("auto_accept_retries") or []), 1)
        self.assertEqual(out["auto_accept_retries"][0]["action"], "continue_run")
        self.assertEqual(out["auto_accept_retries"][0]["code"], "rebase_conflict")
        updated = store.get_run("run-remed-1")
        self.assertEqual(updated["status"], "queued")
        u_ap = autopilot._ap(autopilot._sa(updated))
        self.assertEqual(u_ap.get("last_continue_reason"), "rebase_conflict")
        prompt_path = Path(u_ap["resume"]["prompt_file"])
        prompt_text = prompt_path.read_text(encoding="utf-8")
        self.assertIn("a.txt", prompt_text)
        self.assertNotIn("do NOT amend or rebase", prompt_text)

    # 2. _branch_ready + _bring_back accept rebased commit when ref matches brought_back_shas, else branch_exists
    def test_branch_ready_and_bring_back_accept_own_rebased_branch_and_reject_external(self):
        repo = self.tmp / "repo-rb"
        base_sha = _init_repo(repo)
        clone = self.tmp / "clone-rb"
        _git(self.tmp, "clone", str(repo), str(clone))
        _git(clone, "remote", "remove", "origin")
        _git(clone, "checkout", "-b", "fix/rb")
        (clone / "feature.txt").write_text("v1\n", encoding="utf-8")
        _git(clone, "add", "feature.txt")
        _git(clone, "commit", "-m", "feature v1")
        old_sha = _git(clone, "rev-parse", "HEAD").stdout.strip()

        store, row = self._make_store_and_row(repo, clone, "fix/rb", base_sha)
        sa = autopilot._sa(row)
        ap = autopilot._ap(sa)

        # Initial bring-back succeeds and records brought_back_shas
        self.assertIsNone(autopilot._branch_ready(row, ap))
        self.assertIsNone(autopilot._bring_back(row, ap))
        self.assertEqual(ap["brought_back_shas"][str(repo)], old_sha)

        # Advance main in repo, then rebase clone onto new main (new_sha is NOT a descendant of old_sha)
        (repo / "main.txt").write_text("main2\n", encoding="utf-8")
        _git(repo, "add", "main.txt")
        _git(repo, "commit", "-m", "main2")
        new_main = _git(repo, "rev-parse", "HEAD").stdout.strip()

        _git(clone, "fetch", str(repo), "main:refs/heads/main-upstream")
        _git(clone, "rebase", "refs/heads/main-upstream")
        new_sha = _git(clone, "rev-parse", "HEAD").stdout.strip()
        self.assertNotEqual(old_sha, new_sha)

        # Without last_continue_reason == "rebase_conflict", _branch_ready rejects with branch_exists
        self.assertEqual(autopilot._branch_ready(row, ap), "branch_exists")

        # With last_continue_reason == "rebase_conflict", _branch_ready and _bring_back accept it
        ap["last_continue_reason"] = "rebase_conflict"
        self.assertIsNone(autopilot._branch_ready(row, ap))
        self.assertIsNone(autopilot._bring_back(row, ap))
        self.assertEqual(
            _git(repo, "rev-parse", "refs/heads/fix/rb").stdout.strip(),
            new_sha,
        )
        self.assertEqual(ap["brought_back_shas"][str(repo)], new_sha)
        self.assertNotIn("last_continue_reason", ap)
        # Backup ref was created
        backup_sha = _git(
            repo,
            "rev-parse",
            "--verify",
            f"{autopilot.SAVED_PREFIX}rebase-run-remed-1-{old_sha[:8]}",
        ).stdout.strip()
        self.assertEqual(backup_sha, old_sha)

        # If someone externally modifies refs/heads/fix/rb in repo, even with rebase_conflict flag it is rejected
        _git(repo, "branch", "-f", "fix/rb", new_main)
        ap["last_continue_reason"] = "rebase_conflict"
        self.assertEqual(autopilot._branch_ready(row, ap), "branch_exists")
        self.assertEqual(autopilot._bring_back(row, ap), "branch_exists")

    # 3. check_timeout routed to auto_continue with root-cause/slow-test/timeout instructions
    def test_check_timeout_routed_to_auto_continue_with_diagnosis_instructions(self):
        self.assertIn("check_timeout", autopilot._H4_CONTINUE_CODES)

        policy = delivery_config.copy.deepcopy(delivery_config.AUTO_ACCEPT_DEFAULTS)
        policy["enabled"] = True
        policy["continue_on"] = sorted(autopilot._H4_CONTINUE_CODES)

        action, info = autopilot._auto_accept_recovery(
            policy,
            {},
            {"ok": False, "code": "check_timeout", "detail": "TimeoutExpired: dev/check.sh timed out after 900s"},
            None,
            NOW,
        )
        self.assertEqual(action, "continue_run")
        self.assertEqual(info["attempt"], 1)

        prompt = autopilot._auto_accept_continue_prompt(
            {"code": "check_timeout", "detail": "TimeoutExpired: dev/check.sh timed out after 900s"},
            1,
            3,
        )
        self.assertIn("check_timeout", prompt)
        self.assertIn("Diagnose WHY the check timed out", prompt)
        self.assertIn("dev/loome-project.json", prompt)
        self.assertIn("timed out after 900s", prompt)

        ac_prompt = autopilot._auto_continue_prompt(
            "check_timeout",
            1,
            3,
            {},
            detail="timed out after 900s",
        )
        self.assertIn("check_timeout", ac_prompt)
        self.assertIn("Diagnose WHY the check timed out", ac_prompt)

    # 4. _open_batched_regression_item deduplicates and auto-starts for auto-review repos
    def test_open_batched_regression_item_dedup_and_auto_start(self):
        dp = self.tmp / "data"
        db = data_mod.Data(dp, no_sync=True)
        db.ensure()

        # Auto-managed repo (auto_accept.enabled = True)
        auto_conf = SimpleNamespace(
            project="loome",
            delivery={
                "project": "loome",
                "repositories": {
                    "loome": {"auto_accept": {"enabled": True}},
                    "manual-repo": {"auto_accept": {"enabled": False}},
                },
            },
            path_of=lambda k: dp if k == "data" else None,
            repo=lambda name: str(self.tmp / name),
        )
        tail_a = "FAIL: test_alpha (dev.tests.test_x.TestX)\nRan 5 tests\n"
        wi1 = autopilot._open_batched_regression_item(
            auto_conf,
            db,
            repo_name="loome",
            head_sha="aaaa111122223333",
            reason="quiet_window",
            outcome="failed",
            full_cmd="sh dev/check.sh --full",
            tail=tail_a,
            state={"last_full_sha": "00001111"},
            pending_commits=["aaaa1111"],
            pending_items=["WI-1"],
        )
        self.assertIsNotNone(wi1)

        # Second failure on a different head_sha deduplicates into wi1 and refreshes summary/repro
        wi2 = autopilot._open_batched_regression_item(
            auto_conf,
            db,
            repo_name="loome",
            head_sha="bbbb444455556666",
            reason="max_wait",
            outcome="failed",
            full_cmd="sh dev/check.sh --full",
            tail=tail_a,
            state={"last_full_sha": "00001111"},
            pending_commits=["bbbb4444"],
            pending_items=["WI-2"],
        )
        self.assertEqual(wi2, wi1)

        q = work_items_mod.WorkItems(db, "loome", None, delivery_cfg=auto_conf.delivery)
        items = [i for i in q.all() if "loome" in (i.get("repos") or [])]
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["status"], "ready")
        self.assertTrue(item["auto_start"])
        self.assertIn("bbbb4444", item["summary"])
        self.assertIn("sh dev/check.sh --full", item["repro"]["evidence"])
        self.assertIn("bbbb444455556666", item["repro"]["evidence"])

        # Non-auto repo stays in intake with auto_start=False and repro populated
        wi_manual = autopilot._open_batched_regression_item(
            auto_conf,
            db,
            repo_name="manual-repo",
            head_sha="cccc777788889999",
            reason="quiet_window",
            outcome="error",
            full_cmd="pytest -q",
            tail="timeout after 300s",
            state={"last_full_sha": "00002222"},
            pending_commits=["cccc7777"],
            pending_items=[],
        )
        self.assertIsNotNone(wi_manual)
        manual_item = [i for i in q.all() if i["_id"] == wi_manual][0]
        self.assertEqual(manual_item["status"], "intake")
        self.assertFalse(manual_item["auto_start"])
        self.assertIn("pytest -q", manual_item["repro"]["evidence"])


if __name__ == "__main__":
    unittest.main()
