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



from _legacy_hitl_helper import open_legacy_hitl as _open_legacy_hitl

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

    def _add_ready_run(self, run_id: str, *, branch: str, worktree: str | None, work_item_ref: str | None = None,
                       repo: Path | None = None) -> None:
        self._store().create_run(
            run_id,
            kind="background",
            status="ready",
            work_item_ref=work_item_ref,
            branch=branch,
            worktree=worktree,
            start_args={"autopilot": {"repo": str(repo or self.repo), "base": "origin/main"}},
        )

    def test_ghost_classification_and_open_hitl_guard(self):
        self._add_ready_run("run-ghost-1", branch="autopilot/gone", worktree=str(self.tmp / "missing-wt"))
        self._add_ready_run("run-ghost-hitl", branch="autopilot/gone-hitl", worktree=str(self.tmp / "missing-wt-2"))
        _open_legacy_hitl(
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
        h4 = _open_legacy_hitl(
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
        wi = self.db.add("work_item", {"title": "Cancelled work", "type": "feature", "status": "cancelled", "visibility": "shared", "project": "demo"}, key="WI-cancel")["record"]

        wt = self._add_worktree("autopilot/cancel-1")
        tip = self._commit(wt, "wip.txt", "wip\n", "wip work")
        self._add_ready_run("run-cancel-1", branch="autopilot/cancel-1", worktree=str(wt), work_item_ref=wi["id"])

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
        self._add_ready_run("run-cancel-hitl", branch="autopilot/cancel-hitl", worktree=str(wt2), work_item_ref=wi["id"])
        _open_legacy_hitl(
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
        parent = self.db.add("work_item", {"title": "Active epic", "type": "epic", "status": "in_progress", "visibility": "shared", "project": "demo"}, key="WI-live-p")["record"]
        wi = self.db.add("work_item", {"title": "Live feature", "type": "feature", "status": "in_progress", "visibility": "shared", "parent": parent["id"], "project": "demo"}, key="WI-live")["record"]
        wt = self._add_worktree("autopilot/live-feat")
        self._commit(wt, "live.txt", "line1\nline2\n", "implement live feature")
        self._commit(self.repo, "main-ahead.txt", "ahead\n", "main moved forward")
        self.git(self.repo, "push", "-q", "origin", "main")

        self._add_ready_run("run-live", branch="autopilot/live-feat", worktree=str(wt), work_item_ref=wi["id"])
        # Also test via CLI `delivery.py branches reconcile`
        out = self.cli("branches", "reconcile")["data"]
        self.assertFalse(out["applied"])
        self.assertEqual(out["counts"]["undecided"], 1)
        ctx = out["undecided"][0]["context"]
        self.assertEqual(ctx["commits_ahead"], 1)
        self.assertEqual(ctx["commits_behind"], 1)
        self.assertEqual(ctx["commit_subjects"], ["implement live feature"])
        self.assertIn("1 file changed", ctx["shortstat"])
        self.assertEqual(ctx["work_item_ref"], wi["alias"])
        self.assertEqual(ctx["work_item_status"], "in_progress")
        self.assertEqual(ctx["parent_ref"], parent["alias"])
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
        gate_item = _open_legacy_hitl(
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
        wi = self.db.add("work_item", {"title": "Cancelled clone work", "type": "feature", "status": "cancelled", "visibility": "shared", "project": "demo"}, key="WI-clone")["record"]
        ap_wts = self.sr / "autopilot" / "worktrees"
        ap_wts.mkdir(parents=True)

        # Case A: standalone clone with NO distinct surviving repo (repo missing / points to clone itself) -> preserved!
        clone_nodist = ap_wts / "app-nodist"
        subprocess.run(["git", "clone", "-q", "--local", "--no-hardlinks", str(self.repo), str(clone_nodist)],
                       check=True, env=self.env)
        self.git(clone_nodist, "checkout", "-q", "-b", "autopilot/clone-nodist")
        self._commit(clone_nodist, "only-here.txt", "unique\n", "unique commit without distinct repo")
        self._store().create_run(
            "run-clone-nodist", kind="background", status="ready", work_item_ref=wi["id"],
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
                            work_item_ref=wi["id"], repo=self.repo)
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
                              commits: tuple[int, ...], work_item_ref: str | None = None):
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
            run_id, kind="background", status="ready", work_item_ref=work_item_ref,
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
        h4 = _open_legacy_hitl(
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
        wi_cancel = self.cli("work-item", "add", "--source", "manual", "--ref", "c-m", "--title", "cancel multi")["data"]
        self.cli("work-item", "decide", wi_cancel["alias"], "--decision", "decline", "--reason", "no", "--by", "owner")
        cwd3, _ = self._make_multi_ready_run("run-multi-cancel", [self.repo, repo_b],
                                             "autopilot/m-cancel", (1, 1), work_item_ref=wi_cancel["id"])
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
        self.assertEqual(res["counts"], {"total": 0, "ghost": 0, "merged": 0, "accepted": 0, "cancelled": 0,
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

    def test_merged_branch_auto_syncs_work_item_to_done(self):
        """[IT-0195d245] Merged implement branch auto-syncs active work_item to done."""
        base_sha = self.git(self.repo, "rev-parse", "HEAD")
        wi = self.db.add("work_item", {"title": "Deliver feature", "status": "in_progress", "project": "demo", "history": []}, key="WI-sync")["record"]
        wt = self._add_worktree("autopilot/sync-merged")
        self._commit(wt, "sync.txt", "done\n", "ship feature")
        self.git(self.repo, "merge", "--ff-only", "autopilot/sync-merged")
        self.git(self.repo, "push", "-q", "origin", "main")
        self._store().create_run(
            run_id="run-sync-merged",
            kind="background",
            status="ready",
            work_item_ref=wi["id"],
            branch="autopilot/sync-merged",
            worktree=str(wt),
            start_args={"autopilot": {"repo": str(self.repo), "base": base_sha}},
        )
        h4 = _open_legacy_hitl(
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
        self.assertEqual(res["synced_done"]["work_items"], [wi["alias"]])
        wi_after = self.db.get(wi["id"])
        self.assertEqual(wi_after["data"]["status"], "done")
        self.assertEqual(wi_after["data"]["history"][-1]["by"], "autopilot:sync")
        self.assertEqual(wi_after["data"]["history"][-1]["state"], "done")

    def test_sync_completed_work_guards_multi_run_open_child_unmerged_and_cancelled(self):
        """[IT-0195d245] Guards block premature closure for open/multi/child/cancelled/noop runs."""
        # 1. Unmerged ready run keeps work_item open
        wi_unm = self.db.add("work_item", {"title": "Unmerged", "status": "in_progress", "project": "demo"}, key="WI-unm")["record"]
        wt_unm = self._add_worktree("autopilot/unmerged")
        self._commit(wt_unm, "unm.txt", "wip\n", "not merged")
        self._add_ready_run("run-unm", branch="autopilot/unmerged", worktree=str(wt_unm), work_item_ref=wi_unm["id"])

        # 2. Multi-run on same work_item: one done, one still running
        wi_multi = self.db.add("work_item", {"title": "Multi", "status": "in_progress", "project": "demo"}, key="WI-multi")["record"]
        self._store().create_run(run_id="r-multi-done", kind="background", status="done", work_item_ref=wi_multi["id"], start_args={"autopilot": {"archive_reason": "merged"}})
        self._store().create_run(run_id="r-multi-open", kind="background", status="running", work_item_ref=wi_multi["id"], start_args={"autopilot": {}})

        # 3. Open child task work_item blocks parent completion until closed
        wi_parent = self.db.add("work_item", {"title": "Tasked", "status": "verifying", "project": "demo"}, key="WI-task")["record"]
        child = self.db.add("work_item", {"title": "Verify", "type": "task", "status": "in_progress", "parent": wi_parent["id"]}, key="WI-child-1")["record"]
        self._store().create_run(run_id="r-task-done", kind="background", status="done", work_item_ref=wi_parent["id"], start_args={"autopilot": {"archive_reason": "merged"}})
        # Leftover legacy repro row should NOT block completion
        self._store().create_run(run_id="r-task-repro", kind="background", status="ready", work_item_ref=wi_parent["id"], start_args={"autopilot": {"repro": {"id": wi_parent["id"]}, "repro_done": True}})

        # 4. Cancelled and nothing_to_do done runs do NOT close work_item
        wi_canc = self.db.add("work_item", {"title": "Canc", "status": "in_progress", "project": "demo"}, key="WI-canc")["record"]
        self._store().create_run(run_id="r-canc", kind="background", status="done", work_item_ref=wi_canc["id"], start_args={"autopilot": {"archive_reason": "cancelled"}})
        self._store().create_run(run_id="r-noop", kind="background", status="done", work_item_ref=wi_canc["id"], error_code="nothing_to_do", start_args={"autopilot": {}})

        synced = ready_reconcile.sync_completed_work(self.sr, store=self._store(), db=self.db)
        self.assertEqual(synced["work_items"], [])

        # Once the open child work_item is done, WI-task closes cleanly (even with legacy repro row in ready)
        self.db.update(child["id"], {"status": "done"}, expect_rev=child["rev"])
        synced2 = ready_reconcile.sync_completed_work(self.sr, store=self._store(), db=self.db)
        self.assertEqual(synced2["work_items"], [wi_parent["alias"]])
        self.assertEqual(self.db.get(wi_unm["id"])["data"]["status"], "in_progress")
        self.assertEqual(self.db.get(wi_multi["id"])["data"]["status"], "in_progress")
        self.assertEqual(self.db.get(wi_canc["id"])["data"]["status"], "in_progress")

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

        wi = self.db.add("work_item", {"title": "Fast sync", "status": "in_progress", "project": "demo"}, key="WI-fast")["record"]
        self._store().create_run(run_id="r-fast-done", kind="background", status="done", work_item_ref=wi["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})

        out2 = autopilot.tick(self.sr, now=t0 + dt.timedelta(seconds=60), reader=_StubReader(),
                              sched_cfg={"pools": {}, "task_types": {}}, ready_reconcile_db=self.db)
        self.assertIsNone(out2["ready_reconcile"])
        self.assertEqual(out2["synced_done"]["work_items"], [wi["alias"]])
        self.assertEqual(self.db.get(wi["id"])["data"]["status"], "done")

    def test_open_record_origin_hitl_on_work_item_blocks_closure(self):
        """[IT-0195d245] Open record-origin HITL on work_item blocks closure."""
        wi_h1 = self.db.add("work_item", {"title": "WI HITL id", "status": "in_progress", "project": "demo"}, key="WI-ih")["record"]
        self._store().create_run(run_id="r-ih", kind="background", status="done", work_item_ref=wi_h1["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})
        _open_legacy_hitl(
            self.sr,
            hitl_type="triage_decision",
            title="Pending work_item question",
            choices=["ok"],
            origin={"kind": "record", "record_kind": "work_item", "ref": wi_h1["id"]},
        )

        wi_h2 = self.db.add("work_item", {"title": "WI HITL alias", "status": "in_progress", "project": "demo"}, key="WI-th")["record"]
        self._store().create_run(run_id="r-th", kind="background", status="done", work_item_ref=wi_h2["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})
        _open_legacy_hitl(
            self.sr,
            hitl_type="acceptance_release",
            title="Pending work_item alias question",
            choices=["ok"],
            origin={"kind": "record", "record_kind": "work_item", "ref": wi_h2["alias"]},
        )

        synced = ready_reconcile.sync_completed_work(self.sr, store=self._store(), db=self.db)
        self.assertEqual(synced["work_items"], [])
        self.assertEqual(self.db.get(wi_h1["id"])["data"]["status"], "in_progress")
        self.assertEqual(self.db.get(wi_h2["id"])["data"]["status"], "in_progress")

    def test_self_apply_merged_run_with_deleted_branch_classifies_merged_and_syncs(self):
        """[IT-0195d245] self_apply run with deleted branch/worktree classifies merged and syncs."""
        wi_sa = self.db.add("work_item", {"title": "Self-apply wi", "status": "in_progress", "project": "demo"}, key="WI-sa")["record"]
        self._store().create_run(
            run_id="run-sa-gone",
            kind="background",
            status="ready",
            work_item_ref=wi_sa["id"],
            branch="autopilot/sa-gone",
            worktree=str(self.tmp / "missing-sa-wt"),
            start_args={"autopilot": {"repo": str(self.repo), "base": "origin/main", "applied": "abc1234deadbeef"}},
        )
        res = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual(res["counts"]["merged"], 1)
        self.assertEqual(res["counts"]["ghost"], 0)
        self.assertEqual(res["archived"][0]["merge_reason"], "self_apply")
        self.assertEqual(self._store().get_run("run-sa-gone")["status"], "done")
        self.assertEqual(res["synced_done"]["work_items"], [wi_sa["alias"]])

        # Also verify ghost-archived run with ap.applied is still eligible in sync_completed_work
        wi_sg = self.db.add("work_item", {"title": "SA ghost wi", "status": "in_progress", "project": "demo"}, key="WI-sg")["record"]
        self._store().create_run(
            run_id="run-sa-ghost",
            kind="background",
            status="done",
            work_item_ref=wi_sg["id"],
            start_args={"autopilot": {"archive_reason": "ghost", "applied": "def5678"}},
        )
        synced = ready_reconcile.sync_completed_work(self.sr, store=self._store(), db=self.db)
        self.assertEqual(synced["work_items"], [wi_sg["alias"]])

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

    def test_sync_completed_work_early_returns_without_extra_queries(self):
        """[IT-0195d245] Early-returns before link/HITL/pre-release queries when unmatched."""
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
        self.assertEqual(res1, {"work_items": [], "warnings": []})
        self.assertEqual(calls, [])

        # 2. Eligible done run exists, but no matching active work_item: only work_item query runs
        self._store().create_run(
            run_id="r-unmatched", kind="background", status="done", work_item_ref="WI-missing",
            start_args={"autopilot": {"archive_reason": "merged"}},
        )
        res2 = ready_reconcile.sync_completed_work(self.sr, store=self._store(), db=SpyDb())
        self.assertEqual(res2, {"work_items": [], "warnings": []})
        self.assertEqual(calls, [{"kind": "work_item", "limit": 0}])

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
        wi = self.db.add("work_item", {"title": "Fail closed wi", "status": "in_progress", "project": "demo"}, key="WI-fc")["record"]
        self._store().create_run(run_id="r-fc-done", kind="background", status="done", work_item_ref=wi["id"],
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
            self.assertEqual(res["work_items"], [], mode)
            self.assertTrue(res["warnings"], mode)
        self.assertEqual(updates, [])
        self.assertEqual(self.db.get(wi["id"])["data"]["status"], "in_progress")

    def test_open_run_bound_directly_to_work_item_blocks_closure(self):
        """[IT-0195d245] open run bound via binding.work_item_ref or binding.issue_ref blocks closure."""
        wi_a = self.db.add("work_item", {"title": "Bound wi A", "status": "in_progress", "project": "demo"}, key="WI-bnd-a")["record"]
        self._store().create_run(run_id="r-bnd-a-done", kind="background", status="done", work_item_ref=wi_a["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})
        self._store().create_run(run_id="r-bnd-a-open", kind="background", status="running",
                                 start_args={"binding": {"work_item_ref": wi_a["alias"]}, "autopilot": {}})

        wi_b = self.db.add("work_item", {"title": "Bound wi B", "status": "in_progress", "project": "demo"}, key="WI-bnd-b")["record"]
        self._store().create_run(run_id="r-bnd-b-done", kind="background", status="done", work_item_ref=wi_b["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})
        self._store().create_run(run_id="r-bnd-b-open", kind="background", status="waiting",
                                 start_args={"binding": {"issue_ref": wi_b["id"]}, "autopilot": {}})

        synced = ready_reconcile.sync_completed_work(self.sr, store=self._store(), db=self.db)
        self.assertEqual(synced["work_items"], [])
        self.assertEqual(self.db.get(wi_a["id"])["data"]["status"], "in_progress")
        self.assertEqual(self.db.get(wi_b["id"])["data"]["status"], "in_progress")

    def test_self_apply_with_open_non_h4_hitl_stays_undecided(self):
        """[IT-0195d245] self_apply with open non-H4 HITL stays undecided."""
        self._store().create_run(
            run_id="run-sa-h6",
            kind="background",
            status="ready",
            branch="autopilot/sa-h6",
            worktree=str(self.tmp / "missing-sa-h6"),
            start_args={"autopilot": {"repo": str(self.repo), "base": "origin/main", "applied": "abc9999"}},
        )
        _open_legacy_hitl(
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

    def test_pre_release_blocker_and_awaiting_release_and_error_fail_closed(self):
        """[IT-0195d245] blocks_release, awaiting_release, and pre-release check errors block closure."""
        # 1. Open blocks_release work_item blocks closing the target work_item.
        wi_blk = self.db.add("work_item", {"title": "Blocked release", "status": "verifying", "project": "demo"}, key="WI-pr-blk")["record"]
        wi_hard = self.db.add("work_item", {"title": "Hard blocker", "status": "intake", "type": "bug"}, key="WI-pr-hard")["record"]
        self.db.link(wi_hard["id"], "blocks_release", wi_blk["id"])
        self._store().create_run(run_id="r-pr-blk", kind="background", status="done", work_item_ref=wi_blk["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})

        # 2. verifying_stage == awaiting_release blocks closure even with no pre-release blockers.
        wi_aw = self.db.add("work_item", {"title": "Awaiting release", "status": "verifying",
                                          "verifying_stage": "awaiting_release", "project": "demo"}, key="WI-aw")["record"]
        self._store().create_run(run_id="r-aw", kind="background", status="done", work_item_ref=wi_aw["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})

        synced = ready_reconcile.sync_completed_work(self.sr, store=self._store(), db=self.db)
        self.assertEqual(synced["work_items"], [])
        self.assertEqual(self.db.get(wi_blk["id"])["data"]["status"], "verifying")
        self.assertEqual(self.db.get(wi_aw["id"])["data"]["status"], "verifying")

        # 3. collect_pre_release_for_work_items raising fails closed without mutating anything.
        wi_err = self.db.add("work_item", {"title": "PR error", "status": "in_progress", "project": "demo"}, key="WI-pr-err")["record"]
        self._store().create_run(run_id="r-pr-err", kind="background", status="done", work_item_ref=wi_err["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})
        import work_items as work_items_mod
        with mock.patch.object(work_items_mod, "collect_pre_release_for_work_items", side_effect=RuntimeError("pr boom")):
            synced_err = ready_reconcile.sync_completed_work(self.sr, store=self._store(), db=self.db)
        self.assertEqual(synced_err["work_items"], [])
        self.assertTrue(any("pre-release check failed" in w for w in synced_err["warnings"]))
        self.assertEqual(self.db.get(wi_err["id"])["data"]["status"], "in_progress")

    def test_binding_issue_ref_and_task_type_exclusion_and_disabled_config(self):
        """[IT-0195d245] binding.issue_ref blocks closure; non-impl task_type ignored; disabled config skips sync."""
        wi_i = self.db.add("work_item", {"title": "Issue bound", "status": "in_progress", "project": "demo"}, key="WI-iss")["record"]
        self._store().create_run(run_id="r-iss-done", kind="background", status="done", work_item_ref=wi_i["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})
        self._store().create_run(run_id="r-iss-open", kind="background", status="running",
                                 start_args={"binding": {"issue_ref": wi_i["alias"]}, "autopilot": {}})

        # Done run with task_type=review should NOT make a work_item eligible.
        wi_rev = self.db.add("work_item", {"title": "Review only", "status": "in_progress", "project": "demo"}, key="WI-rev")["record"]
        self._store().create_run(run_id="r-rev-done", kind="background", status="done", task_type="review",
                                 work_item_ref=wi_rev["id"], start_args={"autopilot": {}})

        synced = ready_reconcile.sync_completed_work(self.sr, store=self._store(), db=self.db)
        self.assertEqual(synced["work_items"], [])
        self.assertEqual(self.db.get(wi_i["id"])["data"]["status"], "in_progress")
        self.assertEqual(self.db.get(wi_rev["id"])["data"]["status"], "in_progress")

        # When ready_reconcile.enabled is False, autopilot.tick skips _sync_completed_phase too.
        wi_dis = self.db.add("work_item", {"title": "Disabled sync", "status": "in_progress", "project": "demo"}, key="WI-dis")["record"]
        self._store().create_run(run_id="r-dis-done", kind="background", status="done", work_item_ref=wi_dis["id"],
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
        self.assertEqual(self.db.get(wi_dis["id"])["data"]["status"], "in_progress")

    def test_open_stops_ask_issue_hitl_blocks_closure(self):
        """[IT-0195d245] Open record_kind=issue HITL (via ref or issue field) blocks closure."""
        wi_ref = self.db.add("work_item", {"title": "Stop ref wi", "status": "in_progress", "project": "demo"}, key="WI-stop-ref")["record"]
        self._store().create_run(run_id="r-stop-ref", kind="background", status="done", work_item_ref=wi_ref["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})
        _open_legacy_hitl(
            self.sr,
            hitl_type="triage_decision",
            title="Hard gate via ref",
            choices=["ok"],
            origin={"kind": "record", "record_kind": "issue", "ref": wi_ref["id"]},
        )

        wi_iss = self.db.add("work_item", {"title": "Stop issue wi", "status": "in_progress", "project": "demo"}, key="WI-stop-iss")["record"]
        self._store().create_run(run_id="r-stop-iss", kind="background", status="done", work_item_ref=wi_iss["id"],
                                 start_args={"autopilot": {"archive_reason": "merged"}})
        _open_legacy_hitl(
            self.sr,
            hitl_type="triage_decision",
            title="Hard gate via issue field",
            choices=["ok"],
            origin={"kind": "record", "record_kind": "issue", "ref": "other-ref", "issue": wi_iss["id"]},
        )

        synced = ready_reconcile.sync_completed_work(self.sr, store=self._store(), db=self.db)
        self.assertEqual(synced["work_items"], [])
        self.assertEqual(self.db.get(wi_ref["id"])["data"]["status"], "in_progress")
        self.assertEqual(self.db.get(wi_iss["id"])["data"]["status"], "in_progress")

    def _create_feature_branch(self, repo: Path, name: str = "feature/demo-shop") -> str:
        self.git(repo, "checkout", "-q", "-b", name, "main")
        sha = self._commit(repo, "feature_base.txt", "feature base\n", f"init {name}")
        self.git(repo, "push", "-q", "-u", "origin", name)
        self.git(repo, "checkout", "-q", "main")
        return sha

    def test_wi4797e524_feature_branch_cherry_pick_and_bundled_merge_multi_repo(self):
        """[WI-4797e524] Multi-repo run targeting feature branch detects cherry-pick and bundled merge."""
        repo2, _origin2 = self._make_repo("demo_service")
        fb_app = self._create_feature_branch(self.repo, "feature/demo-shop")
        fb_cp = self._create_feature_branch(repo2, "feature/demo-shop")

        # Prepare a multi-file starting point on demo_service feature branch.
        self.git(repo2, "checkout", "-q", "feature/demo-shop")
        (repo2 / "a.txt").write_text("line1\nline2\nline3\n", encoding="utf-8")
        self.git(repo2, "add", "a.txt")
        self.git(repo2, "commit", "-q", "-m", "seed a.txt")
        self.git(repo2, "push", "-q", "origin", "feature/demo-shop")
        fb_cp = self.git(repo2, "rev-parse", "HEAD")
        self.git(repo2, "checkout", "-q", "main")

        # Branch in repo1 (cherry-pick scenario) and repo2 (bundled/squashed scenario).
        branch = "autopilot/WI-fe457a64"
        self.git(self.repo, "checkout", "-q", "-b", branch, fb_app)
        app_sha = self._commit(self.repo, "fix_app.txt", "app fix\n", "fix in app")
        self.git(self.repo, "checkout", "-q", "main")

        self.git(repo2, "checkout", "-q", "-b", branch, fb_cp)
        cp_sha = self._commit(repo2, "a.txt", "line1\nline2-fixed\nline3\n", "fix in demo_service")
        self.git(repo2, "checkout", "-q", "main")

        # Cherry-pick repo1 onto origin/feature/demo-shop after an unrelated commit so it gets a new SHA.
        self.git(self.repo, "checkout", "-q", "--detach", "origin/feature/demo-shop")
        self._commit(self.repo, "other_upstream.txt", "upstream\n", "upstream commit")
        self.git(self.repo, "cherry-pick", app_sha)
        self.git(self.repo, "push", "-q", "origin", "HEAD:refs/heads/feature/demo-shop")
        self.git(self.repo, "checkout", "-q", "main")

        # Bundle repo2's fix together with unrelated P0/P1 edits into a single commit on origin/feature/demo-shop.
        self.git(repo2, "checkout", "-q", "--detach", "origin/feature/demo-shop")
        (repo2 / "a.txt").write_text("line1\nline2-fixed\nline3\n", encoding="utf-8")
        (repo2 / "unrelated_p0.txt").write_text("other fix\n", encoding="utf-8")
        self.git(repo2, "add", "-A")
        self.git(repo2, "commit", "-q", "-m", "bundled P0/P1 fixes")
        self.git(repo2, "push", "-q", "origin", "HEAD:refs/heads/feature/demo-shop")
        self.git(repo2, "checkout", "-q", "main")

        self._store().create_run(
            run_id="run-wi4797-multi",
            kind="background",
            status="ready",
            branch=branch,
            worktree=None,
            start_args={
                "autopilot": {
                    "base_branch": "feature/demo-shop",
                    "repos": [
                        {"name": "app", "repo": str(self.repo), "branch": branch, "base": fb_app, "base_branch": "feature/demo-shop"},
                        {"name": "demo_service", "repo": str(repo2), "branch": branch, "base": fb_cp, "base_branch": "feature/demo-shop"},
                    ],
                },
            },
        )

        # Verify detection tiers directly before archival.
        app_refs = ready_reconcile.target_refs_for_repo(self.repo, base=fb_app, base_branch="feature/demo-shop")
        cp_refs = ready_reconcile.target_refs_for_repo(repo2, base=fb_cp, base_branch="feature/demo-shop")
        self.assertEqual(ready_reconcile.check_merged(self.repo, app_sha, app_refs), (True, "patch_equivalent", "refs/remotes/origin/feature/demo-shop"))
        self.assertEqual(ready_reconcile.check_merged(repo2, cp_sha, cp_refs), (True, "content_equivalent", "refs/remotes/origin/feature/demo-shop"))

        res = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual(res["counts"]["merged"], 1)
        self.assertEqual(res["counts"]["archived"], 1)
        self.assertEqual(self._store().get_run("run-wi4797-multi")["status"], "done")
        # Both branches backed up under refs/loome/saved/ready/... and deleted locally.
        for r, expected_sha in ((self.repo, app_sha), (repo2, cp_sha)):
            self.assertEqual(self.git(r, "rev-parse", "--verify", f"refs/heads/{branch}", ok=False), "")
            saved_refs = self.git(r, "for-each-ref", "--format=%(refname) %(objectname)", ready_reconcile.SAVED_READY_PREFIX)
            self.assertIn(expected_sha, saved_refs)

    def test_wi4797e524_content_equivalent_fail_closed_negatives(self):
        """[WI-4797e524] Partial merge, conflict, revert, empty commit, and git error must fail closed."""
        base_sha = self._commit(self.repo, "doc.txt", "h1\n---\nh2\n", "seed doc")
        self.git(self.repo, "push", "-q", "origin", "main")
        target_refs = ready_reconcile.target_refs_for_repo(self.repo, base_branch="main")

        # 1. Partial merge: branch modifies h1 and h2; target only lands h1 (+ unrelated file).
        self.git(self.repo, "checkout", "-q", "-b", "br-partial", base_sha)
        partial_sha = self._commit(self.repo, "doc.txt", "h1-new\n---\nh2-new\n", "two hunks")
        self.git(self.repo, "checkout", "-q", "main")
        self._commit(self.repo, "doc.txt", "h1-new\n---\nh2\n", "only hunk 1")
        (self.repo / "other.txt").write_text("x\n", encoding="utf-8")
        self.git(self.repo, "add", "other.txt")
        self.git(self.repo, "commit", "-q", "--amend", "--no-edit")
        self.assertEqual(ready_reconcile.check_merged(self.repo, partial_sha, target_refs), (False, None, None))

        # 2. Conflicting edit on target.
        self.git(self.repo, "checkout", "-q", "-b", "br-conflict", base_sha)
        conflict_sha = self._commit(self.repo, "doc.txt", "h1-branch\n---\nh2\n", "branch edit")
        self.git(self.repo, "checkout", "-q", "main")
        self._commit(self.repo, "doc.txt", "h1-main-conflict\n---\nh2\n", "conflicting edit")
        self.assertEqual(ready_reconcile.check_merged(self.repo, conflict_sha, target_refs), (False, None, None))

        # 3. Revert on target (target has unrelated commit so target_tree != mb_tree).
        self.git(self.repo, "checkout", "-q", "-b", "br-revert", base_sha)
        rev_sha = self._commit(self.repo, "rev.txt", "v2\n", "add rev")
        self.git(self.repo, "checkout", "-q", "main")
        self._commit(self.repo, "rev.txt", "v2\n", "land rev")
        self.git(self.repo, "revert", "--no-edit", "HEAD")
        self._commit(self.repo, "extra.txt", "still moved\n", "extra")
        self.assertEqual(ready_reconcile.check_merged(self.repo, rev_sha, target_refs), (False, None, None))

        # 4. Empty commit on branch (no net tree diff vs merge-base).
        self.git(self.repo, "checkout", "-q", "-b", "br-empty", base_sha)
        self.git(self.repo, "commit", "-q", "--allow-empty", "-m", "empty")
        empty_sha = self.git(self.repo, "rev-parse", "HEAD")
        self.git(self.repo, "checkout", "-q", "main")
        self.assertEqual(ready_reconcile.check_merged(self.repo, empty_sha, target_refs), (False, None, None))

        # 5. Failing/unsupported `git merge-tree` on a genuinely content-equivalent branch fails closed.
        cur_main = self.git(self.repo, "rev-parse", "main")
        self.git(self.repo, "checkout", "-q", "-b", "br-bundled-failclosed", cur_main)
        bundled_sha = self._commit(self.repo, "bundle_doc.txt", "b1\nb2\n", "bundled target change")
        self.git(self.repo, "checkout", "-q", "main")
        (self.repo / "bundle_doc.txt").write_text("b1\nb2\n", encoding="utf-8")
        (self.repo / "unrelated_bundle.txt").write_text("u\n", encoding="utf-8")
        self.git(self.repo, "add", "-A")
        self.git(self.repo, "commit", "-q", "-m", "bundled commit on main")
        target_refs_now = ready_reconcile.target_refs_for_repo(self.repo, base_branch="main")
        self.assertEqual(ready_reconcile.check_merged(self.repo, bundled_sha, target_refs_now), (True, "content_equivalent", "refs/heads/main"))

        real_git = ready_reconcile._git

        def fake_git(cwd, *args, **kwargs):
            if args and args[0] == "merge-tree":
                return subprocess.CompletedProcess(list(args), 129, "", "unknown option")
            return real_git(cwd, *args, **kwargs)

        with mock.patch.object(ready_reconcile, "_git", side_effect=fake_git):
            self.assertEqual(ready_reconcile.check_merged(self.repo, bundled_sha, target_refs_now), (False, None, None))

    def test_wi4797e524_h4_accept_archives_with_backup_and_rework_or_open_stays_undecided(self):
        """[WI-4797e524] H4 answered accept archives safely with backup; rework/open stay undecided."""
        # Case A: H4 answered accept -> archive with backup and remove clean worktree + branch.
        wt_acc = self._add_worktree("autopilot/wi4797-accept")
        acc_sha = self._commit(wt_acc, "acc.txt", "accepted work\n", "accepted commit")
        self._add_ready_run("run-h4-accept", branch="autopilot/wi4797-accept", worktree=str(wt_acc))
        h_acc = _open_legacy_hitl(
            self.sr,
            hitl_type="acceptance_release",
            title="Accept WI-4797e524",
            choices=["accept", "rework"],
            origin={"kind": "run", "mode": "question", "run_id": "run-h4-accept"},
            gate="H4",
        )
        hitl.answer(self.sr, h_acc["id"], choice="accept", by="owner")

        # Case B: H4 answered rework -> stays undecided.
        wt_rew = self._add_worktree("autopilot/wi4797-rework")
        self._commit(wt_rew, "rew.txt", "rework work\n", "rework commit")
        self._add_ready_run("run-h4-rework", branch="autopilot/wi4797-rework", worktree=str(wt_rew))
        h_rew = _open_legacy_hitl(
            self.sr,
            hitl_type="acceptance_release",
            title="Rework WI-4797e524",
            choices=["accept", "rework"],
            origin={"kind": "run", "mode": "question", "run_id": "run-h4-rework"},
            gate="H4",
        )
        hitl.answer(self.sr, h_rew["id"], choice="rework", by="owner")

        # Case C: H4 still open -> stays undecided.
        wt_open = self._add_worktree("autopilot/wi4797-open")
        self._commit(wt_open, "op.txt", "open work\n", "open commit")
        self._add_ready_run("run-h4-open", branch="autopilot/wi4797-open", worktree=str(wt_open))
        _open_legacy_hitl(
            self.sr,
            hitl_type="acceptance_release",
            title="Open WI-4797e524",
            choices=["accept", "rework"],
            origin={"kind": "run", "mode": "question", "run_id": "run-h4-open"},
            gate="H4",
        )

        res = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual(res["counts"]["accepted"], 1)
        self.assertEqual(res["counts"]["archived"], 1)
        self.assertEqual(res["counts"]["undecided"], 2)

        row_acc = self._store().get_run("run-h4-accept")
        self.assertEqual(row_acc["status"], "done")
        self.assertEqual(row_acc["start_args"]["autopilot"]["archive_reason"], "accepted")
        self.assertFalse(wt_acc.exists())
        self.assertEqual(self.git(self.repo, "rev-parse", "--verify", "refs/heads/autopilot/wi4797-accept", ok=False), "")
        saved_ref = row_acc["start_args"]["autopilot"]["saved_ref"]
        self.assertTrue(saved_ref.startswith(ready_reconcile.SAVED_READY_PREFIX))
        self.assertEqual(self.git(self.repo, "rev-parse", "--verify", saved_ref), acc_sha)

        self.assertEqual(self._store().get_run("run-h4-rework")["status"], "ready")
        self.assertEqual(self._store().get_run("run-h4-open")["status"], "ready")
        self.assertTrue(wt_rew.exists())
        self.assertTrue(wt_open.exists())

    def test_wi4797e524_multi_repo_h4_accept_and_dirty_clone_guard(self):
        """[WI-4797e524] Multi-repo H4 accept backs up every repo; dirty clone skips archival even without top worktree."""
        repo2, _origin2 = self._make_repo("svc")
        branch = "autopilot/wi4797-multi-acc"
        self.git(self.repo, "checkout", "-q", "-b", branch)
        sha1 = self._commit(self.repo, "r1.txt", "1\n", "c1")
        self.git(self.repo, "checkout", "-q", "main")
        self.git(repo2, "checkout", "-q", "-b", branch)
        sha2 = self._commit(repo2, "r2.txt", "2\n", "c2")
        self.git(repo2, "checkout", "-q", "main")

        # Dirty standalone clone in repo2 with no top-level worktree path on the run row.
        dirty_clone = self.sr / "autopilot" / "worktrees" / "run-dirty-multi" / "svc"
        dirty_clone.parent.mkdir(parents=True)
        subprocess.run(["git", "clone", "-q", str(repo2), str(dirty_clone)], check=True, env=self.env)
        (dirty_clone / "uncommitted.txt").write_text("dirty\n", encoding="utf-8")

        self._store().create_run(
            run_id="run-dirty-multi",
            kind="background",
            status="ready",
            branch=branch,
            worktree=None,
            start_args={
                "autopilot": {
                    "repos": [
                        {"name": "app", "repo": str(self.repo), "branch": branch},
                        {"name": "svc", "repo": str(repo2), "branch": branch, "clone": str(dirty_clone)},
                    ],
                },
            },
        )
        h_id = _open_legacy_hitl(
            self.sr,
            hitl_type="acceptance_release",
            title="Accept dirty multi",
            choices=["accept", "rework"],
            origin={"kind": "run", "mode": "question", "run_id": "run-dirty-multi"},
            gate="H4",
        )["id"]
        hitl.answer(self.sr, h_id, choice="accept", by="owner")

        res_dirty = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual(res_dirty["counts"]["accepted"], 1)
        self.assertEqual(res_dirty["counts"]["archived"], 0)
        self.assertEqual(res_dirty["counts"]["skipped"], 1)
        self.assertEqual(res_dirty["skipped"][0]["reason"], "dirty_worktree")
        self.assertTrue(dirty_clone.exists())

        # Dry-run apply=False must also report dirty multi-repo clone as skipped, not would_archive.
        res_preview = ready_reconcile.reconcile(self.sr, db=self.db, apply=False)
        self.assertEqual(res_preview["counts"]["accepted"], 1)
        self.assertEqual(res_preview["counts"]["skipped"], 1)
        self.assertEqual(res_preview["would_archive"], [])
        self.assertEqual(res_preview["skipped"][0]["reason"], "dirty_worktree")

        # Remove dirty file -> archival succeeds, both repos backed up and deleted.
        (dirty_clone / "uncommitted.txt").unlink()
        res_clean = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual(res_clean["counts"]["archived"], 1)
        for r, expected in ((self.repo, sha1), (repo2, sha2)):
            self.assertEqual(self.git(r, "rev-parse", "--verify", f"refs/heads/{branch}", ok=False), "")
            saved = self.git(r, "for-each-ref", "--format=%(objectname)", ready_reconcile.SAVED_READY_PREFIX)
            self.assertIn(expected, saved)

    def test_wi4797e524_autopilot_close_obsolete_on_cherry_pick_and_bundled_merge(self):
        """[WI-4797e524] autopilot._close_obsolete closes H4 on cherry-pick and bundled merge into feature branch, not partial."""
        fb_sha = self._create_feature_branch(self.repo, "feature/demo-shop")
        self.git(self.repo, "checkout", "-q", "feature/demo-shop")
        (self.repo / "plan.txt").write_text("p1\np2\n", encoding="utf-8")
        self.git(self.repo, "add", "plan.txt")
        self.git(self.repo, "commit", "-q", "-m", "seed plan")
        self.git(self.repo, "push", "-q", "origin", "feature/demo-shop")
        fb_sha = self.git(self.repo, "rev-parse", "HEAD")
        self.git(self.repo, "checkout", "-q", "main")

        # Branch 1: cherry-picked onto origin/feature/demo-shop.
        self.git(self.repo, "checkout", "-q", "-b", "ap/cp-h4", fb_sha)
        cp_sha = self._commit(self.repo, "cp.txt", "cp\n", "cp fix")
        self.git(self.repo, "checkout", "-q", "main")
        self.git(self.repo, "checkout", "-q", "--detach", "origin/feature/demo-shop")
        self.git(self.repo, "cherry-pick", cp_sha)
        self.git(self.repo, "push", "-q", "origin", "HEAD:refs/heads/feature/demo-shop")
        self.git(self.repo, "checkout", "-q", "main")

        # Branch 2: bundled into origin/feature/demo-shop with unrelated edits.
        self.git(self.repo, "checkout", "-q", "-b", "ap/bundled-h4", fb_sha)
        self._commit(self.repo, "plan.txt", "p1-done\np2-done\n", "plan done")
        self.git(self.repo, "checkout", "-q", "main")
        self.git(self.repo, "checkout", "-q", "--detach", "origin/feature/demo-shop")
        (self.repo / "plan.txt").write_text("p1-done\np2-done\n", encoding="utf-8")
        (self.repo / "bundle_extra.txt").write_text("extra\n", encoding="utf-8")
        self.git(self.repo, "add", "-A")
        self.git(self.repo, "commit", "-q", "-m", "bundled commit")
        self.git(self.repo, "push", "-q", "origin", "HEAD:refs/heads/feature/demo-shop")
        self.git(self.repo, "checkout", "-q", "main")

        # Branch 3: only partially landed (must NOT auto-close).
        self.git(self.repo, "checkout", "-q", "-b", "ap/partial-h4", fb_sha)
        self._commit(self.repo, "partial.txt", "a\nb\n", "partial two lines")
        self.git(self.repo, "checkout", "-q", "main")
        self.git(self.repo, "checkout", "-q", "--detach", "origin/feature/demo-shop")
        self._commit(self.repo, "partial.txt", "a\n", "only one line")
        self.git(self.repo, "push", "-q", "origin", "HEAD:refs/heads/feature/demo-shop")
        self.git(self.repo, "checkout", "-q", "main")

        store = self._store()
        for rid, br in (
            ("r-h4-cp", "ap/cp-h4"),
            ("r-h4-bundled", "ap/bundled-h4"),
            ("r-h4-partial", "ap/partial-h4"),
        ):
            store.create_run(
                run_id=rid,
                kind="background",
                status="ready",
                branch=br,
                work_item_ref=f"WI-{rid}",
                start_args={"autopilot": {"repo": str(self.repo), "base": fb_sha, "base_branch": "feature/demo-shop"}},
            )
            _open_legacy_hitl(
                self.sr,
                hitl_type="acceptance_release",
                title=f"Review {rid}",
                choices=["accept", "rework"],
                origin={"kind": "run", "mode": "question", "run_id": rid},
                gate="H4",
            )

        out = {"closed_questions": [], "cleaned": []}
        autopilot._close_obsolete(self.sr, store, out)
        closed_runs = {q["run_id"]: q["reason"] for q in out["closed_questions"]}
        self.assertEqual(closed_runs.get("r-h4-cp"), "already_merged")
        self.assertEqual(closed_runs.get("r-h4-bundled"), "already_merged")
        self.assertNotIn("r-h4-partial", closed_runs)

    def test_wi4797e524_review_fixes_stale_binding_origin_prefix_and_stale_local_revert(self):
        """[WI-4797e524] Guard binding.branch_head mismatch, origin/ prefix, stale local revert, and self_apply_pending."""
        # 1. origin/<branch> base ref is normalized without doubling origin/.
        fb_sha = self._create_feature_branch(self.repo, "feature/demo-shop")
        origin_refs = ready_reconcile.target_refs_for_repo(self.repo, base="origin/feature/demo-shop")
        self.assertIn("refs/remotes/origin/feature/demo-shop", origin_refs)
        self.assertFalse(any("origin/origin/" in r for r in origin_refs))

        # 2. Remote revert with stale local feature branch strictly behind origin must NOT classify as merged.
        self.git(self.repo, "checkout", "-q", "-b", "ap/reverted-fb", fb_sha)
        rev_sha = self._commit(self.repo, "rev_fb.txt", "fb-fix\n", "fix on branch")
        self.git(self.repo, "checkout", "-q", "feature/demo-shop")
        self._commit(self.repo, "upstream_fb.txt", "upstream\n", "upstream before cherry-pick")
        self.git(self.repo, "cherry-pick", rev_sha)
        self.git(self.repo, "push", "-q", "origin", "feature/demo-shop")
        # Now revert on remote while leaving local refs/heads/feature/demo-shop stale (pre-revert).
        self.git(self.repo, "checkout", "-q", "--detach", "origin/feature/demo-shop")
        self.git(self.repo, "revert", "--no-edit", "HEAD")
        self._commit(self.repo, "after_revert.txt", "moved\n", "moved past revert")
        self.git(self.repo, "push", "-q", "origin", "HEAD:refs/heads/feature/demo-shop")
        self.git(self.repo, "checkout", "-q", "main")
        fb_refs = ready_reconcile.target_refs_for_repo(self.repo, base_branch="feature/demo-shop")
        self.assertIn("refs/remotes/origin/feature/demo-shop", fb_refs)
        self.assertNotIn("refs/heads/feature/demo-shop", fb_refs)
        self.assertEqual(ready_reconcile.check_merged(self.repo, rev_sha, fb_refs), (False, None, None))

        # 3. H4 accept bound to an older branch_head must stay undecided after a new commit lands.
        wt_stale = self._add_worktree("autopilot/wi4797-stale-bind")
        old_sha = self._commit(wt_stale, "stale.txt", "v1\n", "v1 accepted")
        self._commit(wt_stale, "stale.txt", "v2\n", "v2 unaccepted")
        self._add_ready_run("run-stale-bind", branch="autopilot/wi4797-stale-bind", worktree=str(wt_stale))
        h_stale = _open_legacy_hitl(
            self.sr,
            hitl_type="acceptance_release",
            title="Stale binding accept",
            choices=["accept", "rework"],
            origin={"kind": "run", "mode": "question", "run_id": "run-stale-bind"},
            branch_head=old_sha,
            gate="H4",
        )
        hitl.answer(self.sr, h_stale["id"], choice="accept", by="owner")

        # 4. H4 accept while self_apply_pending stays undecided.
        wt_pend = self._add_worktree("autopilot/wi4797-pend")
        pend_sha = self._commit(wt_pend, "pend.txt", "p\n", "pending")
        self._store().create_run(
            run_id="run-pend-acc",
            kind="background",
            status="ready",
            branch="autopilot/wi4797-pend",
            worktree=str(wt_pend),
            start_args={"autopilot": {"repo": str(self.repo), "self_apply_pending": True}},
        )
        h_pend = _open_legacy_hitl(
            self.sr,
            hitl_type="acceptance_release",
            title="Pending accept",
            choices=["accept", "rework"],
            origin={"kind": "run", "mode": "question", "run_id": "run-pend-acc"},
            branch_head=pend_sha,
            gate="H4",
        )
        hitl.answer(self.sr, h_pend["id"], choice="accept", by="owner")

        res = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual(res["counts"]["accepted"], 0)
        self.assertEqual(res["counts"]["undecided"], 2)
        self.assertEqual(self._store().get_run("run-stale-bind")["status"], "ready")
        self.assertEqual(self._store().get_run("run-pend-acc")["status"], "ready")

    def test_wi4797e524_accepted_does_not_auto_close_work_item_and_multi_binding_and_ties(self):
        """[WI-4797e524] Unmerged accepted run does not close work_item as run_merged; ties break by append order; symlink multi binding matches."""
        # 1. Unmerged H4-accepted run archives with backup but does NOT close its active work_item as run_merged.
        wi = self.db.add("work_item", {"title": "Accepted unmerged", "status": "in_progress", "project": "demo"}, key="WI-acc-unm")["record"]
        wt_unm = self._add_worktree("autopilot/wi4797-acc-unm")
        unm_sha = self._commit(wt_unm, "unm.txt", "u\n", "unmerged")
        self._add_ready_run("run-acc-unm", branch="autopilot/wi4797-acc-unm", worktree=str(wt_unm), work_item_ref=wi["id"])
        h_unm = _open_legacy_hitl(
            self.sr,
            hitl_type="acceptance_release",
            title="Accept unmerged",
            choices=["accept", "rework"],
            origin={"kind": "run", "mode": "question", "run_id": "run-acc-unm"},
            branch_head=unm_sha,
            gate="H4",
        )
        hitl.answer(self.sr, h_unm["id"], choice="accept", by="owner")

        # 2. Same-second tie-breaking: older accept + newer rework -> MUST NOT archive.
        same_ts = dt.datetime(2026, 12, 29, 3, 0, 0, tzinfo=dt.timezone.utc)
        wt_tie = self._add_worktree("autopilot/wi4797-tie")
        tie_sha = self._commit(wt_tie, "tie.txt", "t\n", "tie")
        self._add_ready_run("run-tie", branch="autopilot/wi4797-tie", worktree=str(wt_tie))
        h1 = _open_legacy_hitl(
            self.sr, hitl_type="acceptance_release", title="Old accept", choices=["accept", "rework"],
            origin={"kind": "run", "mode": "question", "run_id": "run-tie"}, branch_head=tie_sha, gate="H4", now=same_ts,
        )
        hitl.answer(self.sr, h1["id"], choice="accept", by="owner")
        h2 = _open_legacy_hitl(
            self.sr, hitl_type="acceptance_release", title="New rework", choices=["accept", "rework"],
            origin={"kind": "run", "mode": "question", "run_id": "run-tie"}, branch_head=tie_sha, gate="H4", now=same_ts,
        )
        hitl.answer(self.sr, h2["id"], choice="rework", by="owner")

        # 3. Same-second tie-breaking: older rework + newer accept -> archives safely.
        wt_tie_ok = self._add_worktree("autopilot/wi4797-tie-ok")
        tie_ok_sha = self._commit(wt_tie_ok, "tie_ok.txt", "ok\n", "tie ok")
        self._add_ready_run("run-tie-ok", branch="autopilot/wi4797-tie-ok", worktree=str(wt_tie_ok))
        hr1 = _open_legacy_hitl(
            self.sr, hitl_type="acceptance_release", title="Old rework", choices=["accept", "rework"],
            origin={"kind": "run", "mode": "question", "run_id": "run-tie-ok"}, branch_head=tie_ok_sha, gate="H4", now=same_ts,
        )
        hitl.answer(self.sr, hr1["id"], choice="rework", by="owner")
        hr2 = _open_legacy_hitl(
            self.sr, hitl_type="acceptance_release", title="New accept", choices=["accept", "rework"],
            origin={"kind": "run", "mode": "question", "run_id": "run-tie-ok"}, branch_head=tie_ok_sha, gate="H4", now=same_ts,
        )
        hitl.answer(self.sr, hr2["id"], choice="accept", by="owner")

        # 4. Multi-repo H4 accept with symlinked repo path matches raw-path binding from autopilot._branch_heads_binding.
        repo2, _ = self._make_repo("sym_svc")
        sym_repo1 = self.tmp / "app-symlink"
        sym_repo1.symlink_to(self.repo)
        br_sym = "autopilot/wi4797-sym"
        self.git(self.repo, "checkout", "-q", "-b", br_sym)
        self._commit(self.repo, "sym1.txt", "1\n", "s1")
        self.git(self.repo, "checkout", "-q", "main")
        self.git(repo2, "checkout", "-q", "-b", br_sym)
        self._commit(repo2, "sym2.txt", "2\n", "s2")
        self.git(repo2, "checkout", "-q", "main")
        multi_targets = [
            {"repo": str(sym_repo1), "branch": br_sym},
            {"repo": str(repo2), "branch": br_sym},
        ]
        bound_multi = autopilot._branch_heads_binding(multi_targets)
        self.assertTrue(bound_multi and bound_multi.startswith("multi:"))
        self._store().create_run(
            run_id="run-sym-multi",
            kind="background",
            status="ready",
            branch=br_sym,
            worktree=None,
            start_args={"autopilot": {"repos": [
                {"name": "app", "repo": str(sym_repo1), "branch": br_sym},
                {"name": "sym_svc", "repo": str(repo2), "branch": br_sym},
            ]}},
        )
        h_sym = _open_legacy_hitl(
            self.sr, hitl_type="acceptance_release", title="Accept symlink multi", choices=["accept", "rework"],
            origin={"kind": "run", "mode": "question", "run_id": "run-sym-multi"}, branch_head=bound_multi, gate="H4",
        )
        hitl.answer(self.sr, h_sym["id"], choice="accept", by="owner")

        # 5. Order-independent stale-local filter in target_refs_for_repo and merge-tree timeout fallback.
        fb = self._create_feature_branch(self.repo, "feature/order-test")
        self.git(self.repo, "checkout", "-q", "-b", "ap/order-cp", fb)
        cp_sha = self._commit(self.repo, "ocp.txt", "o\n", "ocp")
        self.git(self.repo, "checkout", "-q", "feature/order-test")
        self._commit(self.repo, "oup.txt", "u\n", "oup")
        self.git(self.repo, "cherry-pick", cp_sha)
        self.git(self.repo, "push", "-q", "origin", "feature/order-test")
        # Move remote ahead so local refs/heads/feature/order-test is strictly behind even when passed first as full ref.
        self.git(self.repo, "checkout", "-q", "--detach", "origin/feature/order-test")
        self._commit(self.repo, "oremote.txt", "r\n", "oremote")
        self.git(self.repo, "push", "-q", "origin", "HEAD:refs/heads/feature/order-test")
        self.git(self.repo, "checkout", "-q", "main")
        ordered_refs = ready_reconcile.target_refs_for_repo(self.repo, base="refs/heads/feature/order-test", base_branch="feature/order-test")
        self.assertIn("refs/remotes/origin/feature/order-test", ordered_refs)
        self.assertNotIn("refs/heads/feature/order-test", ordered_refs)
        real_git = ready_reconcile._git
        with mock.patch.object(
            ready_reconcile, "_git",
            side_effect=lambda cwd, *a, **kw: None if (a and a[0] == "merge-tree") else real_git(cwd, *a, **kw),
        ):
            self.assertEqual(
                ready_reconcile.check_merged(self.repo, cp_sha, ordered_refs),
                (True, "patch_equivalent", "refs/remotes/origin/feature/order-test"),
            )

        res = ready_reconcile.reconcile(self.sr, db=self.db, apply=True)
        self.assertEqual(res["counts"]["accepted"], 3)
        self.assertEqual(res["counts"]["archived"], 3)
        self.assertEqual(res["counts"]["undecided"], 1)
        self.assertEqual(self._store().get_run("run-acc-unm")["status"], "done")
        self.assertEqual(self._store().get_run("run-tie")["status"], "ready")
        self.assertEqual(self._store().get_run("run-tie-ok")["status"], "done")
        self.assertEqual(self._store().get_run("run-sym-multi")["status"], "done")
        # Unmerged accepted run MUST NOT close its linked work_item as run_merged.
        self.assertEqual(self.db.get(wi["id"])["data"]["status"], "in_progress")


if __name__ == "__main__":
    unittest.main()
