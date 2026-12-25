"""Unit tests for automatic intake preprocessing (AC1) and feature-branch preservation (AC2)."""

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
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO))

import autopilot  # noqa: E402
import data as data_mod  # noqa: E402
import delivery  # noqa: E402
import work_items  # noqa: E402
import work_item_sync  # noqa: E402
import landscape  # noqa: E402
import quota_runs  # noqa: E402
import run_outcome  # noqa: E402
from core.handoff import hitl  # noqa: E402
from core.runner.port import RunnerRequest, RunnerResult  # noqa: E402
from core.runner.registry import discover_runners  # noqa: E402
from core.workflow import autopilot_config, wake  # noqa: E402
from core.workflow.run_store import RunStore, default_db_path  # noqa: E402
from dev.tests.test_delivery import DeliveryTestCase  # noqa: E402

GIB = 1024 ** 3
SCHED = {
    "auto_continue": {"enabled": True, "max_attempts": 3},
    "kind_task_type": {"feature": "implement", "bug": "implement"},
    "task_types": {"implement": ["p1"], "repro": ["p1"], "research": ["p1"]},
    "pools": {"p1": {"host": "antigravity", "enabled": True}},
}


class StubReader:
    def __init__(self):
        self.pressure = "normal"
        self.boot = "boot-1"

    def read(self):
        return {
            "disk_free": 500 * GIB,
            "disk_total": 1000 * GIB,
            "compressed": 0,
            "ram": 32 * GIB,
            "swap_used": 0,
            "pressure": self.pressure,
        }

    def boot_time(self):
        return self.boot


def git(*args, cwd=None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )


class PrepAndBranchBase(DeliveryTestCase):
    def setUp(self):
        super().setUp()
        self.config_path = self.repo / ".loome" / "config" / "project.json"
        self.sr = self.tmp / "state"
        self.sr.mkdir()
        self.env.update(LOOME_STATE_ROOT=str(self.sr))
        self._env_patch = mock.patch.dict(os.environ, {"LOOME_STATE_ROOT": str(self.sr), "HOME": str(self.home)})
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        self.set_ap_config(enabled=True)
        self.reader = StubReader()
        self.launched: list[tuple[list[str], str]] = []

    def set_ap_config(self, **cfg):
        d = self.sr / "config"
        d.mkdir(exist_ok=True)
        (d / "autopilot.json").write_text(json.dumps(cfg), encoding="utf-8")

    def launcher(self, args, name):
        self.launched.append((args, name))
        return os.getpid()

    def store(self) -> RunStore:
        return RunStore(default_db_path(self.sr))

    def make_repo_with_feature_branch(self, name="DemoWebApp", branch="feature/demo-shop"):
        repo = self.tmp / name
        repo.mkdir()
        git("init", "-q", "-b", "master", cwd=repo)
        (repo / "README.md").write_text("base\n", encoding="utf-8")
        git("add", ".", cwd=repo)
        git("commit", "-q", "-m", "init master", cwd=repo)
        master_sha = git("rev-parse", "HEAD", cwd=repo).stdout.strip()

        origin = self.tmp / f"{name}-origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True, capture_output=True)
        git("remote", "add", "origin", str(origin), cwd=repo)
        git("push", "-q", "-u", "origin", "master", cwd=repo)

        # Create feature branch on origin, and remove it locally in real repo to test remote fetch!
        git("checkout", "-q", "-b", branch, cwd=repo)
        (repo / "DashboardPanel.tsx").write_text("demo shop card\n", encoding="utf-8")
        git("add", ".", cwd=repo)
        git("commit", "-q", "-m", "add DashboardPanel", cwd=repo)
        feature_sha = git("rev-parse", "HEAD", cwd=repo).stdout.strip()
        git("push", "-q", "origin", branch, cwd=repo)
        git("checkout", "-q", "master", cwd=repo)
        git("branch", "-D", branch, cwd=repo)
        return repo, origin, master_sha, feature_sha


class AutoPrepTests(PrepAndBranchBase):
    def test_colleague_items_selected_for_prep_but_decide_and_push_remain_owner_gated(self):
        colleague = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "msg-1",
            "--title", "colleague bug", "--requester", "bob", "--type", "bug",
        )
        owner_item = self.ok(
            "work-item", "add", "--source", "chat", "--ref", "msg-2",
            "--title", "owner feature", "--requester", "alice", "--type", "feature",
        )
        # Default --view prep stays owner-only.
        owner_prep = self.ok("work-item", "list", "--view", "prep")
        self.assertEqual([r["id"] for r in owner_prep], [owner_item["id"]])

        # autopilot_hooks intake_prep_pending selects BOTH colleague and owner items.
        hooks = delivery.autopilot_hooks(SimpleNamespace(config=str(self.config_path), db=self.env["LOOME_DATA_DB"]))
        pending = hooks["intake_prep_pending"]()
        self.assertEqual({r["id"] for r in pending}, {colleague["id"], owner_item["id"]})

        # Even if colleague item is prepped, --view decide and work-item push remain owner-only.
        hooks["intake_prep_record"](colleague["id"], {
            "type": "bug",
            "summary": "colleague bug summary",
            "confidence": "medium",
            "digest": {"decision": "defer", "reason": "wait"},
        })
        decide = self.ok("work-item", "list", "--view", "decide")
        self.assertEqual(decide, [])
        push_out = self.ok("work-item", "push", "--by", "agent:prep", "--dry-run")
        self.assertEqual(push_out["pending"], 0)

    def test_wake_dropped_on_add_collect_and_edit_for_eligible_work_items(self):
        # 1. work-item add (work bucket, intake, unprepped) -> drops intake-prep-<id>
        item = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "w1",
            "--title", "needs prep", "--requester", "bob",
        )
        wake_dir = wake.wake_dir(self.sr)
        self.assertTrue((wake_dir / f"intake-prep-{item['id']}").is_file())
        wake.consume(self.sr)

        # Telemetry item does NOT drop prep wake.
        tel = self.ok(
            "work-item", "add", "--source", "telemetry", "--ref", "t1",
            "--title", "tel noise", "--bucket", "telemetry",
        )
        self.assertFalse((wake_dir / f"intake-prep-{tel['id']}").exists())

        # Record fresh prep, then edit -> becomes stale -> drops wake again!
        hooks = delivery.autopilot_hooks(SimpleNamespace(config=str(self.config_path), db=self.env["LOOME_DATA_DB"]))
        hooks["intake_prep_record"](item["id"], {"type": "feature", "summary": "initial summary"})
        self.assertFalse((wake_dir / f"intake-prep-{item['id']}").exists())
        self.ok("work-item", "edit", item["alias"], "--note", "extra detail", "--by", "bob")
        self.assertTrue((wake_dir / f"intake-prep-{item['id']}").is_file())
        wake.consume(self.sr)

        # collect event emission drops prep wake for newly collected work items.
        item2 = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "w2",
            "--title", "collected item", "--requester", "carol",
        )
        wake.consume(self.sr)
        delivery._emit_collected_intake_events(
            delivery.cfg.load(str(self.config_path)),
            data_mod.Data(self.env["LOOME_DATA_DB"]),
            self.sr,
            work_items.WorkItems(data_mod.Data(self.env["LOOME_DATA_DB"]), "demo", None),
            [{"id": item2["id"], "status": item2["status"]}],
        )
        self.assertTrue((wake_dir / f"intake-prep-{item2['id']}").is_file())

    def test_new_prep_priority_concurrency_cap_and_busy_exclusion(self):
        self.set_ap_config(enabled=True, slots={"background": 4}, prep_max_concurrent=2)
        repo, _origin, _m, _f = self.make_repo_with_feature_branch("r1")
        ready_items = [{"id": "i-ready", "alias": "WI-R", "title": "ready", "type": "feature", "summary": "s", "repos": ["r1"]}]
        repro_items = [{"id": "i-repro", "alias": "WI-B", "title": "bug", "type": "bug", "summary": "s", "repos": ["r1"], "basis": "b1"}]
        prep_items = [
            {"id": "i-ready", "alias": "WI-R", "title": "ready", "type": "feature", "summary": "s", "repos": ["r1"], "status": "ready", "prep_kind": "feature", "basis": "p0"},
            {"id": "i-p1", "alias": "WI-1", "title": "p1", "type": "feature", "summary": "s1", "repos": ["r1"], "status": "intake", "prep_kind": "feature", "basis": "p1"},
            {"id": "i-p2", "alias": "WI-2", "title": "p2", "type": "bug", "summary": "s2", "repos": [], "status": "intake", "prep_kind": "bug", "basis": "p2"},
            {"id": "i-p3", "alias": "WI-3", "title": "p3", "type": "chore", "summary": "s3", "repos": ["missing"], "status": "intake", "prep_kind": "digest_only", "basis": "p3"},
        ]
        started: list[tuple[str, str]] = []
        out = autopilot.tick(
            self.sr,
            reader=self.reader,
            launcher=self.launcher,
            sched_cfg=SCHED,
            intake_ready=lambda: ready_items,
            intake_start=lambda iid, key: started.append((iid, key)),
            intake_repro_pending=lambda: repro_items,
            intake_prep_pending=lambda: prep_items,
            resolve_repo=lambda name: repo if name == "r1" else None,
        )
        rows = {r["work_item_ref"]: r for r in self.store().list_runs(kind="background")}
        # i-ready took implement, i-repro took repro, and ONLY 2 prep runs started (prep_max_concurrent=2);
        # i-ready was NOT duplicated by prep because _busy held it!
        self.assertEqual(set(rows), {"i-ready", "i-repro", "i-p1", "i-p2"})
        self.assertEqual(rows["i-ready"]["task_type"], "implement")
        self.assertEqual(rows["i-repro"]["task_type"], "repro")
        self.assertEqual(rows["i-p1"]["task_type"], "research")
        self.assertEqual(rows["i-p2"]["task_type"], "research")
        self.assertFalse(rows["i-p1"]["start_args"]["write_access"])
        self.assertFalse(rows["i-p2"]["start_args"]["write_access"])
        # Empty tools in start_args so antigravity/codex/claude all work.
        self.assertEqual(rows["i-p1"]["start_args"].get("tools"), [])
        self.assertNotIn("--tools", self.launched[2][0])
        self.assertIn("--no-write", self.launched[2][0])
        # Second tick while prep runs are active starts neither i-p3 (cap=2) nor duplicates.
        self.launched.clear()
        autopilot.tick(
            self.sr,
            reader=self.reader,
            launcher=self.launcher,
            sched_cfg=SCHED,
            intake_ready=lambda: [],
            intake_repro_pending=lambda: [],
            intake_prep_pending=lambda: prep_items,
            resolve_repo=lambda name: repo if name == "r1" else None,
        )
        self.assertEqual(self.launched, [])
        self.assertEqual(out["errors"], [])

    def test_prep_attempts_dedup_and_retrigger_on_edit(self):
        self.set_ap_config(enabled=True, slots={"background": 2}, prep_max_concurrent=2)
        basis = "fp-v1"
        prep_items = [
            {"id": "i-1", "alias": "IN-1", "title": "t", "kind": "feature", "summary": "s", "repos": [], "status": "new", "prep_kind": "feature", "basis": basis},
        ]
        autopilot.tick(
            self.sr,
            reader=self.reader,
            launcher=self.launcher,
            sched_cfg=SCHED,
            intake_prep_pending=lambda: prep_items,
        )
        self.assertEqual(len(self.launched), 1)
        row = self.store().list_runs(kind="background")[0]
        # Finish run with malformed output -> prep_done=True, done, attempt kept for fp-v1.
        sa = dict(row["start_args"])
        sa["last_result"] = {"text": "not valid json at all"}
        self.store().set_fields(row["run_id"], start_args=sa)
        self.store().transition(row["run_id"], ["running"], "ready")
        recorded = []
        out = autopilot.tick(
            self.sr,
            reader=self.reader,
            launcher=self.launcher,
            sched_cfg=SCHED,
            intake_prep_pending=lambda: prep_items,
            intake_prep_record=lambda iid, data: recorded.append((iid, data)),
        )
        self.assertEqual(recorded, [])
        self.assertEqual(hitl.list_items(self.sr), [])  # zero H4/H6 spam
        done_row = self.store().get_run(row["run_id"])
        self.assertEqual(done_row["status"], "done")
        self.assertTrue(done_row["start_args"]["autopilot"]["prep_done"])
        self.assertTrue(any("prep" in w.lower() for w in out["warnings"]))

        # Finish any spawned diagnostician run before checking same-basis dedup so
        # the assertion isolates prep-attempts.json deduplication rather than _busy(store).
        for dr in self.store().list_runs(kind="background"):
            if dr["run_id"] != row["run_id"] and dr["status"] == "running":
                self.store().transition(dr["run_id"], ["running"], "done")

        # WI-a61cc431: transient malformed_json auto-retries on next tick without HITL escalation,
        # and stops retrying for the same basis after 2 retries.
        self.launched.clear()
        autopilot.tick(
            self.sr,
            reader=self.reader,
            launcher=self.launcher,
            sched_cfg=SCHED,
            intake_prep_pending=lambda: prep_items,
        )
        self.assertEqual(len(self.launched), 1)
        row2 = [r for r in self.store().list_runs(kind="background") if r["run_id"] != row["run_id"]][0]
        autopilot._write_private(autopilot._prep_attempts_path(self.sr),
                                 json.dumps({"i-1": {"run_id": row2["run_id"], "basis": "fp-v1"}}))
        # Second transient failure consumes retry #2 (clears attempts).
        autopilot._record_prep_failure(self.sr, {"run_id": row2["run_id"]},
                                       {"id": "i-1", "alias": "IN-1", "basis": "fp-v1"},
                                       "malformed_json", "still not valid json")
        # Third transient failure hits cap -> keeps attempts entry so same basis is deduped.
        autopilot._write_private(autopilot._prep_attempts_path(self.sr),
                                 json.dumps({"i-1": {"run_id": row2["run_id"], "basis": "fp-v1"}}))
        autopilot._record_prep_failure(self.sr, {"run_id": row2["run_id"]},
                                       {"id": "i-1", "alias": "IN-1", "basis": "fp-v1"},
                                       "malformed_json", "still not valid json 3")
        self.assertEqual(hitl.list_items(self.sr), [])

        # Finish row2 so the next tick tests prep-attempts.json dedup rather than _busy(store).
        self.store().transition(row2["run_id"], [row2["status"]], "done")
        # Next tick with same basis after retry cap does NOT re-run prep.
        self.launched.clear()
        autopilot.tick(
            self.sr,
            reader=self.reader,
            launcher=self.launcher,
            sched_cfg=SCHED,
            intake_prep_pending=lambda: prep_items,
        )
        self.assertEqual(self.launched, [])

        # When item is edited, basis changes -> prep triggers again automatically!
        prep_items[0]["basis"] = "fp-v2"
        autopilot.tick(
            self.sr,
            reader=self.reader,
            launcher=self.launcher,
            sched_cfg=SCHED,
            intake_prep_pending=lambda: prep_items,
        )
        self.assertEqual(len(self.launched), 1)

    def test_prep_finished_writes_prep_md_records_prep_and_updates_landscape(self):
        self.set_ap_config(enabled=True, slots={"background": 2})
        item = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "colleague-1",
            "--title", "Fix pagination", "--requester", "bob", "--type", "bug",
        )
        hooks = delivery.autopilot_hooks(SimpleNamespace(config=str(self.config_path), db=self.env["LOOME_DATA_DB"]))
        autopilot.tick(
            self.sr,
            reader=self.reader,
            launcher=self.launcher,
            sched_cfg=SCHED,
            intake_prep_pending=hooks["intake_prep_pending"],
            intake_prep_record=hooks["intake_prep_record"],
            resolve_repo=hooks["resolve_repo"],
            project_root=hooks["project_root"],
        )
        row = self.store().list_runs(kind="background")[0]
        wt = Path(row["worktree"])
        self.assertTrue(wt.is_dir())
        payload = {
            "type": "bug",
            "summary": "Pagination skips page 2 when filter changes.",
            "confidence": "high",
            "digest": {
                "group": "table-ui",
                "priority": "P1",
                "decision": "accept",
                "reason": "Clear regression on list filter.",
            },
            "questions": ["Should reset go to page 1?"],
            "repro_steps": "Run filter change test on page 2.",
            "detail_markdown": "## Root Cause\nOffset is preserved across filter reset.",
        }
        sa = dict(row["start_args"])
        sa["last_result"] = {"text": f"Here is the result:\n```json\n{json.dumps(payload)}\n```"}
        self.store().set_fields(row["run_id"], start_args=sa)
        self.store().transition(row["run_id"], ["running"], "ready")

        out = autopilot.tick(
            self.sr,
            reader=self.reader,
            launcher=self.launcher,
            sched_cfg=SCHED,
            intake_prep_pending=hooks["intake_prep_pending"],
            intake_prep_record=hooks["intake_prep_record"],
        )
        self.assertEqual(len(out["prepped"]), 1)
        self.assertFalse(wt.exists())
        self.assertEqual(self.store().get_run(row["run_id"])["status"], "done")
        self.assertEqual(hitl.list_items(self.sr), [])

        shown = self.ok("work-item", "show", item["alias"])
        self.assertEqual(shown["prep_state"], "fresh")
        self.assertEqual(shown["prep"]["summary"], "Pagination skips page 2 when filter changes.")
        self.assertEqual(shown["prep"]["digest"]["decision"], "accept")
        prep_file = self.sr / shown["prep"]["path"]
        self.assertTrue(prep_file.is_file())
        self.assertIn("Offset is preserved across filter reset.", prep_file.read_text(encoding="utf-8"))

        # Landscape snapshot exposes compact prep on work_items.open when fresh!
        snap = landscape.snapshot(self.sr, db=data_mod.Data(self.env["LOOME_DATA_DB"]), project="demo")
        [open_row] = snap["work_items"]["open"]
        self.assertEqual(open_row["prep"]["summary"], "Pagination skips page 2 when filter changes.")
        self.assertEqual(open_row["prep"]["confidence"], "high")
        self.assertEqual(open_row["prep"]["questions"], ["Should reset go to page 1?"])
        self.assertEqual(open_row["prep"]["digest"]["decision"], "accept")
        self.assertNotIn("basis", open_row["prep"])

    def test_read_only_prep_compatible_with_all_three_runners_and_retains_text(self):
        runners = discover_runners(REPO / "adapters")
        for host in ("antigravity", "codex", "claude-code"):
            req = RunnerRequest(prompt="inspect", cwd=self.tmp, write_access=False, tools=())
            argv = runners[host].build_argv(req, binary=host)
            if host == "claude-code":
                self.assertIn("Read,Grep,Glob", argv)
                self.assertIn("--restricted", argv)
            elif host == "codex":
                self.assertIn("read-only", argv)
            else:
                self.assertIn("plan", argv)

        # quota_runs._record_result preserves last_result.text for prep runs (even > 4000 chars).
        store = self.store()
        big_json = json.dumps({"type": "feature", "summary": "ok", "detail_markdown": "x" * 5000})
        store.create_run(
            "run-prep-1", kind="background", status="running", work_item_ref="i1", task_type="research",
            start_args={"autopilot": {"prep": {"id": "i1", "basis": "b1"}, "nonce": "n1"}},
        )
        quota_runs._record_result(
            store,
            "run-prep-1",
            RunnerResult(text=f"```json\n{big_json}\n```", status="done"),
            SCHED,
            None,
            dt.datetime.now(dt.timezone.utc),
            __import__("random").Random(0),
            nonce="n1",
            state_root=self.sr,
        )
        saved_text = store.get_run("run-prep-1")["start_args"]["last_result"]["text"]
        self.assertGreater(len(saved_text), 4500)
        self.assertIn("x" * 4000, saved_text)


class FeatureBranchPreservationTests(PrepAndBranchBase):
    def test_repo_branches_hook_parses_requirements_and_item_mentions(self):
        proj_cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        proj_cfg["delivery"]["branches"] = {
            "requirements": {
                "1.1.2": ["feature/demo-shop", "lowcode-blocks:feature/mall-ui-figma", "proto/*"],
                "edu": ["review-desk:feat/edu-review"],
            }
        }
        self.config_path.write_text(json.dumps(proj_cfg), encoding="utf-8")
        hooks = delivery.autopilot_hooks(SimpleNamespace(config=str(self.config_path), db=self.env["LOOME_DATA_DB"]))

        ttc = hooks["repo_branches"]("DemoWebApp", {"title": "fix", "summary": "in feature/demo-shop branch"})
        self.assertIn("feature/demo-shop", ttc)
        self.assertNotIn("feature/mall-ui-figma", ttc)
        self.assertNotIn("proto/*", ttc)

        lcb = hooks["repo_branches"]("lowcode-blocks", {"title": "ui", "summary": "also feat/extra-fix"})
        self.assertIn("feature/mall-ui-figma", lcb)
        self.assertIn("feature/demo-shop", lcb)
        self.assertIn("feat/extra-fix", lcb)

    def test_clone_materializes_active_branches_as_local_heads_and_selects_target_base(self):
        repo, _origin, master_sha, feature_sha = self.make_repo_with_feature_branch(
            "DemoWebApp", "feature/demo-shop",
        )
        # Case 1: Intake explicitly mentions feature/demo-shop -> branch off feature_sha!
        item_feat = {
            "id": "i-mall",
            "alias": "IN-c7f32df5",
            "title": "购课情况字号不一致",
            "kind": "bug",
            "summary": "对应实现位于 DemoWebApp（feature/demo-shop 分支）DashboardPanel.tsx",
            "repos": ["DemoWebApp"],
            "basis": "b-mall",
        }
        self.set_ap_config(enabled=True, slots={"background": 2})
        autopilot.tick(
            self.sr,
            reader=self.reader,
            launcher=self.launcher,
            sched_cfg=SCHED,
            intake_repro_pending=lambda: [item_feat],
            resolve_repo=lambda name: repo if name == "DemoWebApp" else None,
            repo_branches=lambda name, it: ["feature/demo-shop", "feature/nonexistent"],
        )
        row = self.store().list_runs(kind="background")[0]
        clone = Path(row["worktree"])
        self.assertTrue((clone / "DashboardPanel.tsx").is_file())
        self.assertEqual(row["start_args"]["autopilot"]["base"], feature_sha)
        self.assertEqual(
            git("rev-parse", "refs/heads/feature/demo-shop", cwd=clone).stdout.strip(),
            feature_sha,
        )
        # Critical invariant: refs/remotes/* MUST stay empty and no upstream set!
        remotes = git("for-each-ref", "--format=%(refname)", "refs/remotes", cwd=clone).stdout.strip()
        self.assertEqual(remotes, "")
        prompt = Path(row["start_args"]["prompt_file"]).read_text(encoding="utf-8")
        self.assertIn("feature/demo-shop", prompt)

        # _unsaved must NOT flag materialized feature/demo-shop as unsaved work!
        self.assertEqual(autopilot._save_clone_work(row["run_id"], str(repo), str(clone)), {"state": "nothing"})

        # Add a commit on autopilot/repro-IN-c7f32df5 and verify _branch_ready passes!
        (clone / "fix.txt").write_text("repro\n", encoding="utf-8")
        git("add", ".", cwd=clone)
        git("commit", "-q", "-m", "repro commit", cwd=clone)
        self.assertIsNone(autopilot._branch_ready(row, row["start_args"]["autopilot"]))

        # Case 2: Unrelated item without branch mention -> branches off master_sha, still materializes feature/demo-shop!
        item_plain = {
            "id": "i-other",
            "alias": "IN-999",
            "title": "unrelated fix",
            "kind": "feature",
            "summary": "something on master",
            "repos": ["DemoWebApp"],
        }
        autopilot.tick(
            self.sr,
            reader=self.reader,
            launcher=self.launcher,
            sched_cfg=SCHED,
            intake_ready=lambda: [item_plain],
            intake_start=lambda iid, key: None,
            resolve_repo=lambda name: repo if name == "DemoWebApp" else None,
            repo_branches=lambda name, it: ["feature/demo-shop"],
        )
        row2 = [r for r in self.store().list_runs(kind="background") if r["work_item_ref"] == "i-other"][0]
        clone2 = Path(row2["worktree"])
        self.assertEqual(row2["start_args"]["autopilot"]["base"], master_sha)
        self.assertFalse((clone2 / "DashboardPanel.tsx").exists())
        self.assertEqual(
            git("rev-parse", "refs/heads/feature/demo-shop", cwd=clone2).stdout.strip(),
            feature_sha,
        )
        self.assertEqual(git("for-each-ref", "--format=%(refname)", "refs/remotes", cwd=clone2).stdout.strip(), "")

    def test_unambiguous_linked_requirement_branch_and_unreadable_prep_attempts(self):
        repo, _origin, master_sha, feature_sha = self.make_repo_with_feature_branch(
            "DemoWebApp", "feature/demo-shop",
        )
        # Single unambiguous requirement_branches -> picks feature_sha even without branch text in summary.
        item = {
            "id": "i-req",
            "alias": "IN-REQ",
            "title": "Fix card",
            "kind": "feature",
            "summary": "Adjust padding",
            "repos": ["DemoWebApp"],
            "requirement_branches": ["feature/demo-shop"],
        }
        self.set_ap_config(enabled=True, slots={"background": 2})
        autopilot.tick(
            self.sr,
            reader=self.reader,
            launcher=self.launcher,
            sched_cfg=SCHED,
            intake_ready=lambda: [item],
            intake_start=lambda iid, key: None,
            resolve_repo=lambda name: repo if name == "DemoWebApp" else None,
            repo_branches=lambda name, it: ["feature/demo-shop"],
        )
        row = self.store().list_runs(kind="background")[0]
        self.assertEqual(row["start_args"]["autopilot"]["base"], feature_sha)
        self.assertNotEqual(feature_sha, master_sha)

        # Unreadable prep-attempts.json must never be overwritten and must start 0 prep runs.
        self.launched.clear()
        (self.sr / "autopilot" / "prep-attempts.json").write_text("{corrupt", encoding="utf-8")
        out = autopilot.tick(
            self.sr,
            reader=self.reader,
            launcher=self.launcher,
            sched_cfg=SCHED,
            intake_prep_pending=lambda: [
                {"id": "i-x", "alias": "IN-X", "title": "t", "kind": "feature", "summary": "s",
                 "repos": [], "status": "new", "prep_kind": "feature", "basis": "bx"},
            ],
        )
        self.assertEqual(self.launched, [])
        self.assertTrue(any("prep-attempts" in w for w in out["warnings"]))
        self.assertEqual((self.sr / "autopilot" / "prep-attempts.json").read_text(encoding="utf-8"), "{corrupt")

    def test_prep_sanitizes_accepted_digest_and_traversal_ref(self):
        self.set_ap_config(enabled=True, slots={"background": 2})
        recorded: list[tuple[str, dict]] = []
        prep_item = {
            "id": "i-acc",
            "alias": "../../etc/passwd",
            "title": "ready item",
            "type": "feature",
            "status": "ready",
            "summary": "s",
            "repos": [],
            "prep_kind": "feature",
            "basis": "b-acc",
        }
        autopilot.tick(
            self.sr,
            reader=self.reader,
            launcher=self.launcher,
            sched_cfg=SCHED,
            intake_prep_pending=lambda: [prep_item],
        )
        row = self.store().list_runs(kind="background")[0]
        sa = dict(row["start_args"])
        sa["last_result"] = {
            "text": "```json\n" + json.dumps({
                "type": "feature",
                "summary": "Accepted item analysis.",
                "digest": {"decision": "accept", "priority": "P0", "group": "g1"},
            }) + "\n```"
        }
        self.store().set_fields(row["run_id"], start_args=sa)
        self.store().transition(row["run_id"], ["running"], "ready")
        autopilot.tick(
            self.sr,
            reader=self.reader,
            launcher=self.launcher,
            sched_cfg=SCHED,
            intake_prep_pending=lambda: [prep_item],
            intake_prep_record=lambda iid, data: recorded.append((iid, data)),
        )
        self.assertEqual(len(recorded), 1)
        data = recorded[0][1]
        # Accepted item must not keep digest.decision or digest.priority.
        self.assertEqual(data["digest"], {"group": "g1"})
        # Path stays strictly inside research/work-items/.
        self.assertTrue(data["path"].startswith("research/work-items/"))
        self.assertNotIn("..", Path(data["path"]).parts)
        self.assertTrue((self.sr / data["path"]).is_file())

    def test_manual_prep_run_settles_without_h6_and_unresolvable_stays_plain(self):
        self.set_ap_config(enabled=True, slots={"background": 1}, prep_max_concurrent=5)
        prep_items = [
            {
                "id": "i-unres",
                "alias": "IN-U1",
                "title": "missing repo prep",
                "kind": "feature",
                "status": "new",
                "summary": "s",
                "repos": ["does-not-exist"],
                "prep_kind": "feature",
                "basis": "bu1",
            },
            {
                "id": "i-extra",
                "alias": "IN-U2",
                "title": "second item",
                "kind": "feature",
                "status": "new",
                "summary": "s2",
                "repos": [],
                "prep_kind": "feature",
                "basis": "bu2",
            },
        ]
        # free_bg_slots=1 < prep_max_concurrent=5 -> only 1 prep run starts.
        autopilot.tick(
            self.sr,
            reader=self.reader,
            launcher=self.launcher,
            sched_cfg=SCHED,
            intake_prep_pending=lambda: prep_items,
            resolve_repo=lambda _name: None,
            project_root=self.repo,
        )
        rows = self.store().list_runs(kind="background")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        # Unresolvable repo stays plain directory (does NOT clone project_root).
        self.assertTrue(row["start_args"].get("plain_directory"))
        self.assertTrue(Path(row["worktree"]).is_dir())
        self.assertFalse((Path(row["worktree"]) / ".git").exists())

        # Transition to manual (e.g. runner error) -> settles to done with zero H6 items and removes dir.
        self.store().transition(row["run_id"], ["running"], "manual", error_code="runner")
        out = autopilot.tick(
            self.sr,
            reader=self.reader,
            launcher=self.launcher,
            sched_cfg=SCHED,
            intake_prep_pending=lambda: [],
        )
        self.assertEqual(self.store().get_run(row["run_id"])["status"], "done")
        self.assertEqual(hitl.list_items(self.sr), [])
        self.assertFalse(Path(row["worktree"]).exists())
        self.assertTrue(any("runner" in w for w in out["warnings"]))

    def test_checked_out_diverged_feature_branch_and_hooks_linked_requirement_branches(self):
        # Set up project config with 1.1.2 -> feature/demo-shop and local repo checkout.
        repo, origin, _master_sha, old_feature_sha = self.make_repo_with_feature_branch(
            "DemoWebApp", "feature/demo-shop",
        )
        # Advance origin/feature/demo-shop by one commit while real repo has feature/demo-shop
        # checked out at the OLD commit (testing checkout-before-fetch and `+` refspec).
        adv = self.tmp / "adv"
        git("clone", "-q", "-b", "feature/demo-shop", str(origin), str(adv))
        (adv / "DashboardPanel.tsx").write_text("updated mall card\n", encoding="utf-8")
        git("add", ".", cwd=adv)
        git("commit", "-q", "-m", "advance feature/demo-shop", cwd=adv)
        new_feature_sha = git("rev-parse", "HEAD", cwd=adv).stdout.strip()
        git("push", "-q", "origin", "feature/demo-shop", cwd=adv)
        git("checkout", "-q", "-b", "feature/demo-shop", old_feature_sha, cwd=repo)
        self.assertEqual(autopilot._git_branch(str(repo)), "feature/demo-shop")

        proj_cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        proj_cfg["delivery"]["branches"] = {"requirements": {"1.1.2": ["feature/demo-shop"]}}
        self.config_path.write_text(json.dumps(proj_cfg), encoding="utf-8")

        # Create parent work_item 1.1.2 and link work items to it (testing ready, repro_pending, prep_pending hooks!).
        data_mod.Data(self.env["LOOME_DATA_DB"]).ensure()
        self.data_cli(
            "add", "work_item", "--data", "-", "--key", "1.1.2",
            stdin=json.dumps({"title": "Course Mall", "type": "epic", "status": "in_progress", "visibility": "shared", "legacy": ["1.1.2"]}),
        )
        # 1) prep_pending + prep preserves item["branch"] and requirement_branches
        prep_item = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "linked-prep",
            "--title", "Fix card", "--requester", "bob", "--repo", "DemoWebApp",
        )
        self.ok("work-item", "link", prep_item["alias"], "relates", "1.1.2")

        # 2) repro_pending (auto-start owner bug linked to 1.1.2)
        bug_item = self.ok(
            "work-item", "add", "--source", "chat", "--ref", "linked-bug",
            "--title", "Mall bug", "--requester", "alice", "--type", "bug", "--repo", "DemoWebApp",
        )
        self.ok("work-item", "link", bug_item["alias"], "relates", "1.1.2")

        # 3) ready (auto-start feature linked to 1.1.2)
        feat_item = self.ok(
            "work-item", "add", "--source", "chat", "--ref", "linked-feat",
            "--title", "Mall feat", "--requester", "alice", "--type", "feature", "--repo", "DemoWebApp",
        )
        self.ok("work-item", "link", feat_item["alias"], "relates", "1.1.2")
        self.ok("work-item", "decide", feat_item["alias"], "--decision", "accept", "--priority", "P1", "--auto-start", "--by", "alice")

        hooks = delivery.autopilot_hooks(SimpleNamespace(config=str(self.config_path), db=self.env["LOOME_DATA_DB"]))
        ready_rows = {r["id"]: r for r in hooks["intake_ready"]()}
        repro_rows = {r["id"]: r for r in hooks["intake_repro_pending"]()}
        prep_rows = {r["id"]: r for r in hooks["intake_prep_pending"]()}

        self.assertEqual(ready_rows[feat_item["id"]]["requirement_branches"], ["feature/demo-shop"])
        self.assertEqual(repro_rows[bug_item["id"]]["requirement_branches"], ["feature/demo-shop"])
        self.assertEqual(prep_rows[prep_item["id"]]["requirement_branches"], ["feature/demo-shop"])

        # Launch all 3 through tick() while real repo has feature/demo-shop checked out & stale!
        self.set_ap_config(enabled=True, slots={"background": 4}, prep_max_concurrent=2)
        # Inject explicit branch on one prep item too to verify _new_prep keeps `branch`.
        prep_only = [
            {**prep_rows[prep_item["id"]], "branch": "feature/demo-shop"},
        ]
        autopilot.tick(
            self.sr,
            reader=self.reader,
            launcher=self.launcher,
            sched_cfg=SCHED,
            intake_ready=lambda: [ready_rows[feat_item["id"]]],
            intake_start=lambda iid, key: None,
            intake_repro_pending=lambda: [repro_rows[bug_item["id"]]],
            intake_prep_pending=lambda: prep_only,
            resolve_repo=lambda name: repo if name == "DemoWebApp" else None,
            repo_branches=hooks["repo_branches"],
        )
        runs = {r["work_item_ref"]: r for r in self.store().list_runs(kind="background")}
        self.assertEqual(set(runs), {feat_item["id"], bug_item["id"], prep_item["id"]})
        for iid, run in runs.items():
            clone = Path(run["worktree"])
            self.assertEqual(
                git("rev-parse", "refs/heads/feature/demo-shop", cwd=clone).stdout.strip(),
                new_feature_sha,
                f"clone for {iid} did not advance checked-out feature/demo-shop",
            )
            self.assertEqual(run["start_args"]["autopilot"]["base"], new_feature_sha)
            prompt = Path(run["start_args"]["prompt_file"]).read_text(encoding="utf-8")
            self.assertIn("feature/demo-shop", prompt)
        # Verify prep run also recorded 12-char commit SHA.
        prep_run = runs[prep_item["id"]]
        self.assertEqual(prep_run["start_args"]["autopilot"]["commits"]["DemoWebApp"], new_feature_sha[:12])
        self.assertEqual(prep_run["start_args"]["autopilot"]["prep"].get("branch"), "feature/demo-shop")

    def test_sanitize_prep_data_and_prep_finished_backfill_repos_and_branch(self):
        self.set_ap_config(enabled=True, slots={"background": 2})
        repo, _origin, _m, _f = self.make_repo_with_feature_branch("DemoWebApp", "feature/demo-shop")
        resolve = lambda n: repo if n == "DemoWebApp" else None  # noqa: E731

        # _sanitize_prep_data drops unresolvable repos (warning) and invalid branch strings.
        warn_out = {"warnings": []}
        sanitized = autopilot._sanitize_prep_data(
            {
                "type": "bug",
                "summary": "Found repo and branch",
                "repos": ["DemoWebApp", "HallucinatedRepo", "DemoWebApp"],
                "branch": "feature/demo-shop",
            },
            {"id": "x1", "type": "bug", "status": "intake", "prep_kind": "bug"},
            "research/work-items/x1/prep.md",
            None,
            resolve_repo=resolve,
            sr=self.sr,
            out=warn_out,
        )
        self.assertEqual(sanitized["repos"], ["DemoWebApp"])
        self.assertEqual(sanitized["branch"], "feature/demo-shop")
        self.assertTrue(any("HallucinatedRepo" in w for w in warn_out["warnings"]))

        bad_branch = autopilot._sanitize_prep_data(
            {"type": "feature", "summary": "ok", "branch": "bad branch\nname"},
            {"id": "x2", "type": "feature", "status": "intake", "prep_kind": "feature"},
            "research/work-items/x2/prep.md",
            None,
        )
        self.assertNotIn("branch", bad_branch)

        # End-to-end: 0-repo item gets prepped, discovers repos + branch, stays prep_state == "fresh".
        item = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "discover-1",
            "--title", "Unknown repo bug", "--requester", "bob", "--type", "bug",
        )
        hooks = delivery.autopilot_hooks(SimpleNamespace(config=str(self.config_path), db=self.env["LOOME_DATA_DB"]))
        autopilot.tick(
            self.sr,
            reader=self.reader,
            launcher=self.launcher,
            sched_cfg=SCHED,
            intake_prep_pending=hooks["intake_prep_pending"],
            intake_prep_record=hooks["intake_prep_record"],
            resolve_repo=resolve,
            project_root=hooks["project_root"],
        )
        row = self.store().list_runs(kind="background")[0]
        payload = {
            "type": "bug",
            "summary": "Located in DemoWebApp feature/demo-shop.",
            "repos": ["DemoWebApp", "FakeRepo"],
            "branch": "feature/demo-shop",
        }
        sa = dict(row["start_args"])
        sa["last_result"] = {"text": f"```json\n{json.dumps(payload)}\n```"}
        self.store().set_fields(row["run_id"], start_args=sa)
        self.store().transition(row["run_id"], ["running"], "ready")

        out = autopilot.tick(
            self.sr,
            reader=self.reader,
            launcher=self.launcher,
            sched_cfg=SCHED,
            intake_prep_pending=hooks["intake_prep_pending"],
            intake_prep_record=hooks["intake_prep_record"],
            resolve_repo=resolve,
        )
        self.assertEqual(len(out["prepped"]), 1)
        self.assertTrue(any("FakeRepo" in w for w in out["warnings"]))
        shown = self.ok("work-item", "show", item["alias"])
        self.assertEqual(shown["repos"], ["DemoWebApp"])
        self.assertEqual(shown["branch"], "feature/demo-shop")
        self.assertEqual(shown["prep_state"], "fresh")
        self.assertEqual(hooks["intake_prep_pending"](), [])


class AutoDedupAndLinkedContextTests(PrepAndBranchBase):
    def test_prep_pending_context_includes_active_linked_items_and_links(self):
        linked = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "gl-235",
            "--title", "Mall export bug", "--requester", "bob", "--type", "bug",
            "--link", "https://gitlab.example.com/demo-org/prd-docs/-/issues/235",
        )
        self.ok("work-item", "decide", linked["alias"], "--decision", "accept", "--priority", "P1",
                "--repro", "repro-1", "--by", "alice")
        self.ok("work-item", "start", linked["alias"], "--key", "iter-235", "--by", "alice")

        # Completed work item (status=done) should NOT crowd active context.
        done_linked = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "gl-old",
            "--title", "Old shipped item", "--requester", "bob", "--type", "feature",
            "--link", "https://gitlab.example.com/demo-org/prd-docs/-/issues/100",
        )
        self.ok("work-item", "decide", done_linked["alias"], "--decision", "accept", "--priority", "P2", "--by", "alice")
        started_done = self.ok("work-item", "start", done_linked["alias"], "--key", "iter-old", "--by", "alice")
        wi_rec = data_mod.Data(self.env["LOOME_DATA_DB"]).get(started_done["work_item"]["id"])
        data_mod.Data(self.env["LOOME_DATA_DB"]).update(
            wi_rec["id"], {**wi_rec["data"], "status": "done"}, expect_rev=wi_rec["rev"],
        )

        incoming = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "msg-new",
            "--title", "Another issue", "--requester", "carol", "--type", "feature",
        )
        hooks = delivery.autopilot_hooks(SimpleNamespace(config=str(self.config_path), db=self.env["LOOME_DATA_DB"]))
        pending = {r["id"]: r for r in hooks["intake_prep_pending"]()}
        self.assertIn(incoming["id"], pending)
        open_ctx = {r["id"]: r for r in pending[incoming["id"]]["context"]["open_work_items"]}
        self.assertIn(linked["id"], open_ctx)
        self.assertEqual(open_ctx[linked["id"]]["status"], "in_progress")
        self.assertEqual(
            open_ctx[linked["id"]]["links"],
            ["https://gitlab.example.com/demo-org/prd-docs/-/issues/235"],
        )
        self.assertNotIn(done_linked["id"], open_ctx)

    def test_structural_cross_ref_auto_dedup_url_and_alias_and_precedence(self):
        self.set_ap_config(enabled=True, slots={"background": 2})
        # 1. Closed/declined items must NEVER be canonical targets.
        declined = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "dec-1",
            "--title", "Declined", "--requester", "bob",
            "--link", "https://gitlab.example.com/demo-org/prd-docs/-/issues/999",
        )
        self.ok("work-item", "decide", declined["alias"], "--decision", "decline", "--reason", "wontfix", "--by", "alice")

        # 2. Active in_progress item with external issue URL and explicit alias citation.
        canon_linked = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "gl-235",
            "--title", "PRD issue 235", "--requester", "bob", "--type", "feature",
            "--link", "https://gitlab.example.com/demo-org/prd-docs/-/issues/235",
        )
        self.ok("work-item", "decide", canon_linked["alias"], "--decision", "accept", "--priority", "P1", "--by", "alice")
        self.ok("work-item", "start", canon_linked["alias"], "--key", "iter-235-a", "--by", "alice")

        # Incoming intake item whose summary cites the normalized URL (trailing slash + punctuation).
        dup_url = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "bot-url-dup",
            "--title", "Bot duplicate via summary URL", "--requester", "carol", "--type", "bug",
            "--summary", "See https://gitlab.example.com/demo-org/prd-docs/-/issues/235/.",
        )
        # Incoming intake item whose `ref` is a canonical tracker URL matching canon_linked's `links`.
        dup_ref = self.ok(
            "work-item", "add", "--source", "bot", "--ref",
            "https://gitlab.example.com/demo-org/prd-docs/-/issues/235#note_9",
            "--title", "Ref URL duplicate", "--requester", "dave", "--type", "feature",
        )
        # Active item citing an intake item's alias in prose MUST NOT auto-dedup it!
        prose_cited = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "bot-prose-only",
            "--title", "Follow-up task", "--requester", "dave", "--type", "feature",
        )
        db = data_mod.Data(self.env["LOOME_DATA_DB"])
        rec_linked = db.get(canon_linked["id"])
        db.update(
            rec_linked["id"],
            {**rec_linked["data"], "summary": f"Related to {prose_cited['alias']}; not a duplicate of {prose_cited['alias']}"},
            expect_rev=rec_linked["rev"],
        )

        # Two intake items sharing a non-tracker doc/Figma/repo URL MUST NOT auto-dedup!
        doc_url = "https://gitlab.example.com/demo-org/prd-docs/-/blob/main/followup-to-1.1.2-release.md"
        figma_url = "https://www.figma.com/design/abc123/Mall-UI"
        doc_a = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "doc-a",
            "--title", "Doc task A", "--requester", "bob", "--received-at", "2026-12-01T09:00:00Z",
            "--link", doc_url, "--link", figma_url,
        )
        doc_b = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "doc-b",
            "--title", "Doc task B", "--requester", "carol", "--received-at", "2026-12-01T09:30:00Z",
            "--summary", f"See {doc_url} and {figma_url}",
        )

        # Two intake items sharing a canonical TAPD tracker URL: earlier received_at stays, later becomes duplicate.
        url_shared = "https://www.tapd.cn/12345/bugtrace/bugs/view?bug_id=500"
        early_new = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "early-500",
            "--title", "Early 500", "--requester", "bob", "--received-at", "2026-12-01T10:00:00Z",
            "--link", url_shared,
        )
        late_new = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "late-500",
            "--title", "Late 500", "--requester", "carol", "--received-at", "2026-12-01T11:00:00Z",
            "--link", "https://www.tapd.cn/12345/bugtrace/bugs/view/500",
        )
        # Intake item matching ONLY declined item stays intake.
        not_dup = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "fresh-999",
            "--title", "Reopened 999", "--requester", "bob",
            "--link", "https://gitlab.example.com/demo-org/prd-docs/-/issues/999",
        )

        hooks = delivery.autopilot_hooks(SimpleNamespace(config=str(self.config_path), db=self.env["LOOME_DATA_DB"]))
        out = autopilot.tick(
            self.sr,
            reader=self.reader,
            launcher=self.launcher,
            sched_cfg=SCHED,
            intake_auto_dedup=hooks["intake_auto_dedup"],
            intake_prep_pending=hooks["intake_prep_pending"],
            intake_prep_record=hooks["intake_prep_record"],
            resolve_repo=hooks["resolve_repo"],
        )

        self.assertEqual(self.ok("work-item", "show", dup_url["alias"])["status"], "duplicate")
        self.assertEqual(self.ok("work-item", "show", dup_url["alias"])["duplicate_of"], canon_linked["id"])
        self.assertEqual(self.ok("work-item", "show", dup_ref["alias"])["status"], "duplicate")
        self.assertEqual(self.ok("work-item", "show", dup_ref["alias"])["duplicate_of"], canon_linked["id"])
        self.assertEqual(self.ok("work-item", "show", prose_cited["alias"])["status"], "intake")
        self.assertEqual(self.ok("work-item", "show", doc_a["alias"])["status"], "intake")
        self.assertEqual(self.ok("work-item", "show", doc_b["alias"])["status"], "intake")
        self.assertEqual(self.ok("work-item", "show", early_new["alias"])["status"], "intake")
        self.assertEqual(self.ok("work-item", "show", late_new["alias"])["status"], "duplicate")
        self.assertEqual(self.ok("work-item", "show", late_new["alias"])["duplicate_of"], early_new["id"])
        self.assertEqual(self.ok("work-item", "show", not_dup["alias"])["status"], "intake")

        # Active item merged reports from duplicates and early dedup prevented prep runs on dup_*!
        canon_shown = self.ok("work-item", "show", canon_linked["alias"])
        merged_ids = {m.get("work_item") or m.get("intake") for m in canon_shown["merged"]}
        self.assertEqual(merged_ids, {dup_url["id"], dup_ref["id"]})
        self.assertEqual({d["id"] for d in out["auto_deduped"]}, {dup_url["id"], dup_ref["id"], late_new["id"]})
        launched_refs = {r["work_item_ref"] for r in self.store().list_runs(kind="background")}
        self.assertFalse(launched_refs & {dup_url["id"], dup_ref["id"], late_new["id"]})

        # Non-blocking notice only (no blocking HITL questions).
        self.assertEqual(hitl.list_items(self.sr, status="open", include_notices=False), [])
        notices = [i for i in hitl.list_items(self.sr, status="open", include_notices=True) if hitl.is_notice(i)]
        self.assertEqual(len(notices), 1)
        self.assertIn(dup_url["alias"], notices[0]["body"])
        self.assertIn(dup_ref["alias"], notices[0]["body"])

    def test_prep_finished_auto_dedups_high_confidence_only_and_leaves_medium_for_triage(self):
        self.set_ap_config(enabled=True, slots={"background": 4}, prep_max_concurrent=4)
        canon = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "canon-1",
            "--title", "Canonical issue", "--requester", "alice", "--type", "feature",
        )
        self.ok("work-item", "decide", canon["alias"], "--decision", "accept", "--priority", "P1", "--by", "alice")
        self.ok("work-item", "start", canon["alias"], "--key", "iter-canon-1", "--by", "alice")

        hi_item = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "hi-dup-1",
            "--title", "Same issue worded differently", "--requester", "bob", "--type", "feature",
        )
        med_item = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "med-dup-1",
            "--title", "Maybe duplicate", "--requester", "carol", "--type", "feature",
        )
        hooks = delivery.autopilot_hooks(SimpleNamespace(config=str(self.config_path), db=self.env["LOOME_DATA_DB"]))
        # Record prep on canon? canon is in_progress, not in prep_pending. Start prep runs on hi_item and med_item.
        autopilot.tick(
            self.sr,
            reader=self.reader,
            launcher=self.launcher,
            sched_cfg=SCHED,
            intake_auto_dedup=hooks["intake_auto_dedup"],
            intake_prep_pending=hooks["intake_prep_pending"],
            intake_prep_record=hooks["intake_prep_record"],
            resolve_repo=hooks["resolve_repo"],
            project_root=hooks["project_root"],
        )
        rows = {r["work_item_ref"]: r for r in self.store().list_runs(kind="background")}
        self.assertEqual(set(rows), {hi_item["id"], med_item["id"]})

        hi_payload = {
            "type": "feature",
            "summary": "Matches canonical issue.",
            "confidence": "high",
            "digest": {
                "decision": "duplicate",
                "attach_to": canon["alias"],
                "reason": "Identical feature already tracked in canonical issue.",
            },
        }
        med_payload = {
            "type": "feature",
            "summary": "Possibly related to canonical issue.",
            "confidence": "medium",
            "digest": {
                "decision": "duplicate",
                "duplicate_of": canon["alias"],
                "reason": "Uncertain overlap.",
            },
        }
        for iid, payload in ((hi_item["id"], hi_payload), (med_item["id"], med_payload)):
            r = rows[iid]
            sa = dict(r["start_args"])
            sa["last_result"] = {"text": f"```json\n{json.dumps(payload)}\n```"}
            self.store().set_fields(r["run_id"], start_args=sa)
            self.store().transition(r["run_id"], ["running"], "ready")

        out = autopilot.tick(
            self.sr,
            reader=self.reader,
            launcher=self.launcher,
            sched_cfg=SCHED,
            intake_auto_dedup=hooks["intake_auto_dedup"],
            intake_prep_pending=hooks["intake_prep_pending"],
            intake_prep_record=hooks["intake_prep_record"],
            resolve_repo=hooks["resolve_repo"],
        )
        self.assertEqual([d["id"] for d in out["auto_deduped"]], [hi_item["id"]])
        hi_shown = self.ok("work-item", "show", hi_item["alias"])
        self.assertEqual(hi_shown["status"], "duplicate")
        self.assertEqual(hi_shown["duplicate_of"], canon["id"])
        # Medium confidence stays `intake` for human triage.
        med_shown = self.ok("work-item", "show", med_item["alias"])
        self.assertEqual(med_shown["status"], "intake")
        canon_shown = self.ok("work-item", "show", canon["alias"])
        self.assertTrue(any(rep.get("ref") == "hi-dup-1" for rep in canon_shown["reports"]))
        self.assertEqual(hitl.list_items(self.sr, status="open", include_notices=False), [])
        notices = [i for i in hitl.list_items(self.sr, status="open", include_notices=True) if hitl.is_notice(i)]
        self.assertEqual(len(notices), 1)
        self.assertIn(hi_item["alias"], notices[0]["title"])

    def test_linked_intake_edit_and_cli_run_retry_refreshes_repos_and_branch(self):
        repo, _origin, _m, _f = self.make_repo_with_feature_branch("DemoWebApp", "feature/demo-shop")
        item = self.ok("work-item", "add", "--source", "bot", "--ref", "retry-1", "--title", "Fix mall", "--requester", "alice")
        self.ok("work-item", "decide", item["alias"], "--decision", "accept", "--priority", "P1", "--by", "alice")
        self.ok("work-item", "start", item["alias"], "--key", "iter-retry-1", "--by", "alice")

        # Simulate a failed/manual run whose worktree was already cleaned/gone (had 0 repos initially).
        self.store().create_run(
            "run-retry-cli", kind="background", status="manual", work_item_ref=item["id"],
            error_code="no_commits", worktree=str(self.sr / "autopilot" / "worktrees" / "missing-ws"),
            start_args={"cwd": str(self.sr / "autopilot" / "worktrees" / "missing-ws"),
                        "autopilot": {"item": {"id": item["id"], "alias": item["alias"], "title": "Fix mall", "repos": []}}},
        )
        # Update in-progress work item with actual repo + branch via CLI.
        self.ok("work-item", "edit", item["alias"], "--repo", "DemoWebApp", "--branch", "feature/demo-shop", "--by", "alice")
        retry_res = self.ok("run", "retry", "run-retry-cli")
        self.assertTrue(retry_res["refreshed"])
        self.assertFalse(retry_res["resume"])
        refreshed = self.store().get_run("run-retry-cli")
        self.assertEqual(refreshed["status"], "queued")
        self.assertEqual(refreshed["start_args"]["autopilot"]["item"]["repos"], ["DemoWebApp"])
        self.assertEqual(refreshed["start_args"]["autopilot"]["item"]["branch"], "feature/demo-shop")
        self.assertTrue(refreshed["start_args"]["autopilot"]["already_linked"])


class AutoContextRepoMountingTests(PrepAndBranchBase):
    """[WI-03da4399] Auto-mount registered business repo context for 0-repo prep/repro runs."""

    def _register_repos(self, rows: list[tuple[str, str, str]]) -> None:
        reg_dir = self.repo / "project"
        reg_dir.mkdir(exist_ok=True)
        lines = [
            "# Repositories",
            "",
            "| Name | Path | Repo |",
            "| --- | --- | --- |",
        ]
        for label, rel, note in rows:
            url = f"https://gitlab.example.test/team/{Path(rel).name}.git"
            lines.append(f"| {label} | `{rel}` | [{Path(rel).name}]({url}) {note} |")
        (reg_dir / "repositories.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _init_project_git(self) -> None:
        if not (self.repo / ".git").exists():
            git("init", "-q", "-b", "main", cwd=self.repo)
        (self.repo / "PRD.md").write_text("# PRD\nWorkspace specification.\n", encoding="utf-8")
        git("add", ".", cwd=self.repo)
        git("commit", "-q", "-m", "init workspace with PRD", cwd=self.repo)
        origin = self.tmp / "workspace-origin.git"
        if not origin.exists():
            subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True, capture_output=True)
            git("remote", "add", "origin", str(origin), cwd=self.repo)
        branch_name = git("rev-parse", "--abbrev-ref", "HEAD", cwd=self.repo).stdout.strip() or "main"
        git("push", "-q", "-u", "origin", branch_name, cwd=self.repo)

    def test_project_repos_reads_registry_and_honors_clone_opt_out(self):
        repo_a, _oa, _ma, _fa = self.make_repo_with_feature_branch("service_alpha", "feature/alpha-fix")
        repo_b, _ob, _mb, _fb = self.make_repo_with_feature_branch("service_beta", "feature/beta-feature")
        self._register_repos([
            ("service_alpha", f"../{repo_a.name}", ""),
            ("service_beta", f"../{repo_b.name}", ""),
            ("skipped_repo", "../skipped_repo", "loome-clone: off"),
            ("missing_repo", "../missing_repo", ""),
        ])
        listed = delivery.project_repos(self.repo, {})
        by_name = {e["name"]: e for e in listed}
        self.assertEqual(set(by_name), {"service_alpha", "service_beta", "missing_repo"})
        self.assertTrue(by_name["service_alpha"]["available"])
        self.assertTrue(by_name["service_beta"]["available"])
        self.assertFalse(by_name["missing_repo"]["available"])

    def test_project_repos_delivery_cfg_fallback_and_clone_opt_out(self):
        repo_a, _oa, _ma, _fa = self.make_repo_with_feature_branch("service_alpha", "feature/alpha-fix")
        repo_b, _ob, _mb, _fb = self.make_repo_with_feature_branch("service_beta", "feature/beta-feature")
        delivery_cfg = {"repositories": {repo_a.name: {}, repo_b.name: {}, "missing_repo": {}}}

        # Without project/repositories.md, delivery.repositories acts as fallback for locally resolvable repos.
        fallback = delivery.project_repos(self.repo, delivery_cfg)
        self.assertEqual([e["name"] for e in fallback], ["service_alpha", "service_beta"])
        self.assertTrue(all(e["available"] for e in fallback))

        # When project/repositories.md exists and opts out all entries with loome-clone: off,
        # delivery.repositories must NOT resurrect opted-out repos or fall back.
        self._register_repos([
            ("service_alpha", f"../{repo_a.name}", "loome-clone: off"),
        ])
        self.assertEqual(delivery.project_repos(self.repo, delivery_cfg), [])

    def test_prep_auto_mounts_registered_repos_when_item_repos_empty_no_name_match(self):
        self._init_project_git()
        repo_a, _oa, _ma, feat_a = self.make_repo_with_feature_branch("service_alpha", "feature/alpha-fix")
        repo_b, _ob, _mb, feat_b = self.make_repo_with_feature_branch("service_beta", "feature/beta-feature")
        self._register_repos([
            ("service_alpha", f"../{repo_a.name}", ""),
            ("service_beta", f"../{repo_b.name}", ""),
        ])
        proj_cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        proj_cfg["delivery"]["branches"] = {
            "requirements": {
                "alpha": ["service_alpha:feature/alpha-fix", "service_beta:feature/beta-feature"],
            }
        }
        self.config_path.write_text(json.dumps(proj_cfg), encoding="utf-8")

        self.ok(
            "work-item", "add", "--source", "gitlab", "--ref", "example-org/docs-repo#101",
            "--title", "Group roster displays entries from another group",
            "--summary", "Test environment sample-tenant-1",
            "--requester", "alice", "--type", "bug",
        )
        self.set_ap_config(enabled=True, slots={"background": 2}, prep_max_context_repos=4)
        hooks = delivery.autopilot_hooks(SimpleNamespace(config=str(self.config_path), db=self.env["LOOME_DATA_DB"]))
        out = autopilot.tick(
            self.sr,
            reader=self.reader,
            launcher=self.launcher,
            sched_cfg=SCHED,
            intake_prep_pending=hooks["intake_prep_pending"],
            intake_prep_record=hooks["intake_prep_record"],
            resolve_repo=hooks["resolve_repo"],
            project_root=hooks["project_root"],
            repo_branches=hooks["repo_branches"],
            available_repos=hooks["available_repos"],
        )
        self.assertEqual(out["errors"], [])
        row = self.store().list_runs(kind="background")[0]
        ap = row["start_args"]["autopilot"]
        self.assertEqual(set(ap["context_repos"]), {"service_alpha", "service_beta"})
        wt = Path(row["worktree"])
        self.assertTrue((wt / self.repo.name / "PRD.md").is_file())
        self.assertTrue((wt / "service_alpha" / "README.md").is_file())
        self.assertTrue((wt / "service_beta" / "README.md").is_file())
        # Active requirement branches are materialized as local heads even when HEAD stays on default branch.
        self.assertEqual(
            git("rev-parse", "refs/heads/feature/alpha-fix", cwd=wt / "service_alpha").stdout.strip(),
            feat_a,
        )
        self.assertEqual(
            git("rev-parse", "refs/heads/feature/beta-feature", cwd=wt / "service_beta").stdout.strip(),
            feat_b,
        )
        self.assertEqual(len(ap["commits"]["service_alpha"]), 12)
        self.assertEqual(len(ap["commits"]["service_beta"]), 12)
        prompt = Path(row["start_args"]["prompt_file"]).read_text(encoding="utf-8")
        self.assertIn("auto-mounted from project registry", prompt)
        self.assertIn("service_alpha", prompt)
        self.assertIn("service_beta", prompt)
        self.assertIn("feature/alpha-fix", prompt)

    def test_prep_matches_repo_name_verbatim_and_skips_unrelated_and_broken_context_repo(self):
        self._init_project_git()
        repo_a, _oa, _ma, _fa = self.make_repo_with_feature_branch("service_alpha", "feature/alpha-fix")
        repo_b, _ob, _mb, _fb = self.make_repo_with_feature_branch("service_beta", "feature/beta-feature")
        # Create a broken repo (no commits / no remote branch) to verify per-repo fault isolation.
        broken = self.tmp / "broken_repo"
        broken.mkdir()
        git("init", "-q", "-b", "main", cwd=broken)
        self._register_repos([
            ("service_alpha", f"../{repo_a.name}", ""),
            ("service_beta", f"../{repo_b.name}", ""),
            ("broken_repo", "../broken_repo", ""),
        ])
        self.set_ap_config(enabled=True, slots={"background": 2}, prep_max_context_repos=4)
        hooks = delivery.autopilot_hooks(SimpleNamespace(config=str(self.config_path), db=self.env["LOOME_DATA_DB"]))

        # Case 1: Title mentions service_alpha verbatim -> only service_alpha (+ workspace) is mounted.
        item_named = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "named-1",
            "--title", "service_alpha query returns unexpected records",
            "--requester", "bob", "--type", "bug",
        )
        autopilot.tick(
            self.sr,
            reader=self.reader,
            launcher=self.launcher,
            sched_cfg=SCHED,
            intake_prep_pending=hooks["intake_prep_pending"],
            intake_prep_record=hooks["intake_prep_record"],
            resolve_repo=hooks["resolve_repo"],
            project_root=hooks["project_root"],
            repo_branches=hooks["repo_branches"],
            available_repos=hooks["available_repos"],
        )
        rows = {r["work_item_ref"]: r for r in self.store().list_runs(kind="background")}
        self.assertEqual(rows[item_named["id"]]["start_args"]["autopilot"]["context_repos"], ["service_alpha"])
        prompt = Path(rows[item_named["id"]]["start_args"]["prompt_file"]).read_text(encoding="utf-8")
        self.assertIn("matched by name in item", prompt)

        # Case 2: Unnamed item with broken_repo in registry -> broken_repo skipped with warning, healthy repos mount!
        self.set_ap_config(enabled=True, slots={"background": 4}, prep_max_context_repos=4)
        item_unnamed = self.ok(
            "work-item", "add", "--source", "gitlab", "--ref", "example-org/docs-repo#102",
            "--title", "Filter dropdown shows unexpected items", "--requester", "carol", "--type", "bug",
        )
        out2 = autopilot.tick(
            self.sr,
            reader=self.reader,
            launcher=self.launcher,
            sched_cfg=SCHED,
            intake_prep_pending=hooks["intake_prep_pending"],
            intake_prep_record=hooks["intake_prep_record"],
            resolve_repo=hooks["resolve_repo"],
            project_root=hooks["project_root"],
            repo_branches=hooks["repo_branches"],
            available_repos=hooks["available_repos"],
        )
        rows2 = {r["work_item_ref"]: r for r in self.store().list_runs(kind="background")}
        self.assertEqual(
            set(rows2[item_unnamed["id"]]["start_args"]["autopilot"]["context_repos"]),
            {"service_alpha", "service_beta"},
        )
        self.assertTrue(any("broken_repo" in w for w in out2["warnings"]))

    def test_repro_auto_mounts_registered_repos_when_item_repos_empty(self):
        self._init_project_git()
        repo_a, _oa, _ma, _fa = self.make_repo_with_feature_branch("service_alpha", "feature/alpha-fix")
        repo_b, _ob, _mb, _fb = self.make_repo_with_feature_branch("service_beta", "feature/beta-feature")
        self._register_repos([
            ("service_alpha", f"../{repo_a.name}", ""),
            ("service_beta", f"../{repo_b.name}", ""),
        ])
        self.set_ap_config(enabled=True, slots={"background": 2}, prep_max_context_repos=4)
        hooks = delivery.autopilot_hooks(SimpleNamespace(config=str(self.config_path), db=self.env["LOOME_DATA_DB"]))
        repro_items = [{
            "id": "i-repro-0",
            "alias": "IN-00000001",
            "title": "Group roster displays entries from another group",
            "type": "bug",
            "summary": "Test environment sample-tenant-1",
            "repos": [],
            "ref": "example-org/docs-repo#101",
            "basis": "b-101",
        }]
        out = autopilot.tick(
            self.sr,
            reader=self.reader,
            launcher=self.launcher,
            sched_cfg=SCHED,
            intake_repro_pending=lambda: repro_items,
            resolve_repo=hooks["resolve_repo"],
            project_root=hooks["project_root"],
            repo_branches=hooks["repo_branches"],
            available_repos=hooks["available_repos"],
        )
        self.assertEqual(out["errors"], [])
        row = self.store().list_runs(kind="background")[0]
        ap = row["start_args"]["autopilot"]
        self.assertEqual(row["task_type"], "repro")
        self.assertEqual(set(ap["context_repos"]), {"service_alpha", "service_beta"})
        wt = Path(row["worktree"])
        self.assertTrue((wt / self.repo.name / "PRD.md").is_file())
        self.assertTrue((wt / "service_alpha").is_dir())
        self.assertTrue((wt / "service_beta").is_dir())
        prompt = Path(row["start_args"]["prompt_file"]).read_text(encoding="utf-8")
        self.assertIn("Do not report `blocked`", prompt)
        self.assertIn("auto-mounted from project registry", prompt)
        self.assertIn("service_alpha", prompt)
        self.assertIn("service_beta", prompt)

    def test_repro_pending_matches_repo_names_from_ref_and_links_end_to_end(self):
        self._init_project_git()
        repo_a, _oa, _ma, _fa = self.make_repo_with_feature_branch("service_alpha", "feature/alpha-fix")
        repo_b, _ob, _mb, _fb = self.make_repo_with_feature_branch("service_beta", "feature/beta-feature")
        repo_c, _oc, _mc, _fc = self.make_repo_with_feature_branch("service_gamma", "feature/gamma-feature")
        self._register_repos([
            ("service_alpha", f"../{repo_a.name}", ""),
            ("service_beta", f"../{repo_b.name}", ""),
            ("service_gamma", f"../{repo_c.name}", ""),
        ])
        bug = self.ok(
            "work-item", "add", "--source", "gitlab",
            "--ref", "team/service_alpha#42",
            "--link", "https://gitlab.example.test/team/service_beta/-/issues/99",
            "--title", "Unexpected empty state",
            "--requester", "alice", "--type", "bug",
        )
        self.set_ap_config(enabled=True, slots={"background": 2}, prep_max_context_repos=4)
        hooks = delivery.autopilot_hooks(SimpleNamespace(config=str(self.config_path), db=self.env["LOOME_DATA_DB"]))
        out = autopilot.tick(
            self.sr,
            reader=self.reader,
            launcher=self.launcher,
            sched_cfg=SCHED,
            intake_repro_pending=hooks["intake_repro_pending"],
            resolve_repo=hooks["resolve_repo"],
            project_root=hooks["project_root"],
            repo_branches=hooks["repo_branches"],
            available_repos=hooks["available_repos"],
        )
        self.assertEqual(out["errors"], [])
        row = self.store().list_runs(kind="background")[0]
        self.assertEqual(row["work_item_ref"], bug["id"])
        self.assertEqual(row["task_type"], "repro")
        ap = row["start_args"]["autopilot"]
        self.assertEqual(set(ap["context_repos"]), {"service_alpha", "service_beta"})
        wt = Path(row["worktree"])
        self.assertTrue((wt / self.repo.name / "PRD.md").is_file())
        self.assertTrue((wt / "service_alpha").is_dir())
        self.assertTrue((wt / "service_beta").is_dir())
        self.assertFalse((wt / "service_gamma").exists())
        prompt = Path(row["start_args"]["prompt_file"]).read_text(encoding="utf-8")
        self.assertIn("matched by name in item", prompt)
        self.assertIn("Not mounted (unavailable or over context cap): service_gamma", prompt)

    def test_prep_single_optional_context_repo_no_remote_branch_falls_back_to_plain_workspace(self):
        # project_root has no .git, and the single registered context repo has no remote branch.
        broken = self.tmp / "broken_single"
        broken.mkdir()
        git("init", "-q", "-b", "main", cwd=broken)
        self._register_repos([("broken_single", "../broken_single", "")])
        self.ok(
            "work-item", "add", "--source", "bot", "--ref", "single-broken-1",
            "--title", "Issue without explicit repos", "--requester", "alice", "--type", "bug",
        )
        shutil.rmtree(self.repo / ".git")
        self.assertFalse((self.repo / ".git").exists())
        self.set_ap_config(enabled=True, slots={"background": 2}, prep_max_context_repos=4)
        hooks = delivery.autopilot_hooks(SimpleNamespace(config=str(self.config_path), db=self.env["LOOME_DATA_DB"]))
        out = autopilot.tick(
            self.sr,
            reader=self.reader,
            launcher=self.launcher,
            sched_cfg=SCHED,
            intake_prep_pending=hooks["intake_prep_pending"],
            intake_prep_record=hooks["intake_prep_record"],
            resolve_repo=hooks["resolve_repo"],
            project_root=hooks["project_root"],
            repo_branches=hooks["repo_branches"],
            available_repos=hooks["available_repos"],
        )
        self.assertEqual(out["errors"], [])
        self.assertTrue(any("broken_single" in w for w in out["warnings"]))
        row = self.store().list_runs(kind="background")[0]
        self.assertTrue(row["start_args"]["plain_directory"])
        self.assertEqual(row["start_args"]["autopilot"]["context_repos"], [])
        prompt = Path(row["start_args"]["prompt_file"]).read_text(encoding="utf-8")
        self.assertIn("broken_single: not mounted (no_remote_branch)", prompt)

    def test_prep_single_optional_context_repo_fetch_failed_refunds_attempt(self):
        # project_root has no .git, so len(resolved_pairs) == 1 exercises single-entry fetch_failed isolation.
        repo_a, _oa, _ma, _fa = self.make_repo_with_feature_branch("service_alpha", "feature/alpha-fix")
        self._register_repos([("service_alpha", f"../{repo_a.name}", "")])
        item = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "single-fetch-fail-1",
            "--title", "Single repo transient fetch failure", "--requester", "alice", "--type", "bug",
        )
        shutil.rmtree(self.repo / ".git")
        self.assertFalse((self.repo / ".git").exists())
        self.set_ap_config(enabled=True, slots={"background": 2}, prep_max_context_repos=4)
        hooks = delivery.autopilot_hooks(SimpleNamespace(config=str(self.config_path), db=self.env["LOOME_DATA_DB"]))
        with mock.patch.object(autopilot, "_clone_checked", side_effect=autopilot.AutopilotError("network down", "fetch_failed")):
            out = autopilot.tick(
                self.sr,
                reader=self.reader,
                launcher=self.launcher,
                sched_cfg=SCHED,
                intake_prep_pending=hooks["intake_prep_pending"],
                intake_prep_record=hooks["intake_prep_record"],
                resolve_repo=hooks["resolve_repo"],
                project_root=hooks["project_root"],
                repo_branches=hooks["repo_branches"],
                available_repos=hooks["available_repos"],
            )
        self.assertTrue(any(s.get("item") == item["id"] and s.get("reason") == "fetch_failed" for s in out["skipped"]))
        self.assertEqual(self.store().list_runs(kind="background"), [])
        attempts_file = autopilot._prep_attempts_path(self.sr)
        attempts = json.loads(attempts_file.read_text(encoding="utf-8")) if attempts_file.is_file() else {}
        self.assertNotIn(item["id"], attempts)
        wi = self.ok("work-item", "show", item["id"])
        self.assertNotEqual(wi.get("prep_state"), "done")

    def test_repro_multi_container_partial_failure_projects_connectors_and_root_prompt(self):
        # project_root is not git; 2 context repos registered: one healthy (with connector), one broken.
        shutil.rmtree(self.repo / ".git")
        self.assertFalse((self.repo / ".git").exists())
        repo_a, _oa, _ma, _fa = self.make_repo_with_feature_branch("service_alpha", "feature/alpha-fix")
        conn_dir = repo_a / ".loome" / "config"
        conn_dir.mkdir(parents=True, exist_ok=True)
        (conn_dir / "connectors.json").write_text(
            json.dumps({"servers": {"alpha_srv": {"command": "echo", "args": ["ok"]}}}),
            encoding="utf-8",
        )
        git("add", ".loome/config/connectors.json", cwd=repo_a)
        git("commit", "-q", "-m", "add connector", cwd=repo_a)
        git("push", "-q", "origin", "HEAD", cwd=repo_a)

        broken = self.tmp / "broken_repo"
        broken.mkdir()
        git("init", "-q", "-b", "main", cwd=broken)
        self._register_repos([
            ("service_alpha", f"../{repo_a.name}", ""),
            ("broken_repo", "../broken_repo", ""),
        ])
        self.set_ap_config(enabled=True, slots={"background": 2}, prep_max_context_repos=4)
        hooks = delivery.autopilot_hooks(SimpleNamespace(config=str(self.config_path), db=self.env["LOOME_DATA_DB"]))
        repro_items = [{
            "id": "i-repro-partial",
            "alias": "IN-00000002",
            "title": "Partial failure in multi container",
            "type": "bug",
            "repos": [],
            "basis": "b-102",
        }]
        out = autopilot.tick(
            self.sr,
            reader=self.reader,
            launcher=self.launcher,
            sched_cfg=SCHED,
            intake_repro_pending=lambda: repro_items,
            resolve_repo=hooks["resolve_repo"],
            project_root=hooks["project_root"],
            repo_branches=hooks["repo_branches"],
            available_repos=hooks["available_repos"],
        )
        self.assertEqual(out["errors"], [])
        row = self.store().list_runs(kind="background")[0]
        wt = Path(row["worktree"])
        self.assertTrue(wt.name.startswith("multi-"))
        self.assertTrue((wt / ".mcp.json").is_file())
        self.assertIn("mcp_config", row["start_args"])
        prompt = Path(row["start_args"]["prompt_file"]).read_text(encoding="utf-8")
        self.assertIn("write .loome-repro.json in this workspace root", prompt)
        self.assertIn("broken_repo: not mounted (no_remote_branch)", prompt)

    def test_context_workspace_propagates_fetch_failed_and_refunds_attempt(self):
        repo_a, _oa, _ma, _fa = self.make_repo_with_feature_branch("service_alpha", "feature/alpha-fix")
        repo_b, _ob, _mb, _fb = self.make_repo_with_feature_branch("service_beta", "feature/beta-feature")
        self._register_repos([
            ("service_alpha", f"../{repo_a.name}", ""),
            ("service_beta", f"../{repo_b.name}", ""),
        ])
        item = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "fetch-fail-1",
            "--title", "Transient fetch failure test", "--requester", "alice", "--type", "bug",
        )
        self.set_ap_config(enabled=True, slots={"background": 2}, prep_max_context_repos=4)
        hooks = delivery.autopilot_hooks(SimpleNamespace(config=str(self.config_path), db=self.env["LOOME_DATA_DB"]))
        with mock.patch.object(autopilot, "_clone_checked", side_effect=autopilot.AutopilotError("network down", "fetch_failed")):
            out = autopilot.tick(
                self.sr,
                reader=self.reader,
                launcher=self.launcher,
                sched_cfg=SCHED,
                intake_prep_pending=hooks["intake_prep_pending"],
                intake_prep_record=hooks["intake_prep_record"],
                resolve_repo=hooks["resolve_repo"],
                project_root=hooks["project_root"],
                repo_branches=hooks["repo_branches"],
                available_repos=hooks["available_repos"],
            )
        self.assertTrue(any(s.get("item") == item["id"] and s.get("reason") == "fetch_failed" for s in out["skipped"]))
        self.assertEqual(self.store().list_runs(kind="background"), [])
        # Attempt was refunded so item is not marked prep_done, manual, or recorded in prep-attempts.
        attempts_file = autopilot._prep_attempts_path(self.sr)
        attempts = json.loads(attempts_file.read_text(encoding="utf-8")) if attempts_file.is_file() else {}
        self.assertNotIn(item["id"], attempts)
        wi = self.ok("work-item", "show", item["id"])
        self.assertNotEqual(wi.get("prep_state"), "done")

    def test_context_workspace_propagates_fetch_failed_with_project_git_and_refunds_attempt(self):
        self._init_project_git()
        repo_a, _oa, _ma, _fa = self.make_repo_with_feature_branch("service_alpha", "feature/alpha-fix")
        repo_b, _ob, _mb, _fb = self.make_repo_with_feature_branch("service_beta", "feature/beta-feature")
        self._register_repos([
            ("service_alpha", f"../{repo_a.name}", ""),
            ("service_beta", f"../{repo_b.name}", ""),
        ])
        item = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "fetch-fail-proj-git-1",
            "--title", "Transient fetch failure with project git", "--requester", "alice", "--type", "bug",
        )
        self.set_ap_config(enabled=True, slots={"background": 2}, prep_max_context_repos=4)
        hooks = delivery.autopilot_hooks(SimpleNamespace(config=str(self.config_path), db=self.env["LOOME_DATA_DB"]))
        real_clone = autopilot._clone_checked
        root_resolved = self.repo.resolve()

        def clone_root_only(c, real_repo, path, branch, **kwargs):
            if Path(real_repo).resolve() == root_resolved:
                return real_clone(c, real_repo, path, branch, **kwargs)
            raise autopilot.AutopilotError("network down", "fetch_failed")

        with mock.patch.object(autopilot, "_clone_checked", side_effect=clone_root_only):
            out = autopilot.tick(
                self.sr,
                reader=self.reader,
                launcher=self.launcher,
                sched_cfg=SCHED,
                intake_prep_pending=hooks["intake_prep_pending"],
                intake_prep_record=hooks["intake_prep_record"],
                resolve_repo=hooks["resolve_repo"],
                project_root=hooks["project_root"],
                repo_branches=hooks["repo_branches"],
                available_repos=hooks["available_repos"],
            )
        self.assertTrue(any(s.get("item") == item["id"] and s.get("reason") == "fetch_failed" for s in out["skipped"]))
        self.assertEqual(self.store().list_runs(kind="background"), [])
        attempts_file = autopilot._prep_attempts_path(self.sr)
        attempts = json.loads(attempts_file.read_text(encoding="utf-8")) if attempts_file.is_file() else {}
        self.assertNotIn(item["id"], attempts)
        wi = self.ok("work-item", "show", item["id"])
        self.assertNotEqual(wi.get("prep_state"), "done")
        wt_root = autopilot.ap_dir(self.sr) / "worktrees"
        leftovers = [p for p in wt_root.iterdir() if p.name != ".metadata_never_index"] if wt_root.exists() else []
        self.assertEqual(leftovers, [])

    def test_prep_max_context_repos_config_validation_and_cap(self):
        self.assertEqual(autopilot_config.DEFAULTS["prep_max_context_repos"], 8)
        for bad in (None, True, False, -1, "4", 1.5):
            cfg_path = autopilot_config.config_path(self.sr)
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text(json.dumps({"prep_max_context_repos": bad}), encoding="utf-8")
            with self.assertRaises(autopilot_config.AutopilotConfigError):
                autopilot_config.load(self.sr)

        # Valid 0 disables context auto-mounting; positive int caps mounted repos.
        self._init_project_git()
        repo_a, _oa, _ma, _fa = self.make_repo_with_feature_branch("service_alpha", "feature/alpha-fix")
        repo_b, _ob, _mb, _fb = self.make_repo_with_feature_branch("service_beta", "feature/beta-feature")
        self._register_repos([
            ("service_alpha", f"../{repo_a.name}", ""),
            ("service_beta", f"../{repo_b.name}", ""),
        ])
        hooks = delivery.autopilot_hooks(SimpleNamespace(config=str(self.config_path), db=self.env["LOOME_DATA_DB"]))

        item0 = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "cap-0",
            "--title", "Zero context cap item", "--requester", "alice", "--type", "bug",
        )
        self.set_ap_config(enabled=True, slots={"background": 4}, prep_max_context_repos=0)
        autopilot.tick(
            self.sr, reader=self.reader, launcher=self.launcher, sched_cfg=SCHED,
            intake_prep_pending=hooks["intake_prep_pending"], intake_prep_record=hooks["intake_prep_record"],
            resolve_repo=hooks["resolve_repo"], project_root=hooks["project_root"],
            repo_branches=hooks["repo_branches"], available_repos=hooks["available_repos"],
        )
        rows = {r["work_item_ref"]: r for r in self.store().list_runs(kind="background")}
        self.assertNotIn("context_repos", rows[item0["id"]]["start_args"]["autopilot"])

        item1 = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "cap-1",
            "--title", "One context cap item", "--requester", "alice", "--type", "bug",
        )
        self.set_ap_config(enabled=True, slots={"background": 4}, prep_max_context_repos=1)
        autopilot.tick(
            self.sr, reader=self.reader, launcher=self.launcher, sched_cfg=SCHED,
            intake_prep_pending=hooks["intake_prep_pending"], intake_prep_record=hooks["intake_prep_record"],
            resolve_repo=hooks["resolve_repo"], project_root=hooks["project_root"],
            repo_branches=hooks["repo_branches"], available_repos=hooks["available_repos"],
        )
        rows = {r["work_item_ref"]: r for r in self.store().list_runs(kind="background")}
        self.assertEqual(rows[item1["id"]]["start_args"]["autopilot"]["context_repos"], ["service_alpha"])
        prompt1 = Path(rows[item1["id"]]["start_args"]["prompt_file"]).read_text(encoding="utf-8")
        self.assertIn("Not mounted (unavailable or over context cap): service_beta", prompt1)


if __name__ == "__main__":
    unittest.main()
