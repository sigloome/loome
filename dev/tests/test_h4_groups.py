"""Tests for H4 acceptance aggregation by root work item and batch accept (WI-bc9a714d, D-64f9fa9e).

Uses an isolated temp HOME, state root, RunStore, and subprocess CLI calls.
"""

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
DELIVERY = REPO / "core" / "delivery-workflow" / "delivery.py"
QUESTIONS_JS = REPO / "adapters" / "orca" / "workbench-plugin" / "src" / "wb" / "questions.js"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))

import acceptance  # noqa: E402
import dashboard  # noqa: E402
import landscape  # noqa: E402
import workbench_server  # noqa: E402
from core.handoff import hitl  # noqa: E402
from core.workflow.run_store import RunStore, default_db_path  # noqa: E402


class H4GroupingUnitTests(unittest.TestCase):
    def test_groups_by_root_dedups_stale_and_rolls_up_status(self):
        work_items = [
            {"id": "wi-root", "alias": "WI-ROOT", "title": "Big Parent Issue", "status": "in_progress", "repos": ["repo-a", "repo-b"]},
            {"id": "wi-mid", "alias": "WI-MID", "parent": "wi-root", "title": "Middle Task", "status": "in_progress", "repos": ["repo-a"]},
            {"id": "wi-c1", "alias": "WI-C1", "parent": "wi-mid", "title": "Child 1", "status": "verifying", "repos": ["repo-a"]},
            {"id": "wi-c2", "alias": "WI-C2", "parent": "wi-root", "title": "Child 2", "status": "verifying", "repos": ["repo-b"]},
            {"id": "wi-other", "alias": "WI-OTHER", "title": "Unrelated Issue", "status": "verifying", "repos": ["repo-c"]},
        ]
        runs = {
            "r-c1-old": {"run_id": "r-c1-old", "work_item_ref": "WI-C1", "branch": "feat/c1-v1"},
            "r-c1-new": {"run_id": "r-c1-new", "work_item_ref": "WI-C1", "branch": "feat/c1-v2", "test_status": "pass", "review_status": "pass"},
            "r-c2": {"run_id": "r-c2", "work_item_ref": "WI-C2", "branch": "feat/c2", "test_status": "fail", "review_status": "pass"},
            "r-other": {"run_id": "r-other", "work_item_ref": "WI-OTHER", "branch": "feat/other"},
        }
        hitl_items = [
            {
                "id": "H-c1old", "hitl_type": "acceptance_release", "gate": "H4", "status": "open",
                "title": "Branch ready for WI-C1", "choices": ["accept", "rework"],
                "origin": {"kind": "run", "mode": "question", "run_id": "r-c1-old"},
                "created_at": "2026-12-24T01:00:00Z", "updated_at": "2026-12-24T01:00:00Z",
            },
            {
                "id": "H-c1new", "hitl_type": "acceptance_release", "gate": "H4", "status": "open",
                "title": "Branch ready for WI-C1", "choices": ["accept", "rework"],
                "origin": {"kind": "run", "mode": "question", "run_id": "r-c1-new"},
                "created_at": "2026-12-24T02:00:00Z", "updated_at": "2026-12-24T02:00:00Z",
            },
            {
                "id": "H-c2", "hitl_type": "acceptance_release", "gate": "H4", "status": "open",
                "title": "Branch ready for WI-C2", "choices": ["accept", "rework"],
                "origin": {"kind": "run", "mode": "question", "run_id": "r-c2"},
                "created_at": "2026-12-24T02:30:00Z", "updated_at": "2026-12-24T02:30:00Z",
            },
            {
                "id": "H-other", "hitl_type": "acceptance_release", "gate": "H4", "status": "open",
                "title": "Branch ready for WI-OTHER", "choices": ["accept", "rework"],
                "origin": {"kind": "run", "mode": "question", "run_id": "r-other"},
                "created_at": "2026-12-24T00:30:00Z", "updated_at": "2026-12-24T00:30:00Z",
            },
            {
                "id": "H-h6", "hitl_type": "permission_admin", "gate": "GATE", "status": "open",
                "title": "Denied request", "choices": ["do not"],
                "origin": {"kind": "run", "mode": "question", "run_id": "r-c2"},
                "created_at": "2026-12-24T02:40:00Z",
            },
        ]

        groups = acceptance.group_h4_items(hitl_items, runs, work_items)
        self.assertEqual(len(groups), 2)

        root_grp = acceptance.find_h4_group(groups, "WI-ROOT")
        self.assertIsNotNone(root_grp)
        self.assertEqual(root_grp["root_work_item"]["title"], "Big Parent Issue")
        self.assertEqual(root_grp["item_ids"], ["H-c1new", "H-c2"])
        self.assertEqual(root_grp["superseded_ids"], ["H-c1old"])
        self.assertEqual(root_grp["summary"]["total_active"], 2)
        self.assertEqual(root_grp["summary"]["total_superseded"], 1)
        self.assertEqual(root_grp["summary"]["tests"], "fail")
        self.assertEqual(root_grp["summary"]["review"], "pass")
        self.assertEqual({b["branch"] for b in root_grp["branches"]}, {"feat/c1-v2", "feat/c2"})

        # Lookup by child ref, superseded item id, and active item id all resolve to root group.
        self.assertIs(acceptance.find_h4_group(groups, "WI-C1"), root_grp)
        self.assertIs(acceptance.find_h4_group(groups, "H-c1old"), root_grp)
        self.assertIs(acceptance.find_h4_group(groups, "H-c2"), root_grp)

    def test_parent_cycle_terminates_cleanly(self):
        work_items = [
            {"id": "wi-a", "alias": "WI-A", "parent": "wi-b", "title": "A"},
            {"id": "wi-b", "alias": "WI-B", "parent": "wi-a", "title": "B"},
        ]
        runs = {"r-a": {"run_id": "r-a", "work_item_ref": "WI-A", "branch": "feat/a"}}
        items = [
            {
                "id": "H-aaaa", "hitl_type": "acceptance_release", "gate": "H4", "status": "open",
                "title": "Branch ready", "choices": ["accept", "rework"],
                "origin": {"kind": "run", "mode": "question", "run_id": "r-a"},
                "created_at": "2026-12-24T01:00:00Z",
            }
        ]
        groups = acceptance.group_h4_items(items, runs, work_items)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["item_ids"], ["H-aaaa"])


class H4CliAndDashboardTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.sr = self.tmp / "state"
        self.sr.mkdir()
        self.db_path = self.tmp / "store.db"
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "LOOME_STATE_ROOT": str(self.sr),
        }

    def run_cli(self, *args: str) -> tuple[int, dict]:
        proc = subprocess.run(
            [sys.executable, "-B", str(DELIVERY), *args],
            capture_output=True, text=True, env=self.env, cwd=str(self.tmp),
        )
        self.assertTrue(proc.stdout.strip(), proc.stderr[-1500:])
        return proc.returncode, json.loads(proc.stdout)

    def _seed_store_and_runs(self):
        data_cli = REPO / "core" / "store" / "loome_data.py"
        init_res = subprocess.run(
            [sys.executable, "-B", str(data_cli), "--db", str(self.db_path), "init"],
            capture_output=True, text=True, env=self.env,
        )
        self.assertEqual(init_res.returncode, 0, init_res.stderr + init_res.stdout)

        def put(title: str, parent: str | None = None, repos: list[str] | None = None):
            payload = {"title": title, "status": "in_progress", "type": "feature", "repos": repos or ["loome"]}
            if parent:
                payload["parent"] = parent
            cmd = [sys.executable, "-B", str(data_cli), "--db", str(self.db_path),
                   "add", "work_item", "--data", json.dumps(payload)]
            res = subprocess.run(cmd, capture_output=True, text=True, env=self.env)
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            d = json.loads(res.stdout)["data"]["record"]
            return d["id"], d.get("alias") or d["id"]

        root_id, root_ref = put("Parent Epic Delivery", repos=["repo-a", "repo-b"])
        sub1_id, sub1_ref = put("Subtask 1", parent=root_id, repos=["repo-a"])
        sub2_id, sub2_ref = put("Subtask 2", parent=root_id, repos=["repo-b"])

        store = RunStore(default_db_path(self.sr))
        for rid, wi_ref, branch in (
            ("run-sub1-v1", sub1_ref, "feat/sub1-v1"),
            ("run-sub1-v2", sub1_ref, "feat/sub1-v2"),
            ("run-sub2", sub2_ref, "feat/sub2"),
        ):
            store.create_run(
                run_id=rid, kind="background", work_item_ref=wi_ref, host="stub",
                status="ready", branch=branch,
            )

        h1_old = hitl.open_item(
            self.sr, hitl_type="acceptance_release", title=f"Branch ready for {sub1_ref}",
            choices=["accept", "rework"], gate="H4",
            origin={"kind": "run", "mode": "question", "run_id": "run-sub1-v1"},
            now=dt.datetime(2026, 12, 24, 1, 0, 0, tzinfo=dt.timezone.utc),
        )
        h1_new = hitl.open_item(
            self.sr, hitl_type="acceptance_release", title=f"Branch ready for {sub1_ref}",
            choices=["accept", "rework"], gate="H4",
            origin={"kind": "run", "mode": "question", "run_id": "run-sub1-v2"},
            now=dt.datetime(2026, 12, 24, 2, 0, 0, tzinfo=dt.timezone.utc),
        )
        h2 = hitl.open_item(
            self.sr, hitl_type="acceptance_release", title=f"Branch ready for {sub2_ref}",
            choices=["accept", "rework"], gate="H4",
            origin={"kind": "run", "mode": "question", "run_id": "run-sub2"},
            now=dt.datetime(2026, 12, 24, 2, 30, 0, tzinfo=dt.timezone.utc),
        )
        return root_id, root_ref, h1_old, h1_new, h2

    def test_cli_list_grouped_and_batch_accept_closes_superseded(self):
        root_id, root_ref, h1_old, h1_new, h2 = self._seed_store_and_runs()

        code, out = self.run_cli("--db", str(self.db_path), "hitl", "list", "--grouped")
        self.assertEqual(code, 0)
        data = out["data"]
        self.assertEqual({i["id"] for i in data["items"]}, {h1_new["id"], h2["id"]})
        self.assertEqual(len(data["h4_groups"]), 1)
        grp = data["h4_groups"][0]
        self.assertEqual(grp["root_work_item"]["id"], root_id)
        self.assertEqual(grp["superseded_ids"], [h1_old["id"]])

        # Batch accept via root ref
        code, ans = self.run_cli(
            "--db", str(self.db_path), "hitl", "answer", root_ref, "accept", "--group", "--by", "owner"
        )
        self.assertEqual(code, 0)
        self.assertEqual({a["id"] for a in ans["data"]["answered"]}, {h1_new["id"], h2["id"]})
        self.assertEqual(ans["data"]["superseded_closed"], [h1_old["id"]])
        self.assertEqual(ans["data"]["errors"], [])

        # All three H4 items are closed; stale one has close_reason=superseded
        self.assertEqual(hitl.get(self.sr, h1_old["id"])["close_reason"], "superseded")
        self.assertEqual(hitl.get(self.sr, h1_new["id"])["answer"], "accept")
        self.assertEqual(hitl.get(self.sr, h2["id"])["answer"], "accept")

    def test_cli_single_child_rework_leaves_sibling_open(self):
        _root_id, _root_ref, h1_old, h1_new, h2 = self._seed_store_and_runs()
        code, ans = self.run_cli(
            "--db", str(self.db_path), "hitl", "answer", h2["id"], "rework",
            "--text", "fix typo", "--by", "owner"
        )
        self.assertEqual(code, 0)
        self.assertEqual(ans["data"]["item"]["answer"], "rework")
        self.assertEqual(hitl.get(self.sr, h1_new["id"])["status"], "open")
        self.assertEqual(hitl.get(self.sr, h1_old["id"])["status"], "open")

    def test_workbench_server_action_command_and_dashboard_projection(self):
        cmd = workbench_server.build_action_command({
            "action": "hitl_answer_group",
            "group_key": "WI-BIG",
            "choice": "accept",
            "text": "looks good",
        })
        self.assertEqual(
            cmd,
            ["hitl", "answer", "WI-BIG", "accept", "--group", "--by=workbench-ui", "--text=looks good"],
        )
        self.assertIn("hitl_answer_group", workbench_server.INDEX_HTML)
        self.assertIn("data-h4-group", workbench_server.INDEX_HTML)

        snap = {
            "generated_at": "2026-12-24T03:00:00Z",
            "enabled": True,
            "admission": {"admit": True, "reasons": []},
            "slots": {},
            "runs": {},
            "hitl": [],
            "h4_groups": [{"group_key": "WI-BIG", "root_work_item": {"ref": "WI-BIG", "title": "Big"}, "items": []}],
            "notices": [],
            "work_items": {"open": []},
            "session_work_items": [],
            "worktrees": [],
            "warnings": [],
        }
        vm = dashboard.from_snapshot(snap, self.sr)
        self.assertEqual(len(vm["h4_groups"]), 1)
        self.assertEqual(vm["h4_groups"][0]["group_key"], "WI-BIG")


class H4QuestionsJsParityTests(unittest.TestCase):
    def test_questions_js_aggregates_and_dedups_h4(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        script = f"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync({json.dumps(str(QUESTIONS_JS))}, 'utf8');
const sandbox = {{
  location: {{ search: '' }},
  sessionStorage: {{ getItem: () => null, setItem: () => {{}} }},
  localStorage: {{ getItem: () => null, setItem: () => {{}} }},
  document: {{
    createElement: () => ({{ addEventListener() {{}}, setAttribute() {{}}, append() {{}} }}),
    createTextNode: s => s,
    body: {{ append() {{}} }},
  }},
  window: {{ addEventListener() {{}} }},
  setTimeout, clearTimeout, setInterval: () => 0, clearInterval: () => {{}}, Date, Math, JSON, Object, Array, Map, Set, String, Number, RegExp, console,
}};
sandbox.window.window = sandbox.window;
vm.runInNewContext(code, sandbox);
const sample = {{
  questions: [
    {{ id: 'H-old1', status: 'open', hitl_type: 'acceptance_release', gate: 'H4', title: 'Branch ready for WI-C1', choices: ['accept', 'rework'], origin: {{ kind: 'run', mode: 'question', run_id: 'r1-old' }}, created_at: '2026-12-24T01:00:00Z' }},
    {{ id: 'H-new1', status: 'open', hitl_type: 'acceptance_release', gate: 'H4', title: 'Branch ready for WI-C1', choices: ['accept', 'rework'], origin: {{ kind: 'run', mode: 'question', run_id: 'r1-new' }}, created_at: '2026-12-24T02:00:00Z', outcome: {{ test_status: 'pass', review_status: 'pass' }} }},
    {{ id: 'H-sub2', status: 'open', hitl_type: 'acceptance_release', gate: 'H4', title: 'Branch ready for WI-C2', choices: ['accept', 'rework'], origin: {{ kind: 'run', mode: 'question', run_id: 'r2' }}, created_at: '2026-12-24T02:30:00Z', outcome: {{ test_status: 'fail', review_status: 'pass' }} }},
  ],
  loome: {{
    runs: {{ ready: [
      {{ run_id: 'r1-old', work_item_ref: 'WI-C1', branch: 'feat/c1-old' }},
      {{ run_id: 'r1-new', work_item_ref: 'WI-C1', branch: 'feat/c1-new' }},
      {{ run_id: 'r2', work_item_ref: 'WI-C2', branch: 'feat/c2' }},
    ] }},
    work_items: {{ open: [
      {{ id: 'wi-root', alias: 'WI-ROOT', title: 'Root Epic', repos: ['r-a', 'r-b'] }},
      {{ id: 'wi-c1', alias: 'WI-C1', parent: 'wi-root', title: 'Child 1', repos: ['r-a'] }},
      {{ id: 'wi-c2', alias: 'WI-C2', parent: 'wi-root', title: 'Child 2', repos: ['r-b'] }},
    ] }},
  }},
}};
const norm = sandbox.window.WBQuestions.normalize(sample);
const groups = sandbox.window.WBQuestions.groupH4(sample);
console.log(JSON.stringify({{ normIds: norm.map(q => q.id), groups }}));
"""
        proc = subprocess.run([node, "-e", script], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = json.loads(proc.stdout)
        self.assertEqual(set(res["normIds"]), {"H-new1", "H-sub2"})
        self.assertEqual(len(res["groups"]), 1)
        g = res["groups"][0]
        self.assertEqual(g["root_work_item"]["title"], "Root Epic")
        self.assertEqual(g["superseded_ids"], ["H-old1"])
        self.assertEqual(g["summary"]["total_active"], 2)
        self.assertEqual(g["summary"]["total_superseded"], 1)
        self.assertEqual(g["summary"]["tests"], "fail")
        self.assertEqual(g["summary"]["review"], "pass")
        self.assertEqual(set(g["branches"]), {"feat/c1-new", "feat/c2"})


if __name__ == "__main__":
    unittest.main()
