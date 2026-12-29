"""Tests for `delivery_audit.py` and `delivery.py delivery audit` (WI-c03f746a / D-a7075474 Phase 1d)."""

from __future__ import annotations

import hashlib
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

import data as data_mod  # noqa: E402
import delivery_audit  # noqa: E402
import worktree_bind  # noqa: E402
from core.handoff import hitl  # noqa: E402
from core.workflow.run_store import RunStore, default_db_path  # noqa: E402

DELIVERY = REPO / "core" / "delivery-workflow" / "delivery.py"


class DeliveryAuditTests(unittest.TestCase):
    """WI-c03f746a: read-only drift audit tests with fake HOME and temp git repos."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-audit-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.sr = self.tmp / "state"
        self.proj = self.tmp / "proj"
        for d in (self.home, self.sr, self.proj / ".loome" / "config"):
            d.mkdir(parents=True)
        (self.proj / ".loome" / "config" / "project.json").write_text(
            json.dumps({"delivery": {"project": "demo"}}), encoding="utf-8",
        )
        self.env = {
            **{k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "LOOME_", "CODEX_HOME", "CLAUDE_CONFIG_DIR"))},
            "HOME": str(self.home),
            "CODEX_HOME": str(self.home / ".codex"),
            "CLAUDE_CONFIG_DIR": str(self.home / ".claude"),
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
        self.db = data_mod.Data(self.db_path, no_sync=True)
        self.store = RunStore(default_db_path(self.sr))

    def cli(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        proc = subprocess.run(
            [sys.executable, "-B", str(DELIVERY), *args],
            capture_output=True, text=True, env=self.env, stdin=subprocess.DEVNULL,
        )
        if check and proc.returncode != 0:
            self.fail(f"CLI {args} failed ({proc.returncode}): stdout={proc.stdout} stderr={proc.stderr}")
        return proc

    def cli_json(self, *args: str) -> dict:
        proc = self.cli(*args)
        env = json.loads(proc.stdout)
        self.assertEqual(env["schema"], 1)
        self.assertTrue(env["ok"], env)
        return env

    def git(self, cwd: Path, *args: str, ok: bool = True) -> str:
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True, text=True, env=self.env, stdin=subprocess.DEVNULL,
        )
        if ok:
            self.assertEqual(proc.returncode, 0, f"git {args} failed: {proc.stderr}")
        return proc.stdout.strip()

    def _make_repo(self, name: str, *, default_branch: str = "main") -> tuple[Path, Path]:
        origin = self.tmp / f"{name}.git"
        repo = self.tmp / "repos" / name
        repo.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "init", "--bare", "-b", default_branch, str(origin)],
            check=True, capture_output=True, env=self.env, stdin=subprocess.DEVNULL,
        )
        repo.mkdir(parents=True)
        self.git(repo, "init", "-b", default_branch)
        self.git(repo, "remote", "add", "origin", str(origin))
        (repo / "README.md").write_text(f"# {name}\n", encoding="utf-8")
        self.git(repo, "add", "README.md")
        self.git(repo, "commit", "-m", "initial")
        self.git(repo, "push", "-u", "origin", default_branch)
        self.git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", f"refs/remotes/origin/{default_branch}")
        return repo, origin

    def _add_run(
        self,
        run_id: str,
        *,
        status: str = "ready",
        branch: str | None = None,
        worktree: str | None = None,
        work_item_ref: str | None = None,
        error_code: str | None = None,
        wait_reason: str | None = None,
        task_type: str | None = None,
        ap: dict | None = None,
    ) -> None:
        now = "2026-12-28T00:00:00Z"
        sa = {"autopilot": ap or {}}
        with self.store._connect() as conn:  # noqa: SLF001
            conn.execute(
                "INSERT INTO runs (run_id, status, branch, worktree, work_item_ref, error_code, wait_reason, "
                "task_type, start_args, created_at, updated_at, kind) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'autopilot')",
                (run_id, status, branch, worktree, work_item_ref, error_code, wait_reason,
                 task_type, json.dumps(sa), now, now),
            )

    def _add_work_item(self, key: str, *, status: str = "in_progress") -> str:
        rec = self.db.add(
            "work_item",
            {"title": f"Item {key}", "type": "feature", "status": status, "visibility": "shared", "project": "demo"},
            key=key,
        )["record"]
        return str(rec.get("id"))

    def _add_h4(
        self,
        run_id: str,
        *,
        answer: str | None = None,
        close_reason: str | None = None,
        branch_head: str | None = None,
        consumed: bool = False,
        open_card: bool = False,
    ) -> str:
        item = hitl.open_item(
            self.sr,
            hitl_type="acceptance_release",
            title=f"Review {run_id}",
            body="Check changes",
            origin={"kind": "autopilot", "run_id": run_id},
            gate="H4",
            human_review_required=True,
            run_id=run_id,
            branch_head=branch_head,
        )
        hid = item["id"]
        if not open_card:
            hitl.close_item(
                self.sr,
                hid,
                reason=close_reason or ("answered" if answer else "superseded"),
                answer=answer,
                answer_text=f"note for {answer}" if answer else None,
                by="owner",
            )
            if consumed:
                hitl.mark_consumed(self.sr, hid)
        return hid

    def _commit_file(self, repo: Path, rel: str, content: str, msg: str) -> str:
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        self.git(repo, "add", rel)
        self.git(repo, "commit", "-m", msg)
        return self.git(repo, "rev-parse", "HEAD")

    def _snapshot_tree(self) -> dict[str, str]:
        snap: dict[str, str] = {}
        for root in (self.sr, self.tmp / "repos"):
            if not root.exists():
                continue
            for p in sorted(root.rglob("*")):
                if p.is_file():
                    h = hashlib.sha256(p.read_bytes()).hexdigest()
                    snap[str(p)] = h
        return snap

    def test_all_drift_codes_and_tiers(self):
        """WI-c03f746a: covers every DriftCode, multi-repo feature branch equivalence, H4 rework/accept, orphan, env, settled, ghost."""
        repo_a, _ = self._make_repo("repo-a")
        repo_b, _ = self._make_repo("repo-b")

        # Prepare a non-default feature branch on both repos.
        for r in (repo_a, repo_b):
            self.git(r, "checkout", "-b", "feature/demo-shop")
            self._commit_file(r, "base.txt", "base\n", "feature base")
            self.git(r, "push", "-u", "origin", "feature/demo-shop")

        # 1. ALL_TARGETS_LANDED via content_equivalent (squash/bundle) on feature/demo-shop.
        self.git(repo_a, "checkout", "-b", "autopilot/WI-landed", "feature/demo-shop")
        self._commit_file(repo_a, "landed.txt", "hello\n", "part 1")
        self._commit_file(repo_a, "landed2.txt", "world\n", "part 2")
        self.git(repo_a, "checkout", "feature/demo-shop")
        (repo_a / "landed.txt").write_text("hello\n", encoding="utf-8")
        (repo_a / "landed2.txt").write_text("world\n", encoding="utf-8")
        self.git(repo_a, "add", "landed.txt", "landed2.txt")
        self.git(repo_a, "commit", "-m", "squashed bundle commit")
        self.git(repo_a, "push", "origin", "feature/demo-shop")
        self._add_run(
            "run-landed",
            branch="autopilot/WI-landed",
            ap={"repo": str(repo_a), "base_branch": "feature/demo-shop"},
        )

        # 2. PARTIAL_TARGETS_LANDED (multi-repo: repo_a cherry-picked onto feature/demo-shop, repo_b unmerged).
        self.git(repo_a, "checkout", "-b", "autopilot/WI-partial", "feature/demo-shop")
        sha_pa = self._commit_file(repo_a, "pa.txt", "pa\n", "pa change")
        self.git(repo_a, "checkout", "feature/demo-shop")
        self._commit_file(repo_a, "intervening.txt", "mid\n", "intervening commit")
        self.git(repo_a, "cherry-pick", sha_pa)
        self.git(repo_a, "push", "origin", "feature/demo-shop")

        self.git(repo_b, "checkout", "-b", "autopilot/WI-partial", "feature/demo-shop")
        self._commit_file(repo_b, "pb.txt", "pb\n", "pb unmerged")
        self.git(repo_b, "checkout", "feature/demo-shop")
        self._add_run(
            "run-partial",
            branch="autopilot/WI-partial",
            ap={
                "repos": [
                    {"name": "repo-a", "repo": str(repo_a), "branch": "autopilot/WI-partial", "base_branch": "feature/demo-shop"},
                    {"name": "repo-b", "repo": str(repo_b), "branch": "autopilot/WI-partial", "base_branch": "feature/demo-shop"},
                ],
            },
        )

        # 3. H4_REWORK_UNCONSUMED (stale behind threshold -> Tier 3).
        self.git(repo_a, "checkout", "-b", "autopilot/WI-rework-stale", "feature/demo-shop")
        sha_rw = self._commit_file(repo_a, "rw.txt", "rw\n", "rw change")
        self.git(repo_a, "checkout", "feature/demo-shop")
        for i in range(5):
            self._commit_file(repo_a, f"ahead_{i}.txt", f"{i}\n", f"advance {i}")
        self.git(repo_a, "push", "origin", "feature/demo-shop")
        self._add_run(
            "run-rework-stale",
            branch="autopilot/WI-rework-stale",
            ap={"repo": str(repo_a), "base_branch": "feature/demo-shop"},
        )
        self._add_h4("run-rework-stale", answer="rework", branch_head=sha_rw, consumed=False)

        # 4. H4_ACCEPTED_UNCONSUMED (fresh unmerged -> Tier 2).
        self.git(repo_a, "checkout", "-b", "autopilot/WI-acc", "feature/demo-shop")
        sha_acc = self._commit_file(repo_a, "acc.txt", "acc\n", "acc change")
        self.git(repo_a, "checkout", "feature/demo-shop")
        self._add_run("run-acc", branch="autopilot/WI-acc", ap={"repo": str(repo_a), "base_branch": "feature/demo-shop"})
        self._add_h4("run-acc", answer="accept", branch_head=sha_acc, consumed=False)

        # 5. HEAD_CHANGED_ORPHAN (H4 closed superseded, no open H4, not settled).
        self.git(repo_a, "checkout", "-b", "autopilot/WI-orphan", "feature/demo-shop")
        old_sha = self._commit_file(repo_a, "orp1.txt", "1\n", "orp 1")
        self._commit_file(repo_a, "orp2.txt", "2\n", "orp 2")
        self.git(repo_a, "checkout", "feature/demo-shop")
        self._add_run("run-orphan", branch="autopilot/WI-orphan", ap={"repo": str(repo_a), "base_branch": "feature/demo-shop"})
        self._add_h4("run-orphan", close_reason="superseded", branch_head=old_sha)

        # 6. ENV_PREREQ_BLOCKED (`main_not_synced` escalated_reason on manual run).
        self.git(repo_a, "checkout", "-b", "autopilot/WI-env", "feature/demo-shop")
        self._commit_file(repo_a, "env.txt", "env\n", "env change")
        self.git(repo_a, "checkout", "feature/demo-shop")
        self._add_run(
            "run-env",
            status="manual",
            branch="autopilot/WI-env",
            ap={
                "repo": str(repo_a),
                "base_branch": "feature/demo-shop",
                "auto_accept": {"escalated_reason": "main_not_synced"},
            },
        )

        # 7. WORK_ITEM_SETTLED_LEFTOVER (work item done, branch still exists).
        wi_done = self._add_work_item("settled-1", status="done")
        self.git(repo_a, "checkout", "-b", "autopilot/WI-settled", "feature/demo-shop")
        self._commit_file(repo_a, "set.txt", "set\n", "settled leftover")
        self.git(repo_a, "checkout", "feature/demo-shop")
        self._add_run(
            "run-settled",
            branch="autopilot/WI-settled",
            work_item_ref=wi_done,
            ap={"repo": str(repo_a), "base_branch": "feature/demo-shop"},
        )

        # 8. GHOST_OR_EMPTY (branch absent, worktree absent).
        self._add_run("run-ghost", branch="autopilot/WI-missing", ap={"repo": str(repo_a)})

        # 9. Bindings anomalies: self_referential, missing_directory, ephemeral_leftover.
        self._add_run("run-prep", status="manual", task_type="prep", ap={"prep": True})
        fake_clone = self.tmp / "clone-self"
        fake_clone.mkdir()
        (fake_clone / ".git").mkdir()
        bindings_path = worktree_bind._bindings_path(self.sr)  # noqa: SLF001
        bindings_path.parent.mkdir(parents=True, exist_ok=True)
        bindings_path.write_text(
            json.dumps({
                "schema": 1,
                "bindings": {
                    str(fake_clone): {
                        "path": str(fake_clone),
                        "repo": str(fake_clone),
                        "run_id": "run-prep",
                        "work_item_ref": "WI-prep",
                        "branch": "autopilot/WI-prep",
                    },
                    str(self.tmp / "gone-wt"): {
                        "path": str(self.tmp / "gone-wt"),
                        "repo": str(repo_a),
                        "run_id": "run-ghost",
                        "work_item_ref": "WI-gone",
                        "branch": "autopilot/WI-gone",
                    },
                },
            }),
            encoding="utf-8",
        )

        # 10. External unbound worktree root (one valid linked worktree, one broken gitdir).
        ext_root = self.tmp / "ext-worktrees"
        ext_root.mkdir()
        good_wt = ext_root / "wt-good"
        self.git(repo_a, "worktree", "add", "-b", "ext/good", str(good_wt), "feature/demo-shop")
        broken_wt = ext_root / "wt-broken"
        broken_wt.mkdir()
        (broken_wt / ".git").write_text(f"gitdir: {self.tmp / 'nonexistent-gitdir'}\n", encoding="utf-8")

        report = delivery_audit.audit(
            self.sr,
            db=self.db,
            roots=[ext_root],
            limit=None,
            stale_behind=3,
            home=self.home,
        )
        by_run = {r["run_id"]: r for r in report["runs"]}

        self.assertEqual(by_run["run-landed"]["primary_drift"], "ALL_TARGETS_LANDED")
        self.assertEqual(by_run["run-landed"]["targets"][0]["landing_status"], "content_equivalent")
        self.assertEqual(by_run["run-landed"]["tier"], "auto_archive_safe")

        self.assertEqual(by_run["run-partial"]["primary_drift"], "PARTIAL_TARGETS_LANDED")
        self.assertEqual(by_run["run-partial"]["targets"][0]["landing_status"], "patch_equivalent")
        self.assertEqual(by_run["run-partial"]["targets"][1]["landing_status"], "unmerged")
        self.assertEqual(by_run["run-partial"]["tier"], "owner_batch_decision")

        self.assertEqual(by_run["run-acc"]["primary_drift"], "H4_ACCEPTED_UNCONSUMED")
        self.assertEqual(by_run["run-acc"]["tier"], "auto_advance_candidate")

        self.assertEqual(by_run["run-rework-stale"]["primary_drift"], "H4_REWORK_UNCONSUMED")
        self.assertEqual(by_run["run-rework-stale"]["tier"], "owner_batch_decision")
        self.assertGreaterEqual(by_run["run-rework-stale"]["max_commits_behind"], 5)

        self.assertEqual(by_run["run-orphan"]["primary_drift"], "HEAD_CHANGED_ORPHAN")
        self.assertEqual(len(report["superseded_orphans"]), 1)

        self.assertEqual(by_run["run-env"]["primary_drift"], "ENV_PREREQ_BLOCKED")
        self.assertEqual(by_run["run-env"]["env_block_code"], "main_not_synced")

        self.assertEqual(by_run["run-settled"]["primary_drift"], "WORK_ITEM_SETTLED_LEFTOVER")
        self.assertEqual(by_run["run-settled"]["tier"], "auto_archive_safe")

        self.assertEqual(by_run["run-ghost"]["primary_drift"], "GHOST_OR_EMPTY")
        self.assertEqual(by_run["run-ghost"]["tier"], "auto_archive_safe")

        s = report["summary"]
        self.assertEqual(s["runs_scanned"], 9)
        self.assertEqual(s["runs_by_status"]["ready"], 7)
        self.assertEqual(s["runs_by_status"]["manual"], 2)
        self.assertEqual(s["unconsumed_h4"], {"total": 2, "rework": 1, "accept": 1})
        self.assertEqual(s["bindings"]["self_referential"], 1)
        self.assertEqual(s["bindings"]["missing_directory"], 1)
        self.assertEqual(s["bindings"]["ephemeral_leftover"], 1)
        self.assertEqual(s["unbound_worktrees"]["unbound_count"], 2)
        self.assertEqual(s["unbound_worktrees"]["broken_gitdir_count"], 1)

    def test_strictly_read_only_and_cli_contract(self):
        """WI-c03f746a: CLI emits valid JSON envelope / text report and makes zero disk or git mutations."""
        repo, _ = self._make_repo("ro-app")
        # Diverged branch forces `git merge-tree --write-tree` to run; must still write zero objects.
        self.git(repo, "checkout", "-b", "autopilot/WI-ro", "main")
        sha = self._commit_file(repo, "ro.txt", "ro\n", "ro change")
        self.git(repo, "checkout", "main")
        self._commit_file(repo, "main-ahead.txt", "ahead\n", "diverge main")
        self.git(repo, "push", "origin", "main")
        self._add_run("run-ro-1", branch="autopilot/WI-ro", ap={"repo": str(repo)})
        self._add_run("run-ro-2", branch="autopilot/WI-missing", ap={"repo": str(repo)})
        self._add_h4("run-ro-1", answer="rework", branch_head=sha, consumed=False)

        before = self._snapshot_tree()

        env = self.cli_json("delivery", "audit", "--state-root", str(self.sr), "--limit", "1")
        data = env["data"]
        self.assertTrue(data["read_only"])
        self.assertEqual(data["summary"]["runs_scanned"], 2)
        self.assertTrue(data["truncated"]["runs"])
        self.assertEqual(len(data["runs"]), 1)

        env_all = self.cli_json("delivery", "audit", "--state-root", str(self.sr), "--all")
        self.assertFalse(env_all["data"]["truncated"]["runs"])
        self.assertEqual(len(env_all["data"]["runs"]), 2)

        text_proc = self.cli("delivery", "audit", "--state-root", str(self.sr), "--format", "text")
        self.assertIn("Delivery Drift Audit (read-only)", text_proc.stdout)
        self.assertIn("Verdict: DRIFT_DETECTED", text_proc.stdout)
        self.assertNotIn('"schema": 1', text_proc.stdout)

        bad_proc = self.cli("delivery", "audit", "--state-root", str(self.tmp / "does-not-exist"), check=False)
        self.assertEqual(bad_proc.returncode, 2)
        bad_env = json.loads(bad_proc.stdout)
        self.assertFalse(bad_env["ok"])
        self.assertEqual(bad_env["error"]["code"], "usage")

        bad_limit = self.cli("delivery", "audit", "--state-root", str(self.sr), "--limit", "-1", check=False)
        self.assertEqual(bad_limit.returncode, 2)
        self.assertEqual(json.loads(bad_limit.stdout)["error"]["code"], "usage")

        after = self._snapshot_tree()
        self.assertEqual(before, after, "delivery audit must not mutate any DB, file, or git state")

    def test_review_edge_cases(self):
        """WI-c03f746a: covers mismatched H4 head, dirty landed run, unresolved multi-repo, active ephemeral run, corrupt state."""
        repo_a, _ = self._make_repo("edge-a")

        # 1. H4 accepted with mismatched branch_head -> Tier 3 owner review (not Tier 2).
        self.git(repo_a, "checkout", "-b", "autopilot/WI-acc-moved", "main")
        old_sha = self._commit_file(repo_a, "m1.txt", "1\n", "m1")
        self._commit_file(repo_a, "m2.txt", "2\n", "m2")
        self.git(repo_a, "checkout", "main")
        self._add_run("run-acc-moved", branch="autopilot/WI-acc-moved", ap={"repo": str(repo_a)})
        self._add_h4("run-acc-moved", answer="accept", branch_head=old_sha, consumed=False)

        # 2. Landed branch with dirty worktree -> keeps ALL_TARGETS_LANDED drift code, demotes to Tier 3.
        self.git(repo_a, "checkout", "-b", "autopilot/WI-landed-dirty", "main")
        self._commit_file(repo_a, "ld.txt", "ld\n", "ld")
        self.git(repo_a, "checkout", "main")
        self.git(repo_a, "merge", "--ff-only", "autopilot/WI-landed-dirty")
        self.git(repo_a, "push", "origin", "main")
        dirty_wt = self.tmp / "dirty-landed-wt"
        self.git(repo_a, "worktree", "add", str(dirty_wt), "autopilot/WI-landed-dirty")
        (dirty_wt / "untracked.txt").write_text("unsaved\n", encoding="utf-8")
        self._add_run(
            "run-landed-dirty",
            branch="autopilot/WI-landed-dirty",
            worktree=str(dirty_wt),
            ap={"repo": str(repo_a)},
        )

        # 3. Multi-repo with one merged repo and one unresolved repo -> NOT ALL_TARGETS_LANDED.
        self._add_run(
            "run-multi-unresolved",
            branch="autopilot/WI-landed-dirty",
            ap={
                "repos": [
                    {"name": "edge-a", "repo": str(repo_a), "branch": "autopilot/WI-landed-dirty"},
                    {"name": "missing-repo", "repo": str(self.tmp / "missing-repo"), "branch": "autopilot/WI-landed-dirty"},
                ],
            },
        )

        # 4. Active running ephemeral prep run -> NOT flagged as ephemeral_leftover.
        self._add_run("run-prep-active", status="running", task_type="prep", ap={"prep": True})
        act_dir = self.tmp / "active-prep-clone"
        act_dir.mkdir()
        (act_dir / ".git").mkdir()
        bpath = worktree_bind._bindings_path(self.sr)  # noqa: SLF001
        bpath.parent.mkdir(parents=True, exist_ok=True)
        bpath.write_text(
            json.dumps({
                "schema": 1,
                "bindings": {
                    str(act_dir): {
                        "path": str(act_dir),
                        "repo": str(repo_a),
                        "run_id": "run-prep-active",
                        "work_item_ref": "WI-prep-live",
                        "branch": "autopilot/WI-prep-live",
                    },
                },
            }),
            encoding="utf-8",
        )

        # 5. External `--state-root` without `--db` must NOT leak LOOME_DATA_DB.
        wi_leak = self._add_work_item("leak-done", status="done")
        other_sr = self.tmp / "other-state"
        other_sr.mkdir()
        other_store = RunStore(default_db_path(other_sr))
        with other_store._connect() as conn:  # noqa: SLF001
            conn.execute(
                "INSERT INTO runs (run_id, status, branch, worktree, work_item_ref, start_args, created_at, updated_at, kind) "
                "VALUES (?, 'ready', NULL, NULL, ?, '{}', '2026-12-28T00:00:00Z', '2026-12-28T00:00:00Z', 'autopilot')",
                ("run-other-sr", wi_leak),
            )
        proc_other = subprocess.run(
            [sys.executable, "-B", str(DELIVERY), "delivery", "audit", "--state-root", str(other_sr)],
            capture_output=True, text=True, env=self.env, stdin=subprocess.DEVNULL,
        )
        self.assertEqual(proc_other.returncode, 0, proc_other.stderr)
        other_runs = json.loads(proc_other.stdout)["data"]["runs"]
        self.assertEqual(len(other_runs), 1)
        self.assertIsNone(other_runs[0]["work_item_status"])
        self.assertNotEqual(other_runs[0]["primary_drift"], "WORK_ITEM_SETTLED_LEFTOVER")

        report = delivery_audit.audit(self.sr, db=self.db, limit=None, home=self.home)
        by_run = {r["run_id"]: r for r in report["runs"]}

        self.assertEqual(by_run["run-acc-moved"]["primary_drift"], "H4_ACCEPTED_UNCONSUMED")
        self.assertEqual(by_run["run-acc-moved"]["tier"], "owner_batch_decision")
        self.assertEqual(by_run["run-acc-moved"]["recommended_action"], "owner_decide_head_moved_accepted")

        self.assertIn("ALL_TARGETS_LANDED", by_run["run-landed-dirty"]["drift_codes"])
        self.assertEqual(by_run["run-landed-dirty"]["tier"], "owner_batch_decision")
        self.assertEqual(by_run["run-landed-dirty"]["recommended_action"], "preserve_dirty_worktree_owner_review")

        self.assertNotIn("ALL_TARGETS_LANDED", by_run["run-multi-unresolved"]["drift_codes"])
        self.assertEqual(by_run["run-multi-unresolved"]["tier"], "owner_batch_decision")

        self.assertEqual(report["summary"]["bindings"]["ephemeral_leftover"], 0)

        # 6. Corrupt bindings JSON fails closed with exit code 1.
        bpath.write_text("{corrupt", encoding="utf-8")
        proc_corrupt = self.cli("delivery", "audit", "--state-root", str(self.sr), check=False)
        self.assertEqual(proc_corrupt.returncode, 1)
        self.assertFalse(json.loads(proc_corrupt.stdout)["ok"])

    def test_live_wal_snapshot_reads_uncheckpointed_row_without_mutating(self):
        """WI-c03f746a: live non-empty WAL sidecar is recovered in a temp copy without touching original DB/WAL/SHM."""
        import sqlite3

        db_path = default_db_path(self.sr)
        wal_path = Path(f"{db_path}-wal")
        writer = sqlite3.connect(str(db_path))
        try:
            writer.execute("PRAGMA journal_mode = WAL")
            writer.execute("PRAGMA wal_autocheckpoint = 0")
            writer.execute(
                "INSERT INTO runs (run_id, status, branch, worktree, work_item_ref, start_args, created_at, updated_at, kind) "
                "VALUES (?, 'ready', NULL, NULL, NULL, '{}', '2026-12-28T00:00:00Z', '2026-12-28T00:00:00Z', 'autopilot')",
                ("run-wal-only",),
            )
            writer.commit()
            self.assertTrue(wal_path.is_file() and wal_path.stat().st_size > 0, "expected non-empty WAL sidecar")
            before = {
                str(p): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in (db_path, wal_path, Path(f"{db_path}-shm"))
                if p.is_file()
            }
            report = delivery_audit.audit(self.sr, db=self.db, limit=None, home=self.home)
            after = {
                str(p): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in (db_path, wal_path, Path(f"{db_path}-shm"))
                if p.is_file()
            }
        finally:
            writer.close()

        self.assertEqual(before, after, "live WAL audit must not modify original DB/WAL/SHM")
        ids = {r["run_id"] for r in report["runs"]}
        self.assertIn("run-wal-only", ids)

    def test_decision_table_guards_and_boundaries(self):
        """WI-c03f746a: covers blocked archives, stale actions, empty gitdir, symlink DB, boundary flags, and CLEAN verdict."""
        repo, _ = self._make_repo("dt-repo")

        # Advance main by 5 commits for stale-behind checks.
        self.git(repo, "checkout", "-b", "autopilot/WI-stale-acc", "main")
        sha_sa = self._commit_file(repo, "sa.txt", "sa\n", "sa")
        self.git(repo, "checkout", "-b", "autopilot/WI-stale-env", "main")
        self._commit_file(repo, "se.txt", "se\n", "se")
        self.git(repo, "checkout", "-b", "autopilot/WI-stale-orph", "main")
        sha_so1 = self._commit_file(repo, "so1.txt", "1\n", "so1")
        self._commit_file(repo, "so2.txt", "2\n", "so2")
        self.git(repo, "checkout", "main")
        for i in range(5):
            self._commit_file(repo, f"m_{i}.txt", f"{i}\n", f"m {i}")
        self.git(repo, "push", "origin", "main")

        # 1. Stale H4_ACCEPTED_UNCONSUMED -> owner_decide_stale_accepted.
        self._add_run("run-stale-acc", branch="autopilot/WI-stale-acc", ap={"repo": str(repo)})
        self._add_h4("run-stale-acc", answer="accept", branch_head=sha_sa, consumed=False)

        # 2. Stale ENV_PREREQ_BLOCKED -> owner_decide_stale_env_blocked.
        self._add_run("run-stale-env", status="manual", branch="autopilot/WI-stale-env", error_code="main_not_synced", ap={"repo": str(repo)})

        # 3. Stale HEAD_CHANGED_ORPHAN -> owner_decide_stale_orphan.
        self._add_run("run-stale-orph", branch="autopilot/WI-stale-orph", ap={"repo": str(repo)})
        self._add_h4("run-stale-orph", close_reason="superseded", branch_head=sha_so1)

        # 4. Branchless run with env_code -> ENV_PREREQ_BLOCKED (NOT GHOST_OR_EMPTY).
        self._add_run("run-branchless-env", status="manual", error_code="fetch_failed", ap={})

        # 5. Fresh H4_REWORK_UNCONSUMED -> Tier 2 rematerialize_and_rework.
        self.git(repo, "checkout", "-b", "autopilot/WI-fresh-rw", "main")
        sha_frw = self._commit_file(repo, "frw.txt", "frw\n", "frw")
        self.git(repo, "checkout", "main")
        self._add_run("run-fresh-rw", branch="autopilot/WI-fresh-rw", ap={"repo": str(repo)})
        self._add_h4("run-fresh-rw", answer="rework", branch_head=sha_frw, consumed=False)

        # 6. ALL_TARGETS_LANDED blocked by open non-H4 (tests merge_reason_masked re-check) and self_apply_pending.
        self.git(repo, "checkout", "-b", "autopilot/WI-landed-blk", "main")
        self._commit_file(repo, "lb.txt", "lb\n", "lb")
        self.git(repo, "checkout", "main")
        self.git(repo, "merge", "--ff-only", "autopilot/WI-landed-blk")
        self.git(repo, "push", "origin", "main")
        self._add_run("run-landed-h6", branch="autopilot/WI-landed-blk", ap={"repo": str(repo)})
        hitl.open_item(
            self.sr,
            hitl_type="clarification",
            title="Need decision",
            body="Question",
            origin={"kind": "autopilot", "run_id": "run-landed-h6"},
            gate="H6",
            questions=[{"id": "q1", "text": "Which way?"}],
            run_id="run-landed-h6",
        )
        self._add_run("run-landed-sap", branch="autopilot/WI-landed-blk", ap={"repo": str(repo), "self_apply_pending": True})

        # 7. self_apply landed run (ap.applied set, branch absent, wt absent).
        self._add_run("run-applied", branch="autopilot/WI-already-applied", ap={"repo": str(repo), "applied": "abc1234"})

        # 8. Accepted H4 with branch_absent but wt_exists=True -> must NOT be Tier 1.
        leftover_wt = self.tmp / "leftover-acc-wt"
        leftover_wt.mkdir()
        (leftover_wt / ".git").mkdir()
        self._add_run("run-acc-wt-exists", branch="autopilot/WI-gone-br", worktree=str(leftover_wt), ap={"repo": str(repo)})
        self._add_h4("run-acc-wt-exists", answer="accept", consumed=False)

        # 9. DRIFT_UNDECIDED (fresh unmerged, no H4/env/settled).
        self._add_run("run-undecided", branch="autopilot/WI-fresh-rw", ap={"repo": str(repo)})

        # 10. Malformed empty `gitdir:` file detected as broken via worktree_gc._is_broken_gitfile.
        ext_root = self.tmp / "bad-gitfile-root"
        ext_root.mkdir()
        empty_gd = ext_root / "wt-empty-gd"
        empty_gd.mkdir()
        (empty_gd / ".git").write_text("gitdir:\n", encoding="utf-8")

        # 11. Settled work item with standalone clone and no distinct repo -> Tier 3 (no_distinct_repo).
        wi_settled_nd = self._add_work_item("settled-nd", status="done")
        self_clone = self.tmp / "settled-self-clone"
        self_clone.mkdir()
        (self_clone / ".git").mkdir()
        self._add_run(
            "run-settled-no-distinct-repo",
            branch="autopilot/WI-nd",
            worktree=str(self_clone),
            work_item_ref=wi_settled_nd,
            ap={"repo": str(self_clone)},
        )

        # 12. Settled work item blocked by open HITL -> Tier 3.
        wi_settled_hitl = self._add_work_item("settled-hitl", status="done")
        self._add_run(
            "run-settled-hitl",
            branch="autopilot/WI-sh",
            work_item_ref=wi_settled_hitl,
            ap={"repo": str(repo)},
        )
        hitl.open_item(
            self.sr,
            hitl_type="clarification",
            title="Blocked settled",
            body="Open question",
            origin={"kind": "autopilot", "run_id": "run-settled-hitl"},
            gate="H6",
            questions=[{"id": "q1", "text": "Wait?"}],
            run_id="run-settled-hitl",
        )

        # 13. Valid accepted H4 with branch_absent and no worktree -> Tier 1 archive_accepted.
        self._add_run("run-acc-absent-clean", branch="autopilot/WI-acc-gone", ap={"repo": str(repo)})
        self._add_h4("run-acc-absent-clean", answer="accept", consumed=False)

        # 14. Accepted H4 with branch_absent and an older open H4 -> Tier 3 (must not archive_accepted).
        self._add_run("run-acc-open-h4", branch="autopilot/WI-acc-open-h4", ap={"repo": str(repo)})
        hitl.open_item(
            self.sr,
            hitl_type="acceptance_release",
            title="Older open H4",
            body="Still open",
            origin={"kind": "autopilot", "run_id": "run-acc-open-h4"},
            gate="H4",
            human_review_required=True,
            run_id="run-acc-open-h4",
        )
        self._add_h4("run-acc-open-h4", answer="accept", consumed=False)

        # 15. Ghost run blocked by self_apply_pending -> Tier 3 (not Tier 1).
        self._add_run("run-ghost-sap", branch="autopilot/WI-ghost-sap", ap={"repo": str(repo), "self_apply_pending": True})

        # 16. Self-referential `parent_repo` binding detected via worktree_gc._is_binding_self_ref.
        parent_self_clone = self.tmp / "parent-self-clone"
        parent_self_clone.mkdir()
        (parent_self_clone / ".git").mkdir()
        bpath = worktree_bind._bindings_path(self.sr)  # noqa: SLF001
        bpath.parent.mkdir(parents=True, exist_ok=True)
        bpath.write_text(
            json.dumps({
                "schema": 1,
                "bindings": {
                    str(parent_self_clone): {
                        "path": str(parent_self_clone),
                        "parent_repo": str(parent_self_clone),
                        "work_item_ref": "WI-parent-self",
                        "branch": "autopilot/WI-parent-self",
                    },
                },
            }),
            encoding="utf-8",
        )

        # 17. Env-blocked accepted H4 with absent branch must NOT hit Tier 1 archive_accepted.
        self._add_run("run-acc-env-absent", status="manual", branch="autopilot/WI-acc-env-gone", error_code="fetch_failed", ap={"repo": str(repo)})
        self._add_h4("run-acc-env-absent", answer="accept", consumed=False)

        # 18. Fresh accepted H4 blocked by self_apply_pending or open HITL -> Tier 3 (not Tier 2).
        self._add_run("run-acc-fresh-sap", branch="autopilot/WI-fresh-rw", ap={"repo": str(repo), "self_apply_pending": True})
        self._add_h4("run-acc-fresh-sap", answer="accept", branch_head=sha_frw, consumed=False)

        # 19. Unconsumed rework H4 with absent branch or moved HEAD -> Tier 3 (not Tier 2).
        self._add_run("run-rw-absent", branch="autopilot/WI-rw-gone", ap={"repo": str(repo)})
        self._add_h4("run-rw-absent", answer="rework", consumed=False)
        self._add_run("run-rw-moved", branch="autopilot/WI-fresh-rw", ap={"repo": str(repo)})
        self._add_h4("run-rw-moved", answer="rework", branch_head="0" * 40, consumed=False)

        # 20. ENV_PREREQ_BLOCKED with open HITL or unresolved repo on branch-bearing run -> Tier 3.
        self._add_run("run-env-open-hitl", status="manual", error_code="fetch_failed", ap={})
        hitl.open_item(
            self.sr,
            hitl_type="clarification",
            title="Env blocked question",
            body="Wait for user?",
            origin={"kind": "autopilot", "run_id": "run-env-open-hitl"},
            gate="H6",
            questions=[{"id": "q1", "text": "Retry?"}],
            run_id="run-env-open-hitl",
        )
        self._add_run("run-env-unresolved-br", status="manual", branch="autopilot/WI-env-unres", error_code="main_not_synced", ap={})

        # 21. HEAD_CHANGED_ORPHAN with open non-H4 HITL or absent branch -> Tier 3.
        self._add_run("run-orph-open-h6", branch="autopilot/WI-fresh-rw", ap={"repo": str(repo)})
        self._add_h4("run-orph-open-h6", close_reason="superseded", branch_head="0" * 40)
        hitl.open_item(
            self.sr,
            hitl_type="clarification",
            title="Orphan question",
            body="Clarify",
            origin={"kind": "autopilot", "run_id": "run-orph-open-h6"},
            gate="H6",
            questions=[{"id": "q1", "text": "Keep?"}],
            run_id="run-orph-open-h6",
        )
        self._add_run("run-orph-unresolved", branch="autopilot/WI-orph-unres", ap={})
        self._add_h4("run-orph-unresolved", close_reason="superseded", branch_head="0" * 40)

        # 22. Multi-repo where repo B has present branch with commits_behind=None -> max_behind is None (Tier 3).
        repo_noref = self.tmp / "repo-noref"
        repo_noref.mkdir(parents=True)
        self.git(repo_noref, "init", "-b", "custom-only")
        self._commit_file(repo_noref, "x.txt", "x\n", "init custom")
        self.git(repo_noref, "checkout", "-b", "autopilot/WI-unknown-behind")
        self._commit_file(repo_noref, "y.txt", "y\n", "change")
        self._add_run(
            "run-multi-unknown-behind",
            status="manual",
            branch="autopilot/WI-fresh-rw",
            error_code="main_not_synced",
            ap={
                "repos": [
                    {"name": "dt-repo", "repo": str(repo), "branch": "autopilot/WI-fresh-rw"},
                    {"name": "repo-noref", "repo": str(repo_noref), "branch": "autopilot/WI-unknown-behind"},
                ],
            },
        )

        # 23. Multi-repo with branch_absent + standalone clone_unmerged -> ENV/ORPHAN must stay Tier 3.
        unmerged_clone = self.tmp / "unmerged-multi-clone"
        subprocess.run(
            ["git", "clone", str(repo), str(unmerged_clone)],
            check=True, capture_output=True, env=self.env, stdin=subprocess.DEVNULL,
        )
        self.git(unmerged_clone, "checkout", "-b", "autopilot/WI-clone-unm")
        self._commit_file(unmerged_clone, "u.txt", "u\n", "unmerged clone commit")
        self._add_run(
            "run-env-clone-unmerged",
            status="manual",
            branch="autopilot/WI-fresh-rw",
            error_code="main_not_synced",
            ap={
                "repos": [
                    {"name": "dt-repo", "repo": str(repo), "branch": "autopilot/WI-fresh-rw"},
                    {"name": "dt-repo", "repo": str(repo), "branch": "autopilot/WI-clone-unm", "clone": str(unmerged_clone)},
                ],
            },
        )
        self._add_run(
            "run-orph-clone-unmerged",
            branch="autopilot/WI-fresh-rw",
            ap={
                "repos": [
                    {"name": "dt-repo", "repo": str(repo), "branch": "autopilot/WI-fresh-rw"},
                    {"name": "dt-repo", "repo": str(repo), "branch": "autopilot/WI-clone-unm", "clone": str(unmerged_clone)},
                ],
            },
        )
        self._add_h4("run-orph-clone-unmerged", close_reason="superseded", branch_head="0" * 40)

        # 24. Repo without default/base ref where ap.base is a 40-char starting SHA -> landing_status unknown, commits_behind None (Tier 3).
        base_sha_noref = self.git(repo_noref, "rev-parse", "autopilot/WI-unknown-behind")
        self._add_run(
            "run-noref-basesha",
            branch="autopilot/WI-unknown-behind",
            ap={"repo": str(repo_noref), "base": base_sha_noref},
        )
        self._add_h4("run-noref-basesha", answer="rework", branch_head=base_sha_noref, consumed=False)

        # 25. ALL_TARGETS_LANDED with active work item and unconsumed H4 rework -> Tier 3 (must not drop rework).
        self._add_run("run-landed-rework", branch="autopilot/WI-landed-blk", ap={"repo": str(repo)})
        self._add_h4("run-landed-rework", answer="rework", consumed=False)

        # 26. Multi-repo with worktree=None, all parent branches absent, but standalone clone unmerged -> NOT GHOST/Tier 1.
        self._add_run(
            "run-multi-ghost-clone-unmerged",
            ap={
                "repos": [
                    {"name": "dt-repo", "repo": str(repo), "branch": "autopilot/WI-clone-unm", "clone": str(unmerged_clone)},
                ],
            },
        )

        # 27. Dirty worktree demotes Tier-2 paths (`worktree_dirty`, H4 `accept`, H4 `rework`) to Tier 3.
        dirty_t2_wt = self.tmp / "dirty-t2-wt"
        self.git(repo, "worktree", "add", str(dirty_t2_wt), "autopilot/WI-fresh-rw")
        (dirty_t2_wt / "untracked.txt").write_text("wip\n", encoding="utf-8")
        self._add_run(
            "run-dirty-env",
            status="manual",
            branch="autopilot/WI-fresh-rw",
            worktree=str(dirty_t2_wt),
            error_code="worktree_dirty",
            ap={"repo": str(repo)},
        )
        self._add_run(
            "run-dirty-h4-accept",
            branch="autopilot/WI-fresh-rw",
            worktree=str(dirty_t2_wt),
            ap={"repo": str(repo)},
        )
        self._add_h4("run-dirty-h4-accept", answer="accept", branch_head=sha_frw, consumed=False)
        self._add_run(
            "run-dirty-h4-rework",
            branch="autopilot/WI-fresh-rw",
            worktree=str(dirty_t2_wt),
            ap={"repo": str(repo)},
        )
        self._add_h4("run-dirty-h4-rework", answer="rework", branch_head=sha_frw, consumed=False)

        report = delivery_audit.audit(self.sr, db=self.db, roots=[ext_root], limit=None, stale_behind=3, home=self.home)
        by_run = {r["run_id"]: r for r in report["runs"]}

        self.assertEqual(by_run["run-stale-acc"]["recommended_action"], "owner_decide_stale_accepted")
        self.assertEqual(by_run["run-stale-env"]["recommended_action"], "owner_decide_stale_env_blocked")
        self.assertEqual(by_run["run-stale-orph"]["recommended_action"], "owner_decide_stale_orphan")
        self.assertEqual(by_run["run-branchless-env"]["primary_drift"], "ENV_PREREQ_BLOCKED")
        self.assertNotIn("GHOST_OR_EMPTY", by_run["run-branchless-env"]["drift_codes"])
        self.assertEqual(by_run["run-fresh-rw"]["tier"], "auto_advance_candidate")
        self.assertEqual(by_run["run-fresh-rw"]["recommended_action"], "rematerialize_and_rework")
        self.assertEqual(by_run["run-landed-h6"]["primary_drift"], "ALL_TARGETS_LANDED")
        self.assertEqual(by_run["run-landed-h6"]["tier"], "owner_batch_decision")
        self.assertEqual(by_run["run-landed-sap"]["primary_drift"], "ALL_TARGETS_LANDED")
        self.assertEqual(by_run["run-landed-sap"]["tier"], "owner_batch_decision")
        self.assertEqual(by_run["run-applied"]["primary_drift"], "ALL_TARGETS_LANDED")
        self.assertEqual(by_run["run-applied"]["tier"], "auto_archive_safe")
        self.assertNotEqual(by_run["run-acc-wt-exists"]["tier"], "auto_archive_safe")
        self.assertEqual(by_run["run-undecided"]["primary_drift"], "UNDECIDED")
        self.assertEqual(by_run["run-settled-no-distinct-repo"]["primary_drift"], "WORK_ITEM_SETTLED_LEFTOVER")
        self.assertEqual(by_run["run-settled-no-distinct-repo"]["tier"], "owner_batch_decision")
        self.assertEqual(by_run["run-settled-no-distinct-repo"]["recommended_action"], "owner_review_blocked_archive")
        self.assertEqual(by_run["run-settled-hitl"]["primary_drift"], "WORK_ITEM_SETTLED_LEFTOVER")
        self.assertEqual(by_run["run-settled-hitl"]["tier"], "owner_batch_decision")
        self.assertEqual(by_run["run-acc-absent-clean"]["primary_drift"], "H4_ACCEPTED_UNCONSUMED")
        self.assertEqual(by_run["run-acc-absent-clean"]["tier"], "auto_archive_safe")
        self.assertEqual(by_run["run-acc-absent-clean"]["recommended_action"], "archive_accepted")
        self.assertEqual(by_run["run-acc-env-absent"]["primary_drift"], "H4_ACCEPTED_UNCONSUMED")
        self.assertNotEqual(by_run["run-acc-env-absent"]["tier"], "auto_archive_safe")
        self.assertEqual(by_run["run-acc-fresh-sap"]["primary_drift"], "H4_ACCEPTED_UNCONSUMED")
        self.assertEqual(by_run["run-acc-fresh-sap"]["tier"], "owner_batch_decision")
        self.assertEqual(by_run["run-acc-fresh-sap"]["recommended_action"], "owner_review_blocked_archive")
        self.assertEqual(by_run["run-rw-absent"]["primary_drift"], "H4_REWORK_UNCONSUMED")
        self.assertEqual(by_run["run-rw-absent"]["tier"], "owner_batch_decision")
        self.assertEqual(by_run["run-rw-moved"]["primary_drift"], "H4_REWORK_UNCONSUMED")
        self.assertEqual(by_run["run-rw-moved"]["tier"], "owner_batch_decision")
        self.assertEqual(by_run["run-env-open-hitl"]["primary_drift"], "ENV_PREREQ_BLOCKED")
        self.assertEqual(by_run["run-env-open-hitl"]["tier"], "owner_batch_decision")
        self.assertEqual(by_run["run-env-unresolved-br"]["primary_drift"], "ENV_PREREQ_BLOCKED")
        self.assertEqual(by_run["run-env-unresolved-br"]["tier"], "owner_batch_decision")
        self.assertEqual(by_run["run-orph-open-h6"]["primary_drift"], "HEAD_CHANGED_ORPHAN")
        self.assertEqual(by_run["run-orph-open-h6"]["tier"], "owner_batch_decision")
        self.assertEqual(by_run["run-orph-unresolved"]["primary_drift"], "HEAD_CHANGED_ORPHAN")
        self.assertEqual(by_run["run-orph-unresolved"]["tier"], "owner_batch_decision")
        self.assertIsNone(by_run["run-multi-unknown-behind"]["max_commits_behind"])
        self.assertEqual(by_run["run-multi-unknown-behind"]["tier"], "owner_batch_decision")
        self.assertEqual(by_run["run-env-clone-unmerged"]["primary_drift"], "ENV_PREREQ_BLOCKED")
        self.assertEqual(by_run["run-env-clone-unmerged"]["tier"], "owner_batch_decision")
        self.assertEqual(by_run["run-orph-clone-unmerged"]["primary_drift"], "HEAD_CHANGED_ORPHAN")
        self.assertEqual(by_run["run-orph-clone-unmerged"]["tier"], "owner_batch_decision")
        self.assertEqual(by_run["run-noref-basesha"]["targets"][0]["landing_status"], "unknown")
        self.assertIsNone(by_run["run-noref-basesha"]["targets"][0]["commits_behind"])
        self.assertEqual(by_run["run-noref-basesha"]["tier"], "owner_batch_decision")
        self.assertEqual(by_run["run-landed-rework"]["primary_drift"], "ALL_TARGETS_LANDED")
        self.assertEqual(by_run["run-landed-rework"]["tier"], "owner_batch_decision")
        self.assertEqual(by_run["run-landed-rework"]["recommended_action"], "owner_review_blocked_archive")
        self.assertNotEqual(by_run["run-multi-ghost-clone-unmerged"]["primary_drift"], "GHOST_OR_EMPTY")
        self.assertEqual(by_run["run-multi-ghost-clone-unmerged"]["tier"], "owner_batch_decision")
        for dirty_id in ("run-dirty-env", "run-dirty-h4-accept", "run-dirty-h4-rework"):
            self.assertEqual(by_run[dirty_id]["tier"], "owner_batch_decision")
            self.assertEqual(by_run[dirty_id]["recommended_action"], "preserve_dirty_worktree_owner_review")
        self.assertEqual(by_run["run-acc-open-h4"]["primary_drift"], "H4_ACCEPTED_UNCONSUMED")
        self.assertNotEqual(by_run["run-acc-open-h4"]["tier"], "auto_archive_safe")
        self.assertEqual(by_run["run-ghost-sap"]["primary_drift"], "UNDECIDED")
        self.assertEqual(by_run["run-ghost-sap"]["tier"], "owner_batch_decision")
        self.assertEqual(report["summary"]["bindings"]["self_referential"], 1)
        self.assertEqual(report["summary"]["unbound_worktrees"]["broken_gitdir_count"], 1)

        # Boundary CLI flags: --limit 0 and --stale-behind -1 exit 2.
        self.assertEqual(self.cli("delivery", "audit", "--state-root", str(self.sr), "--limit", "0", check=False).returncode, 2)
        self.assertEqual(self.cli("delivery", "audit", "--state-root", str(self.sr), "--stale-behind", "-1", check=False).returncode, 2)

        # Clean empty state prints Verdict: CLEAN.
        clean_sr = self.tmp / "clean-state"
        clean_sr.mkdir()
        clean_report = delivery_audit.audit(clean_sr, home=self.home)
        self.assertIn("Verdict: CLEAN", delivery_audit.format_text(clean_report))

        # Symlinked runs.db fails closed with DeliveryAuditError.
        sym_sr = self.tmp / "sym-state"
        sym_db = default_db_path(sym_sr)
        sym_db.parent.mkdir(parents=True)
        sym_db.symlink_to(default_db_path(self.sr))
        with self.assertRaises(delivery_audit.DeliveryAuditError):
            delivery_audit.audit(sym_sr, home=self.home)


if __name__ == "__main__":
    unittest.main()
