"""Red-then-green regression tests for D-953158a0, D-743674ba, and D-ad2f1c9b:
1. H4 `rework` auto-rework loop (structured payload, worktree recreation after deletion, opt-out).
2. Historical exception & orphan reconciler (`rebase_conflict`, `review_malformed`, `main_not_synced`,
   orphaned `superseded` H4, strict `hard_gate` preservation).
3. Cross-project scheduler visibility (`project="loome"` in `WorkItems.all()`).
4. CLI `delivery.py hitl batch-recommend` (`--scope`, `--dry-run`, `--apply`, CAS, audit trail, safety guards).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
DELIVERY = REPO / "core" / "delivery-workflow" / "delivery.py"
for _p in (str(REPO / "core" / "delivery-workflow"), str(REPO)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import autopilot  # noqa: E402
import data as data_mod  # noqa: E402
import run_outcome  # noqa: E402
import work_items as work_items_mod  # noqa: E402
from core.handoff import hitl  # noqa: E402
from core.workflow import wake  # noqa: E402
from core.workflow.run_store import RunStore, default_db_path  # noqa: E402

GIB = 1024 ** 3
NOW = dt.datetime(2026, 12, 29, 12, 0, 0, tzinfo=dt.timezone.utc)
SCHED = {"auto_continue": {"enabled": True, "max_attempts": 3}, "kind_task_type": {"feature": "implement"}}


class _Reader:
    def read(self) -> dict:
        return {
            "disk_free": 500 * GIB, "disk_total": 1000 * GIB, "compressed": 0,
            "ram": 32 * GIB, "swap_used": 0, "pressure": "normal",
        }

    def boot_time(self) -> str:
        return "boot-1"


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True, text=True, check=True, env=env,
    )


def _init_repo_with_origin(tmp: Path, name: str = "loome") -> tuple[Path, Path, str]:
    bare = tmp / "origins" / f"{name}.git"
    bare.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(bare)], check=True)
    repo = tmp / "repos" / name
    repo.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "clone", "-q", str(bare), str(repo)], check=True)
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-q", "-m", "init")
    _git(repo, "push", "-q", "-u", "origin", "main")
    sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    return repo, bare, sha


def _create_feature_branch(repo: Path, branch: str, filename: str = "feat.txt", content: str = "v1\n") -> str:
    cur = _git(repo, "symbolic-ref", "--short", "HEAD").stdout.strip()
    _git(repo, "checkout", "-q", "-b", branch)
    (repo / filename).write_text(content, encoding="utf-8")
    _git(repo, "add", filename)
    _git(repo, "commit", "-q", "-m", f"commit on {branch}")
    tip = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", "-q", cur)
    return tip


class BaseIsolatedTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.codex_home = self.tmp / "codex"
        self.codex_home.mkdir()
        self.sr = self.tmp / "state"
        self.sr.mkdir(parents=True)
        self.proj = self.tmp / "proj"
        self.proj.mkdir()
        self.db_path = self.tmp / "data.db"
        self.cfg_path = self.proj / "loome-project.json"
        self.cfg_path.write_text(
            json.dumps({"delivery": {"project": "demo-workspace"}}),
            encoding="utf-8",
        )
        cfg_dir = self.sr / "config"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "autopilot.json").write_text(
            json.dumps({"enabled": True, "auto_continue": {"enabled": True, "max_attempts": 3}}),
            encoding="utf-8",
        )
        self.store = RunStore(default_db_path(self.sr))
        self.reader = _Reader()
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "CODEX_HOME": str(self.codex_home),
                "LOOME_STATE_ROOT": str(self.sr),
                "LOOME_DATA_DB": str(self.db_path),
            },
            clear=False,
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

    def _run_cli(self, *args: str) -> tuple[int, dict]:
        proc = subprocess.run(
            [
                sys.executable, "-B", str(DELIVERY),
                "--config", str(self.cfg_path),
                "--db", str(self.db_path),
                *args,
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "HOME": str(self.home),
                "CODEX_HOME": str(self.codex_home),
                "LOOME_STATE_ROOT": str(self.sr),
                "LOOME_DATA_DB": str(self.db_path),
            },
        )
        return proc.returncode, json.loads(proc.stdout)

    def _write_review(self, rel_path: str, must_fix: list[dict]) -> str:
        full = self.sr / rel_path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(json.dumps({"verdict": {"must_fix": must_fix}}), encoding="utf-8")
        return rel_path


class H4ReworkAutoloopTests(BaseIsolatedTest):
    """[D-953158a0] Close the H4 `rework` silent black hole."""

    def _seed_settled_h4_run(
        self,
        run_id: str = "run-rework-1",
        wi_ref: str = "WI-5b8b1c2d",
        branch: str = "autopilot/WI-5b8b1c2d",
        *,
        delete_worktree: bool = True,
        review_rel: str | None = None,
        failure_code: str = "review_must_fix",
    ) -> tuple[Path, str, str, dict]:
        repo, _bare, base_sha = _init_repo_with_origin(self.tmp, name=f"loome-{run_id}")
        tip_sha = _create_feature_branch(repo, branch)
        deleted_wt = self.sr / "autopilot" / "worktrees" / f"loome-{wi_ref}-{run_id[-4:]}"
        if not delete_worktree:
            deleted_wt.mkdir(parents=True, exist_ok=True)
        ap = {
            "item": {"id": wi_ref, "alias": wi_ref, "title": "Merge workbench tabs", "repos": ["loome"]},
            "repo": str(repo),
            "clone": str(deleted_wt),
            "base": base_sha,
            "base_branch": "main",
            "branch": branch,
            "processed": "ready",
            "phase": "settled",
            "cleaned": delete_worktree,
            "brought_back_shas": {str(repo): tip_sha},
            "brought_back_entries": [
                {"name": "loome", "repo": str(repo), "branch": branch, "base": base_sha, "base_branch": "main"}
            ],
            "outcome": {"structured": True, "outcome": "done", "summary": "Initial implementation", "done": ["tabs"], "left": [], "needs": []},
        }
        if review_rel:
            ap["review"] = review_rel
        self.store.create_run(
            run_id,
            kind="background",
            status="ready",
            work_item_ref=wi_ref,
            worktree=str(deleted_wt),
            branch=branch,
            session_id="old-sess-1",
            start_args={"cwd": str(deleted_wt), "autopilot": ap},
        )
        h4 = hitl.open_item(
            self.sr,
            hitl_type="acceptance_release",
            title=f"Branch ready for {wi_ref}",
            body="Review returned must_fix",
            choices=["accept", "rework"],
            origin={"kind": "run", "mode": "question", "run_id": run_id, "failure_code": failure_code},
            gate="H4",
            human_review_required=True,
            work_item_id=wi_ref,
            run_id=run_id,
            now=NOW - dt.timedelta(hours=2),
        )
        return repo, base_sha, tip_sha, h4

    def test_h4_rework_persists_structured_payload_recreates_deleted_worktree_and_dispatches(self) -> None:
        review_rel = self._write_review(
            "autopilot/reviews/r1.json",
            [
                {"location": "work-items.html:878", "issue": "Do not push triage h: items into wi.agents"},
                {"location": "nav.js:170", "issue": "Guard ?embed=1 before channel.onmessage"},
            ],
        )
        repo, _base_sha, tip_sha, h4 = self._seed_settled_h4_run(
            delete_worktree=True, review_rel=review_rel,
        )

        # 1. Answer H4 with rework via CLI -> structured rework_requested persisted
        rc, res = self._run_cli(
            "hitl", "answer", h4["id"], "rework",
            "--text", "Please also fix narrow-screen card overflow.",
            "--by", "owner",
        )
        self.assertEqual(rc, 0, res)
        self.assertTrue(res["ok"])
        closed = hitl.get(self.sr, h4["id"])
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(closed["answer"], "rework")
        rw_meta = (closed.get("answer_meta") or {}).get("rework_requested")
        self.assertIsInstance(rw_meta, dict, f"missing structured rework_requested in answer_meta: {closed}")
        self.assertTrue(rw_meta["auto_rework"])
        self.assertEqual(rw_meta["answer_text"], "Please also fix narrow-screen card overflow.")
        self.assertEqual(rw_meta["review_path"], review_rel)
        self.assertEqual(len(rw_meta["must_fix"]), 2)
        self.assertEqual(rw_meta["must_fix"][0]["location"], "work-items.html:878")

        # 2. Autopilot tick consumes rework_requested, recreates deleted worktree from branch, and dispatches
        launched: list[tuple[list[str], str]] = []
        out = autopilot.tick(
            self.sr,
            now=NOW,
            reader=self.reader,
            sched_cfg=SCHED,
            hitl_ctx={"outlets": []},
            launcher=lambda argv, rid: launched.append((argv, rid)) or 0,
            resolve_repo=lambda name: repo if name == "loome" else None,
        )
        self.assertTrue(any(r.get("reason") == "h4_rework" and r.get("run_id") == "run-rework-1" for r in out["requeued"]), out)
        self.assertTrue(any(rid == "run-rework-1" for _argv, rid in launched), f"expected rework run launch, got {launched}")
        self.assertTrue(hitl.get(self.sr, h4["id"])["consumed"])

        row = self.store.get_run("run-rework-1")
        assert row is not None
        self.assertEqual(row["status"], "running")
        new_wt = Path(row["worktree"])
        self.assertTrue(new_wt.is_dir(), "recreated worktree must exist")
        self.assertEqual(_git(new_wt, "symbolic-ref", "--short", "HEAD").stdout.strip(), "autopilot/WI-5b8b1c2d")
        self.assertEqual(_git(new_wt, "rev-parse", "HEAD").stdout.strip(), tip_sha)
        # Remoteless invariant: refs/remotes/* must be empty
        self.assertEqual(_git(new_wt, "for-each-ref", "refs/remotes").stdout.strip(), "")

        # Prompt must contain both answer_text and structured must_fix findings
        sa = row["start_args"]
        prompt_text = Path(sa["prompt_file"]).read_text(encoding="utf-8")
        self.assertIn("Please also fix narrow-screen card overflow.", prompt_text)
        self.assertIn("work-items.html:878", prompt_text)
        self.assertIn("Do not push triage h: items into wi.agents", prompt_text)
        self.assertIn("nav.js:170", prompt_text)

        # 3. Simulate worker adding a commit on the recreated worktree -> _bring_back + self_apply succeeds cleanly
        (new_wt / "fix.txt").write_text("fixed all must-fix\n", encoding="utf-8")
        _git(new_wt, "add", "fix.txt")
        _git(new_wt, "commit", "-q", "-m", "fix review findings")
        (new_wt / run_outcome.RESULT_FILE).write_text(
            json.dumps({"outcome": "done", "summary": "Fixed all review items", "done": ["fixed"], "left": [], "needs": []}),
            encoding="utf-8",
        )
        self.store.transition("run-rework-1", ["running"], "ready")
        applied_calls: list[tuple[str, str]] = []
        out2 = autopilot.tick(
            self.sr,
            now=NOW + dt.timedelta(minutes=5),
            reader=self.reader,
            sched_cfg=SCHED,
            hitl_ctx={"outlets": []},
            launcher=lambda _a, _r: 0,
            self_apply=lambda r, b: applied_calls.append((r, b)) or {"ok": True, "sha": "deadbeef1234"},
            resolve_repo=lambda name: repo if name == "loome" else None,
        )
        self.assertEqual(len(applied_calls), 1, out2)
        self.assertEqual(out2["applied"][0]["sha"], "deadbeef1234")

    def test_h4_rework_opt_out_marks_consumed_without_requeueing(self) -> None:
        repo, _base, _tip, h4 = self._seed_settled_h4_run(run_id="run-rework-optout")
        rc, res = self._run_cli(
            "hitl", "answer", h4["id"], "rework",
            "--no-auto-rework",
            "--text", "I will fix this manually.",
            "--by", "owner",
        )
        self.assertEqual(rc, 0, res)
        rw_meta = (hitl.get(self.sr, h4["id"]).get("answer_meta") or {}).get("rework_requested")
        self.assertIsInstance(rw_meta, dict)
        self.assertFalse(rw_meta["auto_rework"])

        launched: list[str] = []
        out = autopilot.tick(
            self.sr,
            now=NOW,
            reader=self.reader,
            sched_cfg=SCHED,
            hitl_ctx={"outlets": []},
            launcher=lambda _a, rid: launched.append(rid) or 0,
            resolve_repo=lambda name: repo if name == "loome" else None,
        )
        self.assertEqual(launched, [])
        self.assertEqual(out["requeued"], [])
        self.assertTrue(hitl.get(self.sr, h4["id"])["consumed"])
        self.assertEqual(self.store.get_run("run-rework-optout")["status"], "ready")

    def test_legacy_closed_unconsumed_h4_rework_without_answer_meta_is_recovered(self) -> None:
        review_rel = self._write_review(
            "autopilot/reviews/legacy.json",
            [{"location": "core/x.py:12", "issue": "Check None before deref"}],
        )
        repo, _base, _tip, h4 = self._seed_settled_h4_run(
            run_id="run-legacy-rw", wi_ref="WI-032a4910", branch="autopilot/WI-032a4910",
            delete_worktree=True, review_rel=review_rel,
        )
        # Simulate pre-fix answer written directly without answer_meta
        hitl.answer(self.sr, h4["id"], "rework", text="Fix legacy review items", by="owner")
        self.assertIsNone(hitl.get(self.sr, h4["id"]).get("answer_meta"))

        launched: list[str] = []
        out = autopilot.tick(
            self.sr,
            now=NOW,
            reader=self.reader,
            sched_cfg=SCHED,
            hitl_ctx={"outlets": []},
            launcher=lambda _a, rid: launched.append(rid) or 0,
            resolve_repo=lambda name: repo if name == "loome" else None,
        )
        self.assertIn("run-legacy-rw", launched, out)
        self.assertTrue(hitl.get(self.sr, h4["id"])["consumed"])
        prompt = Path(self.store.get_run("run-legacy-rw")["start_args"]["prompt_file"]).read_text(encoding="utf-8")
        self.assertIn("Check None before deref", prompt)
        self.assertIn("Fix legacy review items", prompt)

    def test_items_h4_and_gate_populate_structured_fields(self) -> None:
        """[D-743674ba] _Items.h4 and _Items.gate emit structured denials/apply_status/review/git_stats."""
        repo, _bare, base_sha = _init_repo_with_origin(self.tmp, name="loome-struct")
        branch = "autopilot/WI-struct1"
        tip_sha = _create_feature_branch(repo, branch, filename="new_mod.py", content="line1\nline2\n")
        rev_rel = self._write_review(
            "autopilot/reviews/struct1.json",
            [{"location": "new_mod.py:1", "issue": "Add docstring"}],
        )
        row = {
            "run_id": "run-struct-1",
            "work_item_ref": "WI-struct1",
            "branch": branch,
            "start_args": {
                "autopilot": {
                    "item": {"id": "WI-struct1", "alias": "WI-struct1", "repos": ["loome"]},
                    "repo": str(repo),
                    "base": base_sha,
                    "review": rev_rel,
                }
            },
        }
        items_helper = autopilot._Items(self.sr, {}, NOW)
        h4_item = items_helper.h4(
            row, str(repo), base_sha,
            applied={"ok": False, "code": "review_must_fix", "detail": "1 must-fix", "review": rev_rel},
            outcome=run_outcome.clean({
                "outcome": "done", "summary": "Added new_mod", "done": ["new_mod.py"], "left": [], "needs": [],
            }),
            human_review_required=True,
        )
        self.assertEqual(h4_item["apply_status"]["code"], "review_must_fix")
        self.assertTrue(h4_item["apply_status"]["review_must_fix"])
        self.assertTrue(h4_item["apply_status"]["not_applied"])
        self.assertEqual(h4_item["review"]["status"], "fail")
        self.assertEqual(h4_item["review"]["must_fix_count"], 1)
        self.assertIn("new_mod.py:1", h4_item["review"]["must_fix_summary"][0])
        self.assertEqual(len(h4_item["git_stats"]), 1)
        gs = h4_item["git_stats"][0]
        self.assertEqual(gs["branch"], branch)
        self.assertEqual(gs["commit"], tip_sha)
        self.assertEqual(gs["files_changed"], 1)
        self.assertEqual(gs["insertions"], 2)
        self.assertEqual(gs["commits_ahead"], 1)

        gate_item = items_helper.gate(
            row,
            [{"tool": "Bash", "_class": "GATE", "source": "hook", "kind": "push", "command_prefix": "git push"}],
        )
        self.assertEqual(len(gate_item["denials"]), 1)
        self.assertEqual(gate_item["denials"][0]["tool"], "Bash")
        self.assertEqual(gate_item["denials"][0]["kind"], "push")
        self.assertEqual(gate_item["denials"][0]["class"], "GATE")


class HistoricalExceptionAndOrphanReconcilerTests(BaseIsolatedTest):
    """[D-953158a0] Reconcile stale escalated_reason, main_not_synced, orphaned superseded H4; preserve hard gates."""

    def test_stale_escalated_rebase_conflict_recreates_worktree_and_requeues_once(self) -> None:
        repo, _bare, base_sha = _init_repo_with_origin(self.tmp, name="loome-rc")
        branch = "autopilot/WI-3867fb43"
        tip_sha = _create_feature_branch(repo, branch, filename="a.txt", content="branch\n")
        # Advance main to create a newer base
        (repo / "b.txt").write_text("main-update\n", encoding="utf-8")
        _git(repo, "add", "b.txt")
        _git(repo, "commit", "-q", "-m", "main update")
        _git(repo, "push", "-q", "origin", "main")
        new_main = _git(repo, "rev-parse", "main").stdout.strip()

        deleted_wt = self.sr / "autopilot" / "worktrees" / "gone-wt-rc"
        self.store.create_run(
            "run-rc-hist",
            kind="background",
            status="ready",
            work_item_ref="WI-3867fb43",
            worktree=str(deleted_wt),
            branch=branch,
            start_args={
                "cwd": str(deleted_wt),
                "autopilot": {
                    "item": {"id": "WI-3867fb43", "alias": "WI-3867fb43", "title": "Concurrency lease", "repos": ["loome"]},
                    "repo": str(repo),
                    "clone": str(deleted_wt),
                    "base": base_sha,
                    "base_branch": "main",
                    "branch": branch,
                    "processed": "ready",
                    "cleaned": True,
                    "brought_back_shas": {str(repo): tip_sha},
                    "auto_accept": {"last_code": "rebase_conflict", "escalated_reason": "non_retryable:rebase_conflict"},
                },
            },
        )
        h4 = hitl.open_item(
            self.sr,
            hitl_type="acceptance_release",
            title="Branch ready for WI-3867fb43",
            body="It was not applied automatically: rebase_conflict",
            choices=["accept", "rework"],
            origin={"kind": "run", "mode": "question", "run_id": "run-rc-hist", "failure_code": "rebase_conflict"},
            gate="H4",
            human_review_required=True,
            work_item_id="WI-3867fb43",
            run_id="run-rc-hist",
            now=NOW - dt.timedelta(days=2),
        )

        out = autopilot.tick(
            self.sr,
            now=NOW,
            reader=self.reader,
            sched_cfg=SCHED,
            hitl_ctx={"outlets": []},
            launcher=lambda _a, _r: 0,
            resolve_repo=lambda name: repo if name == "loome" else None,
        )
        self.assertEqual(hitl.get(self.sr, h4["id"])["status"], "closed", out)
        self.assertEqual(hitl.get(self.sr, h4["id"])["close_reason"], "requeued_auto_recovery")
        row = self.store.get_run("run-rc-hist")
        assert row is not None
        self.assertEqual(row["status"], "queued")
        recreated = Path(row["worktree"])
        self.assertTrue(recreated.is_dir())
        self.assertEqual(_git(recreated, "rev-parse", "refs/loome/rebase-base").stdout.strip(), new_main)
        self.assertEqual(_git(recreated, "for-each-ref", "refs/remotes").stdout.strip(), "")
        ap = row["start_args"]["autopilot"]
        self.assertEqual(ap.get("last_continue_reason"), "rebase_conflict")
        self.assertTrue(ap.get("allow_rebase_update"))

    def test_stale_escalated_review_malformed_requeues_ready_run(self) -> None:
        repo, _bare, base_sha = _init_repo_with_origin(self.tmp, name="loome-rm")
        branch = "autopilot/IT-0a8000c2"
        tip_sha = _create_feature_branch(repo, branch)
        deleted_wt = self.sr / "autopilot" / "worktrees" / "gone-wt-rm"
        self.store.create_run(
            "run-rm-hist",
            kind="background",
            status="ready",
            work_item_ref="IT-0a8000c2",
            worktree=str(deleted_wt),
            branch=branch,
            start_args={
                "cwd": str(deleted_wt),
                "autopilot": {
                    "item": {"id": "IT-0a8000c2", "alias": "IT-0a8000c2", "title": "Malformed review item", "repos": ["loome"]},
                    "repo": str(repo),
                    "clone": str(deleted_wt),
                    "base": base_sha,
                    "base_branch": "main",
                    "branch": branch,
                    "processed": "ready",
                    "cleaned": True,
                    "brought_back_shas": {str(repo): tip_sha},
                    "auto_accept": {"last_code": "review_malformed", "escalated_reason": "fetch_retries_exhausted"},
                },
            },
        )
        h4 = hitl.open_item(
            self.sr,
            hitl_type="acceptance_release",
            title="Branch ready for IT-0a8000c2",
            body="It was not applied automatically: review_malformed",
            choices=["accept", "rework"],
            origin={"kind": "run", "mode": "question", "run_id": "run-rm-hist", "failure_code": "review_malformed"},
            gate="H4",
            human_review_required=True,
            work_item_id="IT-0a8000c2",
            run_id="run-rm-hist",
            now=NOW - dt.timedelta(days=2),
        )

        out = autopilot.tick(
            self.sr,
            now=NOW,
            reader=self.reader,
            sched_cfg=SCHED,
            hitl_ctx={"outlets": []},
            launcher=lambda _a, _r: 0,
            resolve_repo=lambda name: repo if name == "loome" else None,
        )
        self.assertEqual(hitl.get(self.sr, h4["id"])["status"], "closed", out)
        row = self.store.get_run("run-rm-hist")
        assert row is not None
        self.assertEqual(row["status"], "ready")
        ap = row["start_args"]["autopilot"]
        self.assertNotIn("processed", ap)
        self.assertNotIn("auto_accept", ap)
        self.assertIn("review_malformed", ap.get("reconciler_attempts") or {})

    def test_main_not_synced_auto_heals_ff_and_diverged_and_refuses_dirty(self) -> None:
        self.assertNotIn("main_not_synced", autopilot._AUTO_ACCEPT_NON_RETRYABLE)
        self.assertIn("main_not_synced", autopilot._H4_SYNC_REBASE_CODES)

        # Case 1: main is behind origin/main -> ff-only sync
        repo1, bare1, base1 = _init_repo_with_origin(self.tmp, name="loome-ff")
        peer1 = self.tmp / "peer1"
        subprocess.run(["git", "clone", "-q", str(bare1), str(peer1)], check=True)
        (peer1 / "upstream.txt").write_text("up\n", encoding="utf-8")
        _git(peer1, "add", "upstream.txt")
        _git(peer1, "commit", "-q", "-m", "upstream commit")
        _git(peer1, "push", "-q", "origin", "main")
        up_sha = _git(peer1, "rev-parse", "HEAD").stdout.strip()
        self.assertNotEqual(_git(repo1, "rev-parse", "main").stdout.strip(), up_sha)

        heal1 = autopilot._auto_heal_main_not_synced(repo1)
        self.assertTrue(heal1["ok"], heal1)
        self.assertEqual(heal1["action"], "ff_only")
        self.assertEqual(_git(repo1, "rev-parse", "main").stdout.strip(), up_sha)

        # Case 2: diverged on disjoint files with clean checkout:
        # First verify unauthorized non-loome repo refuses push
        repo2, bare2, _ = _init_repo_with_origin(self.tmp, name="loome-div")
        peer2 = self.tmp / "peer2"
        subprocess.run(["git", "clone", "-q", str(bare2), str(peer2)], check=True)
        (peer2 / "remote_only.txt").write_text("remote\n", encoding="utf-8")
        _git(peer2, "add", "remote_only.txt")
        _git(peer2, "commit", "-q", "-m", "remote commit")
        _git(peer2, "push", "-q", "origin", "main")

        (repo2 / "local_only.txt").write_text("local\n", encoding="utf-8")
        _git(repo2, "add", "local_only.txt")
        _git(repo2, "commit", "-q", "-m", "local commit")

        heal_unauth = autopilot._auto_heal_main_not_synced(repo2, sr=self.sr)
        self.assertFalse(heal_unauth["ok"])
        self.assertEqual(heal_unauth["code"], "push_not_authorized")

        # When push is authorized (loome checkout or allow_push=True), clean rebase + push succeeds
        heal2 = autopilot._auto_heal_main_not_synced(repo2, sr=self.sr, allow_push=True)
        self.assertTrue(heal2["ok"], heal2)
        self.assertEqual(heal2["action"], "rebased_and_pushed")
        _git(repo2, "fetch", "-q", "origin", "main")
        self.assertEqual(
            _git(repo2, "rev-parse", "main").stdout.strip(),
            _git(repo2, "rev-parse", "origin/main").stdout.strip(),
        )
        self.assertTrue((repo2 / "remote_only.txt").is_file())
        self.assertTrue((repo2 / "local_only.txt").is_file())

        # Case 3: dirty checkout -> refuses safely without modifying files
        (repo2 / "untracked.txt").write_text("dirty\n", encoding="utf-8")
        heal3 = autopilot._auto_heal_main_not_synced(repo2, sr=self.sr, allow_push=True)
        self.assertFalse(heal3["ok"])
        self.assertEqual(heal3["code"], "main_dirty")
        self.assertTrue((repo2 / "untracked.txt").is_file())

        # End-to-end reconciler on historical main_not_synced H4
        branch = "autopilot/WI-0b10dd13"
        tip = _create_feature_branch(repo1, branch)
        (peer1 / "upstream2.txt").write_text("up2\n", encoding="utf-8")
        _git(peer1, "add", "upstream2.txt")
        _git(peer1, "commit", "-q", "-m", "upstream 2")
        _git(peer1, "push", "-q", "origin", "main")
        up2 = _git(peer1, "rev-parse", "HEAD").stdout.strip()

        self.store.create_run(
            "run-mns-hist",
            kind="background",
            status="ready",
            work_item_ref="WI-0b10dd13",
            worktree=str(self.sr / "autopilot" / "worktrees" / "gone-mns"),
            branch=branch,
            start_args={
                "autopilot": {
                    "item": {"id": "WI-0b10dd13", "alias": "WI-0b10dd13", "title": "Squash", "repos": ["loome"]},
                    "repo": str(repo1),
                    "base": base1,
                    "base_branch": "main",
                    "branch": branch,
                    "processed": "ready",
                    "cleaned": True,
                    "brought_back_shas": {str(repo1): tip},
                    "auto_accept": {"last_code": "main_not_synced", "escalated_reason": "non_retryable:main_not_synced"},
                },
            },
        )
        h4 = hitl.open_item(
            self.sr,
            hitl_type="acceptance_release",
            title="Branch ready for WI-0b10dd13",
            body="It was not applied automatically: main_not_synced",
            choices=["accept", "rework"],
            origin={"kind": "run", "mode": "question", "run_id": "run-mns-hist", "failure_code": "main_not_synced"},
            gate="H4",
            human_review_required=True,
            work_item_id="WI-0b10dd13",
            run_id="run-mns-hist",
            now=NOW - dt.timedelta(days=2),
        )
        out = autopilot.tick(
            self.sr,
            now=NOW,
            reader=self.reader,
            sched_cfg=SCHED,
            hitl_ctx={"outlets": []},
            launcher=lambda _a, _r: 0,
            resolve_repo=lambda name: repo1 if name == "loome" else None,
        )
        self.assertEqual(hitl.get(self.sr, h4["id"])["status"], "closed", out)
        self.assertEqual(_git(repo1, "rev-parse", "main").stdout.strip(), up2)
        self.assertNotIn("processed", self.store.get_run("run-mns-hist")["start_args"]["autopilot"])

    def test_orphaned_superseded_h4_without_successor_is_requeued_and_hard_gate_never_bypassed(self) -> None:
        repo, _bare, base_sha = _init_repo_with_origin(self.tmp, name="loome-sup")
        branch = "autopilot/WI-70ad9db8"
        tip_sha = _create_feature_branch(repo, branch)
        self.store.create_run(
            "run-sup-1",
            kind="background",
            status="ready",
            work_item_ref="WI-70ad9db8",
            worktree=str(self.sr / "autopilot" / "worktrees" / "gone-sup"),
            branch=branch,
            start_args={
                "autopilot": {
                    "item": {"id": "WI-70ad9db8", "alias": "WI-70ad9db8", "title": "Structured HITL", "repos": ["loome"]},
                    "repo": str(repo),
                    "base": base_sha,
                    "base_branch": "main",
                    "branch": branch,
                    "processed": "ready",
                    "cleaned": True,
                    "brought_back_shas": {str(repo): tip_sha},
                },
            },
        )
        sup_h4 = hitl.open_item(
            self.sr,
            hitl_type="acceptance_release",
            title="Branch ready for WI-70ad9db8",
            body="It was not applied automatically: review_malformed",
            choices=["accept", "rework"],
            origin={"kind": "run", "mode": "question", "run_id": "run-sup-1", "failure_code": "review_malformed"},
            gate="H4",
            human_review_required=True,
            work_item_id="WI-70ad9db8",
            run_id="run-sup-1",
            now=NOW - dt.timedelta(days=2),
        )
        hitl.close_item(self.sr, sup_h4["id"], reason="superseded", by="autopilot", now=NOW - dt.timedelta(days=1))

        # Also create a genuine hard_gate H4 that MUST NEVER be touched by reconciler
        hg_branch = "autopilot/WI-hardgate"
        hg_tip = _create_feature_branch(repo, hg_branch, filename="hg.txt")
        self.store.create_run(
            "run-hg-1",
            kind="background",
            status="ready",
            work_item_ref="WI-hardgate",
            worktree=str(self.sr / "autopilot" / "worktrees" / "gone-hg"),
            branch=hg_branch,
            start_args={
                "autopilot": {
                    "item": {"id": "WI-hardgate", "alias": "WI-hardgate", "title": "Hard gate item", "repos": ["loome"]},
                    "repo": str(repo),
                    "base": base_sha,
                    "base_branch": "main",
                    "branch": hg_branch,
                    "processed": "ready",
                    "cleaned": True,
                    "brought_back_shas": {str(repo): hg_tip},
                    "auto_accept": {"last_code": "push_failed", "escalated_reason": "post_merge_sha"},
                },
            },
        )
        hg_h4 = hitl.open_item(
            self.sr,
            hitl_type="acceptance_release",
            title="Branch ready for WI-hardgate",
            body="It was merged to main as deadbeef but push failed",
            choices=["accept", "rework"],
            origin={"kind": "run", "mode": "question", "run_id": "run-hg-1", "post_merge_sha": "deadbeef", "failure_code": "push_failed"},
            gate="H4",
            hard_gate=True,
            admission_class="hard_gate",
            work_item_id="WI-hardgate",
            run_id="run-hg-1",
            now=NOW - dt.timedelta(days=2),
        )

        out = autopilot.tick(
            self.sr,
            now=NOW,
            reader=self.reader,
            sched_cfg=SCHED,
            hitl_ctx={"outlets": []},
            launcher=lambda _a, _r: 0,
            resolve_repo=lambda name: repo if name == "loome" else None,
        )
        # Orphaned superseded H4 run was requeued
        self.assertTrue(
            any(r.get("run_id") == "run-sup-1" for r in out["requeued"]),
            f"expected orphaned superseded run requeued, got {out}",
        )
        self.assertNotIn("processed", self.store.get_run("run-sup-1")["start_args"]["autopilot"])
        # Hard gate H4 remains strictly untouched and open
        self.assertEqual(hitl.get(self.sr, hg_h4["id"])["status"], "open")
        self.assertEqual(self.store.get_run("run-hg-1")["start_args"]["autopilot"]["processed"], "ready")

    def test_pass2_does_not_resurrect_answered_h4_and_reconciler_bounds_retries_per_head(self) -> None:
        repo, _bare, base_sha = _init_repo_with_origin(self.tmp, name="loome-nores")
        branch = "autopilot/WI-answered-1"
        tip_sha = _create_feature_branch(repo, branch)
        self.store.create_run(
            "run-ans-1",
            kind="background",
            status="ready",
            work_item_ref="WI-answered-1",
            worktree=str(self.sr / "autopilot" / "worktrees" / "gone-ans"),
            branch=branch,
            start_args={
                "autopilot": {
                    "item": {"id": "WI-answered-1", "alias": "WI-answered-1", "title": "Accepted item", "repos": ["loome"]},
                    "repo": str(repo),
                    "base": base_sha,
                    "base_branch": "main",
                    "branch": branch,
                    "processed": "ready",
                    "cleaned": True,
                    "brought_back_shas": {str(repo): tip_sha},
                },
            },
        )
        h_old = hitl.open_item(
            self.sr,
            hitl_type="acceptance_release",
            title="Branch ready for WI-answered-1 (old)",
            body="Old card",
            choices=["accept", "rework"],
            origin={"kind": "run", "mode": "question", "run_id": "run-ans-1"},
            gate="H4",
            human_review_required=True,
            work_item_id="WI-answered-1",
            run_id="run-ans-1",
            now=NOW - dt.timedelta(days=2),
        )
        h_new = hitl.open_item(
            self.sr,
            hitl_type="acceptance_release",
            title="Branch ready for WI-answered-1 (new)",
            body="New card",
            choices=["accept", "rework"],
            origin={"kind": "run", "mode": "question", "run_id": "run-ans-1"},
            gate="H4",
            human_review_required=True,
            work_item_id="WI-answered-1",
            run_id="run-ans-1",
            now=NOW - dt.timedelta(days=1),
        )
        hitl.close_item(self.sr, h_old["id"], reason="superseded", by="owner", now=NOW - dt.timedelta(hours=12))
        hitl.answer(self.sr, h_new["id"], "accept", by="owner")

        out = autopilot.tick(
            self.sr,
            now=NOW,
            reader=self.reader,
            sched_cfg=SCHED,
            hitl_ctx={"outlets": []},
            launcher=lambda _a, _r: 0,
            resolve_repo=lambda name: repo if name == "loome" else None,
        )
        # Must NOT resurrect run-ans-1 because h_new was already answered accept!
        self.assertFalse(any(r.get("run_id") == "run-ans-1" for r in out["requeued"]), out)
        self.assertEqual(self.store.get_run("run-ans-1")["start_args"]["autopilot"]["processed"], "ready")

        # Loop-prevention test: if a reconciled review_malformed run re-escalates at the same branch head,
        # a second tick must NOT requeue it again.
        branch2 = "autopilot/WI-loop-guard"
        tip2 = _create_feature_branch(repo, branch2, filename="lg.txt")
        self.store.create_run(
            "run-lg-1",
            kind="background",
            status="ready",
            work_item_ref="WI-loop-guard",
            worktree=str(self.sr / "autopilot" / "worktrees" / "gone-lg"),
            branch=branch2,
            start_args={
                "autopilot": {
                    "item": {"id": "WI-loop-guard", "alias": "WI-loop-guard", "title": "Loop guard", "repos": ["loome"]},
                    "repo": str(repo),
                    "base": base_sha,
                    "base_branch": "main",
                    "branch": branch2,
                    "processed": "ready",
                    "cleaned": True,
                    "brought_back_shas": {str(repo): tip2},
                    "auto_accept": {"last_code": "review_malformed", "escalated_reason": "fetch_retries_exhausted"},
                },
            },
        )
        h_lg1 = hitl.open_item(
            self.sr,
            hitl_type="acceptance_release",
            title="Branch ready for WI-loop-guard",
            body="It was not applied automatically: review_malformed",
            choices=["accept", "rework"],
            origin={"kind": "run", "mode": "question", "run_id": "run-lg-1", "failure_code": "review_malformed"},
            gate="H4",
            human_review_required=True,
            work_item_id="WI-loop-guard",
            run_id="run-lg-1",
            now=NOW - dt.timedelta(days=2),
        )
        autopilot.tick(
            self.sr, now=NOW, reader=self.reader, sched_cfg=SCHED,
            hitl_ctx={"outlets": []}, launcher=lambda _a, _r: 0,
            resolve_repo=lambda name: repo if name == "loome" else None,
        )
        self.assertEqual(hitl.get(self.sr, h_lg1["id"])["status"], "closed")
        # Simulate it re-escalating on the exact same branch head
        r_lg = self.store.get_run("run-lg-1")
        sa_lg = dict(r_lg["start_args"])
        sa_lg["autopilot"]["processed"] = "ready"
        sa_lg["autopilot"]["auto_accept"] = {"last_code": "review_malformed", "escalated_reason": "fetch_retries_exhausted"}
        self.store.set_fields("run-lg-1", start_args=sa_lg)
        h_lg2 = hitl.open_item(
            self.sr,
            hitl_type="acceptance_release",
            title="Branch ready for WI-loop-guard (2nd)",
            body="It was not applied automatically: review_malformed",
            choices=["accept", "rework"],
            origin={"kind": "run", "mode": "question", "run_id": "run-lg-1", "failure_code": "review_malformed"},
            gate="H4",
            human_review_required=True,
            work_item_id="WI-loop-guard",
            run_id="run-lg-1",
            now=NOW + dt.timedelta(minutes=1),
        )
        out2 = autopilot.tick(
            self.sr, now=NOW + dt.timedelta(minutes=2), reader=self.reader, sched_cfg=SCHED,
            hitl_ctx={"outlets": []}, launcher=lambda _a, _r: 0,
            resolve_repo=lambda name: repo if name == "loome" else None,
        )
        # Must stay open (loop prevented for unchanged branch head!)
        self.assertEqual(hitl.get(self.sr, h_lg2["id"])["status"], "open", out2)
        self.assertFalse(any(r.get("run_id") == "run-lg-1" for r in out2["requeued"]), out2)


class CrossProjectWorkItemsTests(BaseIsolatedTest):
    """[D-953158a0] Fix cross-project scheduler blindspot in WorkItems.all()."""

    def test_work_items_all_includes_loome_and_configured_projects_but_excludes_unrelated(self) -> None:
        db = data_mod.Data(self.db_path, no_sync=True)
        q_loome = work_items_mod.WorkItems(db, "loome", None)
        q_ws = work_items_mod.WorkItems(db, "demo-workspace", None)
        q_other = work_items_mod.WorkItems(db, "unrelated-project", None)
        q_extra = work_items_mod.WorkItems(db, "extra-harness", None)

        def _add_ready(q: work_items_mod.WorkItems, ref: str, title: str, repos: list[str]) -> str:
            res = q.add(SimpleNamespace(
                source="other", ref=ref, title=title, summary="test",
                bucket="work", type="improvement", kind="improvement", repo=repos,
                priority="P1", requester="owner", assignee=None, link=[],
                received_at=None, due=None, trigger=None, by="tester",
                status="intake", visibility="private", parent=None,
                channel_origin=None, callback=[], input_id=None,
                subject_version=None, derived_from=[], depends_on=[],
                blocks_release=[], warns_release=[], pre_release=[], pre_release_mode=None,
            ))
            wid = res["id"]
            q.decide(SimpleNamespace(
                id=wid, decision="accept", priority="P1", auto_start=True,
                repro=None, reason="ok", by="tester", due=None, revisit_at=None,
                waiting_on=None, trigger=None, clear_trigger=False,
                duplicate_of=None, queue_repro=False, fixed_in=None,
            ))
            return wid

        id_loome = _add_ready(q_loome, "batched-1", "[loome] Batched full-suite regression", ["loome"])
        id_ws = _add_ready(q_ws, "ws-1", "Workspace feature", ["demo_service"])
        id_other = _add_ready(q_other, "other-1", "Unrelated project item", ["other"])
        id_extra = _add_ready(q_extra, "extra-1", "Extra configured project item", ["extra"])

        # Workspace view sees both workspace items AND project="loome" items, NOT unrelated projects
        visible_ids = {i["_id"] for i in q_ws.all()}
        self.assertIn(id_ws, visible_ids)
        self.assertIn(id_loome, visible_ids)
        self.assertNotIn(id_other, visible_ids)
        self.assertNotIn(id_extra, visible_ids)

        # Ready + auto_start listing surfaces the P1 project="loome" item
        ready_ids = {i["id"] for i in q_ws.list(None, None, ready=True, auto_start=True)}
        self.assertIn(id_loome, ready_ids)
        self.assertIn(id_ws, ready_ids)

        # Configured delivery_cfg harness_projects / projects are also included
        q_ws_cfg = work_items_mod.WorkItems(
            db, "demo-workspace", None, delivery_cfg={"harness_projects": ["extra-harness"]},
        )
        cfg_ids = {i["_id"] for i in q_ws_cfg.all()}
        self.assertIn(id_extra, cfg_ids)
        self.assertIn(id_loome, cfg_ids)
        self.assertNotIn(id_other, cfg_ids)


class HitlBatchRecommendCliTests(BaseIsolatedTest):
    """[D-ad2f1c9b] CLI `delivery.py hitl batch-recommend` dry-run, apply, safety guards, CAS, audit trail."""

    def _seed_h6_run(
        self, run_id: str, wi_ref: str, repo_name: str, *, worktree_ok: bool = True, session_id: str | None = "sess-1",
    ) -> Path:
        repo, _bare, base_sha = _init_repo_with_origin(self.tmp, name=f"br-{run_id}")
        branch = f"autopilot/{wi_ref}"
        wt = self.sr / "autopilot" / "worktrees" / f"wt-{run_id}"
        wt.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "-q", "--local", "--no-hardlinks", str(repo), str(wt)], check=True)
        _git(wt, "checkout", "-q", "-b", branch)
        _git(wt, "remote", "remove", "origin")
        if not worktree_ok:
            shutil.rmtree(wt)
        self.store.create_run(
            run_id,
            kind="background",
            status="manual",
            work_item_ref=wi_ref,
            worktree=str(wt),
            branch=branch,
            session_id=session_id,
            error_code="needs_decision",
            start_args={
                "cwd": str(wt),
                "autopilot": {
                    "item": {"id": wi_ref, "alias": wi_ref, "title": f"Task {wi_ref}", "repos": [repo_name]},
                    "repo": str(repo),
                    "base": base_sha,
                },
            },
        )
        return wt

    def test_batch_recommend_dry_run_and_apply_enforces_scope_safety_cas_and_audit(self) -> None:
        # 1. Eligible loome H6 with structured needs + recommended
        self._seed_h6_run("run-br-ok", "WI-ok1", "loome")
        h_ok = hitl.open_item(
            self.sr,
            hitl_type="permission_admin",
            title="Choose caching mode for loome",
            body="Select caching strategy",
            choices=[run_outcome.ANSWER_AND_CONTINUE, "keep folder"],
            recommended=run_outcome.ANSWER_AND_CONTINUE,
            origin={"kind": "run", "mode": "question", "run_id": "run-br-ok"},
            gate="H6",
            outcome={
                "structured": True,
                "outcome": "needs_decision",
                "summary": "Need caching strategy choice",
                "needs": [
                    {
                        "id": "q1",
                        "kind": "decision",
                        "question": "Which cache backend?",
                        "why": "Affects disk footprint",
                        "options": ["sqlite", "json"],
                        "recommended": "sqlite",
                    }
                ],
            },
            work_item_id="WI-ok1",
            run_id="run-br-ok",
            now=NOW,
        )

        # 2. Eligible non-loome H6 (different scope: demo_service) -> excluded by --scope loome
        self._seed_h6_run("run-br-biz", "WI-biz1", "demo_service")
        h_biz = hitl.open_item(
            self.sr,
            hitl_type="permission_admin",
            title="Course mall button color",
            body="Pick color",
            choices=[run_outcome.ANSWER_AND_CONTINUE, "keep folder"],
            recommended=run_outcome.ANSWER_AND_CONTINUE,
            origin={"kind": "run", "mode": "question", "run_id": "run-br-biz"},
            gate="H6",
            outcome={
                "structured": True,
                "outcome": "needs_decision",
                "summary": "Need color choice",
                "needs": [
                    {"id": "q1", "kind": "decision", "question": "Color?", "options": ["blue", "green"], "recommended": "blue"}
                ],
            },
            work_item_id="WI-biz1",
            run_id="run-br-biz",
            now=NOW,
        )

        # 3. Hard-gate loome item -> MUST BE SKIPPED
        self._seed_h6_run("run-br-hg", "WI-hg1", "loome")
        h_hg = hitl.open_item(
            self.sr,
            hitl_type="permission_admin",
            title="Delete production records in loome.db?",
            body="Hard gate delete",
            choices=[run_outcome.ANSWER_AND_CONTINUE, "do not"],
            recommended="do not",
            origin={"kind": "run", "mode": "question", "run_id": "run-br-hg"},
            gate="H6",
            hard_gate=True,
            admission_class="hard_gate",
            work_item_id="WI-hg1",
            run_id="run-br-hg",
            now=NOW,
        )

        # 4. Structured irreversible / permission need on loome item -> MUST BE SKIPPED
        self._seed_h6_run("run-br-irrev", "WI-irrev1", "loome")
        h_irrev = hitl.open_item(
            self.sr,
            hitl_type="permission_admin",
            title="Purge historical loome DB rows",
            body="Irreversible cleanup",
            choices=[run_outcome.ANSWER_AND_CONTINUE, "keep folder"],
            recommended=run_outcome.ANSWER_AND_CONTINUE,
            origin={"kind": "run", "mode": "question", "run_id": "run-br-irrev", "irreversible": True},
            gate="H6",
            outcome={
                "structured": True,
                "outcome": "needs_decision",
                "summary": "Needs approval to purge DB",
                "needs": [
                    {
                        "id": "q1",
                        "kind": "permission",
                        "question": "Allow purge?",
                        "options": ["yes", "no"],
                        "recommended": "yes",
                    }
                ],
            },
            work_item_id="WI-irrev1",
            run_id="run-br-irrev",
            now=NOW,
        )

        # 5. Missing recommended -> MUST BE SKIPPED
        self._seed_h6_run("run-br-norec", "WI-norec1", "loome")
        h_norec = hitl.open_item(
            self.sr,
            hitl_type="permission_admin",
            title="Open question without recommendation",
            body="No rec",
            choices=[run_outcome.ANSWER_AND_CONTINUE, "keep folder"],
            recommended=None,
            origin={"kind": "run", "mode": "question", "run_id": "run-br-norec"},
            gate="H6",
            outcome={
                "structured": True,
                "outcome": "needs_decision",
                "summary": "No rec",
                "needs": [{"id": "q1", "kind": "decision", "question": "Pick?", "options": ["A", "B"], "recommended": None}],
            },
            work_item_id="WI-norec1",
            run_id="run-br-norec",
            now=NOW,
        )

        # 6. Insufficient context (unstructured outcome) -> MUST BE SKIPPED
        self._seed_h6_run("run-br-insuff", "WI-insuff1", "loome")
        h_insuff = hitl.open_item(
            self.sr,
            hitl_type="permission_admin",
            title="Unstructured stop",
            body="Stopped without structured result",
            choices=[run_outcome.ANSWER_AND_CONTINUE, "keep folder"],
            recommended=run_outcome.ANSWER_AND_CONTINUE,
            origin={"kind": "run", "mode": "question", "run_id": "run-br-insuff"},
            gate="H6",
            outcome={"structured": False, "outcome": None, "summary": "", "needs": []},
            work_item_id="WI-insuff1",
            run_id="run-br-insuff",
            now=NOW,
        )

        # 7. Unanswerable H6 (missing session_id) -> MUST BE SKIPPED cleanly, never crash
        self._seed_h6_run("run-br-nosess", "WI-nosess1", "loome", session_id=None)
        h_nosess = hitl.open_item(
            self.sr,
            hitl_type="permission_admin",
            title="Unanswerable run without session",
            body="No session",
            choices=[run_outcome.ANSWER_AND_CONTINUE, "keep folder"],
            recommended=run_outcome.ANSWER_AND_CONTINUE,
            origin={"kind": "run", "mode": "question", "run_id": "run-br-nosess"},
            gate="H6",
            outcome={
                "structured": True,
                "outcome": "needs_decision",
                "summary": "Need choice",
                "needs": [{"id": "q1", "kind": "decision", "question": "Pick?", "options": ["A", "B"], "recommended": "A"}],
            },
            work_item_id="WI-nosess1",
            run_id="run-br-nosess",
            now=NOW,
        )

        # 8. Destructive H6 (`save and remove` / `explicit_review` / `human_review_required`) -> MUST BE SKIPPED
        self._seed_h6_run("run-br-del", "WI-del1", "loome")
        h_del = hitl.open_item(
            self.sr,
            hitl_type="permission_admin",
            title="Run WI-del1 failed; remove worktree?",
            body="Save and remove worktree",
            choices=[autopilot.SAVE_AND_REMOVE, "keep folder"],
            recommended=autopilot.SAVE_AND_REMOVE,
            origin={"kind": "run", "mode": "question", "run_id": "run-br-del"},
            gate="H6",
            admission_class="explicit_review",
            human_review_required=True,
            work_item_id="WI-del1",
            run_id="run-br-del",
            now=NOW,
        )

        # 9. Second eligible loome H6 (to test --limit counts accuracy)
        self._seed_h6_run("run-br-ok2", "WI-ok2", "loome")
        h_ok2 = hitl.open_item(
            self.sr,
            hitl_type="permission_admin",
            title="Choose logging format for loome",
            body="Select format",
            choices=[run_outcome.ANSWER_AND_CONTINUE, "keep folder"],
            recommended=run_outcome.ANSWER_AND_CONTINUE,
            origin={"kind": "run", "mode": "question", "run_id": "run-br-ok2"},
            gate="H6",
            outcome={
                "structured": True,
                "outcome": "needs_decision",
                "summary": "Need format",
                "needs": [{"id": "q1", "kind": "decision", "question": "Format?", "options": ["jsonl", "text"], "recommended": "jsonl"}],
            },
            work_item_id="WI-ok2",
            run_id="run-br-ok2",
            now=NOW,
        )

        # Dry-run with --limit 1 verifies total_eligible vs selected counts
        rc_lim, dry_lim = self._run_cli("hitl", "batch-recommend", "--scope", "loome", "--limit", "1")
        self.assertEqual(rc_lim, 0, dry_lim)
        self.assertTrue(dry_lim["data"]["truncated"])
        self.assertEqual(dry_lim["data"]["counts"]["eligible"], 2)
        self.assertEqual(dry_lim["data"]["counts"]["selected"], 1)
        self.assertEqual(
            dry_lim["data"]["counts"]["scanned"],
            dry_lim["data"]["counts"]["eligible"] + dry_lim["data"]["counts"]["skipped"],
        )

        # Dry-run default preview with --scope loome
        rc, dry = self._run_cli("hitl", "batch-recommend", "--scope", "loome")
        self.assertEqual(rc, 0, dry)
        self.assertTrue(dry["ok"])
        data = dry["data"]
        self.assertTrue(data["dry_run"])
        self.assertEqual(data["scope"], "loome")
        self.assertEqual([c["id"] for c in data["candidates"]], [h_ok["id"], h_ok2["id"]])
        self.assertEqual(data["applied"], [])
        self.assertEqual(data["skipped_label"], "skipped (manual review required)")
        skipped_by_id = {s["id"]: s for s in data["skipped"]}
        self.assertIn(h_hg["id"], skipped_by_id)
        self.assertEqual(skipped_by_id[h_hg["id"]]["reason"], "hard_gate")
        self.assertIn(h_irrev["id"], skipped_by_id)
        self.assertIn(h_norec["id"], skipped_by_id)
        self.assertEqual(skipped_by_id[h_norec["id"]]["reason"], "missing_recommended")
        self.assertIn(h_insuff["id"], skipped_by_id)
        self.assertEqual(skipped_by_id[h_insuff["id"]]["reason"], "insufficient_context")
        self.assertIn(h_nosess["id"], skipped_by_id)
        self.assertEqual(skipped_by_id[h_nosess["id"]]["reason"], "run_not_answerable")
        self.assertIn(h_del["id"], skipped_by_id)
        self.assertEqual(skipped_by_id[h_del["id"]]["reason"], "human_review_required")
        # Non-loome item excluded by scope filter (not in candidates and not in loome skipped)
        self.assertNotIn(h_biz["id"], [c["id"] for c in data["candidates"]])
        self.assertNotIn(h_biz["id"], skipped_by_id)
        # Dry-run wrote nothing
        self.assertEqual(hitl.get(self.sr, h_ok["id"])["status"], "open")

        # --apply without --by -> exit 2 usage
        rc_err, err = self._run_cli("hitl", "batch-recommend", "--scope", "loome", "--apply")
        self.assertEqual(rc_err, 2, err)
        self.assertFalse(err["ok"])
        self.assertEqual(err["error"]["code"], "usage")

        # --apply with --by -> applies eligible items only, leaves unsafe/out-of-scope items open, writes audit trail
        rc_app, applied = self._run_cli(
            "hitl", "batch-recommend", "--scope", "loome", "--apply", "--by", "owner",
        )
        self.assertEqual(rc_app, 0, applied)
        adata = applied["data"]
        self.assertFalse(adata["dry_run"])
        self.assertEqual([a["id"] for a in adata["applied"]], [h_ok["id"], h_ok2["id"]])
        self.assertEqual(adata["conflicts"], [])
        self.assertEqual(adata["errors"], [])

        # Verify h_ok closed with structured need answer
        ok_closed = hitl.get(self.sr, h_ok["id"])
        self.assertEqual(ok_closed["status"], "closed")
        self.assertEqual(ok_closed["answer"], run_outcome.ANSWER_AND_CONTINUE)
        self.assertEqual(ok_closed["answer_meta"]["answers"][0]["id"], "q1")
        self.assertEqual(ok_closed["answer_meta"]["answers"][0]["answer"], "sqlite")
        self.assertIn("batch_recommend", ok_closed["answer_meta"])

        # Verify unsafe & out-of-scope items remain open
        for untouched_id in (h_biz["id"], h_hg["id"], h_irrev["id"], h_norec["id"], h_insuff["id"], h_nosess["id"], h_del["id"]):
            self.assertEqual(hitl.get(self.sr, untouched_id)["status"], "open", untouched_id)

        # Verify audit trail file exists with 0600 permissions and structured records
        audit_path = Path(adata["audit_log"])
        self.assertTrue(audit_path.is_file())
        self.assertEqual(stat.S_IMODE(os.lstat(audit_path).st_mode), 0o600)
        audit_rows = [json.loads(ln) for ln in audit_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(audit_rows), 2)
        self.assertEqual(audit_rows[0]["item_id"], h_ok["id"])
        self.assertEqual(audit_rows[0]["by"], "owner")
        self.assertEqual(audit_rows[0]["scope"], "loome")
        self.assertEqual(audit_rows[0]["status"], "applied")

    def test_batch_recommend_cas_conflict_detected_without_overwriting(self) -> None:
        self._seed_h6_run("run-br-cas", "WI-cas1", "loome")
        h_cas = hitl.open_item(
            self.sr,
            hitl_type="permission_admin",
            title="CAS race test",
            body="Select option",
            choices=[run_outcome.ANSWER_AND_CONTINUE, "keep folder"],
            recommended=run_outcome.ANSWER_AND_CONTINUE,
            origin={"kind": "run", "mode": "question", "run_id": "run-br-cas"},
            gate="H6",
            outcome={
                "structured": True,
                "outcome": "needs_decision",
                "summary": "Pick A or B",
                "needs": [{"id": "q1", "kind": "decision", "question": "Pick?", "options": ["A", "B"], "recommended": "A"}],
            },
            work_item_id="WI-cas1",
            run_id="run-br-cas",
            now=NOW,
        )
        # Import delivery and inject a concurrent close right before CAS check
        import delivery as delivery_mod

        orig_get = hitl.get
        closed_once = {"done": False}

        def _racy_get(sr: Path, iid: str):
            if iid == h_cas["id"] and not closed_once["done"]:
                closed_once["done"] = True
                hitl.close_item(sr, iid, reason="answered", answer="keep folder", by="concurrent-user")
            return orig_get(sr, iid)

        args = delivery_mod.build_parser().parse_args([
            "--config", str(self.cfg_path), "--db", str(self.db_path),
            "hitl", "batch-recommend", "--scope", "loome", "--apply", "--by", "owner",
        ])
        with mock.patch.object(hitl, "get", side_effect=_racy_get):
            with self.assertRaises(hitl.HitlError) as ctx_err:
                delivery_mod.run_hitl(args)
        self.assertEqual(ctx_err.exception.code, "partial_conflict")
        extra = ctx_err.exception.extra
        self.assertEqual(extra["applied"], [])
        self.assertEqual([c["id"] for c in extra["conflicts"]], [h_cas["id"]])
        self.assertEqual(orig_get(self.sr, h_cas["id"])["answer"], "keep folder")

        # Verify CLI main() maps partial_conflict to EXIT_CONFLICT (3)
        h_cas2 = hitl.open_item(
            self.sr,
            hitl_type="permission_admin",
            title="CAS exit-3 test",
            body="Select option",
            choices=[run_outcome.ANSWER_AND_CONTINUE, "keep folder"],
            recommended=run_outcome.ANSWER_AND_CONTINUE,
            origin={"kind": "run", "mode": "question", "run_id": "run-br-cas"},
            gate="H6",
            outcome={
                "structured": True,
                "outcome": "needs_decision",
                "summary": "Pick A or B",
                "needs": [{"id": "q1", "kind": "decision", "question": "Pick?", "options": ["A", "B"], "recommended": "A"}],
            },
            work_item_id="WI-cas1",
            run_id="run-br-cas",
            now=NOW,
        )
        closed_twice = {"done": False}

        def _racy_get2(sr: Path, iid: str):
            if iid == h_cas2["id"] and not closed_twice["done"]:
                closed_twice["done"] = True
                hitl.close_item(sr, iid, reason="answered", answer="keep folder", by="concurrent-user")
            return orig_get(sr, iid)

        with mock.patch.object(hitl, "get", side_effect=_racy_get2):
            with mock.patch.object(delivery_mod, "emit"):
                exit_code = delivery_mod.main([
                    "--config", str(self.cfg_path), "--db", str(self.db_path),
                    "hitl", "batch-recommend", "--scope", "loome", "--apply", "--by", "owner",
                ])
        self.assertEqual(exit_code, delivery_mod.EXIT_CONFLICT)


if __name__ == "__main__":
    unittest.main()
