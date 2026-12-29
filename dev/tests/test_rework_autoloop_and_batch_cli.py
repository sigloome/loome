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
            [
                {
                    "tool": "Bash",
                    "_class": "GATE",
                    "source": "hook",
                    "kind": "push",
                    "command_prefix": "git push",
                    "path": "/tmp/example",
                    "url": "https://example.invalid/push",
                    "pattern": "git push*",
                    "target": "origin/main",
                    "detail": "remote push denied",
                }
            ],
        )
        self.assertEqual(len(gate_item["denials"]), 1)
        self.assertEqual(gate_item["denials"][0]["tool"], "Bash")
        self.assertEqual(gate_item["denials"][0]["kind"], "push")
        self.assertEqual(gate_item["denials"][0]["class"], "GATE")
        self.assertEqual(gate_item["denials"][0]["path"], "/tmp/example")
        self.assertEqual(gate_item["denials"][0]["url"], "https://example.invalid/push")
        self.assertEqual(gate_item["denials"][0]["pattern"], "git push*")
        self.assertEqual(gate_item["denials"][0]["target"], "origin/main")
        self.assertEqual(gate_item["denials"][0]["detail"], "remote push denied")

        # `review_malformed` (in OPS_ERROR_CODES) routes to ops_recovery instead of opening a human H4 card
        h4_ops = items_helper.h4(
            row, str(repo), base_sha,
            applied={"ok": False, "code": "review_malformed", "detail": "invalid json"},
            outcome=run_outcome.clean({
                "outcome": "done", "summary": "Added new_mod", "done": ["new_mod.py"], "left": [], "needs": [],
            }),
            human_review_required=True,
            review_info={"review_status": "failed", "review_path": None},
        )
        self.assertEqual(h4_ops["channel"], "ops_recovery")
        self.assertEqual(h4_ops["code"], "review_malformed")

        # `review_must_fix` fail_code takes precedence over generic review_info['review_status']='failed'
        h4_rev_mf = items_helper.h4(
            row, str(repo), base_sha,
            applied={"ok": False, "code": "review_must_fix", "detail": "1 must-fix"},
            outcome=run_outcome.clean({
                "outcome": "done", "summary": "Added new_mod", "done": ["new_mod.py"], "left": [], "needs": [],
            }),
            human_review_required=True,
            review_info={"review_status": "failed", "review_path": rev_rel},
        )
        self.assertEqual(h4_rev_mf["review"]["status"], "fail")
        self.assertEqual(h4_rev_mf["review"]["code"], "review_must_fix")

        # Non-review Stage B failure detail does not leak onto a clean review object
        h4_stage_b = items_helper.h4(
            row, str(repo), base_sha,
            applied={"ok": False, "code": "push_failed", "detail": "remote rejected push"},
            outcome=run_outcome.clean({
                "outcome": "done", "summary": "Added new_mod", "done": ["new_mod.py"], "left": [], "needs": [],
            }),
            human_review_required=True,
            review_info={"review_status": "clean", "review_path": None},
        )
        self.assertEqual(h4_stage_b["review"]["status"], "pass")
        self.assertNotIn("detail", h4_stage_b["review"])

        # Falsy applied/accepted with empty or missing `code` routes to ask_human cleanly instead of crashing request_acceptance
        h4_empty_code = items_helper.h4(
            row, str(repo), base_sha,
            applied={"ok": False, "code": "", "detail": "unclassified apply failure"},
            outcome=run_outcome.clean({
                "outcome": "done", "summary": "Added new_mod", "done": ["new_mod.py"], "left": [], "needs": [],
            }),
        )
        self.assertEqual(h4_empty_code["gate"], "H4")
        self.assertEqual(h4_empty_code["admission_class"], "human_reply")
        self.assertTrue(h4_empty_code["apply_status"]["not_applied"])

    def test_should_defer_wake_handles_done_rework_and_excludes_stopped_custody(self) -> None:
        """`_should_defer_wake` defers `done` runs with pending H4 rework and ignores `stopped` custody."""
        repo, _base, _tip, h4_done = self._seed_settled_h4_run(run_id="run-wake-done", wi_ref="WI-wake-done")
        self.store.transition("run-wake-done", ["ready"], "done")
        hitl.answer(self.sr, h4_done["id"], "rework", text="Fix done run", by="owner")
        row_done = self.store.get_run("run-wake-done")
        self.assertTrue(autopilot._should_defer_wake(self.sr, row_done))

        _repo2, _base2, _tip2, h4_stop = self._seed_settled_h4_run(run_id="run-wake-stop", wi_ref="WI-wake-stop")
        row_stop = self.store.get_run("run-wake-stop")
        sa_stop = dict(row_stop["start_args"])
        sa_stop["autopilot"]["custody"] = "stopped"
        self.store.set_fields("run-wake-stop", start_args=sa_stop)
        hitl.answer(self.sr, h4_stop["id"], "rework", text="Stopped run", by="owner")
        self.assertFalse(autopilot._should_defer_wake(self.sr, self.store.get_run("run-wake-stop")))

    def test_h4_rework_no_target_plain_workspace_consumes_h4_and_stops_wake_deferral(self) -> None:
        """H4 rework on a plain-workspace run with no target repo/branch marks H4 consumed,
        clears `rework_requested`, records ops_recovery, and stops infinite wake deferral."""
        ws_dir = self.tmp / "plain-ws"
        ws_dir.mkdir(parents=True, exist_ok=True)
        self.store.create_run(
            "run-plain-rw",
            kind="background",
            status="ready",
            work_item_ref="WI-plain-rw",
            worktree=str(ws_dir),
            branch=None,
            start_args={
                "cwd": str(ws_dir),
                "autopilot": {
                    "item": {"id": "WI-plain-rw", "alias": "WI-plain-rw", "title": "Plain ws task", "repos": []},
                    "plain_workspace": True,
                    "processed": "ready",
                },
            },
        )
        h4 = hitl.open_item(
            self.sr,
            hitl_type="acceptance_release",
            title="Branch ready for WI-plain-rw",
            body="Plain workspace output ready",
            choices=["accept", "rework"],
            origin={"kind": "run", "mode": "question", "run_id": "run-plain-rw"},
            gate="H4",
            human_review_required=True,
            work_item_id="WI-plain-rw",
            run_id="run-plain-rw",
            now=NOW - dt.timedelta(hours=1),
        )
        rc, res = self._run_cli("hitl", "answer", h4["id"], "rework", "--text", "Adjust report", "--by", "owner")
        self.assertEqual(rc, 0, res)
        self.assertTrue(autopilot._should_defer_wake(self.sr, self.store.get_run("run-plain-rw")))

        out = autopilot.tick(
            self.sr,
            now=NOW,
            reader=self.reader,
            sched_cfg=SCHED,
            hitl_ctx={"outlets": []},
            launcher=lambda _a, _r: 0,
            resolve_repo=lambda _name: None,
        )
        self.assertTrue(hitl.get(self.sr, h4["id"])["consumed"], out)
        row_after = self.store.get_run("run-plain-rw")
        self.assertNotIn("rework_requested", row_after["start_args"]["autopilot"])
        self.assertFalse(autopilot._should_defer_wake(self.sr, row_after))
        skipped = out.get("rework_skipped") or []
        self.assertTrue(any(s.get("run_id") == "run-plain-rw" and s.get("reason") == "no_target" for s in skipped), out)
        ops_events = hitl.list_ops_recovery(self.sr)
        self.assertTrue(
            any(
                e.get("code") == "rework_no_target" and (e.get("binding") or {}).get("run_id") == "run-plain-rw"
                for e in ops_events
            ),
            ops_events,
        )

    def test_h4_rework_resets_exhausted_auto_continue_attempts(self) -> None:
        """H4 rework clears exhausted `auto_continue_attempts` so the reworked run gets a fresh continuation cycle."""
        repo, _base, _tip, h4 = self._seed_settled_h4_run(
            run_id="run-rw-ac-reset", wi_ref="WI-rw-ac-reset", branch="autopilot/WI-rw-ac-reset",
        )
        row = self.store.get_run("run-rw-ac-reset")
        sa = dict(row["start_args"])
        sa["autopilot"]["auto_continue_attempts"] = 3
        sa["autopilot"]["auto_continue_stopped"] = {"reason": "max_retries_exhausted"}
        self.store.set_fields("run-rw-ac-reset", start_args=sa)

        rc, res = self._run_cli("hitl", "answer", h4["id"], "rework", "--text", "Retry with fix", "--by", "owner")
        self.assertEqual(rc, 0, res)

        out = autopilot.tick(
            self.sr,
            now=NOW,
            reader=self.reader,
            sched_cfg=SCHED,
            hitl_ctx={"outlets": []},
            launcher=lambda _a, _r: 0,
            resolve_repo=lambda name: repo if name == "loome" else None,
        )
        row_after = self.store.get_run("run-rw-ac-reset")
        ap_after = row_after["start_args"]["autopilot"]
        self.assertNotIn("auto_continue_attempts", ap_after, out)
        self.assertNotIn("auto_continue_stopped", ap_after, out)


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
                    "auto_continue_attempts": 3,
                    "auto_continue_stopped": {"reason": "max_retries_exhausted"},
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
        self.assertNotIn("auto_continue_attempts", ap)
        self.assertNotIn("auto_continue_stopped", ap)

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

        # Non-env `fetch_retries_exhausted` (last_code='review_malformed') must NOT be treated as a git env latch
        can_break, break_rsn = autopilot._should_break_escalation_latch(
            {"auto_accept": {"last_code": "review_malformed", "escalated_reason": "fetch_retries_exhausted"}},
            current_generation="gen-1",
            env_health_map={str(repo): {"status": "ok"}},
        )
        self.assertFalse(can_break)
        self.assertIsNone(break_rsn)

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

        # Freshly exhausted `review_malformed` with current `escalated_generation` must stay open on the next tick
        branch_fresh = "autopilot/IT-fresh-rm"
        tip_fresh = _create_feature_branch(repo, branch_fresh, filename="fresh_rm.txt")
        fresh_target = [{"name": "loome", "repo": str(repo), "branch": branch_fresh, "base": base_sha, "base_branch": "main"}]
        fresh_env_health = autopilot._probe_targets_env_health(self.sr, fresh_target)
        fresh_gen = autopilot._delivery_generation(fresh_target, env_health_map=fresh_env_health)
        self.store.create_run(
            "run-rm-fresh",
            kind="background",
            status="ready",
            work_item_ref="IT-fresh-rm",
            worktree=str(self.sr / "autopilot" / "worktrees" / "gone-wt-rm-fresh"),
            branch=branch_fresh,
            start_args={
                "autopilot": {
                    "item": {"id": "IT-fresh-rm", "alias": "IT-fresh-rm", "title": "Fresh malformed", "repos": ["loome"]},
                    "repo": str(repo),
                    "base": base_sha,
                    "base_branch": "main",
                    "branch": branch_fresh,
                    "processed": "ready",
                    "cleaned": True,
                    "brought_back_shas": {str(repo): tip_fresh},
                    "auto_accept": {
                        "last_code": "review_malformed",
                        "escalated_reason": "fetch_retries_exhausted",
                        "escalated_generation": fresh_gen,
                    },
                },
            },
        )
        h4_fresh = hitl.open_item(
            self.sr,
            hitl_type="acceptance_release",
            title="Branch ready for IT-fresh-rm",
            body="It was not applied automatically: review_malformed",
            choices=["accept", "rework"],
            origin={"kind": "run", "mode": "question", "run_id": "run-rm-fresh", "failure_code": "review_malformed"},
            gate="H4",
            human_review_required=True,
            work_item_id="IT-fresh-rm",
            run_id="run-rm-fresh",
            now=NOW - dt.timedelta(minutes=5),
        )
        out_fresh = autopilot.tick(
            self.sr,
            now=NOW + dt.timedelta(minutes=1),
            reader=self.reader,
            sched_cfg=SCHED,
            hitl_ctx={"outlets": []},
            launcher=lambda _a, _r: 0,
            resolve_repo=lambda name: repo if name == "loome" else None,
        )
        # Freshly exhausted `review_malformed` with current `escalated_generation` is NOT requeued by Pass 1
        # (and its ops-error card is migrated to ops_recovery rather than requeued_auto_recovery)
        self.assertFalse(any(r.get("run_id") == "run-rm-fresh" for r in out_fresh["requeued"]), out_fresh)
        self.assertFalse(any(r.get("run_id") == "run-rm-fresh" for r in out_fresh["reconciled"]), out_fresh)
        self.assertEqual(hitl.get(self.sr, h4_fresh["id"])["close_reason"], "migrated_ops_recovery", out_fresh)

    def test_main_not_synced_auto_heals_ff_and_fails_closed_on_ahead_diverged_dirty(self) -> None:
        self.assertNotIn("main_not_synced", autopilot._AUTO_ACCEPT_NON_RETRYABLE)
        self.assertIn("main_not_synced", autopilot._AUTO_ACCEPT_ENV_TRANSIENT_CODES)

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

        # Case 2: ahead or diverged main fails closed (never pushes unreviewed/untested commits directly to origin/main)
        repo2, bare2, _ = _init_repo_with_origin(self.tmp, name="loome-div")
        (repo2 / "local_only.txt").write_text("local\n", encoding="utf-8")
        _git(repo2, "add", "local_only.txt")
        _git(repo2, "commit", "-q", "-m", "local commit")
        local_head = _git(repo2, "rev-parse", "main").stdout.strip()
        origin_before = _git(repo2, "rev-parse", "origin/main").stdout.strip()

        heal_ahead = autopilot._auto_heal_main_not_synced(repo2, sr=self.sr)
        self.assertFalse(heal_ahead["ok"])
        self.assertEqual(heal_ahead["code"], "main_ahead_requires_human")
        _git(repo2, "fetch", "-q", "origin", "main")
        self.assertEqual(_git(repo2, "rev-parse", "origin/main").stdout.strip(), origin_before)

        peer2 = self.tmp / "peer2"
        subprocess.run(["git", "clone", "-q", str(bare2), str(peer2)], check=True)
        (peer2 / "remote_only.txt").write_text("remote\n", encoding="utf-8")
        _git(peer2, "add", "remote_only.txt")
        _git(peer2, "commit", "-q", "-m", "remote commit")
        _git(peer2, "push", "-q", "origin", "main")
        remote_head = _git(peer2, "rev-parse", "HEAD").stdout.strip()

        heal_div = autopilot._auto_heal_main_not_synced(repo2, sr=self.sr)
        self.assertFalse(heal_div["ok"])
        self.assertEqual(heal_div["code"], "main_diverged_requires_human")
        self.assertEqual(_git(repo2, "rev-parse", "main").stdout.strip(), local_head)
        _git(repo2, "fetch", "-q", "origin", "main")
        self.assertEqual(_git(repo2, "rev-parse", "origin/main").stdout.strip(), remote_head)

        # Case 3: dirty checkout -> refuses safely without modifying files
        (repo2 / "untracked.txt").write_text("dirty\n", encoding="utf-8")
        heal3 = autopilot._auto_heal_main_not_synced(repo2, sr=self.sr)
        self.assertFalse(heal3["ok"])
        self.assertEqual(heal3["code"], "main_dirty")
        self.assertTrue((repo2 / "untracked.txt").is_file())

        # Case 4: _settle_self_apply_result preserves main_sync_failed:<code> when heal fails
        branch_dirty = "autopilot/WI-mns-dirty"
        tip_dirty = _create_feature_branch(repo2, branch_dirty, filename="dirty_feat.txt")
        self.store.create_run(
            "run-mns-dirty",
            kind="background",
            status="ready",
            work_item_ref="WI-mns-dirty",
            worktree=str(self.sr / "autopilot" / "worktrees" / "gone-mns-dirty"),
            branch=branch_dirty,
            start_args={
                "autopilot": {
                    "item": {"id": "WI-mns-dirty", "alias": "WI-mns-dirty", "title": "Dirty main", "repos": ["loome"]},
                    "repo": str(repo2),
                    "base": local_head,
                    "base_branch": "main",
                    "branch": branch_dirty,
                    "outcome": run_outcome.clean({"outcome": "done", "summary": "done", "done": ["x"], "left": [], "needs": []}),
                    "brought_back_shas": {str(repo2): tip_dirty},
                },
            },
        )
        dirty_row = self.store.get_run("run-mns-dirty")
        dirty_sa = autopilot._sa(dirty_row)
        dirty_ap = autopilot._ap(dirty_sa)
        target_dirty = {"name": "loome", "repo": str(repo2), "branch": branch_dirty, "base": local_head}
        out_dirty: dict = {"items_opened": [], "warnings": [], "closed_questions": [], "requeued": []}
        handled = autopilot._settle_self_apply_result(
            self.sr, self.store, autopilot._Items(self.sr, {}, NOW),
            dirty_row, dirty_sa, dirty_ap,
            {"enabled": True, "auto_continue": {"enabled": True, "max_attempts": 3}},
            out_dirty, NOW, None,
            target_dirty, [target_dirty],
            {"ok": False, "code": "main_not_synced", "detail": "differ"},
            None, [], False,
        )
        self.assertFalse(handled)
        aa_dirty = dirty_ap.get("auto_accept") or {}
        self.assertEqual(aa_dirty.get("escalated_reason"), "main_sync_failed:main_dirty")
        self.assertNotIn("next_retry_at", aa_dirty)
        self.assertTrue(aa_dirty.get("escalated_generation"))
        self.assertIsInstance(aa_dirty.get("escalated_env_health"), dict)
        same_gen = aa_dirty["escalated_generation"]
        self.assertEqual(
            autopilot._should_break_escalation_latch(
                dirty_ap, current_generation=same_gen, env_health_map={str(repo2): {"status": "dirty"}},
            ),
            (False, None),
        )
        self.assertEqual(
            autopilot._should_break_escalation_latch(
                dirty_ap, current_generation="gen-after-clean", env_health_map={str(repo2): {"status": "ok"}},
            ),
            (True, "generation_changed"),
        )

        # Case 4b: transient `fetch_failed` during main_not_synced heal keeps retry_backoff (no immediate H4)
        self.store.create_run(
            "run-mns-fetch",
            kind="background",
            status="ready",
            work_item_ref="WI-mns-fetch",
            worktree=str(self.sr / "autopilot" / "worktrees" / "gone-mns-fetch"),
            branch=branch_dirty,
            start_args={
                "autopilot": {
                    "item": {"id": "WI-mns-fetch", "alias": "WI-mns-fetch", "title": "Fetch fail main", "repos": ["loome"]},
                    "repo": str(repo2),
                    "base": local_head,
                    "base_branch": "main",
                    "branch": branch_dirty,
                    "outcome": run_outcome.clean({"outcome": "done", "summary": "done", "done": ["x"], "left": [], "needs": []}),
                    "brought_back_shas": {str(repo2): tip_dirty},
                },
            },
        )
        fetch_row = self.store.get_run("run-mns-fetch")
        fetch_sa = autopilot._sa(fetch_row)
        fetch_ap = autopilot._ap(fetch_sa)
        out_fetch: dict = {"items_opened": [], "warnings": [], "closed_questions": [], "requeued": []}
        with mock.patch.object(
            autopilot,
            "_auto_heal_main_not_synced",
            return_value={"ok": False, "code": "fetch_failed", "detail": "network unreachable"},
        ):
            handled_fetch = autopilot._settle_self_apply_result(
                self.sr, self.store, autopilot._Items(self.sr, {}, NOW),
                fetch_row, fetch_sa, fetch_ap,
                {"enabled": True, "auto_continue": {"enabled": True, "max_attempts": 3}},
                out_fetch, NOW, None,
                target_dirty, [target_dirty],
                {"ok": False, "code": "main_not_synced", "detail": "differ"},
                None, [], False,
            )
        self.assertTrue(handled_fetch, out_fetch)
        aa_fetch = (self.store.get_run("run-mns-fetch")["start_args"]["autopilot"].get("auto_accept") or {})
        self.assertTrue(aa_fetch.get("next_retry_at"))
        self.assertNotIn("escalated_reason", aa_fetch)
        self.assertEqual(out_fetch["items_opened"], [])
        self.assertEqual(dirty_ap["auto_accept"]["escalated_reason"], "main_sync_failed:main_dirty")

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
        # Loop prevented for unchanged branch head (never requeued or reconciled again; ops-error card migrated to ops_recovery)
        self.assertFalse(any(r.get("run_id") == "run-lg-1" for r in out2["requeued"]), out2)
        self.assertFalse(any(r.get("run_id") == "run-lg-1" for r in out2["reconciled"]), out2)
        self.assertEqual(hitl.get(self.sr, h_lg2["id"])["close_reason"], "migrated_ops_recovery", out2)

    def test_reconciler_respects_auto_continue_disabled_for_rebase_conflict(self) -> None:
        """When auto_continue.enabled is False, reconciler does not close H4 or spawn rebase agent."""
        (self.sr / "config" / "autopilot.json").write_text(
            json.dumps({"enabled": True, "auto_continue": {"enabled": False, "max_attempts": 3}}),
            encoding="utf-8",
        )
        repo, _bare, base_sha = _init_repo_with_origin(self.tmp, name="loome-ac-off")
        branch = "autopilot/WI-ac-off"
        tip_sha = _create_feature_branch(repo, branch)
        self.store.create_run(
            "run-ac-off",
            kind="background",
            status="ready",
            work_item_ref="WI-ac-off",
            worktree=str(self.sr / "autopilot" / "worktrees" / "gone-ac-off"),
            branch=branch,
            start_args={
                "autopilot": {
                    "item": {"id": "WI-ac-off", "alias": "WI-ac-off", "title": "AC off", "repos": ["loome"]},
                    "repo": str(repo),
                    "base": base_sha,
                    "base_branch": "main",
                    "branch": branch,
                    "processed": "ready",
                    "cleaned": True,
                    "brought_back_shas": {str(repo): tip_sha},
                    "auto_accept": {"last_code": "rebase_conflict", "escalated_reason": "non_retryable:rebase_conflict"},
                    "auto_continue_attempts": 3,
                    "auto_continue_stopped": {"reason": "max_retries_exhausted"},
                },
            },
        )
        h4 = hitl.open_item(
            self.sr,
            hitl_type="acceptance_release",
            title="Branch ready for WI-ac-off",
            body="It was not applied automatically: rebase_conflict",
            choices=["accept", "rework"],
            origin={"kind": "run", "mode": "question", "run_id": "run-ac-off", "failure_code": "rebase_conflict"},
            gate="H4",
            human_review_required=True,
            work_item_id="WI-ac-off",
            run_id="run-ac-off",
            now=NOW - dt.timedelta(days=2),
        )
        out = autopilot.tick(
            self.sr, now=NOW, reader=self.reader, sched_cfg=SCHED,
            hitl_ctx={"outlets": []}, launcher=lambda _a, _r: 0,
            resolve_repo=lambda name: repo if name == "loome" else None,
        )
        self.assertEqual(hitl.get(self.sr, h4["id"])["status"], "open", out)
        self.assertEqual(self.store.get_run("run-ac-off")["status"], "ready")
        self.assertFalse(any(r.get("run_id") == "run-ac-off" for r in out["requeued"]))

    def test_superseded_orphan_skips_when_newer_ready_sibling_is_in_progress_or_pending(self) -> None:
        """Pass 2 does not resurrect an older superseded ready run when a newer ready sibling
        is pending self-apply, freshly requeued (`not processed`), waiting on backoff (`next_retry_at`),
        or strictly newer and non-abandoned."""
        repo, _bare, base_sha = _init_repo_with_origin(self.tmp, name="loome-sup-sib")

        cases = [
            ("self-apply-pending", {"processed": "ready", "self_apply_pending": True}, NOW - dt.timedelta(hours=4)),
            ("unprocessed-requeued", {"cleaned": True}, NOW - dt.timedelta(hours=4)),
            (
                "backoff-retry",
                {"processed": "ready", "auto_accept": {"next_retry_at": autopilot._iso(NOW + dt.timedelta(minutes=5))}},
                NOW - dt.timedelta(hours=4),
            ),
            ("newer-ready", {"processed": "ready"}, NOW - dt.timedelta(hours=1)),
        ]
        for suffix, sibling_ap_extra, new_created in cases:
            wi_ref = f"WI-sib-{suffix}"
            old_branch = f"autopilot/{wi_ref}-old"
            new_branch = f"autopilot/{wi_ref}-new"
            old_tip = _create_feature_branch(repo, old_branch, filename=f"{suffix}-old.txt")
            new_tip = _create_feature_branch(repo, new_branch, filename=f"{suffix}-new.txt")
            old_rid = f"run-old-{suffix}"
            new_rid = f"run-new-{suffix}"

            self.store.create_run(
                old_rid,
                kind="background",
                status="ready",
                work_item_ref=wi_ref,
                worktree=str(self.sr / "autopilot" / "worktrees" / f"gone-{old_rid}"),
                branch=old_branch,
                start_args={
                    "autopilot": {
                        "item": {"id": wi_ref, "alias": wi_ref, "title": f"Case {suffix}", "repos": ["loome"]},
                        "repo": str(repo),
                        "base": base_sha,
                        "base_branch": "main",
                        "branch": old_branch,
                        "processed": "ready",
                        "cleaned": True,
                        "brought_back_shas": {str(repo): old_tip},
                    },
                },
            )
            self.store.create_run(
                new_rid,
                kind="background",
                status="ready",
                work_item_ref=wi_ref,
                worktree=str(self.sr / "autopilot" / "worktrees" / f"gone-{new_rid}"),
                branch=new_branch,
                start_args={
                    "autopilot": {
                        "item": {"id": wi_ref, "alias": wi_ref, "title": f"Case {suffix}", "repos": ["loome"]},
                        "repo": str(repo),
                        "base": base_sha,
                        "base_branch": "main",
                        "branch": new_branch,
                        "brought_back_shas": {str(repo): new_tip},
                        **sibling_ap_extra,
                    },
                },
            )
            with self.store._connect() as conn:
                conn.execute("UPDATE runs SET created_at = ? WHERE run_id = ?", (autopilot._iso(NOW - dt.timedelta(hours=4)), old_rid))
                conn.execute("UPDATE runs SET created_at = ? WHERE run_id = ?", (autopilot._iso(new_created), new_rid))
            h_old = hitl.open_item(
                self.sr,
                hitl_type="acceptance_release",
                title=f"Branch ready for {wi_ref} (old)",
                body="Superseded card",
                choices=["accept", "rework"],
                origin={"kind": "run", "mode": "question", "run_id": old_rid},
                gate="H4",
                human_review_required=True,
                work_item_id=wi_ref,
                run_id=old_rid,
                now=NOW - dt.timedelta(hours=3),
            )
            hitl.close_item(self.sr, h_old["id"], reason="superseded", by="autopilot", now=NOW - dt.timedelta(hours=2))

        out = {"requeued": [], "reconciled": [], "closed_questions": [], "warnings": []}
        autopilot._reconcile_historical_stalls(
            self.sr,
            self.store,
            SCHED,
            out,
            NOW,
            resolve_repo=lambda name: repo if name == "loome" else None,
        )
        for suffix, _extra, _new_created in cases:
            old_rid = f"run-old-{suffix}"
            self.assertFalse(
                any(r.get("run_id") == old_rid for r in out["requeued"]),
                f"older superseded run {old_rid} should not be resurrected when newer ready sibling exists: {out}",
            )
            self.assertEqual(
                self.store.get_run(old_rid)["start_args"]["autopilot"].get("processed"),
                "ready",
                old_rid,
            )

    def test_pass2_superseded_orphan_main_not_synced_failure_records_marker_and_warns_once(self) -> None:
        """Pass 2 `superseded` orphan recovery with `main_not_synced` warns and records
        `reconciler_attempts['main_not_synced_failed']` when heal fails, preventing repeated fetches."""
        repo, _bare, base_sha = _init_repo_with_origin(self.tmp, name="loome-p2-mns")
        branch = "autopilot/WI-p2-mns"
        tip = _create_feature_branch(repo, branch, filename="p2mns.txt")
        # Make local main strictly ahead of origin/main so auto-heal fails closed
        (repo / "ahead.txt").write_text("local ahead\n", encoding="utf-8")
        _git(repo, "add", "ahead.txt")
        _git(repo, "commit", "-q", "-m", "local ahead commit")

        self.store.create_run(
            "run-p2-mns",
            kind="background",
            status="ready",
            work_item_ref="WI-p2-mns",
            worktree=str(self.sr / "autopilot" / "worktrees" / "gone-p2-mns"),
            branch=branch,
            start_args={
                "autopilot": {
                    "item": {"id": "WI-p2-mns", "alias": "WI-p2-mns", "title": "P2 mns", "repos": ["loome"]},
                    "repo": str(repo),
                    "base": base_sha,
                    "base_branch": "main",
                    "branch": branch,
                    "processed": "ready",
                    "cleaned": True,
                    "brought_back_shas": {str(repo): tip},
                },
            },
        )
        h_sup = hitl.open_item(
            self.sr,
            hitl_type="acceptance_release",
            title="Branch ready for WI-p2-mns",
            body="It was not applied automatically: main_not_synced",
            choices=["accept", "rework"],
            origin={"kind": "run", "mode": "question", "run_id": "run-p2-mns", "failure_code": "main_not_synced"},
            gate="H4",
            human_review_required=True,
            work_item_id="WI-p2-mns",
            run_id="run-p2-mns",
            now=NOW - dt.timedelta(hours=2),
        )
        hitl.close_item(self.sr, h_sup["id"], reason="superseded", by="autopilot", now=NOW - dt.timedelta(hours=1))

        out1 = {"requeued": [], "reconciled": [], "closed_questions": [], "warnings": []}
        autopilot._reconcile_historical_stalls(
            self.sr, self.store, SCHED, out1, NOW,
            resolve_repo=lambda name: repo if name == "loome" else None,
        )
        self.assertEqual(out1["requeued"], [])
        self.assertTrue(
            any("main_ahead_requires_human" in w for w in out1["warnings"]),
            out1["warnings"],
        )
        attempts = (self.store.get_run("run-p2-mns")["start_args"]["autopilot"].get("reconciler_attempts") or {})
        self.assertIn("main_not_synced_failed", attempts)

        # Second pass with unchanged heads must skip without calling _auto_heal_main_not_synced again
        out2 = {"requeued": [], "reconciled": [], "closed_questions": [], "warnings": []}
        with mock.patch.object(autopilot, "_auto_heal_main_not_synced", side_effect=AssertionError("should not retry")):
            autopilot._reconcile_historical_stalls(
                self.sr, self.store, SCHED, out2, NOW + dt.timedelta(minutes=5),
                resolve_repo=lambda name: repo if name == "loome" else None,
            )
        self.assertEqual(out2["requeued"], [])
        self.assertEqual(out2["warnings"], [])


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

    def test_cross_project_add_does_not_deduplicate_same_source_ref_across_projects(self) -> None:
        """Adding the same (source, ref) in `demo-workspace` when a `loome` item already exists
        creates a separate workspace item matching `det_key`, rather than mutating the `loome` item."""
        db = data_mod.Data(self.db_path, no_sync=True)
        q_loome = work_items_mod.WorkItems(db, "loome", None)
        q_ws = work_items_mod.WorkItems(db, "demo-workspace", None)

        def _make_args(ref: str, title: str, repos: list[str]):
            return SimpleNamespace(
                source="manual", ref=ref, title=title, summary="test",
                bucket="work", type="improvement", kind="improvement", repo=repos,
                priority="P2", requester="owner", assignee=None, link=[],
                received_at=None, due=None, trigger=None, by="tester",
                status="intake", visibility="private", parent=None,
                channel_origin=None, callback=[], input_id=None,
                subject_version=None, derived_from=[], depends_on=[],
                blocks_release=[], warns_release=[], pre_release=[], pre_release_mode=None,
            )

        res_loome = q_loome.add(_make_args("shared-ref-1", "Loome item", ["loome"]))
        res_ws = q_ws.add(_make_args("shared-ref-1", "Workspace item", ["demo_service"]))
        self.assertNotEqual(res_loome["id"], res_ws["id"])

        wi_loome, _ = q_loome.load(res_loome["id"])
        wi_ws, _ = q_ws.load(res_ws["id"])
        self.assertEqual(wi_loome.get("project"), "loome")
        self.assertEqual(wi_ws.get("project"), "demo-workspace")

        # Re-adding the same (source, ref) within the SAME project still deduplicates
        res_ws_dup = q_ws.add(_make_args("shared-ref-1", "Workspace item again", ["demo_service"]))
        self.assertEqual(res_ws_dup["id"], res_ws["id"])

        # Personal space remains isolated from project="loome"
        q_personal = work_items_mod.WorkItems(db, "personal", None)
        personal_ids = {i["_id"] for i in q_personal.all()}
        self.assertNotIn(res_loome["id"], personal_ids)

        # WorkItems.collect() scopes existing_by_ref to current project (both dry-run and apply),
        # so a collector returning a (source, ref) that exists on project="loome" creates a new
        # item in `demo-workspace` instead of falsely deduping against `loome`.
        loome_bot = q_loome.add(SimpleNamespace(
            source="bot", ref="collect-shared-1", title="Loome bot item", summary="from loome",
            bucket="work", type="improvement", kind="improvement", repo=["loome"],
            priority="P2", requester="owner", assignee=None, link=[],
            received_at=None, due=None, trigger=None, by="tester",
            status="intake", visibility="private", parent=None,
            channel_origin=None, callback=[], input_id=None,
            subject_version=None, derived_from=[], depends_on=[],
            blocks_release=[], warns_release=[], pre_release=[], pre_release_mode=None,
        ))
        fake_mod = SimpleNamespace(
            collect=lambda _owner: [
                {"source": "bot", "ref": "collect-shared-1", "title": "Workspace bot item", "summary": "from ws"},
            ]
        )
        q_ws_collect = work_items_mod.WorkItems(db, "demo-workspace", {"owner": "owner"})
        fake_collectors = ({"bot": {"source": "bot", "adapter": "fake", "collector": "collect"}}, [])
        with (
            mock.patch.object(work_items_mod, "discover_collectors", return_value=fake_collectors),
            mock.patch.object(work_items_mod.callbacks_mod, "load_intake_collector", return_value=fake_mod),
        ):
            dry_res = q_ws_collect.collect(sources=["bot"], dry_run=True, by="collector")
            self.assertEqual(dry_res["added"], 1, dry_res)
            self.assertEqual(dry_res["deduped"], 0, dry_res)

            app_res = q_ws_collect.collect(sources=["bot"], dry_run=False, by="collector")
            self.assertEqual(app_res["added"], 1, app_res)
            self.assertEqual(app_res["deduped"], 0, app_res)
            new_ws_id = app_res["items"][0]["id"]
            self.assertNotEqual(new_ws_id, loome_bot["id"])
            ws_collected, _ = q_ws_collect.load(new_ws_id)
            self.assertEqual(ws_collected.get("project"), "demo-workspace")

            # Re-collecting in `demo-workspace` now dedupes against the workspace item (not loome)
            dup_dry = q_ws_collect.collect(sources=["bot"], dry_run=True, by="collector")
            self.assertEqual(dup_dry["deduped"], 1, dup_dry)
            self.assertEqual(dup_dry["items"][0]["action"], "dedupe")

            dup_app = q_ws_collect.collect(sources=["bot"], dry_run=False, by="collector")
            self.assertEqual(dup_app["deduped"], 1, dup_app)
            self.assertEqual(dup_app["items"][0]["id"], new_ws_id)
            self.assertTrue(dup_app["items"][0]["duplicate_ref"])

        # apply_all(), auto_dedup_structural(), and archive_stale() on `demo-workspace`
        # must NOT mutate, dedup, or archive `project="loome"` items.
        shared_url = "https://git.example.invalid/org/repo/-/issues/4242"
        loome_rule_res = q_loome.add(SimpleNamespace(
            source="manual", ref="loome-mut-1", title="Loome shared link item", summary="loome",
            bucket="work", type="improvement", kind="improvement", repo=["loome"],
            priority=None, requester="owner", assignee=None, link=[shared_url],
            received_at="2020-01-01T00:00:00Z", due=None, trigger=None, by="tester",
            status="intake", visibility="private", parent=None,
            channel_origin=None, callback=[], input_id=None,
            subject_version=None, derived_from=[], depends_on=[],
            blocks_release=[], warns_release=[], pre_release=[], pre_release_mode=None,
        ))
        ws_rule_res = q_ws.add(SimpleNamespace(
            source="manual", ref="ws-mut-1", title="Workspace shared link item", summary="ws",
            bucket="work", type="improvement", kind="improvement", repo=["demo_service"],
            priority=None, requester="owner", assignee=None, link=[shared_url],
            received_at="2020-01-01T00:00:00Z", due=None, trigger=None, by="tester",
            status="intake", visibility="private", parent=None,
            channel_origin=None, callback=[], input_id=None,
            subject_version=None, derived_from=[], depends_on=[],
            blocks_release=[], warns_release=[], pre_release=[], pre_release_mode=None,
        ))
        loome_sug_res = q_loome.add(SimpleNamespace(
            source="manual", ref="loome-sug-stale", title="Old loome suggestion", summary="stale",
            bucket="suggestion", type="improvement", kind="improvement", repo=["loome"],
            priority="P3", requester="owner", assignee=None, link=[],
            received_at="2020-01-01T00:00:00Z", due=None, trigger=None, by="tester",
            status="intake", visibility="private", parent=None,
            channel_origin=None, callback=[], input_id=None,
            subject_version=None, derived_from=[], depends_on=[],
            blocks_release=[], warns_release=[], pre_release=[], pre_release_mode=None,
        ))
        q_ws_rules = work_items_mod.WorkItems(
            db,
            "demo-workspace",
            {
                "schema_version": 2,
                "owner": "owner",
                "rules": [
                    {
                        "id": "r-ws-auto",
                        "when": {"source": ["manual"]},
                        "then": {"priority": "P1", "action": "accept"},
                    }
                ],
            },
        )
        applied_rules = q_ws_rules.apply_all()
        applied_ids = {r["id"] for r in applied_rules}
        self.assertIn(ws_rule_res["id"], applied_ids)
        self.assertNotIn(loome_rule_res["id"], applied_ids)
        loome_after_rules, _ = q_loome.load(loome_rule_res["id"])
        self.assertEqual(loome_after_rules["status"], "intake")

        # auto_dedup_structural and direct auto_dedup_item on demo-workspace must NOT cross-dedup against loome item sharing the same URL
        deduped_ws = q_ws_rules.auto_dedup_structural()
        self.assertEqual(deduped_ws, [])
        self.assertIsNone(q_ws_rules.auto_dedup_item(ws_rule_res["id"]))
        loome_after_dedup, _ = q_loome.load(loome_rule_res["id"])
        self.assertEqual(loome_after_dedup["status"], "intake")

        # telemetry_triage.triage on demo-workspace must NOT archive or promote project="loome" telemetry items
        import telemetry_triage as telemetry_triage_mod

        loome_tel_res = q_loome.add(SimpleNamespace(
            source="telemetry", ref="telemetry:loome-only-sig-1", title="[tool_error] loome hook timeout",
            summary="loome telemetry event",
            bucket="telemetry", type="bug", kind="bug", repo=["loome"],
            priority=None, requester="telemetry", assignee=None, link=[],
            received_at="2026-12-29T10:00:00Z", due=None, trigger=None, by="telemetry",
            status="intake", visibility="private", parent=None,
            channel_origin=None, callback=[], input_id=None,
            subject_version=None, derived_from=[], depends_on=[],
            blocks_release=[], warns_release=[], pre_release=[], pre_release_mode=None,
        ))
        triage_res = telemetry_triage_mod.triage(
            q_ws_rules,
            config={"enabled": True, "min_cluster_items": 1, "max_active_clusters": 5, "auto_promote_kinds": ["tool_error"]},
            apply=True,
            by="autopilot:telemetry",
            now_dt=NOW,
        )
        self.assertEqual(triage_res["promoted"], [], triage_res)
        self.assertEqual(triage_res["proposals"], [], triage_res)
        self.assertEqual(triage_res["archived"], [], triage_res)
        loome_tel_after, _ = q_loome.load(loome_tel_res["id"])
        self.assertEqual(loome_tel_after["status"], "intake")

        # archive_stale on demo-workspace must NOT archive loome suggestions
        archived_ws = q_ws_rules.archive_stale(
            bucket="suggestion", days=1, by="tester", dry_run=False,
            now_dt=NOW + dt.timedelta(days=3650),
        )
        archived_ids = {r["id"] for r in archived_ws["archived"]}
        self.assertNotIn(loome_sug_res["id"], archived_ids)
        loome_sug_after, _ = q_loome.load(loome_sug_res["id"])
        self.assertEqual(loome_sug_after["status"], "intake")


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
            admission_class="human_reply",
            questions=[{"question": "How should this stop proceed?"}],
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

    def test_batch_recommend_record_handlers_and_fail_closed_guards(self) -> None:
        """Cover work_item (eligible, blocked, missing inputs), telemetry_cluster, H4, chat_thread,
        failure_escalation, unknown record, and deferred_tool fail-closed guards."""
        db = data_mod.Data(self.db_path, no_sync=True)
        q = work_items_mod.WorkItems(db, "loome", None)

        # 1. Eligible work_item record with fresh prep
        wi_ok_res = q.add(SimpleNamespace(
            source="manual", ref="br-wi-ok", title="Improve loome CLI help", summary="Make help concise",
            bucket="work", type="improvement", kind="improvement", repo=["loome"],
            priority=None, requester="owner", assignee=None, link=[],
            received_at=None, due=None, trigger=None, by="tester",
            status="intake", visibility="private", parent=None,
            channel_origin=None, callback=[], input_id=None,
            subject_version=None, derived_from=[], depends_on=[],
            blocks_release=[], warns_release=[], pre_release=[], pre_release_mode=None,
        ))
        wi_ok_id = wi_ok_res["id"]
        prep_file = self.tmp / "prep-ok.json"
        prep_file.write_text(json.dumps({
            "type": "feature",
            "summary": "Concise help text improvement",
            "confidence": "high",
            "digest": {"priority": "P2", "decision": "accept", "reason": "Clear improvement"},
        }), encoding="utf-8")
        q.prep_record(SimpleNamespace(id=wi_ok_id, data=f"@{prep_file}", by="prep-bot"))
        wi_ok_loaded, _ = q.load(wi_ok_id)
        h_wi_ok = hitl.ask_human(
            self.sr,
            work_item_id=wi_ok_id,
            questions=[{"question": f"Triage {wi_ok_id}: accept, defer, decline"}],
            hitl_type="triage_decision",
            title="Triage: Improve loome CLI help",
            body="Suggested: accept P2",
            choices=["accept", "defer", "decline"],
            recommended="accept",
            origin={
                "kind": "record",
                "record_kind": "work_item",
                "ref": wi_ok_id,
                "basis": wi_ok_loaded["prep"]["basis"],
                "prep_hash": work_items_mod.prep_hash(wi_ok_loaded["prep"]),
                "blocked": {},
            },
            now=NOW,
        )

        # 2. Blocked work_item record (e.g. needs_repro) -> MUST BE SKIPPED
        h_wi_blocked = hitl.ask_human(
            self.sr,
            work_item_id=wi_ok_id,
            questions=[{"question": "Triage bug missing repro"}],
            hitl_type="triage_decision",
            title="Triage: Bug missing repro",
            body="Suggested: accept",
            choices=["accept", "defer"],
            recommended="accept",
            origin={
                "kind": "record",
                "record_kind": "work_item",
                "ref": wi_ok_id,
                "blocked": {"accept": "needs_repro"},
                "repos": ["loome"],
            },
            now=NOW,
        )

        # 2b. work_item record requiring human inputs (`origin.inputs[rec_choice]`) -> MUST BE SKIPPED
        h_wi_inputs = hitl.ask_human(
            self.sr,
            work_item_id=wi_ok_id,
            questions=[{"question": "Triage accept missing priority"}],
            hitl_type="triage_decision",
            title="Triage: Accept missing priority",
            body="Suggested: accept (needs priority)",
            choices=["accept", "defer"],
            recommended="accept",
            origin={
                "kind": "record",
                "record_kind": "work_item",
                "ref": wi_ok_id,
                "blocked": {},
                "inputs": {"accept": ["priority"]},
                "repos": ["loome"],
            },
            now=NOW,
        )

        # 2c. Legacy work_item recommending irreversible `decline` or `duplicate` without payload.choice_effects -> MUST BE SKIPPED
        h_wi_decline = hitl.ask_human(
            self.sr,
            work_item_id=wi_ok_id,
            questions=[{"question": "Triage legacy decline"}],
            hitl_type="triage_decision",
            title="Triage: Legacy decline recommendation",
            body="Suggested: decline",
            choices=["accept", "decline"],
            recommended="decline",
            origin={
                "kind": "record",
                "record_kind": "work_item",
                "ref": wi_ok_id,
                "blocked": {},
                "repos": ["loome"],
            },
            now=NOW,
        )
        h_wi_duplicate = hitl.ask_human(
            self.sr,
            work_item_id=wi_ok_id,
            questions=[{"question": "Triage legacy duplicate"}],
            hitl_type="triage_decision",
            title="Triage: Legacy duplicate recommendation",
            body="Suggested: duplicate",
            choices=["accept", "duplicate"],
            recommended="duplicate",
            origin={
                "kind": "record",
                "record_kind": "work_item",
                "ref": wi_ok_id,
                "blocked": {},
                "repos": ["loome"],
            },
            now=NOW,
        )

        # 2d. work_item carrying open payload.questions without origin.inputs -> MUST BE SKIPPED
        h_wi_questions = hitl.ask_human(
            self.sr,
            work_item_id=wi_ok_id,
            questions=[{"question": "Confirm scope?"}],
            hitl_type="triage_decision",
            title="Triage: Accept with unanswered questions",
            body="Suggested: accept",
            choices=["accept", "defer"],
            recommended="accept",
            origin={
                "kind": "record",
                "record_kind": "work_item",
                "ref": wi_ok_id,
                "blocked": {},
                "repos": ["loome"],
            },
            payload={
                "kind": "work_item_triage",
                "questions_open": True,
                "questions": [{"id": "q1", "question": "Confirm scope?"}],
            },
            now=NOW,
        )

        # 3. Eligible telemetry_cluster record -> applied with batch_recommend audit meta
        tel_res = q.add(SimpleNamespace(
            source="telemetry", ref="tel-br-1", title="[tool_error] test noise", summary="Noise event",
            bucket="telemetry", type="bug", kind="bug", repo=["loome"],
            priority=None, requester="telemetry", assignee=None, link=[],
            received_at=None, due=None, trigger=None, by="telemetry",
            status="intake", visibility="private", parent=None,
            channel_origin=None, callback=[], input_id=None,
            subject_version=None, derived_from=[], depends_on=[],
            blocks_release=[], warns_release=[], pre_release=[], pre_release_mode=None,
        ))
        h_tel = hitl.request_acceptance(
            self.sr,
            work_item_id="cluster-br-1",
            run_id="cluster-br-1",
            gate="telemetry_proposal",
            hitl_type="triage_decision",
            title="Telemetry cluster: dismiss noise",
            body="Cluster proposal",
            choices=["accept", "decline"],
            recommended="decline",
            origin={
                "kind": "record",
                "record_kind": "telemetry_cluster",
                "ref": "cluster-br-1",
                "cluster_key": "cluster-br-1",
                "target_repo": "loome",
                "member_ids": [tel_res["id"]],
                "count": 1,
            },
            now=NOW,
        )

        # 3b. Multi-repo and unscoped telemetry_cluster proposals -> excluded from `--scope loome`
        h_tel_multi = hitl.request_acceptance(
            self.sr,
            work_item_id="cluster-br-multi",
            run_id="cluster-br-multi",
            gate="telemetry_proposal",
            hitl_type="triage_decision",
            title="Telemetry cluster: cross-repo noise",
            body="Cross-repo cluster proposal",
            choices=["accept", "decline"],
            recommended="decline",
            origin={
                "kind": "record",
                "record_kind": "telemetry_cluster",
                "ref": "cluster-br-multi",
                "cluster_key": "cluster-br-multi",
                "target_repo": "loome+demo_service",
                "member_ids": [tel_res["id"]],
                "count": 1,
            },
            now=NOW,
        )
        h_tel_unscoped = hitl.request_acceptance(
            self.sr,
            work_item_id="cluster-br-unscoped",
            run_id="cluster-br-unscoped",
            gate="telemetry_proposal",
            hitl_type="triage_decision",
            title="Telemetry cluster: unscoped noise",
            body="Unscoped cluster proposal",
            choices=["accept", "decline"],
            recommended="decline",
            origin={
                "kind": "record",
                "record_kind": "telemetry_cluster",
                "ref": "cluster-br-unscoped",
                "cluster_key": "cluster-br-unscoped",
                "target_repo": "unscoped",
                "member_ids": [tel_res["id"]],
                "count": 1,
            },
            now=NOW,
        )

        # 3c. Structured per-choice non-reversible effect (`payload.choice_effects[rec]['reversible'] is False`) -> MUST BE SKIPPED
        h_tel_nonrev = hitl.request_acceptance(
            self.sr,
            work_item_id="cluster-br-nonrev",
            run_id="cluster-br-nonrev",
            gate="telemetry_proposal",
            hitl_type="triage_decision",
            title="Telemetry cluster: irreversible decline",
            body="Cluster proposal with non-reversible recommended decline",
            choices=["accept", "decline"],
            recommended="decline",
            origin={
                "kind": "record",
                "record_kind": "telemetry_cluster",
                "ref": "cluster-br-nonrev",
                "cluster_key": "cluster-br-nonrev",
                "target_repo": "loome",
                "member_ids": [tel_res["id"]],
                "count": 1,
            },
            payload={
                "kind": "telemetry_cluster",
                "choice_effects": {
                    "accept": {"reversible": True},
                    "decline": {"reversible": False},
                },
            },
            now=NOW,
        )

        # 4. H4 acceptance_release -> MUST BE SKIPPED (acceptance_requires_human)
        h_h4 = hitl.request_acceptance(
            self.sr,
            work_item_id="WI-h4",
            run_id="r-h4",
            hitl_type="acceptance_release",
            title="Branch ready for WI-h4",
            body="Accept branch",
            choices=["accept", "rework"],
            recommended="accept",
            origin={"kind": "run", "mode": "question", "run_id": "r-h4", "repos": ["loome"]},
            gate="H4",
            now=NOW,
        )

        # 5. chat_thread outbound reply -> MUST BE SKIPPED (external_outbound_reply)
        h_chat = hitl.ask_human(
            self.sr,
            work_item_id="WI-chat",
            questions=[{"question": "Send reply?"}],
            hitl_type="triage_decision",
            title="Reply to external thread",
            body="Outbound reply",
            choices=["send", "cancel"],
            recommended="send",
            origin={"kind": "chat_thread", "outlet": "dingtalk", "repos": ["loome"]},
            now=NOW,
        )

        # 6. failure_escalation -> MUST BE SKIPPED (failure_escalation)
        h_fe = hitl.ask_human(
            self.sr,
            work_item_id="WI-fe",
            questions=[{"question": "Retry escalated failure?"}],
            hitl_type="permission_admin",
            title="Escalated failure",
            body="Diagnostician escalated",
            choices=["retry", "dismiss"],
            recommended="retry",
            origin={"kind": "record", "record_kind": "failure_triage", "ref": "ft-1", "purpose": "failure_escalation", "repos": ["loome"]},
            now=NOW,
        )

        # 7. Unknown record_kind -> MUST FAIL CLOSED (unsupported_record_kind)
        h_unknown_rec = hitl.ask_human(
            self.sr,
            work_item_id="WI-unk",
            questions=[{"question": "Approve unknown record?"}],
            hitl_type="triage_decision",
            title="Unknown record proposal",
            body="Unknown handler",
            choices=["approve", "reject"],
            recommended="approve",
            origin={"kind": "record", "record_kind": "custom_unknown", "ref": "x-1", "repos": ["loome"]},
            now=NOW,
        )

        # 8. deferred_tool run wait -> MUST FAIL CLOSED (unsupported_run_item)
        h_deferred = hitl.ask_human(
            self.sr,
            work_item_id="WI-def",
            questions=[{"question": "Allow deferred tool?"}],
            hitl_type="permission_admin",
            title="Deferred tool wait",
            body="Approve tool call",
            choices=["allow", "deny"],
            recommended="allow",
            origin={"kind": "run", "mode": "deferred_tool", "run_id": "r-def-1", "repos": ["loome"]},
            now=NOW,
        )

        rc_dry, dry = self._run_cli("hitl", "batch-recommend", "--scope", "loome")
        self.assertEqual(rc_dry, 0, dry)
        ddata = dry["data"]
        self.assertEqual({c["id"] for c in ddata["candidates"]}, {h_wi_ok["id"], h_tel["id"]})
        self.assertIn("python3 -B ~/.loome/core/delivery-workflow/delivery.py hitl batch-recommend", ddata["next_command"])
        skipped = {s["id"]: s["reason"] for s in ddata["skipped"]}
        self.assertEqual(skipped[h_wi_blocked["id"]], "decision_blocked:needs_repro")
        self.assertEqual(skipped[h_wi_inputs["id"]], "missing_inputs:priority")
        self.assertEqual(skipped[h_wi_decline["id"]], "irreversible")
        self.assertEqual(skipped[h_wi_duplicate["id"]], "irreversible")
        self.assertEqual(skipped[h_wi_questions["id"]], "unhandled_questions")
        self.assertEqual(skipped[h_tel_nonrev["id"]], "irreversible")
        self.assertEqual(skipped[h_h4["id"]], "acceptance_requires_human")
        self.assertEqual(skipped[h_chat["id"]], "external_outbound_reply")
        self.assertEqual(skipped[h_fe["id"]], "failure_escalation")
        self.assertEqual(skipped[h_unknown_rec["id"]], "unsupported_record_kind")
        self.assertEqual(skipped[h_deferred["id"]], "unsupported_run_item")

        # Apply and verify both work_item and telemetry_cluster handlers executed + persisted batch_recommend meta
        rc_app, app = self._run_cli("hitl", "batch-recommend", "--scope", "loome", "--apply", "--by", "owner")
        self.assertEqual(rc_app, 0, app)
        self.assertEqual({a["id"] for a in app["data"]["applied"]}, {h_wi_ok["id"], h_tel["id"]})

        wi_after, _ = q.load(wi_ok_id)
        self.assertEqual(wi_after["status"], "ready")
        self.assertIn("batch_recommend", hitl.get(self.sr, h_wi_ok["id"])["answer_meta"])

        tel_after, _ = q.load(tel_res["id"])
        self.assertEqual(tel_after["status"], "archived")
        self.assertIn("batch_recommend", hitl.get(self.sr, h_tel["id"])["answer_meta"])

        # Verify logical `<repo>:<branch>` refs resolve repo name before path stripping
        import delivery as delivery_mod

        sc_loome, al_loome, _, _ = delivery_mod._derive_hitl_scope(
            {"origin": {"repos": ["loome:main"]}}, {}, {},
        )
        self.assertEqual(sc_loome, "loome")
        self.assertIn("loome", al_loome)

        sc_biz, al_biz, _, _ = delivery_mod._derive_hitl_scope(
            {"origin": {"repos": ["demo_service:feat/loome"]}}, {}, {},
        )
        self.assertEqual(sc_biz, "demo_service")
        self.assertNotIn("loome", al_biz)

        # Shared workspace project must NOT leak onto loome / loome-workspace scoped items,
        # and loome-workspace repo alias must NOT leak onto a loome-scoped item.
        wi_shared_loome = {
            "id": "wi-shared-loome",
            "data": {"project": "demo-workspace", "repos": ["loome", "loome-workspace"]},
        }
        wi_shared_ws = {
            "id": "wi-shared-ws",
            "data": {"project": "demo-workspace", "repos": ["loome-workspace"]},
        }
        wi_shared_biz = {
            "id": "wi-shared-biz",
            "data": {"project": "demo-workspace", "repos": ["demo_service"]},
        }
        wi_map = {
            "wi-shared-loome": wi_shared_loome,
            "wi-shared-ws": wi_shared_ws,
            "wi-shared-biz": wi_shared_biz,
        }
        sc_sl, al_sl, _, _ = delivery_mod._derive_hitl_scope(
            {"origin": {"kind": "record", "record_kind": "work_item", "ref": "wi-shared-loome"}}, {}, wi_map,
        )
        self.assertEqual(sc_sl, "loome")
        self.assertEqual(al_sl, {"loome"})
        self.assertNotIn("demo-workspace", al_sl)
        self.assertNotIn("loome-workspace", al_sl)

        sc_sw, al_sw, _, _ = delivery_mod._derive_hitl_scope(
            {"origin": {"kind": "record", "record_kind": "work_item", "ref": "wi-shared-ws"}}, {}, wi_map,
        )
        self.assertEqual(sc_sw, "loome-workspace")
        self.assertEqual(al_sw, {"loome-workspace"})
        self.assertNotIn("demo-workspace", al_sw)

        sc_sb, al_sb, _, _ = delivery_mod._derive_hitl_scope(
            {"origin": {"kind": "record", "record_kind": "work_item", "ref": "wi-shared-biz"}}, {}, wi_map,
        )
        self.assertEqual(sc_sb, "demo_service")
        self.assertIn("demo-workspace", al_sb)
        self.assertIn("demo_service", al_sb)

        for refused_id in (
            h_wi_blocked["id"], h_wi_inputs["id"], h_wi_decline["id"], h_wi_duplicate["id"],
            h_wi_questions["id"], h_tel_nonrev["id"], h_h4["id"], h_chat["id"], h_fe["id"],
            h_unknown_rec["id"], h_deferred["id"], h_tel_multi["id"], h_tel_unscoped["id"],
        ):
            self.assertEqual(hitl.get(self.sr, refused_id)["status"], "open", refused_id)


if __name__ == "__main__":
    unittest.main()
