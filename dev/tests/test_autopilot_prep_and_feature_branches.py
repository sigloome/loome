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
import intake  # noqa: E402
import intake_sync  # noqa: E402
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
            "intake", "add", "--source", "bot", "--ref", "msg-1",
            "--title", "colleague bug", "--requester", "bob", "--kind", "bug",
        )
        owner_item = self.ok(
            "intake", "add", "--source", "chat", "--ref", "msg-2",
            "--title", "owner feature", "--requester", "alice", "--kind", "feature",
        )
        # Default --view prep stays owner-only.
        owner_prep = self.ok("intake", "list", "--view", "prep")
        self.assertEqual([r["id"] for r in owner_prep], [owner_item["id"]])

        # autopilot_hooks intake_prep_pending selects BOTH colleague and owner items.
        hooks = delivery.autopilot_hooks(SimpleNamespace(config=str(self.config_path), db=self.env["LOOME_DATA_DB"]))
        pending = hooks["intake_prep_pending"]()
        self.assertEqual({r["id"] for r in pending}, {colleague["id"], owner_item["id"]})

        # Even if colleague item is prepped, --view decide and intake push remain owner-only.
        hooks["intake_prep_record"](colleague["id"], {
            "type": "bug",
            "summary": "colleague bug summary",
            "confidence": "medium",
            "digest": {"decision": "defer", "reason": "wait"},
        })
        decide = self.ok("intake", "list", "--view", "decide")
        self.assertEqual(decide, [])
        push_out = self.ok("intake", "push", "--by", "agent:prep", "--dry-run")
        self.assertEqual(push_out["pending"], 0)

    def test_wake_dropped_on_add_collect_and_edit_for_eligible_work_items(self):
        # 1. intake add (work bucket, new, unprepped) -> drops intake-prep-<id>
        item = self.ok(
            "intake", "add", "--source", "bot", "--ref", "w1",
            "--title", "needs prep", "--requester", "bob",
        )
        wake_dir = wake.wake_dir(self.sr)
        self.assertTrue((wake_dir / f"intake-prep-{item['id']}").is_file())
        wake.consume(self.sr)

        # Telemetry item does NOT drop prep wake.
        tel = self.ok(
            "intake", "add", "--source", "telemetry", "--ref", "t1",
            "--title", "tel noise", "--bucket", "telemetry",
        )
        self.assertFalse((wake_dir / f"intake-prep-{tel['id']}").exists())

        # Record fresh prep, then edit -> becomes stale -> drops wake again!
        hooks = delivery.autopilot_hooks(SimpleNamespace(config=str(self.config_path), db=self.env["LOOME_DATA_DB"]))
        hooks["intake_prep_record"](item["id"], {"type": "feature", "summary": "initial summary"})
        self.assertFalse((wake_dir / f"intake-prep-{item['id']}").exists())
        self.ok("intake", "edit", item["alias"], "--note", "extra detail", "--by", "bob")
        self.assertTrue((wake_dir / f"intake-prep-{item['id']}").is_file())
        wake.consume(self.sr)

        # intake collect event emission drops prep wake for newly collected work items.
        item2 = self.ok(
            "intake", "add", "--source", "bot", "--ref", "w2",
            "--title", "collected item", "--requester", "carol",
        )
        wake.consume(self.sr)
        delivery._emit_collected_intake_events(
            delivery.cfg.load(str(self.config_path)),
            data_mod.Data(self.env["LOOME_DATA_DB"]),
            self.sr,
            intake.Intake(data_mod.Data(self.env["LOOME_DATA_DB"]), "demo", None),
            [{"id": item2["id"], "status": item2["status"]}],
        )
        self.assertTrue((wake_dir / f"intake-prep-{item2['id']}").is_file())

    def test_new_prep_priority_concurrency_cap_and_busy_exclusion(self):
        self.set_ap_config(enabled=True, slots={"background": 4}, prep_max_concurrent=2)
        repo, _origin, _m, _f = self.make_repo_with_feature_branch("r1")
        ready_items = [{"id": "i-ready", "alias": "IN-R", "title": "ready", "kind": "feature", "summary": "s", "repos": ["r1"]}]
        repro_items = [{"id": "i-repro", "alias": "IN-B", "title": "bug", "kind": "bug", "summary": "s", "repos": ["r1"], "basis": "b1"}]
        prep_items = [
            {"id": "i-ready", "alias": "IN-R", "title": "ready", "kind": "feature", "summary": "s", "repos": ["r1"], "status": "accepted", "prep_kind": "feature", "basis": "p0"},
            {"id": "i-p1", "alias": "IN-1", "title": "p1", "kind": "feature", "summary": "s1", "repos": ["r1"], "status": "new", "prep_kind": "feature", "basis": "p1"},
            {"id": "i-p2", "alias": "IN-2", "title": "p2", "kind": "bug", "summary": "s2", "repos": [], "status": "new", "prep_kind": "bug", "basis": "p2"},
            {"id": "i-p3", "alias": "IN-3", "title": "p3", "kind": "chore", "summary": "s3", "repos": ["missing"], "status": "new", "prep_kind": "digest_only", "basis": "p3"},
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
        rows = {r["intake_ref"]: r for r in self.store().list_runs(kind="background")}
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
            "intake", "add", "--source", "bot", "--ref", "colleague-1",
            "--title", "Fix pagination", "--requester", "bob", "--kind", "bug",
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

        shown = self.ok("intake", "show", item["alias"])
        self.assertEqual(shown["prep_state"], "fresh")
        self.assertEqual(shown["prep"]["summary"], "Pagination skips page 2 when filter changes.")
        self.assertEqual(shown["prep"]["digest"]["decision"], "accept")
        prep_file = self.sr / shown["prep"]["path"]
        self.assertTrue(prep_file.is_file())
        self.assertIn("Offset is preserved across filter reset.", prep_file.read_text(encoding="utf-8"))

        # Landscape snapshot exposes compact prep on intake.open when fresh!
        snap = landscape.snapshot(self.sr, db=data_mod.Data(self.env["LOOME_DATA_DB"]), project="demo")
        [open_row] = snap["intake"]["open"]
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
            "run-prep-1", kind="background", status="running", intake_ref="i1", task_type="research",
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
        row2 = [r for r in self.store().list_runs(kind="background") if r["intake_ref"] == "i-other"][0]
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
            "title": "accepted item",
            "kind": "feature",
            "status": "accepted",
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
        # Path stays strictly inside research/intake/.
        self.assertTrue(data["path"].startswith("research/intake/"))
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

        # Create iteration 1.1.2 and link an intake item to it (testing ready, repro_pending, prep_pending hooks!).
        data_mod.Data(self.env["LOOME_DATA_DB"]).ensure()
        self.data_cli(
            "add", "iteration", "--data", "-", "--key", "1.1.2",
            stdin=json.dumps({"title": "Course Mall", "status": "in_progress", "legacy": ["1.1.2"]}),
        )
        # 1) prep_pending + prep preserves item["branch"] and requirement_branches
        prep_item = self.ok(
            "intake", "add", "--source", "bot", "--ref", "linked-prep",
            "--title", "Fix card", "--requester", "bob", "--repo", "DemoWebApp",
        )
        self.ok("intake", "link", prep_item["alias"], "relates", "1.1.2")

        # 2) repro_pending (auto-start owner bug linked to 1.1.2)
        bug_item = self.ok(
            "intake", "add", "--source", "chat", "--ref", "linked-bug",
            "--title", "Mall bug", "--requester", "alice", "--kind", "bug", "--repo", "DemoWebApp",
        )
        self.ok("intake", "link", bug_item["alias"], "relates", "1.1.2")

        # 3) ready (accepted auto-start feature linked to 1.1.2)
        feat_item = self.ok(
            "intake", "add", "--source", "chat", "--ref", "linked-feat",
            "--title", "Mall feat", "--requester", "alice", "--kind", "feature", "--repo", "DemoWebApp",
        )
        self.ok("intake", "link", feat_item["alias"], "relates", "1.1.2")
        self.ok("intake", "decide", feat_item["alias"], "--decision", "accept", "--priority", "P1", "--auto-start", "--by", "alice")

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
        runs = {r["intake_ref"]: r for r in self.store().list_runs(kind="background")}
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
            {"id": "x1", "kind": "bug", "status": "new", "prep_kind": "bug"},
            "research/intake/x1/prep.md",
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
            {"id": "x2", "kind": "feature", "status": "new", "prep_kind": "feature"},
            "research/intake/x2/prep.md",
            None,
        )
        self.assertNotIn("branch", bad_branch)

        # End-to-end: 0-repo item gets prepped, discovers repos + branch, stays prep_state == "fresh".
        item = self.ok(
            "intake", "add", "--source", "bot", "--ref", "discover-1",
            "--title", "Unknown repo bug", "--requester", "bob", "--kind", "bug",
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
        shown = self.ok("intake", "show", item["alias"])
        self.assertEqual(shown["repos"], ["DemoWebApp"])
        self.assertEqual(shown["branch"], "feature/demo-shop")
        self.assertEqual(shown["prep_state"], "fresh")
        self.assertEqual(hooks["intake_prep_pending"](), [])


class AutoDedupAndLinkedContextTests(PrepAndBranchBase):
    def test_prep_pending_context_includes_active_linked_items_and_links(self):
        linked = self.ok(
            "intake", "add", "--source", "bot", "--ref", "gl-235",
            "--title", "Mall export bug", "--requester", "bob", "--kind", "bug",
            "--link", "https://gitlab.example.com/demo-org/prd-docs/-/issues/235",
        )
        self.ok("intake", "decide", linked["alias"], "--decision", "accept", "--priority", "P1",
                "--repro", "repro-1", "--by", "alice")
        self.ok("intake", "start", linked["alias"], "--key", "iter-235", "--by", "alice")

        # Completed linked item (iteration status=done) should NOT crowd active linked context.
        done_linked = self.ok(
            "intake", "add", "--source", "bot", "--ref", "gl-old",
            "--title", "Old shipped item", "--requester", "bob", "--kind", "feature",
            "--link", "https://gitlab.example.com/demo-org/prd-docs/-/issues/100",
        )
        self.ok("intake", "decide", done_linked["alias"], "--decision", "accept", "--priority", "P2", "--by", "alice")
        started_done = self.ok("intake", "start", done_linked["alias"], "--key", "iter-old", "--by", "alice")
        it_rec = data_mod.Data(self.env["LOOME_DATA_DB"]).get(started_done["iteration"]["id"])
        data_mod.Data(self.env["LOOME_DATA_DB"]).update(
            it_rec["id"], {**it_rec["data"], "status": "done"}, expect_rev=it_rec["rev"],
        )

        incoming = self.ok(
            "intake", "add", "--source", "bot", "--ref", "msg-new",
            "--title", "Another issue", "--requester", "carol", "--kind", "feature",
        )
        hooks = delivery.autopilot_hooks(SimpleNamespace(config=str(self.config_path), db=self.env["LOOME_DATA_DB"]))
        pending = {r["id"]: r for r in hooks["intake_prep_pending"]()}
        self.assertIn(incoming["id"], pending)
        open_ctx = {r["id"]: r for r in pending[incoming["id"]]["context"]["open_intake"]}
        self.assertIn(linked["id"], open_ctx)
        self.assertEqual(open_ctx[linked["id"]]["status"], "linked")
        self.assertEqual(
            open_ctx[linked["id"]]["links"],
            ["https://gitlab.example.com/demo-org/prd-docs/-/issues/235"],
        )
        self.assertNotIn(done_linked["id"], open_ctx)

    def test_structural_cross_ref_auto_dedup_url_and_alias_and_precedence(self):
        self.set_ap_config(enabled=True, slots={"background": 2})
        # 1. Closed/declined items must NEVER be canonical targets.
        declined = self.ok(
            "intake", "add", "--source", "bot", "--ref", "dec-1",
            "--title", "Declined", "--requester", "bob",
            "--link", "https://gitlab.example.com/demo-org/prd-docs/-/issues/999",
        )
        self.ok("intake", "decide", declined["alias"], "--decision", "decline", "--reason", "wontfix", "--by", "alice")

        # 2. Active linked item IN-b9ce9837 with external issue URL and explicit alias citation.
        canon_linked = self.ok(
            "intake", "add", "--source", "bot", "--ref", "gl-235",
            "--title", "PRD issue 235", "--requester", "bob", "--kind", "feature",
            "--link", "https://gitlab.example.com/demo-org/prd-docs/-/issues/235",
        )
        self.ok("intake", "decide", canon_linked["alias"], "--decision", "accept", "--priority", "P1", "--by", "alice")
        self.ok("intake", "start", canon_linked["alias"], "--key", "iter-235-a", "--by", "alice")

        # Incoming new item whose summary cites the normalized URL (trailing slash + punctuation).
        dup_url = self.ok(
            "intake", "add", "--source", "bot", "--ref", "bot-url-dup",
            "--title", "Bot duplicate via summary URL", "--requester", "carol", "--kind", "bug",
            "--summary", "See https://gitlab.example.com/demo-org/prd-docs/-/issues/235/.",
        )
        # Incoming new item whose `ref` is a canonical tracker URL matching canon_linked's `links`.
        dup_ref = self.ok(
            "intake", "add", "--source", "bot", "--ref",
            "https://gitlab.example.com/demo-org/prd-docs/-/issues/235#note_9",
            "--title", "Ref URL duplicate", "--requester", "dave", "--kind", "feature",
        )
        # Active linked item citing a new item's alias in prose MUST NOT auto-dedup it!
        prose_cited = self.ok(
            "intake", "add", "--source", "bot", "--ref", "bot-prose-only",
            "--title", "Follow-up task", "--requester", "dave", "--kind", "feature",
        )
        db = data_mod.Data(self.env["LOOME_DATA_DB"])
        rec_linked = db.get(canon_linked["id"])
        db.update(
            rec_linked["id"],
            {**rec_linked["data"], "summary": f"Related to {prose_cited['alias']}; not a duplicate of {prose_cited['alias']}"},
            expect_rev=rec_linked["rev"],
        )

        # Two new items sharing a non-tracker doc/Figma/repo URL MUST NOT auto-dedup!
        doc_url = "https://gitlab.example.com/demo-org/prd-docs/-/blob/main/followup-to-1.1.2-release.md"
        figma_url = "https://www.figma.com/design/abc123/Mall-UI"
        doc_a = self.ok(
            "intake", "add", "--source", "bot", "--ref", "doc-a",
            "--title", "Doc task A", "--requester", "bob", "--received-at", "2026-12-01T09:00:00Z",
            "--link", doc_url, "--link", figma_url,
        )
        doc_b = self.ok(
            "intake", "add", "--source", "bot", "--ref", "doc-b",
            "--title", "Doc task B", "--requester", "carol", "--received-at", "2026-12-01T09:30:00Z",
            "--summary", f"See {doc_url} and {figma_url}",
        )

        # Two new items sharing a canonical TAPD tracker URL: earlier received_at stays, later becomes duplicate.
        url_shared = "https://www.tapd.cn/12345/bugtrace/bugs/view?bug_id=500"
        early_new = self.ok(
            "intake", "add", "--source", "bot", "--ref", "early-500",
            "--title", "Early 500", "--requester", "bob", "--received-at", "2026-12-01T10:00:00Z",
            "--link", url_shared,
        )
        late_new = self.ok(
            "intake", "add", "--source", "bot", "--ref", "late-500",
            "--title", "Late 500", "--requester", "carol", "--received-at", "2026-12-01T11:00:00Z",
            "--link", "https://www.tapd.cn/12345/bugtrace/bugs/view/500",
        )
        # New item matching ONLY declined item stays new.
        not_dup = self.ok(
            "intake", "add", "--source", "bot", "--ref", "fresh-999",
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

        self.assertEqual(self.ok("intake", "show", dup_url["alias"])["status"], "duplicate")
        self.assertEqual(self.ok("intake", "show", dup_url["alias"])["duplicate_of"], canon_linked["id"])
        self.assertEqual(self.ok("intake", "show", dup_ref["alias"])["status"], "duplicate")
        self.assertEqual(self.ok("intake", "show", dup_ref["alias"])["duplicate_of"], canon_linked["id"])
        self.assertEqual(self.ok("intake", "show", prose_cited["alias"])["status"], "new")
        self.assertEqual(self.ok("intake", "show", doc_a["alias"])["status"], "new")
        self.assertEqual(self.ok("intake", "show", doc_b["alias"])["status"], "new")
        self.assertEqual(self.ok("intake", "show", early_new["alias"])["status"], "new")
        self.assertEqual(self.ok("intake", "show", late_new["alias"])["status"], "duplicate")
        self.assertEqual(self.ok("intake", "show", late_new["alias"])["duplicate_of"], early_new["id"])
        self.assertEqual(self.ok("intake", "show", not_dup["alias"])["status"], "new")

        # Linked item merged reports from duplicates and early dedup prevented prep runs on dup_*!
        canon_shown = self.ok("intake", "show", canon_linked["alias"])
        merged_ids = {m["intake"] for m in canon_shown["merged"]}
        self.assertEqual(merged_ids, {dup_url["id"], dup_ref["id"]})
        self.assertEqual({d["id"] for d in out["auto_deduped"]}, {dup_url["id"], dup_ref["id"], late_new["id"]})
        launched_refs = {r["intake_ref"] for r in self.store().list_runs(kind="background")}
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
            "intake", "add", "--source", "bot", "--ref", "canon-1",
            "--title", "Canonical issue", "--requester", "alice", "--kind", "feature",
        )
        self.ok("intake", "decide", canon["alias"], "--decision", "accept", "--priority", "P1", "--by", "alice")
        self.ok("intake", "start", canon["alias"], "--key", "iter-canon-1", "--by", "alice")

        hi_item = self.ok(
            "intake", "add", "--source", "bot", "--ref", "hi-dup-1",
            "--title", "Same issue worded differently", "--requester", "bob", "--kind", "feature",
        )
        med_item = self.ok(
            "intake", "add", "--source", "bot", "--ref", "med-dup-1",
            "--title", "Maybe duplicate", "--requester", "carol", "--kind", "feature",
        )
        hooks = delivery.autopilot_hooks(SimpleNamespace(config=str(self.config_path), db=self.env["LOOME_DATA_DB"]))
        # Record prep on canon? canon is linked, not in prep_pending. Start prep runs on hi_item and med_item.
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
        rows = {r["intake_ref"]: r for r in self.store().list_runs(kind="background")}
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
        hi_shown = self.ok("intake", "show", hi_item["alias"])
        self.assertEqual(hi_shown["status"], "duplicate")
        self.assertEqual(hi_shown["duplicate_of"], canon["id"])
        # Medium confidence stays `new` for human triage.
        med_shown = self.ok("intake", "show", med_item["alias"])
        self.assertEqual(med_shown["status"], "new")
        canon_shown = self.ok("intake", "show", canon["alias"])
        self.assertTrue(any(rep.get("ref") == "hi-dup-1" for rep in canon_shown["reports"]))
        self.assertEqual(hitl.list_items(self.sr, status="open", include_notices=False), [])
        notices = [i for i in hitl.list_items(self.sr, status="open", include_notices=True) if hitl.is_notice(i)]
        self.assertEqual(len(notices), 1)
        self.assertIn(hi_item["alias"], notices[0]["title"])

    def test_linked_intake_edit_and_cli_run_retry_refreshes_repos_and_branch(self):
        repo, _origin, _m, _f = self.make_repo_with_feature_branch("DemoWebApp", "feature/demo-shop")
        item = self.ok("intake", "add", "--source", "bot", "--ref", "retry-1", "--title", "Fix mall", "--requester", "alice")
        self.ok("intake", "decide", item["alias"], "--decision", "accept", "--priority", "P1", "--by", "alice")
        self.ok("intake", "start", item["alias"], "--key", "iter-retry-1", "--by", "alice")

        # Simulate a failed/manual run whose worktree was already cleaned/gone (had 0 repos initially).
        self.store().create_run(
            "run-retry-cli", kind="background", status="manual", intake_ref=item["id"],
            error_code="no_commits", worktree=str(self.sr / "autopilot" / "worktrees" / "missing-ws"),
            start_args={"cwd": str(self.sr / "autopilot" / "worktrees" / "missing-ws"),
                        "autopilot": {"item": {"id": item["id"], "alias": item["alias"], "title": "Fix mall", "repos": []}}},
        )
        # Update linked intake item with actual repo + branch via CLI.
        self.ok("intake", "edit", item["alias"], "--repo", "DemoWebApp", "--branch", "feature/demo-shop", "--by", "alice")
        retry_res = self.ok("run", "retry", "run-retry-cli")
        self.assertTrue(retry_res["refreshed"])
        self.assertFalse(retry_res["resume"])
        refreshed = self.store().get_run("run-retry-cli")
        self.assertEqual(refreshed["status"], "queued")
        self.assertEqual(refreshed["start_args"]["autopilot"]["item"]["repos"], ["DemoWebApp"])
        self.assertEqual(refreshed["start_args"]["autopilot"]["item"]["branch"], "feature/demo-shop")
        self.assertTrue(refreshed["start_args"]["autopilot"]["already_linked"])


if __name__ == "__main__":
    unittest.main()
