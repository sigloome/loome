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

    def test_unresolved_repo_or_git_error_never_classifies_as_ghost(self):
        # 1) repo cannot be resolved (repo path missing, worktree missing) -> must stay undecided
        self._store().create_run(
            "run-no-repo", kind="background", status="ready",
            branch="autopilot/no-repo", worktree=str(self.tmp / "missing-wt-norepo"),
            start_args={"autopilot": {"repo": str(self.tmp / "deleted-repo")}},
        )
        res = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual(res["counts"]["ghost"], 0)
        self.assertEqual(res["counts"]["undecided"], 1)
        self.assertEqual(res["counts"]["archived"], 0)
        self.assertEqual(self._store().get_run("run-no-repo")["status"], "ready")

        # 2) git rev-parse fails with error code 128 or times out (None) -> must stay undecided
        self._add_ready_run("run-git-err", branch="autopilot/err-branch", worktree=str(self.tmp / "missing-wt-err"))
        orig_git = ready_reconcile._git

        def fake_git(cwd, *args, **kw):
            if args[:3] == ("rev-parse", "--verify", "-q") and "refs/heads/autopilot/err-branch" in args[3]:
                return subprocess.CompletedProcess(["git", *args], 128, "", "fatal: corrupt object")
            return orig_git(cwd, *args, **kw)

        with mock.patch.object(ready_reconcile, "_git", side_effect=fake_git):
            res_err = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual(res_err["counts"]["ghost"], 0)
        self.assertEqual(res_err["counts"]["archived"], 0)
        self.assertEqual(self._store().get_run("run-git-err")["status"], "ready")

        def fake_timeout(cwd, *args, **kw):
            if args[:3] == ("rev-parse", "--verify", "-q") and "refs/heads/autopilot/err-branch" in args[3]:
                return None
            return orig_git(cwd, *args, **kw)

        with mock.patch.object(ready_reconcile, "_git", side_effect=fake_timeout):
            res_to = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual(res_to["counts"]["ghost"], 0)
        self.assertEqual(res_to["counts"]["archived"], 0)
        self.assertEqual(self._store().get_run("run-git-err")["status"], "ready")

    def test_merged_run_with_open_non_h4_hitl_stays_undecided(self):
        wt = self._add_worktree("autopilot/merged-with-gate")
        self._commit(wt, "gate.txt", "ok\n", "merged commit")
        self.git(self.repo, "merge", "--ff-only", "autopilot/merged-with-gate")
        self.git(self.repo, "push", "-q", "origin", "main")

        self._add_ready_run("run-merged-gate", branch="autopilot/merged-with-gate", worktree=str(wt))
        gate_item = hitl.open_item(
            self.sr,
            hitl_type="permission_admin",
            title="Pending GATE denial",
            choices=["do not"],
            gate="GATE",
            hard_gate=True,
            origin={"kind": "run", "mode": "question", "run_id": "run-merged-gate"},
        )

        res = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual(res["counts"]["merged"], 0)
        self.assertEqual(res["counts"]["undecided"], 1)
        self.assertEqual(res["counts"]["archived"], 0)
        self.assertTrue(wt.is_dir())
        self.assertEqual(self._store().get_run("run-merged-gate")["status"], "ready")
        self.assertEqual(hitl.get(self.sr, gate_item["id"])["status"], "open")

    def test_standalone_autopilot_clone_protects_unique_commits_and_requires_distinct_repo(self):
        it = self.db.add("iteration", {"title": "Cancelled clone work", "status": "cancelled", "project": "demo"}, key="IT-clone")["record"]
        inc = self.db.add("intake", {"title": "Cancelled clone intake", "status": "linked", "work_items": [it["id"]]}, key="IN-clone")["record"]
        ap_wts = self.sr / "autopilot" / "worktrees"
        ap_wts.mkdir(parents=True)

        # Case A: standalone clone with NO distinct surviving repo (repo missing / points to clone itself) -> preserved!
        clone_nodist = ap_wts / "app-nodist"
        subprocess.run(["git", "clone", "-q", "--local", "--no-hardlinks", str(self.repo), str(clone_nodist)],
                       check=True, env=self.env)
        self.git(clone_nodist, "checkout", "-q", "-b", "autopilot/clone-nodist")
        self._commit(clone_nodist, "only-here.txt", "unique\n", "unique commit without distinct repo")
        self._store().create_run(
            "run-clone-nodist", kind="background", status="ready", intake_ref=inc["id"],
            branch="autopilot/clone-nodist", worktree=str(clone_nodist),
            start_args={"autopilot": {"repo": str(clone_nodist)}},
        )
        res_a = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual(res_a["counts"]["archived"], 0)
        self.assertEqual(res_a["counts"]["skipped"], 1)
        self.assertEqual(res_a["skipped"][0]["reason"], "no_distinct_repo")
        self.assertTrue(res_a["skipped"][0]["worktree_preserved"])
        self.assertTrue(clone_nodist.is_dir())
        self.assertEqual(self._store().get_run("run-clone-nodist")["status"], "ready")

        # Case B: standalone clone WITH distinct surviving repo and unique commit only in clone ->
        # fetches & saves commit into repo's refs/loome/saved/ready/<run_id> BEFORE deleting clone!
        clone_uniq = ap_wts / "app-uniq"
        subprocess.run(["git", "clone", "-q", "--local", "--no-hardlinks", str(self.repo), str(clone_uniq)],
                       check=True, env=self.env)
        self.git(clone_uniq, "checkout", "-q", "-b", "autopilot/clone-uniq")
        unique_sha = self._commit(clone_uniq, "precious.txt", "precious work\n", "unique commit in clone")
        self._add_ready_run("run-clone-uniq", branch="autopilot/clone-uniq", worktree=str(clone_uniq),
                            intake_ref=inc["id"], repo=self.repo)
        res_b = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        archived_ids = [a["run_id"] for a in res_b["archived"]]
        self.assertEqual(archived_ids, ["run-clone-uniq"])
        entry = res_b["archived"][0]
        self.assertTrue(entry["worktree_removed"])
        self.assertFalse(clone_uniq.exists())
        self.assertEqual(entry["saved_ref"], "refs/loome/saved/ready/run-clone-uniq")
        self.assertEqual(self.git(self.repo, "rev-parse", entry["saved_ref"]), unique_sha)
        # Case A is STILL untouched!
        self.assertTrue(clone_nodist.is_dir())

    def test_corrupt_or_unreadable_hitl_store_fails_closed_and_cli_emits_clean_error(self):
        self._add_ready_run("run-ghost-failclosed", branch="autopilot/gone-fc", worktree=str(self.tmp / "missing-fc"))
        hitl_file = hitl.items_path(self.sr)
        hitl_file.parent.mkdir(parents=True, exist_ok=True)
        hitl_file.write_text("{corrupt-json-line\n", encoding="utf-8")

        # Library call fails closed: raises ReconcileError, archives 0
        with self.assertRaises(ready_reconcile.ReconcileError):
            ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual(self._store().get_run("run-ghost-failclosed")["status"], "ready")

        # CLI call emits clean JSON error envelope (no AttributeError on exc.extra)
        err = self.cli("branches", "reconcile", "--apply", rc=1)
        self.assertFalse(err["ok"])
        self.assertEqual(err["error"]["code"], "state")
        self.assertIn("HITL", err["error"]["message"])
        self.assertEqual(self._store().get_run("run-ghost-failclosed")["status"], "ready")

        # Unreadable hitl/items.jsonl also fails closed (non-root)
        if os.geteuid() != 0:
            hitl_file.write_text("", encoding="utf-8")
            hitl_file.chmod(0o000)
            try:
                with self.assertRaises(ready_reconcile.ReconcileError):
                    ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
                self.assertEqual(self._store().get_run("run-ghost-failclosed")["status"], "ready")
            finally:
                hitl_file.chmod(0o600)

    def test_pending_messages_fails_closed_on_oserror_and_periodic_cfg_rejects_bool(self):
        # _pending_messages fails closed on symlinked inbox dir -> stays undecided
        self._add_ready_run("run-inbox-err", branch="autopilot/gone-inbox", worktree=str(self.tmp / "missing-inbox"))
        import hashlib
        inbox_root = self.sr / "autopilot" / "inbox"
        inbox_root.mkdir(parents=True, exist_ok=True)
        run_inbox = inbox_root / hashlib.sha256(b"run-inbox-err").hexdigest()[:20]
        outside = self.tmp / "outside-inbox"
        outside.mkdir()
        run_inbox.symlink_to(outside)

        res = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual(res["counts"]["undecided"], 1)
        self.assertEqual(res["counts"]["archived"], 0)
        self.assertTrue(res["undecided"][0]["context"].get("pending_messages_unreadable"))

        # autopilot._periodic_cfg rejects bool for interval_s
        enabled, interval = autopilot._periodic_cfg(
            {"ready_reconcile": {"enabled": True, "interval_s": True}, "ready_reconcile_interval_s": False},
            "ready_reconcile",
            3600,
        )
        self.assertTrue(enabled)
        self.assertEqual(interval, 3600.0)

    def _make_multi_ready_run(self, run_id: str, repos: list[Path], branch: str,
                              commits: tuple[int, ...], intake_ref: str | None = None):
        cwd = self.sr / "autopilot" / "worktrees" / f"multi-{run_id}"
        cwd.mkdir(parents=True, exist_ok=True)
        entries = []
        for idx, (repo, n_commits) in enumerate(zip(repos, commits)):
            clone = cwd / repo.name
            subprocess.run(["git", "clone", "-q", "--local", "--no-hardlinks", str(repo), str(clone)],
                           check=True, env=self.env)
            self.git(clone, "checkout", "-q", "-b", branch)
            base = self.git(clone, "rev-parse", "HEAD")
            self.git(clone, "remote", "remove", "origin")
            for n in range(n_commits):
                self._commit(clone, f"{run_id}_{idx}_{n}.txt", f"v{n}\n", f"m{idx}-{n}")
            if n_commits > 0:
                self.git(repo, "fetch", "-q", str(clone), f"{branch}:{branch}")
            entries.append({"name": repo.name, "repo": str(repo), "clone": str(clone),
                            "base": base, "branch": branch})
        self._store().create_run(
            run_id, kind="background", status="ready", intake_ref=intake_ref,
            branch=branch, worktree=str(cwd),
            start_args={"autopilot": {"repos": entries}},
        )
        return cwd, entries

    def test_multi_repo_merged_partial_and_dirty_and_cancelled_reconcile(self):
        repo_b, _ = self._make_repo("svc-b")
        # 1. Partial change (only self.repo changed & merged; repo_b never had branch brought back)
        cwd1, _ = self._make_multi_ready_run("run-multi-merged", [self.repo, repo_b],
                                             "autopilot/m-merged", (1, 0))
        self.git(self.repo, "merge", "--ff-only", "autopilot/m-merged")
        self.git(self.repo, "push", "-q", "origin", "main")
        h4 = hitl.open_item(
            self.sr, hitl_type="acceptance_release", title="Multi ready",
            choices=["accept", "rework"], gate="H4",
            origin={"kind": "run", "mode": "question", "run_id": "run-multi-merged"},
        )
        res1 = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual([a["run_id"] for a in res1["archived"]], ["run-multi-merged"])
        self.assertFalse(cwd1.exists())
        self.assertEqual(self._store().get_run("run-multi-merged")["status"], "done")
        self.assertEqual(hitl.get(self.sr, h4["id"])["status"], "closed")
        self.assertNotEqual(
            subprocess.run(["git", "-C", str(self.repo), "rev-parse", "--verify", "-q",
                            "refs/heads/autopilot/m-merged"], capture_output=True, env=self.env).returncode,
            0,
        )

        # 2. Dirty clone in multi-repo run preserves entire parent folder
        cwd2, entries2 = self._make_multi_ready_run("run-multi-dirty", [self.repo, repo_b],
                                                  "autopilot/m-dirty", (1, 1))
        self.git(self.repo, "merge", "--ff-only", "autopilot/m-dirty")
        self.git(repo_b, "merge", "--ff-only", "autopilot/m-dirty")
        (Path(entries2[1]["clone"]) / "dirty.txt").write_text("keep\n", encoding="utf-8")
        res2 = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual(res2["counts"]["archived"], 0)
        self.assertEqual(res2["skipped"][0]["reason"], "dirty_worktree")
        self.assertTrue(cwd2.is_dir())

        # Clean up dirty file, then verify both-merged archives cleanly
        (Path(entries2[1]["clone"]) / "dirty.txt").unlink()
        res2b = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual([a["run_id"] for a in res2b["archived"]], ["run-multi-dirty"])
        self.assertFalse(cwd2.exists())

        # 3. Cancelled multi-repo run backs up both branches before deleting
        inc = self.cli("intake", "add", "--source", "manual", "--ref", "c-m", "--title", "cancel multi")["data"]
        self.cli("intake", "decide", inc["alias"], "--decision", "decline", "--reason", "no", "--by", "owner")
        cwd3, _ = self._make_multi_ready_run("run-multi-cancel", [self.repo, repo_b],
                                             "autopilot/m-cancel", (1, 1), intake_ref=inc["id"])
        res3 = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual([a["run_id"] for a in res3["archived"]], ["run-multi-cancel"])
        self.assertFalse(cwd3.exists())
        self.assertEqual(len(res3["archived"][0]["saved_repos"]), 2)
        self.assertEqual(self.git(self.repo, "rev-parse", "--verify", "-q",
                                  "refs/loome/saved/ready/run-multi-cancel") != "", True)
        self.assertEqual(self.git(repo_b, "rev-parse", "--verify", "-q",
                                  "refs/loome/saved/ready/run-multi-cancel") != "", True)

    def test_zero_repo_plain_workspace_ghost_archives(self):
        missing = self.tmp / "missing-ws"
        self._store().create_run(
            "run-ws-ghost", kind="background", status="ready",
            branch=None, worktree=str(missing),
            start_args={"plain_directory": True, "autopilot": {"repos": []}},
        )
        res = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual([a["run_id"] for a in res["archived"]], ["run-ws-ghost"])
        self.assertEqual(self._store().get_run("run-ws-ghost")["status"], "done")

    def test_multi_repo_merged_fails_closed_on_missing_refs_or_branch_lookup_error(self):
        repo_b, _ = self._make_repo("svc-failclosed")
        # Case A: repo A merged, repo B has empty branch (neither branch_exists nor branch_absent)
        cwd_a, entries_a = self._make_multi_ready_run("run-fc-a", [self.repo, repo_b],
                                                      "autopilot/fc-a", (1, 0))
        self.git(self.repo, "merge", "--ff-only", "autopilot/fc-a")
        self.git(self.repo, "push", "-q", "origin", "main")
        entries_a[1]["branch"] = ""
        row_a = self._store().get_run("run-fc-a")
        sa_a = dict(row_a["start_args"])
        sa_a["autopilot"]["repos"] = entries_a
        self._store().set_fields("run-fc-a", branch=None, start_args=sa_a)
        res_a = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual(res_a["counts"]["undecided"], 1)
        self.assertEqual(res_a["counts"]["archived"], 0)
        self.assertEqual(len(res_a["undecided"][0]["context"]["repos"]), 2)
        self.assertTrue(cwd_a.is_dir())
        self._store().transition("run-fc-a", ["ready"], "done")

        # Case B: repo A merged, repo B has branch_absent and existing clone while repo_b has empty target_refs
        cwd_b, _ = self._make_multi_ready_run("run-fc-b", [self.repo, repo_b],
                                              "autopilot/fc-b", (1, 0))
        self.git(self.repo, "merge", "--ff-only", "autopilot/fc-b")
        self.git(self.repo, "push", "-q", "origin", "main")
        self.git(repo_b, "checkout", "-q", "-b", "custom-trunk")
        self.git(repo_b, "branch", "-D", "main")
        self.git(repo_b, "remote", "rm", "origin")
        res_b = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual(res_b["counts"]["undecided"], 1)
        self.assertEqual(res_b["counts"]["archived"], 0)
        self.assertTrue(cwd_b.is_dir())

    def test_ignores_metadata_never_index_in_autopilot_worktrees(self):
        ap_wts = self.sr / "autopilot" / "worktrees"
        ap_wts.mkdir(parents=True)
        marker = ap_wts / ".metadata_never_index"
        marker.write_text("", encoding="utf-8")
        res = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual(res["counts"], {"total": 0, "ghost": 0, "merged": 0, "cancelled": 0,
                                         "undecided": 0, "archived": 0, "skipped": 0})
        self.assertTrue(marker.is_file())

    def test_zero_commit_branch_is_not_classified_as_merged(self):
        """[IT-0195d245] Zero-commit branches are not classified as merged."""
        base_sha = self.git(self.repo, "rev-parse", "HEAD")
        wt_same = self._add_worktree("autopilot/zero-sha")
        self._store().create_run(
            run_id="run-zero-sha",
            kind="background",
            status="ready",
            branch="autopilot/zero-sha",
            worktree=str(wt_same),
            start_args={"autopilot": {"repo": str(self.repo), "base": base_sha}},
        )
        wt_obs = self._add_worktree("autopilot/zero-obs")
        self._commit(wt_obs, "obs.txt", "x\n", "commit masked by obs")
        self.git(self.repo, "merge", "--ff-only", "autopilot/zero-obs")
        self.git(self.repo, "push", "-q", "origin", "main")
        self._store().create_run(
            run_id="run-zero-obs",
            kind="background",
            status="ready",
            branch="autopilot/zero-obs",
            worktree=str(wt_obs),
            start_args={"autopilot": {
                "repo": str(self.repo),
                "base": "origin/main",
                "observed_git": {"commits_ahead": 0},
            }},
        )

        res = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual(res["counts"]["merged"], 0)
        self.assertEqual(res["counts"]["archived"], 0)
        self.assertEqual(res["counts"]["undecided"], 2)
        self.assertEqual(self._store().get_run("run-zero-sha")["status"], "ready")
        self.assertEqual(self._store().get_run("run-zero-obs")["status"], "ready")

    def test_merged_branch_auto_syncs_linked_iteration_and_intake_to_done(self):
        """[IT-0195d245] Merged implement branch auto-syncs linked iteration and intake to done."""
        base_sha = self.git(self.repo, "rev-parse", "HEAD")
        it = self.db.add("iteration", {"title": "Deliver feature", "status": "in_progress", "project": "demo"}, key="IT-sync")["record"]
        inc = self.db.add("intake", {"title": "Sync intake", "status": "linked", "work_items": [it["id"]], "history": []}, key="IN-sync")["record"]
        wt = self._add_worktree("autopilot/sync-merged")
        self._commit(wt, "sync.txt", "done\n", "ship feature")
        self.git(self.repo, "merge", "--ff-only", "autopilot/sync-merged")
        self.git(self.repo, "push", "-q", "origin", "main")
        self._store().create_run(
            run_id="run-sync-merged",
            kind="background",
            status="ready",
            intake_ref=inc["id"],
            branch="autopilot/sync-merged",
            worktree=str(wt),
            start_args={"autopilot": {"repo": str(self.repo), "base": base_sha}},
        )
        h4 = hitl.open_item(
            self.sr,
            hitl_type="acceptance_release",
            title="Ready branch",
            choices=["accept", "rework"],
            gate="H4",
            origin={"kind": "run", "mode": "question", "run_id": "run-sync-merged"},
        )

        res = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual(self._store().get_run("run-sync-merged")["status"], "done")
        self.assertEqual(hitl.get(self.sr, h4["id"])["status"], "closed")
        self.assertEqual(res["synced_done"]["iterations"], [it["alias"]])
        self.assertEqual(res["synced_done"]["intakes"], [inc["alias"]])
        it_after = self.db.get(it["id"])
        inc_after = self.db.get(inc["id"])
        self.assertEqual(it_after["data"]["status"], "done")
        self.assertEqual(inc_after["data"]["status"], "done")
        self.assertEqual(inc_after["data"]["history"][-1]["by"], "autopilot:sync")
        self.assertEqual(inc_after["data"]["history"][-1]["state"], "done")

    def test_sync_completed_work_guards_multi_run_shared_iter_open_task_unmerged_and_cancelled(self):
        """[IT-0195d245] Guards block premature closure for open/multi/shared/task/cancelled runs."""
        # 1. Unmerged ready run keeps iteration/intake open
        it_unm = self.db.add("iteration", {"title": "Unmerged", "status": "in_progress", "project": "demo"}, key="IT-unm")["record"]
        inc_unm = self.db.add("intake", {"title": "Unmerged intake", "status": "linked", "work_items": [it_unm["id"]]}, key="IN-unm")["record"]
        wt_unm = self._add_worktree("autopilot/unmerged")
        self._commit(wt_unm, "unm.txt", "wip\n", "not merged")
        self._add_ready_run("run-unm", branch="autopilot/unmerged", worktree=str(wt_unm), intake_ref=inc_unm["id"])

        # 2. Multi-run on same intake: one done, one still running
        it_multi = self.db.add("iteration", {"title": "Multi", "status": "in_progress", "project": "demo"}, key="IT-multi")["record"]
        inc_multi = self.db.add("intake", {"title": "Multi intake", "status": "linked", "work_items": [it_multi["id"]]}, key="IN-multi")["record"]
        self._store().create_run(run_id="r-multi-done", kind="background", status="done", intake_ref=inc_multi["id"], start_args={"autopilot": {"archive_reason": "merged"}})
        self._store().create_run(run_id="r-multi-open", kind="background", status="running", intake_ref=inc_multi["id"], start_args={"autopilot": {}})

        # 3. Shared iteration across two intakes: IN-a done, IN-b running
        it_shared = self.db.add("iteration", {"title": "Shared", "status": "ready", "project": "demo"}, key="IT-shared")["record"]
        inc_a = self.db.add("intake", {"title": "Shared A", "status": "linked", "work_items": [it_shared["id"]]}, key="IN-sh-a")["record"]
        inc_b = self.db.add("intake", {"title": "Shared B", "status": "linked", "work_items": [it_shared["id"]]}, key="IN-sh-b")["record"]
        self._store().create_run(run_id="r-sh-a", kind="background", status="done", intake_ref=inc_a["id"], start_args={"autopilot": {"archive_reason": "merged"}})
        self._store().create_run(run_id="r-sh-b", kind="background", status="manual", intake_ref=inc_b["id"], start_args={"autopilot": {}})

        # 4. Open task blocks iteration completion until closed
        it_task = self.db.add("iteration", {"title": "Tasked", "status": "verifying", "project": "demo"}, key="IT-task")["record"]
        inc_task = self.db.add("intake", {"title": "Tasked intake", "status": "linked", "work_items": [it_task["id"]]}, key="IN-task")["record"]
        tk = self.db.add("task", {"title": "Verify", "status": "in_progress", "parent": it_task["id"]}, key="TK-1")["record"]
        self._store().create_run(run_id="r-task-done", kind="background", status="done", intake_ref=inc_task["id"], start_args={"autopilot": {"archive_reason": "merged"}})
        # Leftover legacy repro row should NOT block completion
        self._store().create_run(run_id="r-task-repro", kind="background", status="ready", intake_ref=inc_task["id"], start_args={"autopilot": {"repro": {"id": inc_task["id"]}, "repro_done": True}})

        # 5. Cancelled and nothing_to_do done runs do NOT close iteration/intake
        it_canc = self.db.add("iteration", {"title": "Canc", "status": "in_progress", "project": "demo"}, key="IT-canc")["record"]
        inc_canc = self.db.add("intake", {"title": "Canc intake", "status": "linked", "work_items": [it_canc["id"]]}, key="IN-canc")["record"]
        self._store().create_run(run_id="r-canc", kind="background", status="done", intake_ref=inc_canc["id"], start_args={"autopilot": {"archive_reason": "cancelled"}})
        self._store().create_run(run_id="r-noop", kind="background", status="done", intake_ref=inc_canc["id"], error_code="nothing_to_do", start_args={"autopilot": {}})

        synced = ready_reconcile.sync_completed_work(self.sr, store=self._store(), db=self.db)
        self.assertEqual(synced["iterations"], [])
        self.assertEqual(synced["intakes"], [])

        # Once the open task is done, IT-task and IN-task close cleanly (even with legacy repro row in ready)
        self.db.update(tk["id"], {"status": "done"}, expect_rev=tk["rev"])
        synced2 = ready_reconcile.sync_completed_work(self.sr, store=self._store(), db=self.db)
        self.assertEqual(synced2["iterations"], [it_task["alias"]])
        self.assertEqual(synced2["intakes"], [inc_task["alias"]])
        self.assertEqual(self.db.get(it_unm["id"])["data"]["status"], "in_progress")
        self.assertEqual(self.db.get(it_multi["id"])["data"]["status"], "in_progress")
        self.assertEqual(self.db.get(it_shared["id"])["data"]["status"], "ready")
        self.assertEqual(self.db.get(it_canc["id"])["data"]["status"], "in_progress")

    def test_autopilot_tick_syncs_already_done_run_without_waiting_for_periodic_reconcile(self):
        """[IT-0195d245] Tick syncs already-done run without waiting for periodic ready_reconcile."""
        (self.sr / "config").mkdir(exist_ok=True)
        (self.sr / "config" / "autopilot.json").write_text(
            json.dumps({"enabled": True, "ready_reconcile": {"enabled": True, "interval_s": 3600}}),
            encoding="utf-8",
        )
        t0 = dt.datetime(2026, 12, 22, 10, 0, 0, tzinfo=dt.timezone.utc)
        autopilot.tick(self.sr, now=t0, reader=_StubReader(), sched_cfg={"pools": {}, "task_types": {}},
                       ready_reconcile_db=self.db)

        it = self.db.add("iteration", {"title": "Fast sync", "status": "in_progress", "project": "demo"}, key="IT-fast")["record"]
        inc = self.db.add("intake", {"title": "Fast sync intake", "status": "linked", "work_items": [it["id"]]}, key="IN-fast")["record"]
        self._store().create_run(run_id="r-fast-done", kind="background", status="done", intake_ref=inc["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})

        out2 = autopilot.tick(self.sr, now=t0 + dt.timedelta(seconds=60), reader=_StubReader(),
                              sched_cfg={"pools": {}, "task_types": {}}, ready_reconcile_db=self.db)
        self.assertIsNone(out2["ready_reconcile"])
        self.assertEqual(out2["synced_done"]["iterations"], [it["alias"]])
        self.assertEqual(out2["synced_done"]["intakes"], [inc["alias"]])
        self.assertEqual(self.db.get(it["id"])["data"]["status"], "done")
        self.assertEqual(self.db.get(inc["id"])["data"]["status"], "done")

    def test_shared_iter_with_linked_intake_having_no_run_stays_open(self):
        """[IT-0195d245] Shared iteration with an active sibling intake lacking a run stays open."""
        it_shared = self.db.add("iteration", {"title": "Shared no run", "status": "in_progress", "project": "demo"}, key="IT-sh-nr")["record"]
        inc_done = self.db.add("intake", {"title": "Done side", "status": "linked", "work_items": [it_shared["id"]]}, key="IN-sh-done")["record"]
        inc_norun = self.db.add("intake", {"title": "No run yet", "status": "linked", "work_items": [it_shared["id"]]}, key="IN-sh-norun")["record"]
        self._store().create_run(run_id="r-sh-done", kind="background", status="done", intake_ref=inc_done["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})
        synced = ready_reconcile.sync_completed_work(self.sr, store=self._store(), db=self.db)
        self.assertEqual(synced["iterations"], [])
        self.assertEqual(synced["intakes"], [])
        self.assertEqual(self.db.get(it_shared["id"])["data"]["status"], "in_progress")
        self.assertEqual(self.db.get(inc_done["id"])["data"]["status"], "linked")
        self.assertEqual(self.db.get(inc_norun["id"])["data"]["status"], "linked")

    def test_led_to_link_discovered_via_get_many(self):
        """[IT-0195d245] Outgoing led_to link is discovered via db.get_many."""
        it_led = self.db.add("iteration", {"title": "Led-to iter", "status": "in_progress", "project": "demo"}, key="IT-led")["record"]
        inc_led = self.db.add("intake", {"title": "Led-to intake", "status": "linked", "work_items": []}, key="IN-led")["record"]
        self.db.link(inc_led["id"], "led_to", it_led["id"])
        self._store().create_run(run_id="r-led-done", kind="background", status="done", intake_ref=inc_led["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})

        # Open task on led_to iteration blocks closing intake even though work_items is empty.
        tk = self.db.add("task", {"title": "Led task", "status": "in_progress", "parent": it_led["id"]}, key="TK-led")["record"]
        synced_blocked = ready_reconcile.sync_completed_work(self.sr, store=self._store(), db=self.db)
        self.assertEqual(synced_blocked["iterations"], [])
        self.assertEqual(synced_blocked["intakes"], [])

        # Once task is done, led_to iteration and intake both sync to done.
        self.db.update(tk["id"], {"status": "done"}, expect_rev=tk["rev"])
        synced = ready_reconcile.sync_completed_work(self.sr, store=self._store(), db=self.db)
        self.assertEqual(synced["iterations"], [it_led["alias"]])
        self.assertEqual(synced["intakes"], [inc_led["alias"]])
        self.assertEqual(self.db.get(it_led["id"])["data"]["status"], "done")
        self.assertEqual(self.db.get(inc_led["id"])["data"]["status"], "done")

    def test_open_record_origin_hitl_on_intake_or_iteration_blocks_closure(self):
        """[IT-0195d245] Open record-origin HITL on intake or iteration blocks closure."""
        it_ih = self.db.add("iteration", {"title": "Intake HITL iter", "status": "in_progress", "project": "demo"}, key="IT-ih")["record"]
        inc_ih = self.db.add("intake", {"title": "Intake HITL", "status": "linked", "work_items": [it_ih["id"]]}, key="IN-ih")["record"]
        self._store().create_run(run_id="r-ih", kind="background", status="done", intake_ref=inc_ih["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})
        hitl.open_item(
            self.sr,
            hitl_type="triage_decision",
            title="Pending intake question",
            choices=["ok"],
            origin={"kind": "record", "record_kind": "intake", "ref": inc_ih["id"]},
        )

        it_th = self.db.add("iteration", {"title": "Iter HITL iter", "status": "in_progress", "project": "demo"}, key="IT-th")["record"]
        inc_th = self.db.add("intake", {"title": "Iter HITL", "status": "linked", "work_items": [it_th["id"]]}, key="IN-th")["record"]
        self._store().create_run(run_id="r-th", kind="background", status="done", intake_ref=inc_th["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})
        hitl.open_item(
            self.sr,
            hitl_type="acceptance_release",
            title="Pending iteration question",
            choices=["ok"],
            origin={"kind": "record", "record_kind": "iteration", "ref": it_th["alias"]},
        )

        synced = ready_reconcile.sync_completed_work(self.sr, store=self._store(), db=self.db)
        self.assertEqual(synced["iterations"], [])
        self.assertEqual(synced["intakes"], [])
        self.assertEqual(self.db.get(it_ih["id"])["data"]["status"], "in_progress")
        self.assertEqual(self.db.get(inc_ih["id"])["data"]["status"], "linked")
        self.assertEqual(self.db.get(it_th["id"])["data"]["status"], "in_progress")
        self.assertEqual(self.db.get(inc_th["id"])["data"]["status"], "linked")

    def test_self_apply_merged_run_with_deleted_branch_classifies_merged_and_syncs(self):
        """[IT-0195d245] self_apply run with deleted branch/worktree classifies merged and syncs."""
        it_sa = self.db.add("iteration", {"title": "Self-apply iter", "status": "in_progress", "project": "demo"}, key="IT-sa")["record"]
        inc_sa = self.db.add("intake", {"title": "Self-apply intake", "status": "linked", "work_items": [it_sa["id"]]}, key="IN-sa")["record"]
        self._store().create_run(
            run_id="run-sa-gone",
            kind="background",
            status="ready",
            intake_ref=inc_sa["id"],
            branch="autopilot/sa-gone",
            worktree=str(self.tmp / "missing-sa-wt"),
            start_args={"autopilot": {"repo": str(self.repo), "base": "origin/main", "applied": "abc1234deadbeef"}},
        )
        res = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual(res["counts"]["merged"], 1)
        self.assertEqual(res["counts"]["ghost"], 0)
        self.assertEqual(res["archived"][0]["merge_reason"], "self_apply")
        self.assertEqual(self._store().get_run("run-sa-gone")["status"], "done")
        self.assertEqual(res["synced_done"]["iterations"], [it_sa["alias"]])
        self.assertEqual(res["synced_done"]["intakes"], [inc_sa["alias"]])

        # Also verify ghost-archived run with ap.applied is still eligible in sync_completed_work
        it_sg = self.db.add("iteration", {"title": "SA ghost iter", "status": "in_progress", "project": "demo"}, key="IT-sg")["record"]
        inc_sg = self.db.add("intake", {"title": "SA ghost intake", "status": "linked", "work_items": [it_sg["id"]]}, key="IN-sg")["record"]
        self._store().create_run(
            run_id="run-sa-ghost",
            kind="background",
            status="done",
            intake_ref=inc_sg["id"],
            start_args={"autopilot": {"archive_reason": "ghost", "applied": "def5678"}},
        )
        synced = ready_reconcile.sync_completed_work(self.sr, store=self._store(), db=self.db)
        self.assertEqual(synced["iterations"], [it_sg["alias"]])
        self.assertEqual(synced["intakes"], [inc_sg["alias"]])

    def test_zero_commit_hex_base_precedence_over_stale_observed_git(self):
        """[IT-0195d245] Hex base SHA takes precedence over stale observed_git.commits_ahead."""
        base_sha = self.git(self.repo, "rev-parse", "HEAD")
        wt = self._add_worktree("autopilot/stale-obs")
        self._commit(wt, "real.txt", "real commit\n", "real commit beyond base")
        self.git(self.repo, "merge", "--ff-only", "autopilot/stale-obs")
        self.git(self.repo, "push", "-q", "origin", "main")
        self._store().create_run(
            run_id="run-stale-obs",
            kind="background",
            status="ready",
            branch="autopilot/stale-obs",
            worktree=str(wt),
            start_args={"autopilot": {
                "repo": str(self.repo),
                "base": base_sha,
                "observed_git": {"commits_ahead": 0},
            }},
        )
        res = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual(res["counts"]["merged"], 1)
        self.assertEqual(self._store().get_run("run-stale-obs")["status"], "done")

    def test_sync_completed_work_early_returns_without_iteration_or_task_queries(self):
        """[IT-0195d245] Early-returns before iteration/task/link/HITL queries when unmatched."""
        calls: list[dict] = []

        class SpyDb:
            def q(self, **kw):
                calls.append(kw)
                return []

            def get_many(self, refs):
                raise AssertionError("get_many should not be called on early return")

            def update(self, *args, **kw):
                raise AssertionError("update should not be called on early return")

        # 1. No eligible done runs: zero db queries at all
        res1 = ready_reconcile.sync_completed_work(self.sr, store=self._store(), db=SpyDb())
        self.assertEqual(res1, {"iterations": [], "intakes": [], "warnings": []})
        self.assertEqual(calls, [])

        # 2. Eligible done run exists, but no matching linked intake: only intake query runs
        self._store().create_run(
            run_id="r-unmatched", kind="background", status="done", intake_ref="IN-missing",
            start_args={"autopilot": {"archive_reason": "merged"}},
        )
        res2 = ready_reconcile.sync_completed_work(self.sr, store=self._store(), db=SpyDb())
        self.assertEqual(res2, {"iterations": [], "intakes": [], "warnings": []})
        self.assertEqual(calls, [{"kind": "intake", "status": "linked", "limit": 0}])

    def test_autopilot_tick_skips_double_sync_when_ready_reconcile_runs(self):
        """[IT-0195d245] Tick avoids running sync_completed_work twice when ready_reconcile runs."""
        (self.sr / "config").mkdir(exist_ok=True)
        (self.sr / "config" / "autopilot.json").write_text(
            json.dumps({"enabled": True, "ready_reconcile": {"enabled": True, "interval_s": 3600}}),
            encoding="utf-8",
        )
        t0 = dt.datetime(2026, 12, 22, 11, 0, 0, tzinfo=dt.timezone.utc)
        with mock.patch.object(ready_reconcile, "sync_completed_work", wraps=ready_reconcile.sync_completed_work) as spy:
            out = autopilot.tick(self.sr, now=t0, reader=_StubReader(), sched_cfg={"pools": {}, "task_types": {}},
                                 ready_reconcile_db=self.db)
        self.assertIsNotNone(out["ready_reconcile"])
        self.assertEqual(spy.call_count, 1)

    def test_enrich_links_fails_closed_on_exception_or_error_or_missing(self):
        """[IT-0195d245] get_many failure/error/missing fails closed without mutating any record."""
        it = self.db.add("iteration", {"title": "Fail closed iter", "status": "in_progress", "project": "demo"}, key="IT-fc")["record"]
        inc = self.db.add("intake", {"title": "Fail closed intake", "status": "linked", "work_items": [it["id"]]}, key="IN-fc")["record"]
        self._store().create_run(run_id="r-fc-done", kind="background", status="done", intake_ref=inc["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})
        updates: list[tuple] = []

        class FailingGetManyDb:
            def __init__(self, real, mode):
                self._real = real
                self._mode = mode

            def q(self, **kw):
                return self._real.q(**kw)

            def get_many(self, refs):
                if self._mode == "raise":
                    raise RuntimeError("boom")
                if self._mode == "error_entry":
                    return [{"ref": refs[0], "error": "not_found", "message": "gone"}]
                return []

            def update(self, *args, **kw):
                updates.append((args, kw))
                return self._real.update(*args, **kw)

        for mode in ("raise", "error_entry", "missing"):
            res = ready_reconcile.sync_completed_work(self.sr, store=self._store(), db=FailingGetManyDb(self.db, mode))
            self.assertEqual(res["iterations"], [], mode)
            self.assertEqual(res["intakes"], [], mode)
            self.assertTrue(res["warnings"], mode)
        self.assertEqual(updates, [])
        self.assertEqual(self.db.get(it["id"])["data"]["status"], "in_progress")
        self.assertEqual(self.db.get(inc["id"])["data"]["status"], "linked")

    def test_open_run_bound_directly_to_iteration_blocks_closure(self):
        """[IT-0195d245] open run bound via binding.iteration_ref or intake_ref==iteration blocks closure."""
        # Case A: open run bound via start_args.binding.iteration_ref
        it_a = self.db.add("iteration", {"title": "Bound iter A", "status": "in_progress", "project": "demo"}, key="IT-bnd-a")["record"]
        inc_a = self.db.add("intake", {"title": "Bound intake A", "status": "linked", "work_items": [it_a["id"]]}, key="IN-bnd-a")["record"]
        self._store().create_run(run_id="r-bnd-a-done", kind="background", status="done", intake_ref=inc_a["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})
        self._store().create_run(run_id="r-bnd-a-open", kind="background", status="running",
                                 start_args={"binding": {"iteration_ref": it_a["alias"]}, "autopilot": {}})

        # Case B: open run with row.intake_ref pointing directly to the iteration
        it_b = self.db.add("iteration", {"title": "Bound iter B", "status": "in_progress", "project": "demo"}, key="IT-bnd-b")["record"]
        inc_b = self.db.add("intake", {"title": "Bound intake B", "status": "linked", "work_items": [it_b["id"]]}, key="IN-bnd-b")["record"]
        self._store().create_run(run_id="r-bnd-b-done", kind="background", status="done", intake_ref=inc_b["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})
        self._store().create_run(run_id="r-bnd-b-open", kind="background", status="ready", intake_ref=it_b["id"],
                                 start_args={"autopilot": {}})

        # Case C: open run bound via binding.issue_ref pointing to the iteration
        it_c = self.db.add("iteration", {"title": "Bound iter C", "status": "in_progress", "project": "demo"}, key="IT-bnd-c")["record"]
        inc_c = self.db.add("intake", {"title": "Bound intake C", "status": "linked", "work_items": [it_c["id"]]}, key="IN-bnd-c")["record"]
        self._store().create_run(run_id="r-bnd-c-done", kind="background", status="done", intake_ref=inc_c["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})
        self._store().create_run(run_id="r-bnd-c-open", kind="background", status="waiting",
                                 start_args={"binding": {"issue_ref": it_c["id"]}, "autopilot": {}})

        synced = ready_reconcile.sync_completed_work(self.sr, store=self._store(), db=self.db)
        self.assertEqual(synced["iterations"], [])
        self.assertEqual(synced["intakes"], [])
        for it_rec, inc_rec in ((it_a, inc_a), (it_b, inc_b), (it_c, inc_c)):
            self.assertEqual(self.db.get(it_rec["id"])["data"]["status"], "in_progress")
            self.assertEqual(self.db.get(inc_rec["id"])["data"]["status"], "linked")

    def test_self_apply_with_open_non_h4_hitl_and_all_cancelled_iterations(self):
        """[IT-0195d245] self_apply with open non-H4 HITL stays undecided; all-cancelled intake stays linked."""
        self._store().create_run(
            run_id="run-sa-h6",
            kind="background",
            status="ready",
            branch="autopilot/sa-h6",
            worktree=str(self.tmp / "missing-sa-h6"),
            start_args={"autopilot": {"repo": str(self.repo), "base": "origin/main", "applied": "abc9999"}},
        )
        hitl.open_item(
            self.sr,
            hitl_type="permission_admin",
            title="Open H6 on self-applied run",
            choices=["keep waiting"],
            gate="H6",
            origin={"kind": "run", "mode": "question", "run_id": "run-sa-h6"},
        )
        res = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual(res["counts"]["undecided"], 1)
        self.assertEqual(res["counts"]["merged"], 0)
        self.assertEqual(self._store().get_run("run-sa-h6")["status"], "ready")

        it_can = self.db.add("iteration", {"title": "Cancelled only", "status": "cancelled", "project": "demo"}, key="IT-all-can")["record"]
        inc_can = self.db.add("intake", {"title": "Intake all cancelled", "status": "linked", "work_items": [it_can["id"]]}, key="IN-all-can")["record"]
        self._store().create_run(run_id="r-all-can", kind="background", status="done", intake_ref=inc_can["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})
        synced = ready_reconcile.sync_completed_work(self.sr, store=self._store(), db=self.db)
        self.assertEqual(synced["iterations"], [])
        self.assertEqual(synced["intakes"], [])
        self.assertEqual(self.db.get(inc_can["id"])["data"]["status"], "linked")

    def test_pre_release_blocker_and_awaiting_release_and_error_fail_closed(self):
        """[IT-0195d245] blocks_release, awaiting_release, and pre-release check errors block closure."""
        # 1. Open blocks_release intake blocks closing the iteration and its linked intake.
        it_blk = self.db.add("iteration", {"title": "Blocked release", "status": "verifying", "project": "demo"}, key="IT-pr-blk")["record"]
        inc_blk = self.db.add("intake", {"title": "Main intake", "status": "linked", "work_items": [it_blk["id"]]}, key="IN-pr-main")["record"]
        inc_hard = self.db.add("intake", {"title": "Hard blocker", "status": "new", "kind": "bug"}, key="IN-pr-hard")["record"]
        self.db.link(inc_hard["id"], "blocks_release", it_blk["id"])
        self._store().create_run(run_id="r-pr-blk", kind="background", status="done", intake_ref=inc_blk["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})

        # 2. verifying_stage == awaiting_release blocks closure even with no pre-release blockers.
        it_aw = self.db.add("iteration", {"title": "Awaiting release", "status": "verifying",
                                          "verifying_stage": "awaiting_release", "project": "demo"}, key="IT-aw")["record"]
        inc_aw = self.db.add("intake", {"title": "Awaiting intake", "status": "linked", "work_items": [it_aw["id"]]}, key="IN-aw")["record"]
        self._store().create_run(run_id="r-aw", kind="background", status="done", intake_ref=inc_aw["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})

        synced = ready_reconcile.sync_completed_work(self.sr, store=self._store(), db=self.db)
        self.assertEqual(synced["iterations"], [])
        self.assertEqual(synced["intakes"], [])
        self.assertEqual(self.db.get(it_blk["id"])["data"]["status"], "verifying")
        self.assertEqual(self.db.get(inc_blk["id"])["data"]["status"], "linked")
        self.assertEqual(self.db.get(it_aw["id"])["data"]["status"], "verifying")
        self.assertEqual(self.db.get(inc_aw["id"])["data"]["status"], "linked")

        # 3. collect_pre_release_for_iterations raising fails closed without mutating anything.
        it_err = self.db.add("iteration", {"title": "PR error", "status": "in_progress", "project": "demo"}, key="IT-pr-err")["record"]
        inc_err = self.db.add("intake", {"title": "PR err intake", "status": "linked", "work_items": [it_err["id"]]}, key="IN-pr-err")["record"]
        self._store().create_run(run_id="r-pr-err", kind="background", status="done", intake_ref=inc_err["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})
        import intake as intake_mod
        with mock.patch.object(intake_mod, "collect_pre_release_for_iterations", side_effect=RuntimeError("pr boom")):
            synced_err = ready_reconcile.sync_completed_work(self.sr, store=self._store(), db=self.db)
        self.assertEqual(synced_err["iterations"], [])
        self.assertEqual(synced_err["intakes"], [])
        self.assertTrue(any("pre-release check failed" in w for w in synced_err["warnings"]))
        self.assertEqual(self.db.get(it_err["id"])["data"]["status"], "in_progress")
        self.assertEqual(self.db.get(inc_err["id"])["data"]["status"], "linked")

    def test_binding_issue_ref_and_task_type_exclusion_and_disabled_config(self):
        """[IT-0195d245] binding.issue_ref intake blocks closure; non-impl task_type ignored; disabled config skips sync."""
        it_i = self.db.add("iteration", {"title": "Issue bound", "status": "in_progress", "project": "demo"}, key="IT-iss")["record"]
        inc_i = self.db.add("intake", {"title": "Issue bound intake", "status": "linked", "work_items": [it_i["id"]]}, key="IN-iss")["record"]
        self._store().create_run(run_id="r-iss-done", kind="background", status="done", intake_ref=inc_i["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})
        self._store().create_run(run_id="r-iss-open", kind="background", status="running",
                                 start_args={"binding": {"issue_ref": inc_i["alias"]}, "autopilot": {}})

        # Done run with task_type=review should NOT make an intake eligible.
        it_rev = self.db.add("iteration", {"title": "Review only", "status": "in_progress", "project": "demo"}, key="IT-rev")["record"]
        inc_rev = self.db.add("intake", {"title": "Review only intake", "status": "linked", "work_items": [it_rev["id"]]}, key="IN-rev")["record"]
        self._store().create_run(run_id="r-rev-done", kind="background", status="done", task_type="review",
                                 intake_ref=inc_rev["id"], start_args={"autopilot": {}})

        synced = ready_reconcile.sync_completed_work(self.sr, store=self._store(), db=self.db)
        self.assertEqual(synced["iterations"], [])
        self.assertEqual(synced["intakes"], [])
        self.assertEqual(self.db.get(it_i["id"])["data"]["status"], "in_progress")
        self.assertEqual(self.db.get(it_rev["id"])["data"]["status"], "in_progress")

        # When ready_reconcile.enabled is False, autopilot.tick skips _sync_completed_phase too.
        it_dis = self.db.add("iteration", {"title": "Disabled sync", "status": "in_progress", "project": "demo"}, key="IT-dis")["record"]
        inc_dis = self.db.add("intake", {"title": "Disabled sync intake", "status": "linked", "work_items": [it_dis["id"]]}, key="IN-dis")["record"]
        self._store().create_run(run_id="r-dis-done", kind="background", status="done", intake_ref=inc_dis["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})
        (self.sr / "config").mkdir(exist_ok=True)
        (self.sr / "config" / "autopilot.json").write_text(
            json.dumps({"enabled": True, "ready_reconcile": {"enabled": False}}),
            encoding="utf-8",
        )
        t0 = dt.datetime(2026, 12, 22, 12, 0, 0, tzinfo=dt.timezone.utc)
        out = autopilot.tick(self.sr, now=t0, reader=_StubReader(), sched_cfg={"pools": {}, "task_types": {}},
                             ready_reconcile_db=self.db)
        self.assertIsNone(out["ready_reconcile"])
        self.assertNotIn("synced_done", out)
        self.assertEqual(self.db.get(it_dis["id"])["data"]["status"], "in_progress")
        self.assertEqual(self.db.get(inc_dis["id"])["data"]["status"], "linked")

    def test_open_stops_ask_issue_hitl_blocks_closure(self):
        """[IT-0195d245] Open record_kind=issue HITL (via ref or issue field) blocks closure."""
        it_ref = self.db.add("iteration", {"title": "Stop ref iter", "status": "in_progress", "project": "demo"}, key="IT-stop-ref")["record"]
        inc_ref = self.db.add("intake", {"title": "Stop ref intake", "status": "linked", "work_items": [it_ref["id"]]}, key="IN-stop-ref")["record"]
        self._store().create_run(run_id="r-stop-ref", kind="background", status="done", intake_ref=inc_ref["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})
        hitl.open_item(
            self.sr,
            hitl_type="triage_decision",
            title="Hard gate via ref",
            choices=["ok"],
            origin={"kind": "record", "record_kind": "issue", "ref": it_ref["id"]},
        )

        it_iss = self.db.add("iteration", {"title": "Stop issue iter", "status": "in_progress", "project": "demo"}, key="IT-stop-iss")["record"]
        inc_iss = self.db.add("intake", {"title": "Stop issue intake", "status": "linked", "work_items": [it_iss["id"]]}, key="IN-stop-iss")["record"]
        self._store().create_run(run_id="r-stop-iss", kind="background", status="done", intake_ref=inc_iss["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})
        hitl.open_item(
            self.sr,
            hitl_type="triage_decision",
            title="Hard gate via issue field",
            choices=["ok"],
            origin={"kind": "record", "record_kind": "issue", "ref": "other-ref", "issue": inc_iss["id"]},
        )

        synced = ready_reconcile.sync_completed_work(self.sr, store=self._store(), db=self.db)
        self.assertEqual(synced["iterations"], [])
        self.assertEqual(synced["intakes"], [])
        self.assertEqual(self.db.get(it_ref["id"])["data"]["status"], "in_progress")
        self.assertEqual(self.db.get(inc_ref["id"])["data"]["status"], "linked")
        self.assertEqual(self.db.get(it_iss["id"])["data"]["status"], "in_progress")
        self.assertEqual(self.db.get(inc_iss["id"])["data"]["status"], "linked")

    def test_multi_iteration_attribution_and_unresolved_refs_fail_closed(self):
        """[IT-0195d245] Intake-level done run never closes ambiguous multi-iteration or unresolved refs."""
        # 1. 1 done + 1 newly active iteration + intake-level done run -> active stays open, intake stays linked
        it_m1_done = self.db.add("iteration", {"title": "M1 done", "status": "done", "project": "demo"}, key="IT-m1-done")["record"]
        it_m1_new = self.db.add("iteration", {"title": "M1 new", "status": "ready", "project": "demo"}, key="IT-m1-new")["record"]
        inc_m1 = self.db.add("intake", {"title": "M1 intake", "status": "linked",
                                        "work_items": [it_m1_done["id"], it_m1_new["id"]]}, key="IN-m1")["record"]
        self._store().create_run(run_id="r-m1-done", kind="background", status="done", intake_ref=inc_m1["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})

        # 2. 2 active iterations + intake-level done run -> neither closes, intake stays linked
        it_m2_a = self.db.add("iteration", {"title": "M2 A", "status": "in_progress", "project": "demo"}, key="IT-m2-a")["record"]
        it_m2_b = self.db.add("iteration", {"title": "M2 B", "status": "ready", "project": "demo"}, key="IT-m2-b")["record"]
        inc_m2 = self.db.add("intake", {"title": "M2 intake", "status": "linked",
                                        "work_items": [it_m2_a["id"], it_m2_b["id"]]}, key="IN-m2")["record"]
        self._store().create_run(run_id="r-m2-done", kind="background", status="done", intake_ref=inc_m2["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})

        # 3. Explicitly bound done run closes IT-m3-a while unbound active IT-m3-b (and intake) stay open
        it_m3_a = self.db.add("iteration", {"title": "M3 A", "status": "in_progress", "project": "demo"}, key="IT-m3-a")["record"]
        it_m3_b = self.db.add("iteration", {"title": "M3 B", "status": "in_progress", "project": "demo"}, key="IT-m3-b")["record"]
        inc_m3 = self.db.add("intake", {"title": "M3 intake", "status": "linked",
                                        "work_items": [it_m3_a["id"], it_m3_b["id"]]}, key="IN-m3")["record"]
        self._store().create_run(run_id="r-m3-done", kind="background", status="done", intake_ref=inc_m3["id"],
                                 start_args={"binding": {"iteration_ref": it_m3_a["alias"]},
                                             "autopilot": {"archive_reason": "merged"}})

        # 4. Unresolved work_items ref prevents auto-closing both intake and unattributed active iteration
        it_unr = self.db.add("iteration", {"title": "Unres iter", "status": "in_progress", "project": "demo"}, key="IT-unr")["record"]
        inc_unr = self.db.add("intake", {"title": "Unres intake", "status": "linked",
                                         "work_items": [it_unr["id"], "IT-does-not-exist"]}, key="IN-unr")["record"]
        self._store().create_run(run_id="r-unr-done", kind="background", status="done", intake_ref=inc_unr["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})

        synced = ready_reconcile.sync_completed_work(self.sr, store=self._store(), db=self.db)
        self.assertEqual(synced["iterations"], [it_m3_a["alias"]])
        self.assertEqual(synced["intakes"], [])
        self.assertEqual(self.db.get(it_m1_new["id"])["data"]["status"], "ready")
        self.assertEqual(self.db.get(inc_m1["id"])["data"]["status"], "linked")
        self.assertEqual(self.db.get(it_m2_a["id"])["data"]["status"], "in_progress")
        self.assertEqual(self.db.get(it_m2_b["id"])["data"]["status"], "ready")
        self.assertEqual(self.db.get(inc_m2["id"])["data"]["status"], "linked")
        self.assertEqual(self.db.get(it_m3_a["id"])["data"]["status"], "done")
        self.assertEqual(self.db.get(it_m3_b["id"])["data"]["status"], "in_progress")
        self.assertEqual(self.db.get(inc_m3["id"])["data"]["status"], "linked")
        self.assertEqual(self.db.get(it_unr["id"])["data"]["status"], "in_progress")
        self.assertEqual(self.db.get(inc_unr["id"])["data"]["status"], "linked")


if __name__ == "__main__":
    unittest.main()
