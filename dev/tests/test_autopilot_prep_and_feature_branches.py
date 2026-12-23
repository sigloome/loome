"""Unit tests for automatic intake preprocessing (AC1) and feature-branch preservation (AC2)."""

from __future__ import annotations

import datetime as dt
import json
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

        # Next tick with same basis does NOT re-run prep.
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


if __name__ == "__main__":
    unittest.main()
