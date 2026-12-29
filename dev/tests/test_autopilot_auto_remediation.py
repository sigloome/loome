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

    # 5. End-to-end remoteless clone rebase_conflict -> refs/loome/rebase-base -> rebase -> _branch_ready -> _bring_back
    def test_remoteless_clone_rebase_conflict_end_to_end(self):
        repo = self.tmp / "repo-e2e"
        base_sha = _init_repo(repo)
        clone = self.tmp / "clone-e2e"
        _git(self.tmp, "clone", str(repo), str(clone))
        _git(clone, "remote", "remove", "origin")
        self.assertEqual(_git(clone, "remote").stdout.strip(), "")

        _git(clone, "checkout", "-b", "fix/e2e")
        (clone / "README.md").write_text("branch change\n", encoding="utf-8")
        _git(clone, "add", "README.md")
        _git(clone, "commit", "-m", "branch work")
        old_sha = _git(clone, "rev-parse", "HEAD").stdout.strip()

        store, row = self._make_store_and_row(repo, clone, "fix/e2e", base_sha)
        sa = autopilot._sa(row)
        ap = autopilot._ap(sa)
        self.assertIsNone(autopilot._branch_ready(row, ap))
        self.assertIsNone(autopilot._bring_back(row, ap))

        # Advance main in repo with a conflicting change on README.md
        (repo / "README.md").write_text("main conflict\n", encoding="utf-8")
        _git(repo, "add", "README.md")
        _git(repo, "commit", "-m", "main conflict")
        new_main = _git(repo, "rev-parse", "HEAD").stdout.strip()

        out: dict = {}
        changed = [
            {
                "name": "repo",
                "repo": str(repo),
                "clone": str(clone),
                "branch": "fix/e2e",
                "base": base_sha,
                "base_branch": "main",
            }
        ]
        applied = {
            "ok": False,
            "code": "rebase_conflict",
            "detail": "CONFLICT (content): Merge conflict in README.md",
            "conflicted_files": ["README.md"],
            "base_sha": new_main,
            "rebase_commit": old_sha,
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
        updated = store.get_run("run-remed-1")
        self.assertEqual(updated["status"], "queued")
        u_sa = autopilot._sa(updated)
        u_ap = autopilot._ap(u_sa)
        prompt_text = Path(u_ap["resume"]["prompt_file"]).read_text(encoding="utf-8")
        self.assertIn("git rebase refs/loome/rebase-base", prompt_text)
        self.assertNotIn("git fetch origin", prompt_text)
        self.assertIn("do NOT add git remotes", prompt_text)

        # Verify refs/loome/rebase-base exists in remoteless clone and no refs/remotes/* was created
        self.assertEqual(_git(clone, "remote").stdout.strip(), "")
        self.assertEqual(_git(clone, "for-each-ref", "--format=%(refname)", "refs/remotes").stdout.strip(), "")
        self.assertEqual(_git(clone, "rev-parse", "--verify", "refs/loome/rebase-base").stdout.strip(), new_main)

        # Worker runs `git rebase refs/loome/rebase-base` with ZERO out-of-band test fetches
        reb = subprocess.run(
            ["git", "-C", str(clone), "rebase", "refs/loome/rebase-base"],
            capture_output=True, text=True,
        )
        self.assertNotEqual(reb.returncode, 0)
        (clone / "README.md").write_text("main conflict + branch change\n", encoding="utf-8")
        _git(clone, "add", "README.md")
        subprocess.run(
            ["git", "-C", str(clone), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "rebase", "--continue"],
            env={**os.environ, "GIT_EDITOR": "true"},
            capture_output=True, text=True, check=True,
        )
        new_sha = _git(clone, "rev-parse", "HEAD").stdout.strip()

        self.assertIsNone(autopilot._branch_ready(updated, u_ap))
        self.assertIsNone(autopilot._bring_back(updated, u_ap))
        self.assertEqual(_git(repo, "rev-parse", "refs/heads/fix/e2e").stdout.strip(), new_sha)
        # refs/loome/rebase-base was cleaned up best-effort after _bring_back
        chk_clean = subprocess.run(
            ["git", "-C", str(clone), "rev-parse", "--verify", "-q", "refs/loome/rebase-base"],
            capture_output=True, text=True,
        )
        self.assertNotEqual(chk_clean.returncode, 0)

    # 6. _launch_self_apply_async scales outer spec["timeout"] above check_timeout * 2 + 1800
    def test_launch_self_apply_async_scales_outer_timeout(self):
        import json
        import self_apply as self_apply_mod

        repo = self.tmp / "repo-timeout"
        _init_repo(repo)
        fake_proc = SimpleNamespace(pid=424242)
        with (
            mock.patch.object(self_apply_mod, "_resolve_check_timeout", return_value=5400),
            mock.patch.object(autopilot, "_read_repo_main_head", return_value="deadbeef" * 5),
            mock.patch.object(autopilot.subprocess, "Popen", return_value=fake_proc),
            mock.patch.object(autopilot.liveness, "process_started_at", return_value=1.0),
            mock.patch.object(autopilot.liveness, "boot_time", return_value=1.0),
        ):
            autopilot._launch_self_apply_async(
                self.sr,
                "run-timeout-1",
                str(repo),
                "fix/timeout",
                repo_name="loome",
                now=NOW,
            )
        spec_path = autopilot.ap_dir(self.sr) / "maintenance" / "self-apply-run-timeout-1.spec.json"
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        self.assertGreaterEqual(spec["timeout"], 5400 * 2 + 1800)

    # 7. _open_batched_regression_item: fingerprint persistence, no cross-fp clobber, WorkItemError resilience
    def test_open_batched_regression_item_fingerprint_isolation_and_error_handling(self):
        dp = self.tmp / "data-fp"
        db = data_mod.Data(dp, no_sync=True)
        db.ensure()

        auto_conf = SimpleNamespace(
            project="loome",
            delivery={
                "project": "loome",
                "repositories": {
                    "loome": {"auto_accept": True},
                    "disabled-repo": {"auto_accept": False},
                },
            },
            path_of=lambda k: dp if k == "data" else None,
        )
        self.assertTrue(autopilot._is_auto_review_repo(auto_conf, "loome"))
        self.assertFalse(autopilot._is_auto_review_repo(auto_conf, "disabled-repo"))

        wi_a = autopilot._open_batched_regression_item(
            auto_conf,
            db,
            repo_name="loome",
            head_sha="aaaa111122223333",
            reason="quiet_window",
            outcome="failed",
            full_cmd="sh dev/check.sh --full",
            tail="FAIL: test_one (dev.tests.test_a.TestA)\n",
            state={"last_full_sha": "00001111"},
            pending_commits=["aaaa1111"],
            pending_items=[],
        )
        wi_b = autopilot._open_batched_regression_item(
            auto_conf,
            db,
            repo_name="loome",
            head_sha="bbbb111122223333",
            reason="quiet_window",
            outcome="failed",
            full_cmd="sh dev/check.sh --full",
            tail="FAIL: test_two (dev.tests.test_b.TestB)\n",
            state={"last_full_sha": "00001111"},
            pending_commits=["bbbb1111"],
            pending_items=[],
        )
        self.assertIsNotNone(wi_a)
        self.assertIsNotNone(wi_b)
        self.assertNotEqual(wi_a, wi_b)

        q = work_items_mod.WorkItems(db, "loome", None, delivery_cfg=auto_conf.delivery)
        by_id = {i["_id"]: i for i in q.all()}
        self.assertEqual(by_id[wi_a]["status"], "ready")
        self.assertTrue(by_id[wi_a]["auto_start"])
        self.assertTrue(by_id[wi_a].get("batched_fingerprint"))
        self.assertIn("sh dev/check.sh --full", by_id[wi_a]["repro"]["evidence"])
        self.assertEqual(by_id[wi_b]["status"], "ready")
        self.assertTrue(by_id[wi_b]["auto_start"])
        self.assertTrue(by_id[wi_b].get("batched_fingerprint"))
        self.assertNotEqual(by_id[wi_a]["batched_fingerprint"], by_id[wi_b]["batched_fingerprint"])

        # Graceful handling when q.decide raises WorkItemError
        with mock.patch.object(work_items_mod.WorkItems, "decide", side_effect=work_items_mod.WorkItemError("closed")):
            wi_c = autopilot._open_batched_regression_item(
                auto_conf,
                db,
                repo_name="loome",
                head_sha="cccc111122223333",
                reason="quiet_window",
                outcome="failed",
                full_cmd="sh dev/check.sh --full",
                tail="FAIL: test_three (dev.tests.test_c.TestC)\n",
                state={"last_full_sha": "00001111"},
                pending_commits=["cccc1111"],
                pending_items=[],
            )
        self.assertIsNotNone(wi_c)
        self.assertNotIn(wi_c, (wi_a, wi_b))

    # 8. _open_batched_regression_item files under host project_slug when it differs from repo_conf.project
    def test_open_batched_regression_item_uses_host_project_slug_over_repo_conf(self):
        dp = self.tmp / "data-host-proj"
        db = data_mod.Data(dp, no_sync=True)
        db.ensure()

        repo_conf = SimpleNamespace(
            project="loome",
            delivery={
                "project": "loome",
                "repositories": {
                    "loome": {"auto_accept": {"enabled": True}},
                },
            },
            path_of=lambda k: dp if k == "data" else None,
        )
        wi_id = autopilot._open_batched_regression_item(
            repo_conf,
            db,
            repo_name="loome",
            project_slug="workspace-proj",
            head_sha="dddd111122223333",
            reason="quiet_window",
            outcome="failed",
            full_cmd="sh dev/check.sh --full",
            tail="FAIL: test_host_proj (dev.tests.test_x.TestX)\n",
            state={"last_full_sha": "00001111"},
            pending_commits=["dddd1111"],
            pending_items=[],
        )
        self.assertIsNotNone(wi_id)

        host_q = work_items_mod.WorkItems(db, "workspace-proj", None, delivery_cfg=repo_conf.delivery)
        ready_items = host_q.list(None, None, ready=True, auto_start=True)
        self.assertEqual([i["id"] for i in ready_items], [wi_id])
        self.assertEqual(ready_items[0]["status"], "ready")
        self.assertTrue(ready_items[0]["auto_start"])
        stored = [i for i in host_q.all() if i["_id"] == wi_id]
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["project"], "workspace-proj")

        loome_q = work_items_mod.WorkItems(db, "loome", None, delivery_cfg=repo_conf.delivery)
        self.assertEqual(loome_q.list(None, None, ready=True, auto_start=True), [])

    # [WI-035a7a09] Repo branch rebased onto newer main with patch-equivalent commits
    def test_wi_035a7a09_repo_rebased_onto_newer_main_same_patch_succeeds(self):
        repo = self.tmp / "repo-rreb"
        base_sha = _init_repo(repo)
        clone = self.tmp / "clone-rreb"
        _git(self.tmp, "clone", str(repo), str(clone))
        _git(clone, "remote", "remove", "origin")
        _git(clone, "checkout", "-b", "fix/rreb")
        (clone / "feature.txt").write_text("feature line\n", encoding="utf-8")
        _git(clone, "add", "feature.txt")
        _git(clone, "commit", "-m", "feature commit")
        old_sha = _git(clone, "rev-parse", "HEAD").stdout.strip()

        _store, row = self._make_store_and_row(repo, clone, "fix/rreb", base_sha)
        ap = autopilot._ap(autopilot._sa(row))

        self.assertIsNone(autopilot._branch_ready(row, ap))
        self.assertIsNone(autopilot._bring_back(row, ap))
        self.assertEqual(ap["brought_back_shas"][str(repo)], old_sha)

        # Advance main in repo, then rebase repo's fix/rreb onto new main (clone stays untouched).
        (repo / "main_update.txt").write_text("main advance\n", encoding="utf-8")
        _git(repo, "add", "main_update.txt")
        _git(repo, "commit", "-m", "advance main")
        _git(repo, "rebase", "main", "fix/rreb")
        rebased_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
        _git(repo, "checkout", "main")
        self.assertNotEqual(rebased_sha, old_sha)

        self.assertIsNone(autopilot._branch_ready(row, ap))
        self.assertIsNone(autopilot._bring_back(row, ap))
        self.assertEqual(ap["brought_back_shas"][str(repo)], rebased_sha)
        self.assertEqual(ap["brought_back_clone_shas"][str(repo)], old_sha)
        self.assertEqual(
            _git(repo, "rev-parse", "refs/heads/fix/rreb").stdout.strip(),
            rebased_sha,
        )

        # Repeated evaluation (e.g. next tick on self_apply_busy / admission_paused) stays idempotent.
        self.assertIsNone(autopilot._branch_ready(row, ap))
        self.assertIsNone(autopilot._bring_back(row, ap))
        self.assertEqual(ap["brought_back_shas"][str(repo)], rebased_sha)
        self.assertEqual(ap["brought_back_clone_shas"][str(repo)], old_sha)

        # Legacy in-flight run without brought_back_clone_shas migrates cleanly on first call.
        legacy_ap = dict(ap)
        legacy_ap["brought_back_shas"] = {str(repo): old_sha}
        legacy_ap.pop("brought_back_clone_shas", None)
        self.assertIsNone(autopilot._branch_ready(row, legacy_ap))
        self.assertIsNone(autopilot._bring_back(row, legacy_ap))
        self.assertEqual(legacy_ap["brought_back_shas"][str(repo)], rebased_sha)
        self.assertEqual(legacy_ap["brought_back_clone_shas"][str(repo)], old_sha)
        self.assertIsNone(autopilot._branch_ready(row, legacy_ap))
        self.assertIsNone(autopilot._bring_back(row, legacy_ap))

        # Second rebase in repo (rebased_1 -> rebased_2) while clone stays at old_sha also succeeds.
        (repo / "main_update_2.txt").write_text("main advance 2\n", encoding="utf-8")
        _git(repo, "add", "main_update_2.txt")
        _git(repo, "commit", "-m", "advance main 2")
        _git(repo, "rebase", "main", "fix/rreb")
        rebased_sha_2 = _git(repo, "rev-parse", "HEAD").stdout.strip()
        _git(repo, "checkout", "main")
        self.assertNotEqual(rebased_sha_2, rebased_sha)

        self.assertIsNone(autopilot._branch_ready(row, ap))
        self.assertIsNone(autopilot._bring_back(row, ap))
        self.assertEqual(ap["brought_back_shas"][str(repo)], rebased_sha_2)
        self.assertEqual(ap["brought_back_clone_shas"][str(repo)], old_sha)
        self.assertEqual(
            _git(repo, "rev-parse", "refs/heads/fix/rreb").stdout.strip(),
            rebased_sha_2,
        )

    def test_wi_035a7a09_repo_rebased_multi_commit_succeeds(self):
        repo = self.tmp / "repo-rreb-multi"
        base_sha = _init_repo(repo)
        clone = self.tmp / "clone-rreb-multi"
        _git(self.tmp, "clone", str(repo), str(clone))
        _git(clone, "remote", "remove", "origin")
        _git(clone, "checkout", "-b", "fix/rreb-multi")
        (clone / "part1.txt").write_text("one\n", encoding="utf-8")
        _git(clone, "add", "part1.txt")
        _git(clone, "commit", "-m", "part 1")
        (clone / "part2.txt").write_text("two\n", encoding="utf-8")
        _git(clone, "add", "part2.txt")
        _git(clone, "commit", "-m", "part 2")
        old_sha = _git(clone, "rev-parse", "HEAD").stdout.strip()

        _store, row = self._make_store_and_row(repo, clone, "fix/rreb-multi", base_sha)
        ap = autopilot._ap(autopilot._sa(row))

        self.assertIsNone(autopilot._branch_ready(row, ap))
        self.assertIsNone(autopilot._bring_back(row, ap))
        self.assertEqual(ap["brought_back_shas"][str(repo)], old_sha)

        (repo / "main_update.txt").write_text("main advance\n", encoding="utf-8")
        _git(repo, "add", "main_update.txt")
        _git(repo, "commit", "-m", "advance main")
        _git(repo, "rebase", "main", "fix/rreb-multi")
        rebased_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
        _git(repo, "checkout", "main")
        self.assertNotEqual(rebased_sha, old_sha)

        self.assertIsNone(autopilot._branch_ready(row, ap))
        self.assertIsNone(autopilot._bring_back(row, ap))
        self.assertEqual(ap["brought_back_shas"][str(repo)], rebased_sha)
        self.assertEqual(
            _git(repo, "rev-parse", "refs/heads/fix/rreb-multi").stdout.strip(),
            rebased_sha,
        )

    def test_wi_035a7a09_repo_rebased_genuine_divergence_rejected(self):
        # Case A: repo branch has different commit patch -> branch_exists.
        repo_a = self.tmp / "repo-rreb-div-a"
        base_a = _init_repo(repo_a)
        clone_a = self.tmp / "clone-rreb-div-a"
        _git(self.tmp, "clone", str(repo_a), str(clone_a))
        _git(clone_a, "remote", "remove", "origin")
        _git(clone_a, "checkout", "-b", "fix/rreb-div-a")
        (clone_a / "feature.txt").write_text("impl A\n", encoding="utf-8")
        _git(clone_a, "add", "feature.txt")
        _git(clone_a, "commit", "-m", "impl A")
        old_a = _git(clone_a, "rev-parse", "HEAD").stdout.strip()

        _store_a, row_a = self._make_store_and_row(repo_a, clone_a, "fix/rreb-div-a", base_a)
        ap_a = autopilot._ap(autopilot._sa(row_a))
        self.assertIsNone(autopilot._bring_back(row_a, ap_a))
        self.assertEqual(ap_a["brought_back_shas"][str(repo_a)], old_a)

        (repo_a / "main2.txt").write_text("main2\n", encoding="utf-8")
        _git(repo_a, "add", "main2.txt")
        _git(repo_a, "commit", "-m", "main2")
        _git(repo_a, "checkout", "-B", "fix/rreb-div-a", "main")
        (repo_a / "feature.txt").write_text("impl B different\n", encoding="utf-8")
        _git(repo_a, "add", "feature.txt")
        _git(repo_a, "commit", "-m", "impl B")
        alt_sha = _git(repo_a, "rev-parse", "HEAD").stdout.strip()
        _git(repo_a, "checkout", "main")

        self.assertEqual(autopilot._branch_ready(row_a, ap_a), "branch_exists")
        self.assertEqual(autopilot._bring_back(row_a, ap_a), "branch_exists")
        self.assertEqual(
            _git(repo_a, "rev-parse", "refs/heads/fix/rreb-div-a").stdout.strip(),
            alt_sha,
        )

    def test_wi_035a7a09_clone_new_commit_after_repo_rebase_rejected(self):
        # Case B: repo branch rebased with same patch, but clone gained a new commit -> branch_exists.
        repo_b = self.tmp / "repo-rreb-div-b"
        base_b = _init_repo(repo_b)
        clone_b = self.tmp / "clone-rreb-div-b"
        _git(self.tmp, "clone", str(repo_b), str(clone_b))
        _git(clone_b, "remote", "remove", "origin")
        _git(clone_b, "checkout", "-b", "fix/rreb-div-b")
        (clone_b / "feature.txt").write_text("impl 1\n", encoding="utf-8")
        _git(clone_b, "add", "feature.txt")
        _git(clone_b, "commit", "-m", "impl 1")
        _store_b, row_b = self._make_store_and_row(repo_b, clone_b, "fix/rreb-div-b", base_b)
        ap_b = autopilot._ap(autopilot._sa(row_b))
        self.assertIsNone(autopilot._bring_back(row_b, ap_b))

        (repo_b / "main2.txt").write_text("main2\n", encoding="utf-8")
        _git(repo_b, "add", "main2.txt")
        _git(repo_b, "commit", "-m", "main2")
        _git(repo_b, "rebase", "main", "fix/rreb-div-b")
        rebased_b = _git(repo_b, "rev-parse", "HEAD").stdout.strip()
        _git(repo_b, "checkout", "main")

        (clone_b / "followup.txt").write_text("new work in clone\n", encoding="utf-8")
        _git(clone_b, "add", "followup.txt")
        _git(clone_b, "commit", "-m", "new work")

        self.assertEqual(autopilot._branch_ready(row_b, ap_b), "branch_exists")
        self.assertEqual(autopilot._bring_back(row_b, ap_b), "branch_exists")
        self.assertEqual(
            _git(repo_b, "rev-parse", "refs/heads/fix/rreb-div-b").stdout.strip(),
            rebased_b,
        )

    def test_wi_035a7a09_empty_commit_in_clone_rejected(self):
        # Case C: empty commit in clone -> fail closed (branch_exists).
        repo_c = self.tmp / "repo-rreb-div-c"
        base_c = _init_repo(repo_c)
        clone_c = self.tmp / "clone-rreb-div-c"
        _git(self.tmp, "clone", str(repo_c), str(clone_c))
        _git(clone_c, "remote", "remove", "origin")
        _git(clone_c, "checkout", "-b", "fix/rreb-div-c")
        (clone_c / "feature.txt").write_text("impl 1\n", encoding="utf-8")
        _git(clone_c, "add", "feature.txt")
        _git(clone_c, "commit", "-m", "impl 1")
        _git(clone_c, "commit", "--allow-empty", "-m", "empty marker")
        _store_c, row_c = self._make_store_and_row(repo_c, clone_c, "fix/rreb-div-c", base_c)
        ap_c = autopilot._ap(autopilot._sa(row_c))
        self.assertIsNone(autopilot._bring_back(row_c, ap_c))

        (repo_c / "main2.txt").write_text("main2\n", encoding="utf-8")
        _git(repo_c, "add", "main2.txt")
        _git(repo_c, "commit", "-m", "main2")
        _git(repo_c, "rebase", "main", "fix/rreb-div-c")
        _git(repo_c, "checkout", "main")

        self.assertEqual(autopilot._branch_ready(row_c, ap_c), "branch_exists")
        self.assertEqual(autopilot._bring_back(row_c, ap_c), "branch_exists")

    def test_wi_035a7a09_extra_revert_or_merge_commit_in_repo_rejected(self):
        # Extra external commit on repo branch (without rebase) -> branch_exists.
        repo = self.tmp / "repo-rreb-extra"
        base_sha = _init_repo(repo)
        clone = self.tmp / "clone-rreb-extra"
        _git(self.tmp, "clone", str(repo), str(clone))
        _git(clone, "remote", "remove", "origin")
        _git(clone, "checkout", "-b", "fix/rreb-extra")
        (clone / "feature.txt").write_text("impl 1\n", encoding="utf-8")
        _git(clone, "add", "feature.txt")
        _git(clone, "commit", "-m", "impl 1")
        _store, row = self._make_store_and_row(repo, clone, "fix/rreb-extra", base_sha)
        ap = autopilot._ap(autopilot._sa(row))
        self.assertIsNone(autopilot._bring_back(row, ap))

        _git(repo, "checkout", "fix/rreb-extra")
        (repo / "external.txt").write_text("external\n", encoding="utf-8")
        _git(repo, "add", "external.txt")
        _git(repo, "commit", "-m", "external extra commit")
        _git(repo, "checkout", "main")
        self.assertEqual(autopilot._branch_ready(row, ap), "branch_exists")
        self.assertEqual(autopilot._bring_back(row, ap), "branch_exists")

        # Revert commit on repo branch -> branch_exists.
        _git(repo, "checkout", "fix/rreb-extra")
        _git(repo, "revert", "--no-edit", "HEAD")
        _git(repo, "checkout", "main")
        self.assertEqual(autopilot._branch_ready(row, ap), "branch_exists")
        self.assertEqual(autopilot._bring_back(row, ap), "branch_exists")

        # Merge commit on repo branch -> branch_exists.
        (repo / "main_m.txt").write_text("main merge\n", encoding="utf-8")
        _git(repo, "add", "main_m.txt")
        _git(repo, "commit", "-m", "main merge commit")
        _git(repo, "checkout", "fix/rreb-extra")
        _git(repo, "reset", "--hard", ap["brought_back_shas"][str(repo)])
        _git(repo, "merge", "--no-edit", "main")
        _git(repo, "checkout", "main")
        self.assertEqual(autopilot._branch_ready(row, ap), "branch_exists")
        self.assertEqual(autopilot._bring_back(row, ap), "branch_exists")

    def test_wi_035a7a09_diff_config_skew_and_non_main_base_branch_succeed(self):
        repo = self.tmp / "repo-rreb-dev"
        base_sha = _init_repo(repo, branch="develop")
        clone = self.tmp / "clone-rreb-dev"
        _git(self.tmp, "clone", str(repo), str(clone))
        _git(clone, "remote", "remove", "origin")
        _git(clone, "checkout", "-b", "fix/rreb-dev")
        (clone / "feature.txt").write_text("line1\nline2\nline3\n", encoding="utf-8")
        _git(clone, "add", "feature.txt")
        _git(clone, "commit", "-m", "feat dev")
        old_sha = _git(clone, "rev-parse", "HEAD").stdout.strip()

        _store, row = self._make_store_and_row(repo, clone, "fix/rreb-dev", base_sha)
        sa = autopilot._sa(row)
        ap = autopilot._ap(sa)
        ap["base_branch"] = "develop"
        ap["repos"][0]["base_branch"] = "develop"
        self.assertIsNone(autopilot._bring_back(row, ap))

        # Skew repo-local diff settings and add a stale `main` branch pointing at base_sha.
        _git(repo, "config", "diff.noprefix", "true")
        _git(repo, "config", "diff.algorithm", "histogram")
        _git(repo, "branch", "main", base_sha)

        (repo / "develop_adv.txt").write_text("adv\n", encoding="utf-8")
        _git(repo, "add", "develop_adv.txt")
        _git(repo, "commit", "-m", "advance develop")
        _git(repo, "rebase", "develop", "fix/rreb-dev")
        rebased_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
        _git(repo, "checkout", "develop")

        self.assertIsNone(autopilot._branch_ready(row, ap))
        self.assertIsNone(autopilot._bring_back(row, ap))
        self.assertEqual(ap["brought_back_shas"][str(repo)], rebased_sha)
        self.assertEqual(ap["brought_back_clone_shas"][str(repo)], old_sha)

    def test_wi_035a7a09_backward_reset_in_clone_rejected(self):
        repo = self.tmp / "repo-rreb-reset"
        base_sha = _init_repo(repo)
        clone = self.tmp / "clone-rreb-reset"
        _git(self.tmp, "clone", str(repo), str(clone))
        _git(clone, "remote", "remove", "origin")
        _git(clone, "checkout", "-b", "fix/rreb-reset")
        (clone / "c1.txt").write_text("c1\n", encoding="utf-8")
        _git(clone, "add", "c1.txt")
        _git(clone, "commit", "-m", "c1")
        c1_sha = _git(clone, "rev-parse", "HEAD").stdout.strip()
        (clone / "c2.txt").write_text("c2\n", encoding="utf-8")
        _git(clone, "add", "c2.txt")
        _git(clone, "commit", "-m", "c2")

        _store, row = self._make_store_and_row(repo, clone, "fix/rreb-reset", base_sha)
        ap = autopilot._ap(autopilot._sa(row))
        self.assertIsNone(autopilot._bring_back(row, ap))

        (repo / "main2.txt").write_text("main2\n", encoding="utf-8")
        _git(repo, "add", "main2.txt")
        _git(repo, "commit", "-m", "main2")
        _git(repo, "rebase", "main", "fix/rreb-reset")
        _git(repo, "checkout", "main")

        _git(clone, "reset", "--hard", c1_sha)
        self.assertEqual(autopilot._branch_ready(row, ap), "branch_exists")
        self.assertEqual(autopilot._bring_back(row, ap), "branch_exists")

    def test_wi_035a7a09_whitespace_indentation_change_rejected(self):
        # Python indentation change in repo's rebased commit must NOT match (--verbatim).
        repo = self.tmp / "repo-rreb-ws"
        _init_repo(repo)
        (repo / "guard.py").write_text("def run(ok):\n    pass\n", encoding="utf-8")
        _git(repo, "add", "guard.py")
        _git(repo, "commit", "-m", "add guard.py")
        base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

        clone = self.tmp / "clone-rreb-ws"
        _git(self.tmp, "clone", str(repo), str(clone))
        _git(clone, "remote", "remove", "origin")
        _git(clone, "checkout", "-b", "fix/rreb-ws")
        (clone / "guard.py").write_text(
            "def run(ok):\n    if ok:\n        action()\n", encoding="utf-8"
        )
        _git(clone, "add", "guard.py")
        _git(clone, "commit", "-m", "guard action")

        _store, row = self._make_store_and_row(repo, clone, "fix/rreb-ws", base_sha)
        ap = autopilot._ap(autopilot._sa(row))
        self.assertIsNone(autopilot._bring_back(row, ap))

        (repo / "main2.txt").write_text("main2\n", encoding="utf-8")
        _git(repo, "add", "main2.txt")
        _git(repo, "commit", "-m", "main2")
        _git(repo, "checkout", "-B", "fix/rreb-ws", "main")
        (repo / "guard.py").write_text(
            "def run(ok):\n    if ok:\n    action()\n", encoding="utf-8"
        )
        _git(repo, "add", "guard.py")
        _git(repo, "commit", "-m", "guard action")
        _git(repo, "checkout", "main")

        self.assertEqual(autopilot._branch_ready(row, ap), "branch_exists")
        self.assertEqual(autopilot._bring_back(row, ap), "branch_exists")

    def test_wi_035a7a09_rebased_onto_wrong_base_branch_rejected(self):
        # Run targets base_branch="develop", but repo branch was rebased onto `main`
        # carrying extra unrelated commits from `main` -> must return branch_exists.
        repo = self.tmp / "repo-rreb-wrong-base"
        base_sha = _init_repo(repo, branch="develop")
        _git(repo, "branch", "main", base_sha)

        clone = self.tmp / "clone-rreb-wrong-base"
        _git(self.tmp, "clone", str(repo), str(clone))
        _git(clone, "remote", "remove", "origin")
        _git(clone, "checkout", "-b", "fix/rreb-wb")
        (clone / "feature.txt").write_text("feat\n", encoding="utf-8")
        _git(clone, "add", "feature.txt")
        _git(clone, "commit", "-m", "feat")

        _store, row = self._make_store_and_row(repo, clone, "fix/rreb-wb", base_sha)
        ap = autopilot._ap(autopilot._sa(row))
        ap["base_branch"] = "develop"
        ap["repos"][0]["base_branch"] = "develop"
        self.assertIsNone(autopilot._bring_back(row, ap))

        _git(repo, "checkout", "main")
        (repo / "unrelated_on_main.txt").write_text("extra\n", encoding="utf-8")
        _git(repo, "add", "unrelated_on_main.txt")
        _git(repo, "commit", "-m", "unrelated main commit")
        _git(repo, "rebase", "main", "fix/rreb-wb")
        _git(repo, "checkout", "develop")

        self.assertEqual(autopilot._branch_ready(row, ap), "branch_exists")
        self.assertEqual(autopilot._bring_back(row, ap), "branch_exists")

    def test_wi_035a7a09_missing_brought_back_shas_and_older_base_rejected(self):
        # (a) Missing brought_back_shas[repo] -> must reject even if patch-equivalent.
        repo_a = self.tmp / "repo-rreb-noback"
        base_a = _init_repo(repo_a)
        clone_a = self.tmp / "clone-rreb-noback"
        _git(self.tmp, "clone", str(repo_a), str(clone_a))
        _git(clone_a, "remote", "remove", "origin")
        _git(clone_a, "checkout", "-b", "fix/rreb-noback")
        (clone_a / "feature.txt").write_text("same patch\n", encoding="utf-8")
        _git(clone_a, "add", "feature.txt")
        _git(clone_a, "commit", "-m", "same patch")

        _store_a, row_a = self._make_store_and_row(repo_a, clone_a, "fix/rreb-noback", base_a)
        ap_a = autopilot._ap(autopilot._sa(row_a))
        (repo_a / "main2.txt").write_text("main2\n", encoding="utf-8")
        _git(repo_a, "add", "main2.txt")
        _git(repo_a, "commit", "-m", "main2")
        _git(repo_a, "checkout", "-b", "fix/rreb-noback", "main")
        (repo_a / "feature.txt").write_text("same patch\n", encoding="utf-8")
        _git(repo_a, "add", "feature.txt")
        _git(repo_a, "commit", "-m", "same patch")
        _git(repo_a, "checkout", "main")

        self.assertNotIn("brought_back_shas", ap_a)
        self.assertEqual(autopilot._branch_ready(row_a, ap_a), "branch_exists")
        self.assertEqual(autopilot._bring_back(row_a, ap_a), "branch_exists")

        # (b) Repo branch rebased onto a commit strictly older than `base` -> must reject.
        repo_b = self.tmp / "repo-rreb-older"
        older_sha = _init_repo(repo_b)
        (repo_b / "base_commit.txt").write_text("base\n", encoding="utf-8")
        _git(repo_b, "add", "base_commit.txt")
        _git(repo_b, "commit", "-m", "base commit")
        base_b = _git(repo_b, "rev-parse", "HEAD").stdout.strip()

        clone_b = self.tmp / "clone-rreb-older"
        _git(self.tmp, "clone", str(repo_b), str(clone_b))
        _git(clone_b, "remote", "remove", "origin")
        _git(clone_b, "checkout", "-b", "fix/rreb-older")
        (clone_b / "feature.txt").write_text("feat\n", encoding="utf-8")
        _git(clone_b, "add", "feature.txt")
        _git(clone_b, "commit", "-m", "feat")

        store_b = RunStore(quota_runs.db_path(self.sr))
        run_id_b = "run-remed-older"
        sa_b = {
            "cwd": str(clone_b),
            "autopilot": {
                "base": base_b,
                "base_branch": "main",
                "outcome": {"outcome": "done", "needs": [], "left": []},
                "repos": [
                    {
                        "name": "repo",
                        "repo": str(repo_b),
                        "clone": str(clone_b),
                        "branch": "fix/rreb-older",
                        "base": base_b,
                        "base_branch": "main",
                    }
                ],
            },
        }
        store_b.create_run(
            run_id_b,
            kind="background",
            status="ready",
            work_item_ref="WI-035a7a09",
            worktree=str(clone_b),
            branch="fix/rreb-older",
            start_args=sa_b,
            session_id="sess-older",
        )
        row_b = store_b.get_run(run_id_b)
        ap_b = autopilot._ap(autopilot._sa(row_b))
        self.assertIsNone(autopilot._bring_back(row_b, ap_b))

        _git(repo_b, "checkout", "-B", "fix/rreb-older", older_sha)
        (repo_b / "feature.txt").write_text("feat\n", encoding="utf-8")
        _git(repo_b, "add", "feature.txt")
        _git(repo_b, "commit", "-m", "feat")
        _git(repo_b, "checkout", "main")

        self.assertEqual(autopilot._branch_ready(row_b, ap_b), "branch_exists")
        self.assertEqual(autopilot._bring_back(row_b, ap_b), "branch_exists")

    def test_wi_035a7a09_unset_base_branch_uses_origin_head_strictly(self):
        # With base_branch=None and origin/HEAD -> origin/develop:
        # valid rebase onto develop succeeds, rebase onto main with extra commits fails closed.
        repo = self.tmp / "repo-rreb-ohead"
        base_sha = _init_repo(repo, branch="develop")
        _git(repo, "branch", "main", base_sha)
        _git(repo, "update-ref", "refs/remotes/origin/develop", base_sha)
        _git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/develop")

        clone = self.tmp / "clone-rreb-ohead"
        _git(self.tmp, "clone", str(repo), str(clone))
        _git(clone, "remote", "remove", "origin")
        _git(clone, "checkout", "-b", "fix/rreb-ohead")
        (clone / "feature.txt").write_text("feat\n", encoding="utf-8")
        _git(clone, "add", "feature.txt")
        _git(clone, "commit", "-m", "feat")
        old_sha = _git(clone, "rev-parse", "HEAD").stdout.strip()

        _store, row = self._make_store_and_row(repo, clone, "fix/rreb-ohead", base_sha)
        ap = autopilot._ap(autopilot._sa(row))
        ap.pop("base_branch", None)
        ap["repos"][0].pop("base_branch", None)
        self.assertIsNone(autopilot._bring_back(row, ap))

        # Rebase onto develop -> succeeds.
        (repo / "dev_adv.txt").write_text("dev adv\n", encoding="utf-8")
        _git(repo, "add", "dev_adv.txt")
        _git(repo, "commit", "-m", "dev adv")
        dev_adv_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
        _git(repo, "update-ref", "refs/remotes/origin/develop", dev_adv_sha)
        _git(repo, "rebase", "develop", "fix/rreb-ohead")
        rebased_dev_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
        _git(repo, "checkout", "develop")

        self.assertIsNone(autopilot._branch_ready(row, ap))
        self.assertIsNone(autopilot._bring_back(row, ap))
        self.assertEqual(ap["brought_back_shas"][str(repo)], rebased_dev_sha)
        self.assertEqual(ap["brought_back_clone_shas"][str(repo)], old_sha)

        # Now rebase onto `main` carrying unrelated commit -> must fail closed with branch_exists.
        _git(repo, "checkout", "main")
        (repo / "main_extra.txt").write_text("extra\n", encoding="utf-8")
        _git(repo, "add", "main_extra.txt")
        _git(repo, "commit", "-m", "main extra")
        _git(repo, "checkout", "-B", "fix/rreb-ohead", old_sha)
        _git(repo, "rebase", "main", "fix/rreb-ohead")
        _git(repo, "checkout", "develop")

        self.assertEqual(autopilot._branch_ready(row, ap), "branch_exists")
        self.assertEqual(autopilot._bring_back(row, ap), "branch_exists")

    def test_wi_035a7a09_extended_header_changes_rejected(self):
        # Commits with the same text hunk plus a rename, mode change, empty file add,
        # or regular-file-to-symlink swap must all fail closed with branch_exists.
        cases = ("rename", "mode", "empty_file", "symlink_swap")
        for idx, kind in enumerate(cases):
            with self.subTest(kind=kind):
                repo = self.tmp / f"repo-rreb-hdr-{kind}"
                _init_repo(repo)
                (repo / "keep.txt").write_text("base\n", encoding="utf-8")
                (repo / "target.txt").write_text("target", encoding="utf-8")
                _git(repo, "add", "keep.txt", "target.txt")
                _git(repo, "commit", "-m", "setup")
                base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

                clone = self.tmp / f"clone-rreb-hdr-{kind}"
                _git(self.tmp, "clone", str(repo), str(clone))
                _git(clone, "remote", "remove", "origin")
                branch = f"fix/rreb-hdr-{kind}"
                _git(clone, "checkout", "-b", branch)
                (clone / "feature.txt").write_text("same hunk\n", encoding="utf-8")
                if kind == "symlink_swap":
                    (clone / "link_or_file").write_text("target", encoding="utf-8")
                    _git(clone, "add", "feature.txt", "link_or_file")
                else:
                    _git(clone, "add", "feature.txt")
                _git(clone, "commit", "-m", "feature")

                store = RunStore(quota_runs.db_path(self.sr))
                run_id = f"run-remed-hdr-{idx}"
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
                    work_item_ref="WI-035a7a09",
                    worktree=str(clone),
                    branch=branch,
                    start_args=sa,
                    session_id=f"sess-hdr-{idx}",
                )
                row = store.get_run(run_id)
                ap = autopilot._ap(autopilot._sa(row))
                self.assertIsNone(autopilot._bring_back(row, ap))

                (repo / "main_adv.txt").write_text("adv\n", encoding="utf-8")
                _git(repo, "add", "main_adv.txt")
                _git(repo, "commit", "-m", "adv")
                _git(repo, "checkout", "-B", branch, "main")
                (repo / "feature.txt").write_text("same hunk\n", encoding="utf-8")
                _git(repo, "add", "feature.txt")
                if kind == "rename":
                    _git(repo, "mv", "keep.txt", "renamed.txt")
                elif kind == "mode":
                    os.chmod(repo / "keep.txt", 0o755)
                    _git(repo, "add", "keep.txt")
                elif kind == "empty_file":
                    (repo / "empty.txt").write_text("", encoding="utf-8")
                    _git(repo, "add", "empty.txt")
                elif kind == "symlink_swap":
                    os.symlink("target", repo / "link_or_file")
                    _git(repo, "add", "link_or_file")
                _git(repo, "commit", "-m", "feature")
                _git(repo, "checkout", "main")

                self.assertEqual(autopilot._branch_ready(row, ap), "branch_exists")
                self.assertEqual(autopilot._bring_back(row, ap), "branch_exists")


class H6BranchExistsAndStrandedRecoveryTests(unittest.TestCase):
    """Regression tests for H6 `branch_exists` resolve-and-merge and stranded `ready`+`settled` recovery."""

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

    def _setup_diverged_branch(self, branch: str = "feat/conflict") -> tuple[Path, Path, str, str, str]:
        repo = self.tmp / "repo"
        base_sha = _init_repo(repo)
        clone = self.sr / "autopilot" / "worktrees" / "run-h6"
        clone.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "clone", "-q", "--local", "--no-hardlinks", str(repo), str(clone)],
            check=True,
        )
        _git(clone, "remote", "remove", "origin")
        _git(clone, "checkout", "-b", branch, base_sha)
        (clone / "clone_work.txt").write_text("from clone\n", encoding="utf-8")
        _git(clone, "add", "clone_work.txt")
        _git(clone, "commit", "-m", "clone commit")
        clone_sha = _git(clone, "rev-parse", "HEAD").stdout.strip()

        _git(repo, "checkout", "-b", branch, base_sha)
        (repo / "repo_work.txt").write_text("from repo\n", encoding="utf-8")
        _git(repo, "add", "repo_work.txt")
        _git(repo, "commit", "-m", "repo commit")
        have_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
        _git(repo, "checkout", "main")
        return repo, clone, base_sha, clone_sha, have_sha

    def _create_manual_branch_exists_run(
        self, repo: Path, clone: Path, branch: str, base_sha: str, run_id: str = "run-h6-1",
    ) -> tuple[RunStore, dict, dict]:
        store = RunStore(quota_runs.db_path(self.sr))
        sa = {
            "cwd": str(clone),
            "autopilot": {
                "repo": str(repo),
                "base": base_sha,
                "base_branch": "main",
                "item": {"id": "WI-h6", "title": "H6 test", "repos": ["loome"]},
                "repos": [{"name": "loome", "repo": str(repo), "clone": str(clone), "branch": branch, "base": base_sha}],
            },
        }
        store.create_run(
            run_id,
            kind="background",
            status="manual",
            work_item_ref="WI-h6",
            worktree=str(clone),
            branch=branch,
            start_args=sa,
            session_id="sess-h6-1",
            error_code="branch_exists",
            error_detail="branch_exists",
        )
        items = autopilot._Items(self.sr, {}, NOW)
        row = store.get_run(run_id)
        h6_item = items.h6(row, "branch_exists")
        sa_cur = autopilot._sa(row)
        ap_cur = autopilot._ap(sa_cur)
        ap_cur["items"] = [h6_item["id"]]
        store.set_fields(run_id, start_args=sa_cur)
        return store, store.get_run(run_id), h6_item

    def test_h6_branch_exists_offers_resolve_and_merge_as_recommended(self) -> None:
        repo, clone, base_sha, _clone_sha, _have_sha = self._setup_diverged_branch()
        _store, _row, h6_item = self._create_manual_branch_exists_run(repo, clone, "feat/conflict", base_sha)

        self.assertEqual(h6_item["recommended"], autopilot.RESOLVE_AND_MERGE)
        self.assertEqual(h6_item["choices"][0], autopilot.RESOLVE_AND_MERGE)
        self.assertIn(autopilot.KEEP_FOLDER, h6_item["choices"])
        self.assertIn(autopilot.SAVE_AND_REMOVE, h6_item["choices"])
        self.assertIn("refs/loome/existing-branch", h6_item["body"])

    def test_h6_resolve_and_merge_fetches_ref_and_authorizes_bring_back(self) -> None:
        from core.handoff import hitl

        repo, clone, base_sha, _clone_sha, have_sha = self._setup_diverged_branch()
        store, row, h6_item = self._create_manual_branch_exists_run(repo, clone, "feat/conflict", base_sha)

        hitl.answer(self.sr, h6_item["id"], choice=autopilot.RESOLVE_AND_MERGE, by="owner")
        items = autopilot._Items(self.sr, {}, NOW)
        out = {"manual": [], "answered": [], "warnings": []}
        autopilot._answered_questions(self.sr, store, items, out)

        after = store.get_run(row["run_id"])
        self.assertEqual(after["status"], "queued")
        ap = autopilot._ap(autopilot._sa(after))
        self.assertTrue(ap.get("allow_rebase_update"))
        self.assertEqual(ap["brought_back_shas"][str(repo)], have_sha)
        self.assertEqual(ap["resume"]["reason"], "resolve_branch_exists")
        prompt_text = Path(ap["resume"]["prompt_file"]).read_text(encoding="utf-8")
        self.assertIn("refs/loome/existing-branch", prompt_text)

        # Verify ref was fetched into remoteless clone without creating any refs/remotes/*
        fetched_sha = _git(clone, "rev-parse", "refs/loome/existing-branch").stdout.strip()
        self.assertEqual(fetched_sha, have_sha)
        remotes = _git(clone, "for-each-ref", "refs/remotes").stdout.strip()
        self.assertEqual(remotes, "")

        # Simulate agent reconciling and committing a superset commit.
        (clone / "reconciled.txt").write_text("superset\n", encoding="utf-8")
        _git(clone, "add", "reconciled.txt")
        _git(clone, "commit", "-m", "reconciled")
        new_head = _git(clone, "rev-parse", "HEAD").stdout.strip()

        self.assertIsNone(autopilot._bring_back(after, ap))
        self.assertEqual(_git(repo, "rev-parse", "refs/heads/feat/conflict").stdout.strip(), new_head)
        backup_ref = f"{autopilot.SAVED_PREFIX}rebase-{autopilot._slug(row['run_id'])}-{have_sha[:8]}"
        self.assertEqual(_git(repo, "rev-parse", backup_ref).stdout.strip(), have_sha)
        self.assertNotIn("allow_rebase_update", ap)
        # Existing-branch helper ref should be cleaned up inside the clone.
        chk = subprocess.run(
            ["git", "-C", str(clone), "rev-parse", "--verify", "-q", "refs/loome/existing-branch"],
            capture_output=True, text=True,
        )
        self.assertNotEqual(chk.returncode, 0)

    def test_h6_resolve_and_merge_fails_closed_if_branch_moved(self) -> None:
        from core.handoff import hitl

        repo, clone, base_sha, _clone_sha, have_sha = self._setup_diverged_branch()
        store, row, h6_item = self._create_manual_branch_exists_run(repo, clone, "feat/conflict", base_sha)

        hitl.answer(self.sr, h6_item["id"], choice=autopilot.RESOLVE_AND_MERGE, by="owner")
        items = autopilot._Items(self.sr, {}, NOW)
        out = {"manual": [], "answered": [], "warnings": []}
        autopilot._answered_questions(self.sr, store, items, out)

        # Someone else moves refs/heads/feat/conflict in the real repo.
        _git(repo, "checkout", "feat/conflict")
        (repo / "external.txt").write_text("moved externally\n", encoding="utf-8")
        _git(repo, "add", "external.txt")
        _git(repo, "commit", "-m", "external move")
        moved_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
        _git(repo, "checkout", "main")
        self.assertNotEqual(moved_sha, have_sha)

        after = store.get_run(row["run_id"])
        ap = autopilot._ap(autopilot._sa(after))
        self.assertEqual(autopilot._bring_back(after, ap), "branch_exists")
        self.assertEqual(_git(repo, "rev-parse", "refs/heads/feat/conflict").stdout.strip(), moved_sha)

    def _setup_stranded_run(
        self, branch: str = "feat/stranded", run_id: str = "run-stranded-1", wi_status: str = "in_progress",
    ) -> tuple[RunStore, Path, str, str, object]:
        repo = self.tmp / f"repo_{run_id}"
        base_sha = _init_repo(repo)
        _git(repo, "checkout", "-b", branch, base_sha)
        (repo / "stranded.txt").write_text("work\n", encoding="utf-8")
        _git(repo, "add", "stranded.txt")
        _git(repo, "commit", "-m", "stranded commit")
        branch_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
        _git(repo, "checkout", "main")

        # Removed worktree path (does not exist on disk).
        gone_wt = self.sr / "autopilot" / "worktrees" / run_id
        orig_prompt = self.sr / "autopilot" / "prompts" / f"{run_id}.txt"
        orig_prompt.parent.mkdir(parents=True, exist_ok=True)
        orig_prompt.write_text("Original task prompt for stranded recovery\n", encoding="utf-8")
        store = RunStore(quota_runs.db_path(self.sr))
        sa = {
            "cwd": str(gone_wt),
            "prompt_file": str(orig_prompt),
            "directory_id": [1, 2],
            "autopilot": {
                "repo": str(repo),
                "base": base_sha,
                "base_branch": "main",
                "processed": "ready",
                "phase": "settled",
                "cleaned": True,
                "orig_prompt_file": str(orig_prompt),
                "item": {"id": "WI-stranded", "title": "Stranded item", "repos": ["loome"]},
                "brought_back_entries": [
                    {"name": "loome", "repo": str(repo), "branch": branch, "base": base_sha, "base_branch": "main"},
                ],
                "repos": [{"name": "loome", "repo": str(repo), "clone": str(gone_wt), "branch": branch, "base": base_sha}],
            },
        }
        store.create_run(
            run_id,
            kind="background",
            status="ready",
            work_item_ref="WI-stranded",
            worktree=str(gone_wt),
            branch=branch,
            start_args=sa,
            session_id="sess-stranded-1",
        )
        db = lambda ref: {"work_item_ref": ref, "work_item_status": wi_status} if ref == "WI-stranded" else None
        return store, repo, base_sha, branch_sha, db

    def test_stranded_ready_settled_recovery_applies_branch(self) -> None:
        store, repo, _base_sha, _branch_sha, db = self._setup_stranded_run()
        aa_policy = {**delivery_config.AUTO_ACCEPT_DEFAULTS, "enabled": True, "max_retries": 3}
        calls: list[tuple[str, str]] = []

        def fake_self_apply(r: str, b: str) -> dict:
            calls.append((r, b))
            return {"ok": True, "sha": "deadbeef1234", "review": "reviews/r1.md"}

        items = autopilot._Items(self.sr, {}, NOW)
        out = {"applied": [], "warnings": [], "auto_continued": [], "items_opened": []}
        with mock.patch.object(autopilot, "_auto_accept_policy", return_value=aa_policy):
            autopilot._recover_stranded_ready_runs(
                self.sr, store, items, {}, out, NOW,
                self_apply=fake_self_apply, ready_reconcile_db=db,
            )

        self.assertEqual(calls, [(str(repo), "feat/stranded")])
        after = store.get_run("run-stranded-1")
        ap = autopilot._ap(autopilot._sa(after))
        self.assertEqual(ap.get("applied"), "deadbeef1234")
        self.assertEqual(ap.get("stranded_recovery_attempts"), 1)
        self.assertEqual(len(out["applied"]), 1)

    def test_stranded_ready_settled_recovery_recreates_worktree_on_review_must_fix(self) -> None:
        store, repo, _base_sha, branch_sha, db = self._setup_stranded_run()
        aa_policy = {**delivery_config.AUTO_ACCEPT_DEFAULTS, "enabled": True, "max_retries": 3}

        def fake_self_apply(_r: str, _b: str) -> dict:
            return {"ok": False, "code": "review_must_fix", "detail": "Fix bug X"}

        items = autopilot._Items(self.sr, {}, NOW)
        out = {"applied": [], "warnings": [], "auto_continued": [], "items_opened": []}
        with mock.patch.object(autopilot, "_auto_accept_policy", return_value=aa_policy):
            autopilot._recover_stranded_ready_runs(
                self.sr, store, items, {}, out, NOW,
                self_apply=fake_self_apply, ready_reconcile_db=db,
            )

        after = store.get_run("run-stranded-1")
        self.assertEqual(after["status"], "queued")
        self.assertIsNone(after["session_id"])
        wt = Path(after["worktree"])
        self.assertTrue(wt.is_dir())
        self.assertEqual(_git(wt, "rev-parse", "HEAD").stdout.strip(), branch_sha)
        self.assertEqual(_git(wt, "for-each-ref", "refs/remotes").stdout.strip(), "")
        self.assertIsNone(autopilot._head_code(after))
        sa_after = autopilot._sa(after)
        self.assertEqual(sa_after["directory_id"], autopilot._directory_id(wt))
        ap = autopilot._ap(sa_after)
        self.assertEqual(ap["brought_back_shas"][str(repo)], branch_sha)
        self.assertEqual(ap["resume"]["reason"], "restart")
        self.assertTrue(ap["resume"].get("auto_continue"))
        self.assertEqual(ap["stranded_recovery_attempts"], 1)

    def test_stranded_ready_settled_recovery_recreates_worktree_and_rebase_base_on_rebase_conflict(self) -> None:
        store, repo, _base_sha, branch_sha, db = self._setup_stranded_run()
        # Advance main so rebase-base differs from branch base.
        (repo / "main_new.txt").write_text("main\n", encoding="utf-8")
        _git(repo, "add", "main_new.txt")
        _git(repo, "commit", "-m", "advance main")
        main_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

        aa_policy = {**delivery_config.AUTO_ACCEPT_DEFAULTS, "enabled": True, "max_retries": 3}

        def fake_self_apply(_r: str, _b: str) -> dict:
            return {"ok": False, "code": "rebase_conflict", "detail": "conflict", "base_sha": main_sha}

        items = autopilot._Items(self.sr, {}, NOW)
        out = {"applied": [], "warnings": [], "auto_continued": [], "items_opened": []}
        with mock.patch.object(autopilot, "_auto_accept_policy", return_value=aa_policy):
            autopilot._recover_stranded_ready_runs(
                self.sr, store, items, {}, out, NOW,
                self_apply=fake_self_apply, ready_reconcile_db=db,
            )

        after = store.get_run("run-stranded-1")
        self.assertEqual(after["status"], "queued")
        self.assertIsNone(after["session_id"])
        wt = Path(after["worktree"])
        self.assertTrue(wt.is_dir())
        self.assertEqual(_git(wt, "rev-parse", "refs/loome/rebase-base").stdout.strip(), main_sha)
        self.assertIsNone(autopilot._head_code(after))
        ap = autopilot._ap(autopilot._sa(after))
        self.assertEqual(ap["brought_back_shas"][str(repo)], branch_sha)
        self.assertTrue(ap.get("allow_rebase_update"))
        self.assertEqual(ap["last_continue_reason"], "rebase_conflict")
        self.assertEqual(ap["resume"]["reason"], "restart")
        self.assertTrue(ap["resume"].get("auto_continue"))

    def test_stranded_ready_settled_recovery_skips_open_hitl_and_exhausted_budget(self) -> None:
        from core.handoff import hitl

        store, _repo, _base_sha, _branch_sha, db = self._setup_stranded_run()
        aa_policy = {**delivery_config.AUTO_ACCEPT_DEFAULTS, "enabled": True, "max_retries": 3}
        calls: list[tuple[str, str]] = []

        def fake_self_apply(r: str, b: str) -> dict:
            calls.append((r, b))
            return {"ok": False, "code": "check_failed", "detail": "boom"}

        # 1. Open HITL for run -> must skip.
        opened_hitl = hitl.open_item(
            self.sr, hitl_type="permission_admin", title="Wait", body="open",
            choices=["ok"], recommended="ok", urgency="normal",
            admission_class="human_reply", work_item_id="WI-stranded", questions=[{"question": "Wait?"}],
            origin={"kind": "run", "mode": "question", "run_id": "run-stranded-1"},
            gate="H6", now=NOW,
        )
        items = autopilot._Items(self.sr, {}, NOW)
        out = {"applied": [], "warnings": [], "auto_continued": [], "items_opened": []}
        with mock.patch.object(autopilot, "_auto_accept_policy", return_value=aa_policy):
            autopilot._recover_stranded_ready_runs(
                self.sr, store, items, {}, out, NOW,
                self_apply=fake_self_apply, ready_reconcile_db=db,
            )
        self.assertEqual(calls, [])

        # 2. Close HITL, exhaust retry budget -> opens H4 and does not retry again.
        hitl.close_item(self.sr, opened_hitl["id"], reason="done", by="owner", now=NOW)
        row = store.get_run("run-stranded-1")
        sa = autopilot._sa(row)
        ap = autopilot._ap(sa)
        ap["stranded_recovery_attempts"] = autopilot.STRANDED_RECOVERY_MAX_ATTEMPTS
        ap["stranded_recovery_last_at"] = autopilot._iso(NOW - dt.timedelta(seconds=autopilot.STRANDED_RECOVERY_COOLDOWN_S + 10))
        store.set_fields("run-stranded-1", start_args=sa)

        with mock.patch.object(autopilot, "_auto_accept_policy", return_value=aa_policy):
            autopilot._recover_stranded_ready_runs(
                self.sr, store, items, {}, out, NOW,
                self_apply=fake_self_apply, ready_reconcile_db=db,
            )
        self.assertEqual(calls, [])
        after = store.get_run("run-stranded-1")
        ap_after = autopilot._ap(autopilot._sa(after))
        self.assertEqual(ap_after.get("stranded_recovery_stopped"), "max_attempts")
        self.assertEqual(items.opened, [])
        self.assertTrue(any(r.get("code") == "stranded_recovery_exhausted"
                            for r in hitl.list_ops_recovery(self.sr, status="open")))

        # 3. Subsequent tick after stranded_recovery_stopped -> no-op.
        with mock.patch.object(autopilot, "_auto_accept_policy", return_value=aa_policy):
            autopilot._recover_stranded_ready_runs(
                self.sr, store, items, {}, out, NOW + dt.timedelta(hours=1),
                self_apply=fake_self_apply, ready_reconcile_db=db,
            )
        self.assertEqual(items.opened, [])

    def test_h6_resolve_and_merge_does_not_arm_allow_rebase_without_session_or_prompt(self) -> None:
        from core.handoff import hitl

        repo, clone, base_sha, _clone_sha, _have_sha = self._setup_diverged_branch()
        store, row, h6_item = self._create_manual_branch_exists_run(repo, clone, "feat/conflict", base_sha)
        store.set_fields(row["run_id"], session_id=None)

        hitl.answer(self.sr, h6_item["id"], choice=autopilot.RESOLVE_AND_MERGE, by="owner")
        items = autopilot._Items(self.sr, {}, NOW)
        out = {"manual": [], "answered": [], "warnings": []}
        autopilot._answered_questions(self.sr, store, items, out)

        after = store.get_run(row["run_id"])
        self.assertEqual(after["status"], "manual")
        self.assertEqual(after["error_code"], "missing_prompt_file")
        ap = autopilot._ap(autopilot._sa(after))
        self.assertFalse(ap.get("allow_rebase_update"))
        self.assertNotIn("brought_back_shas", ap)
        self.assertTrue(ap.get("hold_messages"))
        self.assertEqual(len(ap.get("items") or []), 2)
        self.assertEqual(out["manual"][-1]["code"], "missing_prompt_file")

    def test_stranded_ready_settled_recovery_skips_superseded_sibling(self) -> None:
        store, _repo, _base_sha, _branch_sha, db = self._setup_stranded_run()
        # Add a newer queued sibling run for the same work item.
        store.create_run(
            "run-stranded-2",
            kind="background",
            status="queued",
            work_item_ref="WI-stranded",
            worktree=str(self.sr / "autopilot" / "worktrees" / "run-stranded-2"),
            branch="feat/stranded-v2",
            start_args={"autopilot": {}},
        )
        aa_policy = {**delivery_config.AUTO_ACCEPT_DEFAULTS, "enabled": True, "max_retries": 3}
        calls: list[tuple[str, str]] = []
        items = autopilot._Items(self.sr, {}, NOW)
        out = {"applied": [], "warnings": [], "auto_continued": [], "items_opened": []}
        with mock.patch.object(autopilot, "_auto_accept_policy", return_value=aa_policy):
            autopilot._recover_stranded_ready_runs(
                self.sr, store, items, {}, out, NOW,
                self_apply=lambda r, b: calls.append((r, b)) or {"ok": True, "sha": "abc"},
                ready_reconcile_db=db,
            )
        self.assertEqual(calls, [])

    def test_stranded_ready_settled_recovery_skips_ready_sibling_with_open_h4(self) -> None:
        from core.handoff import hitl

        store, _repo, _base_sha, _branch_sha, db = self._setup_stranded_run()
        store.create_run(
            "run-stranded-older",
            kind="background",
            status="ready",
            work_item_ref="WI-stranded",
            worktree=str(self.sr / "autopilot" / "worktrees" / "run-stranded-older"),
            branch="feat/stranded-old",
            start_args={"autopilot": {"processed": "ready", "phase": "settled"}},
        )
        hitl.open_item(
            self.sr, hitl_type="permission_admin", title="H4 open", body="open",
            choices=["accept"], recommended="accept", urgency="normal",
            admission_class="explicit_review", human_review_required=True, work_item_id="WI-stranded",
            origin={"kind": "run", "mode": "question", "run_id": "run-stranded-older"},
            gate="H4", now=NOW,
        )
        aa_policy = {**delivery_config.AUTO_ACCEPT_DEFAULTS, "enabled": True, "max_retries": 3}
        calls: list[tuple[str, str]] = []
        items = autopilot._Items(self.sr, {}, NOW)
        out = {"applied": [], "warnings": [], "auto_continued": [], "items_opened": []}
        with mock.patch.object(autopilot, "_auto_accept_policy", return_value=aa_policy):
            autopilot._recover_stranded_ready_runs(
                self.sr, store, items, {}, out, NOW,
                self_apply=lambda r, b: calls.append((r, b)) or {"ok": True, "sha": "abc"},
                ready_reconcile_db=db,
            )
        self.assertEqual(calls, [])


    def test_h6_resolve_and_merge_preserves_folder_in_cleanup(self) -> None:
        from core.handoff import hitl

        repo, clone, base_sha, _clone_sha, _have_sha = self._setup_diverged_branch()
        store, row, h6_item = self._create_manual_branch_exists_run(repo, clone, "feat/conflict", base_sha)
        hitl.answer(self.sr, h6_item["id"], choice=autopilot.RESOLVE_AND_MERGE, by="owner")
        out = {"cleaned": [], "warnings": []}
        autopilot._cleanup(self.sr, store, out)
        self.assertTrue(clone.is_dir())
        self.assertEqual(out["cleaned"], [])
        ap = autopilot._ap(autopilot._sa(store.get_run(row["run_id"])))
        self.assertNotIn("save", ap)

    def test_stranded_ready_settled_recovery_single_repo_clone_field_and_ignore_result(self) -> None:
        store, _repo, _base_sha, _branch_sha, db = self._setup_stranded_run()
        row = store.get_run("run-stranded-1")
        sa = autopilot._sa(row)
        ap = autopilot._ap(sa)
        ap.pop("repos", None)
        ap["clone"] = str(row["worktree"])
        store.set_fields("run-stranded-1", start_args=sa)

        aa_policy = {**delivery_config.AUTO_ACCEPT_DEFAULTS, "enabled": True, "max_retries": 3}
        items = autopilot._Items(self.sr, {}, NOW)
        out = {"applied": [], "warnings": [], "auto_continued": [], "items_opened": []}
        with mock.patch.object(autopilot, "_auto_accept_policy", return_value=aa_policy):
            autopilot._recover_stranded_ready_runs(
                self.sr, store, items, {"auto_continue": {"enabled": True, "max_attempts": 3}}, out, NOW,
                self_apply=lambda _r, _b: {"ok": False, "code": "review_must_fix", "detail": "fix it"},
                ready_reconcile_db=db,
            )

        after = store.get_run("run-stranded-1")
        self.assertEqual(after["status"], "queued")
        self.assertIsNone(after["session_id"])
        wt = Path(after["worktree"])
        self.assertEqual(str(wt), str(wt.resolve()))
        ap_after = autopilot._ap(autopilot._sa(after))
        self.assertEqual(ap_after["clone"], str(wt))
        self.assertIsNone(autopilot._head_code(after))
        excl = (wt / ".git" / "info" / "exclude").read_text(encoding="utf-8")
        self.assertIn(".loome-result.json", excl)

    def test_stranded_ready_settled_recovery_async_round_trip(self) -> None:
        store, repo, _base_sha, branch_sha, db = self._setup_stranded_run()
        aa_policy = {**delivery_config.AUTO_ACCEPT_DEFAULTS, "enabled": True, "max_retries": 3}
        items = autopilot._Items(self.sr, {}, NOW)
        out = {"applied": [], "warnings": [], "auto_continued": [], "items_opened": [], "active_self_applies": []}
        fake_maint = {"run_id": "run-stranded-1", "branch": "feat/stranded", "repo": str(repo)}

        with (
            mock.patch.object(autopilot, "_auto_accept_policy", return_value=aa_policy),
            mock.patch.object(autopilot, "_should_run_self_apply_async", return_value=True),
            mock.patch.object(autopilot, "_launch_self_apply_async", return_value=fake_maint),
        ):
            autopilot._recover_stranded_ready_runs(
                self.sr, store, items, {"auto_continue": {"enabled": True, "max_attempts": 3}}, out, NOW,
                self_apply=lambda _r, _b: self.fail("sync self_apply must not run"),
                ready_reconcile_db=db, admit=True,
            )

        mid = store.get_run("run-stranded-1")
        mid_ap = autopilot._ap(autopilot._sa(mid))
        self.assertTrue(mid_ap.get("self_apply_pending"))
        self.assertTrue(mid_ap.get("stranded_self_apply"))
        self.assertNotIn("processed", mid_ap)

        reaped = [{"run_id": "run-stranded-1", "branch": "feat/stranded",
                   "result": {"ok": False, "code": "review_must_fix", "detail": "async fix"}}]
        out2 = {"applied": [], "accepted": [], "manual": [], "cleaned": [], "warnings": [],
                "auto_continued": [], "items_opened": [], "active_self_applies": []}
        with (
            mock.patch.object(autopilot, "_auto_accept_policy", return_value=aa_policy),
            mock.patch.object(autopilot, "_poll_self_apply_all", return_value=([], reaped)),
        ):
            autopilot._finished(
                self.sr, store, items, out2, None, None, None, None, NOW, None,
                cfg={"auto_continue": {"enabled": True, "max_attempts": 3}},
            )

        after = store.get_run("run-stranded-1")
        self.assertEqual(after["status"], "queued")
        self.assertTrue(Path(after["worktree"]).is_dir())
        self.assertEqual(_git(Path(after["worktree"]), "rev-parse", "HEAD").stdout.strip(), branch_sha)

    def test_stranded_ready_settled_recovery_skips_closed_h4_gate_and_escalated(self) -> None:
        from core.handoff import hitl

        aa_policy = {**delivery_config.AUTO_ACCEPT_DEFAULTS, "enabled": True, "max_retries": 3}
        for case in ("closed_h4_rework", "gate_item", "escalated_reason", "diagnose"):
            with self.subTest(case=case):
                store, _repo, _base_sha, _branch_sha, db = self._setup_stranded_run(run_id=f"run-sg-{case}")
                row = store.get_run(f"run-sg-{case}")
                sa = autopilot._sa(row)
                ap = autopilot._ap(sa)
                if case == "closed_h4_rework":
                    h4 = hitl.open_item(
                        self.sr, hitl_type="permission_admin", title="H4", body="review",
                        choices=["accept", "rework"], recommended="accept", urgency="normal",
                        admission_class="human_reply", work_item_id="WI-stranded", questions=[{"question": "Accept?"}],
                        origin={"kind": "run", "mode": "question", "run_id": row["run_id"]},
                        gate="H4", now=NOW,
                    )
                    hitl.answer(self.sr, h4["id"], choice="rework", by="owner")
                elif case == "gate_item":
                    hitl.open_item(
                        self.sr, hitl_type="permission_admin", title="GATE", body="gate",
                        choices=["do not"], recommended="do not", urgency="normal",
                        admission_class="hard_gate", hard_gate=True, work_item_id="WI-stranded",
                        origin={"kind": "run", "mode": "question", "run_id": row["run_id"]},
                        gate="GATE", now=NOW,
                    )
                elif case == "escalated_reason":
                    ap["auto_accept"] = {"escalated_reason": "max_retries_exhausted"}
                    store.set_fields(row["run_id"], start_args=sa)
                elif case == "diagnose":
                    ap["diagnose"] = True
                    store.set_fields(row["run_id"], start_args=sa)

                calls: list[tuple[str, str]] = []
                items = autopilot._Items(self.sr, {}, NOW)
                out = {"applied": [], "warnings": [], "auto_continued": [], "items_opened": []}
                with mock.patch.object(autopilot, "_auto_accept_policy", return_value=aa_policy):
                    autopilot._recover_stranded_ready_runs(
                        self.sr, store, items, {}, out, NOW,
                        self_apply=lambda r, b: calls.append((r, b)) or {"ok": True, "sha": "abc"},
                        ready_reconcile_db=db,
                    )
                self.assertEqual(calls, [])

    def test_stranded_ready_settled_recovery_respects_auto_continue_disabled(self) -> None:
        store, _repo, _base_sha, _branch_sha, db = self._setup_stranded_run()
        aa_policy = {**delivery_config.AUTO_ACCEPT_DEFAULTS, "enabled": True, "max_retries": 3}
        items = autopilot._Items(self.sr, {}, NOW)
        out = {"applied": [], "warnings": [], "auto_continued": [], "items_opened": []}
        with mock.patch.object(autopilot, "_auto_accept_policy", return_value=aa_policy):
            autopilot._recover_stranded_ready_runs(
                self.sr, store, items, {"auto_continue": {"enabled": False}}, out, NOW,
                self_apply=lambda _r, _b: {"ok": False, "code": "review_must_fix", "detail": "fix"},
                ready_reconcile_db=db,
            )
        after = store.get_run("run-stranded-1")
        self.assertEqual(after["status"], "ready")
        ap_after = autopilot._ap(autopilot._sa(after))
        self.assertEqual(ap_after.get("stranded_recovery_stopped"), "auto_continue_disabled")
        self.assertEqual(len(items.opened), 1)
        self.assertEqual(items.opened[0]["gate"], "H4")

    def test_stranded_ready_settled_recovery_skips_gated_denials_multirepo_and_manual_sibling(self) -> None:
        aa_policy = {**delivery_config.AUTO_ACCEPT_DEFAULTS, "enabled": True, "max_retries": 3}
        for case in ("gated_denial", "multirepo", "manual_sibling"):
            with self.subTest(case=case):
                store, repo, base_sha, _branch_sha, db = self._setup_stranded_run(run_id=f"run-m4-{case}")
                row = store.get_run(f"run-m4-{case}")
                sa = autopilot._sa(row)
                ap = autopilot._ap(sa)
                if case == "gated_denial":
                    sa["denials"] = [{"tool": "Bash", "kind": "push", "command": "git push origin main"}]
                    store.set_fields(row["run_id"], start_args=sa)
                elif case == "multirepo":
                    ap["repos"] = [
                        {"name": "loome", "repo": str(repo), "clone": str(row["worktree"]), "branch": "feat/stranded", "base": base_sha},
                        {"name": "other", "repo": str(repo), "clone": str(row["worktree"]), "branch": "feat/other", "base": base_sha},
                    ]
                    store.set_fields(row["run_id"], start_args=sa)
                elif case == "manual_sibling":
                    store.create_run(
                        f"run-m4-{case}-sib",
                        kind="background",
                        status="manual",
                        work_item_ref="WI-stranded",
                        worktree=str(self.sr / "autopilot" / "worktrees" / f"run-m4-{case}-sib"),
                        branch="feat/stranded-manual",
                        start_args={"autopilot": {"item": {"id": "WI-stranded"}}},
                        error_code="branch_exists",
                    )
                calls: list[tuple[str, str]] = []
                items = autopilot._Items(self.sr, {}, NOW)
                out = {"applied": [], "warnings": [], "auto_continued": [], "items_opened": []}
                with mock.patch.object(autopilot, "_auto_accept_policy", return_value=aa_policy):
                    autopilot._recover_stranded_ready_runs(
                        self.sr, store, items, {}, out, NOW,
                        self_apply=lambda r, b: calls.append((r, b)) or {"ok": True, "sha": "abc"},
                        ready_reconcile_db=db,
                    )
                self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
