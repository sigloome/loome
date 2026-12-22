"""Tests for `ready_reconcile.py`, `delivery.py branches reconcile`, and autopilot periodic archival."""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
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
import data as data_mod  # noqa: E402
import ready_reconcile  # noqa: E402
from core.handoff import hitl  # noqa: E402
from core.workflow.run_store import RunStore, default_db_path  # noqa: E402

DELIVERY = REPO / "core" / "delivery-workflow" / "delivery.py"
GIB = 1024 ** 3


class _StubReader:
    def read(self):
        return {"disk_free": 500 * GIB, "disk_total": 1000 * GIB, "compressed": 0,
                "ram": 32 * GIB, "swap_used": 0, "pressure": "normal"}

    def boot_time(self):
        return "boot-1"


class ReadyReconcileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-reconcile-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.sr = self.tmp / "state"
        self.proj = self.tmp / "proj"
        for d in (self.home, self.sr, self.proj / ".loome" / "config"):
            d.mkdir(parents=True)
        (self.proj / ".loome" / "config" / "project.json").write_text(
            json.dumps({"delivery": {"project": "demo"}}), encoding="utf-8"
        )
        self.env = {
            **{k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "LOOME_"))},
            "HOME": str(self.home),
            "LOOME_STATE_ROOT": str(self.sr),
            "LOOME_DATA_DB": str(self.sr / "data" / "loome.db"),
            "LOOME_PROJECT_CONFIG": str(self.proj / ".loome" / "config" / "project.json"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": str(self.home / ".gitconfig"),
        }
        (self.home / ".gitconfig").write_text(
            "[user]\n\tname = Test\n\temail = test@example.test\n[init]\n\tdefaultBranch = main\n",
            encoding="utf-8",
        )
        patcher = mock.patch.dict(os.environ, self.env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.db_path = str(self.sr / "data" / "loome.db")
        self.cli("data", "init")
        self.db = data_mod.Data(self.db_path)
        self.repo, self.origin = self._make_repo("app")

    def git(self, cwd: Path, *args: str, ok: bool = True) -> str:
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True, text=True, env=self.env, stdin=subprocess.DEVNULL,
        )
        if ok:
            self.assertEqual(proc.returncode, 0, f"git {args} failed: {proc.stderr}")
        return proc.stdout.strip()

    def cli(self, *args: str, rc: int = 0) -> dict:
        proc = subprocess.run(
            [sys.executable, "-B", str(DELIVERY), *args],
            capture_output=True, text=True, env=self.env, cwd=str(self.proj),
        )
        self.assertEqual(proc.returncode, rc, proc.stdout + proc.stderr)
        return json.loads(proc.stdout)

    def _make_repo(self, name: str) -> tuple[Path, Path]:
        origin = self.tmp / f"{name}-origin.git"
        repo = self.tmp / name
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True, env=self.env)
        subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True, env=self.env)
        (repo / "base.txt").write_text("base\n", encoding="utf-8")
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", "initial commit")
        self.git(repo, "push", "-q", "-u", "origin", "main")
        self.git(repo, "remote", "set-head", "origin", "main")
        return repo, origin

    def _commit(self, cwd: Path, fname: str, content: str, msg: str) -> str:
        (cwd / fname).write_text(content, encoding="utf-8")
        self.git(cwd, "add", fname)
        self.git(cwd, "commit", "-q", "-m", msg)
        return self.git(cwd, "rev-parse", "HEAD")

    def _add_worktree(self, branch: str, base: str = "main") -> Path:
        wt = self.tmp / "wt" / branch.replace("/", "-")
        self.git(self.repo, "worktree", "add", "-q", "-b", branch, str(wt), base)
        return wt

    def _store(self) -> RunStore:
        return RunStore(default_db_path(self.sr))

    def _add_ready_run(self, run_id: str, *, branch: str, worktree: str | None, intake_ref: str | None = None,
                       repo: Path | None = None) -> None:
        self._store().create_run(
            run_id,
            kind="background",
            status="ready",
            intake_ref=intake_ref,
            branch=branch,
            worktree=worktree,
            start_args={"autopilot": {"repo": str(repo or self.repo), "base": "origin/main"}},
        )

    def test_ghost_classification_and_open_hitl_guard(self):
        self._add_ready_run("run-ghost-1", branch="autopilot/gone", worktree=str(self.tmp / "missing-wt"))
        self._add_ready_run("run-ghost-hitl", branch="autopilot/gone-hitl", worktree=str(self.tmp / "missing-wt-2"))
        hitl.open_item(
            self.sr,
            hitl_type="acceptance_release",
            title="Pending H4",
            choices=["accept", "rework"],
            gate="H4",
            origin={"kind": "run", "mode": "question", "run_id": "run-ghost-hitl"},
        )

        preview = ready_reconcile.reconcile(self.sr, db=self.db, apply=False)
        self.assertFalse(preview["applied"])
        self.assertEqual(preview["counts"]["ghost"], 1)
        self.assertEqual(preview["counts"]["undecided"], 1)
        self.assertEqual([w["run_id"] for w in preview["would_archive"]], ["run-ghost-1"])
        # Nothing mutated on dry-run
        self.assertEqual(self._store().get_run("run-ghost-1")["status"], "ready")

        applied = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertTrue(applied["applied"])
        self.assertEqual([a["run_id"] for a in applied["archived"]], ["run-ghost-1"])
        row = self._store().get_run("run-ghost-1")
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["start_args"]["autopilot"]["archive_reason"], "ghost")
        # Open HITL ghost stayed ready/undecided
        self.assertEqual(self._store().get_run("run-ghost-hitl")["status"], "ready")

    def test_merged_ancestor_removes_clean_worktree_and_branch_and_closes_h4(self):
        wt = self._add_worktree("autopilot/merged-anc")
        self._commit(wt, "feat.txt", "hello\n", "add feature")
        self.git(self.repo, "merge", "--ff-only", "autopilot/merged-anc")
        self.git(self.repo, "push", "-q", "origin", "main")

        self._add_ready_run("run-merged-anc", branch="autopilot/merged-anc", worktree=str(wt))
        h4 = hitl.open_item(
            self.sr,
            hitl_type="acceptance_release",
            title="Ready branch",
            choices=["accept", "rework"],
            gate="H4",
            origin={"kind": "run", "mode": "question", "run_id": "run-merged-anc"},
        )

        res = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual(res["counts"]["merged"], 1)
        self.assertEqual(res["counts"]["archived"], 1)
        entry = res["archived"][0]
        self.assertEqual(entry["merge_reason"], "ancestor")
        self.assertTrue(entry["worktree_removed"])
        self.assertTrue(entry["branch_deleted"])
        self.assertFalse(wt.exists())
        # Branch deleted from repo
        chk = subprocess.run(["git", "-C", str(self.repo), "rev-parse", "--verify", "-q", "refs/heads/autopilot/merged-anc"],
                             capture_output=True, env=self.env)
        self.assertNotEqual(chk.returncode, 0)
        # Run transitioned to done and H4 closed
        self.assertEqual(self._store().get_run("run-merged-anc")["status"], "done")
        self.assertEqual(hitl.get(self.sr, h4["id"])["status"], "closed")

    def test_merged_patch_equivalent_via_git_cherry_saves_backup_and_archives(self):
        wt = self._add_worktree("autopilot/cherry-feat")
        tip = self._commit(wt, "cherry.txt", "same patch\n", "cherry commit")
        # Advance main with a different commit first, then cherry-pick so SHA differs
        self._commit(self.repo, "other.txt", "other\n", "other commit on main")
        self.git(self.repo, "cherry-pick", tip)
        self.git(self.repo, "push", "-q", "origin", "main")

        self._add_ready_run("run-cherry", branch="autopilot/cherry-feat", worktree=str(wt))
        res = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual(res["counts"]["merged"], 1)
        self.assertEqual(res["counts"]["archived"], 1)
        entry = res["archived"][0]
        self.assertEqual(entry["merge_reason"], "patch_equivalent")
        self.assertEqual(entry["saved_ref"], "refs/loome/saved/ready/run-cherry")
        self.assertEqual(self.git(self.repo, "rev-parse", entry["saved_ref"]), tip)
        self.assertFalse(wt.exists())
        self.assertEqual(self._store().get_run("run-cherry")["status"], "done")

    def test_cancelled_work_saves_ref_backup_and_archives_only_when_hitl_closed(self):
        it = self.db.add("iteration", {"title": "Cancelled iter", "status": "cancelled", "project": "demo"}, key="IT-cancel")["record"]
        inc = self.db.add("intake", {"title": "Cancelled intake", "status": "linked", "work_items": [it["id"]]}, key="IN-cancel")["record"]

        wt = self._add_worktree("autopilot/cancel-1")
        tip = self._commit(wt, "wip.txt", "wip\n", "wip work")
        self._add_ready_run("run-cancel-1", branch="autopilot/cancel-1", worktree=str(wt), intake_ref=inc["id"])

        res = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual(res["counts"]["cancelled"], 1)
        self.assertEqual(res["counts"]["archived"], 1)
        entry = res["archived"][0]
        self.assertEqual(entry["archive_reason"], "cancelled")
        self.assertEqual(entry["saved_ref"], "refs/loome/saved/ready/run-cancel-1")
        self.assertEqual(self.git(self.repo, "rev-parse", entry["saved_ref"]), tip)
        self.assertFalse(wt.exists())
        self.assertEqual(self._store().get_run("run-cancel-1")["status"], "done")

        # Cancelled work WITH an open HITL item stays undecided (not archived yet)
        wt2 = self._add_worktree("autopilot/cancel-hitl")
        self._commit(wt2, "wip2.txt", "wip2\n", "wip2 work")
        self._add_ready_run("run-cancel-hitl", branch="autopilot/cancel-hitl", worktree=str(wt2), intake_ref=inc["id"])
        hitl.open_item(
            self.sr,
            hitl_type="acceptance_release",
            title="Open gate on cancelled work",
            choices=["accept", "rework"],
            gate="H4",
            origin={"kind": "run", "mode": "question", "run_id": "run-cancel-hitl"},
        )
        res2 = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual(res2["counts"]["undecided"], 1)
        self.assertEqual(res2["counts"]["archived"], 0)
        self.assertEqual(self._store().get_run("run-cancel-hitl")["status"], "ready")

    def test_dirty_worktree_is_preserved_never_force_removed(self):
        wt = self._add_worktree("autopilot/dirty-merged")
        self._commit(wt, "done.txt", "done\n", "done work")
        self.git(self.repo, "merge", "--ff-only", "autopilot/dirty-merged")
        self.git(self.repo, "push", "-q", "origin", "main")
        # Leave an uncommitted dirty file in the worktree!
        dirty_file = wt / "uncommitted.txt"
        dirty_file.write_text("do not lose me\n", encoding="utf-8")

        self._add_ready_run("run-dirty", branch="autopilot/dirty-merged", worktree=str(wt))
        res = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual(res["counts"]["merged"], 1)
        self.assertEqual(res["counts"]["archived"], 0)
        self.assertEqual(res["counts"]["skipped"], 1)
        self.assertEqual(res["skipped"][0]["reason"], "dirty_worktree")
        self.assertTrue(res["skipped"][0]["worktree_preserved"])
        # Worktree, dirty file, branch, and ready run status are all intact!
        self.assertTrue(wt.is_dir())
        self.assertEqual(dirty_file.read_text(encoding="utf-8"), "do not lose me\n")
        self.assertEqual(self._store().get_run("run-dirty")["status"], "ready")

    def test_undecided_retains_ready_with_rich_decision_context_and_cli(self):
        it = self.db.add("iteration", {"title": "Active feature", "status": "in_progress", "project": "demo"}, key="IT-live")["record"]
        inc = self.db.add("intake", {"title": "Live intake", "status": "linked", "work_items": [it["id"]]}, key="IN-live")["record"]
        wt = self._add_worktree("autopilot/live-feat")
        self._commit(wt, "live.txt", "line1\nline2\n", "implement live feature")
        self._commit(self.repo, "main-ahead.txt", "ahead\n", "main moved forward")
        self.git(self.repo, "push", "-q", "origin", "main")

        self._add_ready_run("run-live", branch="autopilot/live-feat", worktree=str(wt), intake_ref=inc["id"])
        # Also test via CLI `delivery.py branches reconcile`
        out = self.cli("branches", "reconcile")["data"]
        self.assertFalse(out["applied"])
        self.assertEqual(out["counts"]["undecided"], 1)
        ctx = out["undecided"][0]["context"]
        self.assertEqual(ctx["commits_ahead"], 1)
        self.assertEqual(ctx["commits_behind"], 1)
        self.assertEqual(ctx["commit_subjects"], ["implement live feature"])
        self.assertIn("1 file changed", ctx["shortstat"])
        self.assertEqual(ctx["iteration_ref"], it["alias"])
        self.assertEqual(ctx["hitl_status"], "none")
        self.assertTrue(ctx["worktree_exists"])
        self.assertTrue(ctx["branch_exists"])

    def test_autopilot_periodic_throttled_ready_reconcile_phase(self):
        (self.sr / "config").mkdir(exist_ok=True)
        (self.sr / "config" / "autopilot.json").write_text(
            json.dumps({"enabled": True, "ready_reconcile": {"enabled": True, "interval_s": 3600}}),
            encoding="utf-8",
        )
        self._add_ready_run("run-ghost-ap", branch="autopilot/gone-ap", worktree=str(self.tmp / "no-such-wt"))

        t0 = dt.datetime(2026, 12, 22, 10, 0, 0, tzinfo=dt.timezone.utc)
        out1 = autopilot.tick(self.sr, now=t0, reader=_StubReader(), sched_cfg={"pools": {}, "task_types": {}},
                              ready_reconcile_db=self.db)
        self.assertIsNotNone(out1["ready_reconcile"])
        self.assertEqual(out1["ready_reconcile"]["archived"], ["run-ghost-ap"])
        self.assertEqual(self._store().get_run("run-ghost-ap")["status"], "done")

        # Immediate second tick (5 minutes later) is throttled -> None
        self._add_ready_run("run-ghost-ap2", branch="autopilot/gone-ap2", worktree=str(self.tmp / "no-such-wt2"))
        t1 = t0 + dt.timedelta(minutes=5)
        out2 = autopilot.tick(self.sr, now=t1, reader=_StubReader(), sched_cfg={"pools": {}, "task_types": {}},
                              ready_reconcile_db=self.db)
        self.assertIsNone(out2["ready_reconcile"])
        self.assertEqual(self._store().get_run("run-ghost-ap2")["status"], "ready")

        # Tick after interval (65 minutes later) runs again and archives run-ghost-ap2
        t2 = t0 + dt.timedelta(minutes=65)
        out3 = autopilot.tick(self.sr, now=t2, reader=_StubReader(), sched_cfg={"pools": {}, "task_types": {}},
                              ready_reconcile_db=self.db)
        self.assertIsNotNone(out3["ready_reconcile"])
        self.assertEqual(out3["ready_reconcile"]["archived"], ["run-ghost-ap2"])
        self.assertEqual(self._store().get_run("run-ghost-ap2")["status"], "done")


if __name__ == "__main__":
    unittest.main()
