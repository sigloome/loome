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
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DELIVERY = REPO / "core" / "delivery-workflow" / "delivery.py"
QUESTIONS_JS = REPO / "adapters" / "orca" / "workbench-plugin" / "src" / "wb" / "questions.js"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))

import acceptance  # noqa: E402
import dashboard  # noqa: E402
import data as data_mod  # noqa: E402
import landscape  # noqa: E402
import workbench_server  # noqa: E402
from core.handoff import hitl  # noqa: E402
from core.workflow.run_store import RunStore, default_db_path  # noqa: E402



from _legacy_hitl_helper import open_legacy_hitl as _open_legacy_hitl

class H4GroupingUnitTests(unittest.TestCase):
    def test_groups_by_root_dedups_stale_and_rolls_up_real_status(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "store.db"
            data_cli = REPO / "core" / "store" / "loome_data.py"
            init_res = subprocess.run(
                [sys.executable, "-B", str(data_cli), "--db", str(db_path), "init"],
                capture_output=True, text=True,
            )
            self.assertEqual(init_res.returncode, 0, init_res.stderr + init_res.stdout)
            db = data_mod.Data(db_path)
            root = db.add("work_item", {
                "title": "Big Parent Issue", "status": "in_progress", "type": "feature", "repos": ["repo-a", "repo-b"],
            })["record"]
            mid = db.add("work_item", {
                "title": "Middle Task", "status": "in_progress", "type": "feature", "parent": root["id"], "repos": ["repo-a"],
            })["record"]
            c1 = db.add("work_item", {
                "title": "Child 1", "status": "verifying", "type": "feature", "parent": mid["id"], "repos": ["repo-a"],
            })["record"]
            c2 = db.add("work_item", {
                "title": "Child 2", "status": "verifying", "type": "feature", "parent": root["id"], "repos": ["repo-b"],
            })["record"]
            other = db.add("work_item", {
                "title": "Unrelated Issue", "status": "verifying", "type": "feature", "repos": ["repo-c"],
            })["record"]
            db.add("testrun", {
                "title": "unit tests of repo-a: passed",
                "repo": "repo-a", "mode": "unit", "outcome": "passed", "verifies": [c1["alias"]],
                "at": "2026-12-24T01:50:00Z",
            })
            db.add("testrun", {
                "title": "unit tests of repo-b: failed",
                "repo": "repo-b", "mode": "unit", "outcome": "failed", "verifies": [c2["alias"]],
                "at": "2026-12-24T02:20:00Z",
            })

            runs = {
                "r-c1-old": {"run_id": "r-c1-old", "work_item_ref": c1["alias"], "branch": "feat/c1-v1"},
                "r-c1-new": {
                    "run_id": "r-c1-new", "work_item_ref": c1["alias"], "branch": "feat/c1-v2",
                    "start_args": json.dumps({"autopilot": {"accepted": "agent"}}),
                },
                "r-c2": {
                    "run_id": "r-c2", "work_item_ref": c2["alias"], "branch": "feat/c2",
                    "start_args": {"autopilot": {"accepted": "agent"}},
                },
                "r-other": {"run_id": "r-other", "work_item_ref": other["alias"], "branch": "feat/other"},
            }
            hitl_items = [
                {
                    "id": "H-c1old", "hitl_type": "acceptance_release", "gate": "H4", "status": "open",
                    "title": f"Branch ready for {c1['alias']}", "choices": ["accept", "rework"],
                    "origin": {"kind": "run", "mode": "question", "run_id": "r-c1-old"},
                    "created_at": "2026-12-24T01:00:00Z", "updated_at": "2026-12-24T01:00:00Z",
                },
                {
                    "id": "H-c1new", "hitl_type": "acceptance_release", "gate": "H4", "status": "open",
                    "title": f"Branch ready for {c1['alias']}", "choices": ["accept", "rework"],
                    "origin": {"kind": "run", "mode": "question", "run_id": "r-c1-new"},
                    "created_at": "2026-12-24T02:00:00Z", "updated_at": "2026-12-24T02:00:00Z",
                },
                {
                    "id": "H-c2", "hitl_type": "acceptance_release", "gate": "H4", "status": "open",
                    "title": f"Branch ready for {c2['alias']}", "choices": ["accept", "rework"],
                    "origin": {"kind": "run", "mode": "question", "run_id": "r-c2"},
                    "created_at": "2026-12-24T02:30:00Z", "updated_at": "2026-12-24T02:30:00Z",
                },
                {
                    "id": "H-other", "hitl_type": "acceptance_release", "gate": "H4", "status": "open",
                    "title": f"Branch ready for {other['alias']}", "choices": ["accept", "rework"],
                    "origin": {"kind": "run", "mode": "question", "run_id": "r-other"},
                    "created_at": "2026-12-24T00:30:00Z", "updated_at": "2026-12-24T00:30:00Z",
                },
                {
                    "id": "H-hard", "hitl_type": "permission_admin", "gate": "H4", "hard_gate": True, "status": "open",
                    "title": "Hard gate item", "choices": ["do not"],
                    "origin": {"kind": "run", "mode": "question", "run_id": "r-c2"},
                    "created_at": "2026-12-24T02:40:00Z",
                },
            ]

            groups = acceptance.group_h4_items(hitl_items, runs, db.q(kind="work_item"), db=db)
            self.assertEqual(len(groups), 2)

            root_grp = acceptance.find_h4_group(groups, root["alias"])
            self.assertIsNotNone(root_grp)
            self.assertEqual(root_grp["root_work_item"]["title"], "Big Parent Issue")
            self.assertEqual(root_grp["item_ids"], ["H-c1new", "H-c2"])
            self.assertEqual(root_grp["superseded_ids"], ["H-c1old"])
            self.assertEqual(root_grp["summary"]["total_active"], 2)
            self.assertEqual(root_grp["summary"]["total_superseded"], 1)
            self.assertEqual(root_grp["summary"]["tests"], "fail")
            self.assertEqual(root_grp["summary"]["review"], "pass")
            self.assertEqual({b["branch"] for b in root_grp["branches"]}, {"feat/c1-v2", "feat/c2"})

            # Lookup by child id/alias, superseded item id, and active item id all resolve to root group.
            self.assertIs(acceptance.find_h4_group(groups, c1["id"]), root_grp)
            self.assertIs(acceptance.find_h4_group(groups, c1["alias"]), root_grp)
            self.assertIs(acceptance.find_h4_group(groups, "H-c1old"), root_grp)
            self.assertIs(acceptance.find_h4_group(groups, "H-c2"), root_grp)

    def test_find_h4_group_matches_number_alias_full_number_and_id(self):
        work_items = [
            {"id": "wi-r", "alias": "WI-R", "number": "I-100", "full_number": "PROJ-I-100", "title": "Root"},
            {"id": "wi-c", "alias": "WI-C", "number": "I-101", "full_number": "PROJ-I-101", "parent": "wi-r", "title": "Child"},
        ]
        runs = {"r-1": {"run_id": "r-1", "work_item_ref": "I-101", "branch": "feat/101"}}
        items = [{
            "id": "H-num1", "hitl_type": "acceptance_release", "gate": "H4", "status": "open",
            "title": "Ready", "choices": ["accept", "rework"],
            "origin": {"kind": "run", "mode": "question", "run_id": "r-1"},
            "created_at": "2026-12-24T01:00:00Z",
        }]
        groups = acceptance.group_h4_items(items, runs, work_items)
        self.assertEqual(len(groups), 1)
        for ident in ("wi-r", "WI-R", "I-100", "PROJ-I-100", "wi-c", "WI-C", "I-101", "PROJ-I-101"):
            self.assertIsNotNone(acceptance.find_h4_group(groups, ident), f"failed to match {ident}")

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

    def test_aggregate_status_never_drops_unknown_before_pass(self):
        self.assertEqual(acceptance._aggregate_status(["pass", "pass"]), "pass")
        self.assertEqual(acceptance._aggregate_status(["pass", "unknown"]), "partial")
        self.assertEqual(acceptance._aggregate_status(["unknown", "unknown"]), "unknown")
        self.assertEqual(acceptance._aggregate_status(["pass", "pending"]), "pending")
        self.assertEqual(acceptance._aggregate_status(["pass", "fail"]), "fail")
        self.assertEqual(acceptance._aggregate_status([]), "unknown")

    def test_group_h4_items_skips_db_when_no_open_h4_items(self):
        class SpyDb:
            def __init__(self):
                self.calls = 0

            def q(self, **kwargs):
                self.calls += 1
                return []

        spy = SpyDb()
        non_h4 = [
            {
                "id": "H-h6", "hitl_type": "run_stopped", "gate": "H6", "status": "open",
                "choices": ["continue"], "origin": {"kind": "run", "run_id": "r1"},
            },
            {
                "id": "H-closed", "hitl_type": "acceptance_release", "gate": "H4", "status": "closed",
                "choices": ["accept", "rework"], "origin": {"kind": "run", "run_id": "r2"},
            },
        ]
        self.assertEqual(acceptance.group_h4_items(non_h4, {}, [], db=spy), [])
        self.assertEqual(spy.calls, 0)

    def test_extract_review_status_reads_persisted_verdict_and_rejects_traversal(self):
        with tempfile.TemporaryDirectory() as td:
            sr = Path(td) / "state"
            rev_dir = sr / "local" / "autopilot" / "reviews"
            rev_dir.mkdir(parents=True)
            (rev_dir / "clean.json").write_text(json.dumps({"code": "clean"}), encoding="utf-8")
            (rev_dir / "must_fix.json").write_text(json.dumps({"code": "must_fix"}), encoding="utf-8")
            (rev_dir / "malformed.json").write_text(json.dumps({"code": "malformed"}), encoding="utf-8")
            (rev_dir / "mismatch.json").write_text(json.dumps({"code": "mismatch"}), encoding="utf-8")
            (rev_dir / "incomplete.json").write_text(json.dumps({"code": "incomplete"}), encoding="utf-8")
            outside = Path(td) / "outside.json"
            outside.write_text(json.dumps({"code": "clean"}), encoding="utf-8")

            r_clean = {"start_args": json.dumps({"autopilot": {"review": "local/autopilot/reviews/clean.json"}})}
            r_mf = {"start_args": json.dumps({"autopilot": {"review": "local/autopilot/reviews/must_fix.json"}})}
            r_mal = {"start_args": {"autopilot": {"review": "local/autopilot/reviews/malformed.json"}}}
            r_mis = {"start_args": {"autopilot": {"review": "local/autopilot/reviews/mismatch.json"}}}
            r_inc = {"start_args": {"autopilot": {"review": "local/autopilot/reviews/incomplete.json"}}}
            r_trav = {"start_args": {"autopilot": {"review": "../../outside.json"}}}
            r_stopped = {"start_args": {"autopilot": {"auto_continue_stopped": "max_attempts"}}}
            r_agent = {"start_args": {"autopilot": {"accepted": "agent"}}}

            self.assertEqual(acceptance._extract_review_status(r_clean, state_root=sr), "pass")
            self.assertEqual(acceptance._extract_review_status(r_mf, state_root=sr), "fail")
            # Legacy review_status stays 'fail' for ops_error while review.status / review_verdict report 'ops_error'.
            self.assertEqual(acceptance._extract_review_status(r_mal, state_root=sr), "fail")
            mal_details = acceptance._extract_review_details(r_mal, state_root=sr)
            self.assertEqual(mal_details["review_verdict"], "ops_error")
            self.assertEqual(mal_details["review"]["status"], "ops_error")
            self.assertEqual(acceptance._extract_review_status(r_mis, state_root=sr), "fail")
            self.assertEqual(acceptance._extract_review_status(r_inc, state_root=sr), "fail")
            self.assertEqual(acceptance._extract_review_status(r_trav, state_root=sr), "unknown")
            self.assertEqual(acceptance._extract_review_status(r_stopped, state_root=sr), "fail")
            self.assertEqual(acceptance._extract_review_status(r_agent, state_root=sr), "pass")

            # H4 item outcome/binding and ap.pre_review surface real review_status without overriding traversal rejection.
            h4_clean_item = {
                "id": "H-pre-clean", "hitl_type": "acceptance_release", "gate": "H4", "status": "open",
                "choices": ["accept", "rework"], "origin": {"kind": "run", "mode": "question", "run_id": "r-pre"},
                "outcome": {"review_status": "clean", "review_path": "autopilot/reviews/x.json", "review_summary": "clean"},
                "binding": {"review_status": "clean", "review_path": "autopilot/reviews/x.json"},
                "created_at": "2026-12-29T01:00:00Z",
            }
            groups = acceptance.group_h4_items([h4_clean_item], {"r-pre": {"run_id": "r-pre", "branch": "feat/x"}}, [],
                                               state_root=sr)
            self.assertEqual(groups[0]["items"][0]["review_status"], "pass")
            self.assertEqual(groups[0]["items"][0]["review_verdict"], "clean")
            self.assertEqual(groups[0]["items"][0]["review_path"], "autopilot/reviews/x.json")
            self.assertEqual(groups[0]["summary"]["review"], "pass")
            self.assertEqual(acceptance._extract_review_status(r_trav, state_root=sr, item=h4_clean_item), "unknown")
            # Unsafe review_path in outcome/binding is never surfaced when state_root is provided.
            h4_bad_path = {
                **h4_clean_item,
                "outcome": {"review_status": "clean", "review_path": "../../outside.json"},
                "binding": {"review_status": "clean", "review_path": "../../outside.json"},
            }
            bad_det = acceptance._extract_review_details({"run_id": "r-bp"}, item=h4_bad_path, state_root=sr)
            self.assertNotIn("review_path", bad_det)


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

        h1_old = _open_legacy_hitl(
            self.sr, hitl_type="acceptance_release", title=f"Branch ready for {sub1_ref}",
            choices=["accept", "rework"], gate="H4",
            origin={"kind": "run", "mode": "question", "run_id": "run-sub1-v1"},
            now=dt.datetime(2026, 12, 24, 1, 0, 0, tzinfo=dt.timezone.utc),
        )
        h1_new = _open_legacy_hitl(
            self.sr, hitl_type="acceptance_release", title=f"Branch ready for {sub1_ref}",
            choices=["accept", "rework"], gate="H4",
            origin={"kind": "run", "mode": "question", "run_id": "run-sub1-v2"},
            now=dt.datetime(2026, 12, 24, 2, 0, 0, tzinfo=dt.timezone.utc),
        )
        h2 = _open_legacy_hitl(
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

    def test_cli_single_rework_closes_superseded_and_never_resurrects(self):
        _root_id, _root_ref, h1_old, h1_new, h2 = self._seed_store_and_runs()
        code, ans = self.run_cli(
            "--db", str(self.db_path), "hitl", "answer", h1_new["id"], "rework",
            "--text", "fix issue", "--by", "owner"
        )
        self.assertEqual(code, 0)
        self.assertEqual(ans["data"]["item"]["answer"], "rework")
        self.assertEqual(ans["data"]["superseded_closed"], [h1_old["id"]])
        self.assertEqual(hitl.get(self.sr, h1_old["id"])["close_reason"], "superseded")
        self.assertEqual(hitl.get(self.sr, h2["id"])["status"], "open")

        code, listed = self.run_cli("--db", str(self.db_path), "hitl", "list", "--grouped")
        self.assertEqual(code, 0)
        self.assertEqual([i["id"] for i in listed["data"]["items"]], [h2["id"]])
        self.assertEqual(listed["data"]["h4_groups"][0]["item_ids"], [h2["id"]])
        self.assertEqual(listed["data"]["h4_groups"][0]["superseded_ids"], [])

    def test_cli_group_rework_closes_superseded_and_never_resurrects(self):
        _root_id, root_ref, h1_old, h1_new, h2 = self._seed_store_and_runs()
        code, ans = self.run_cli(
            "--db", str(self.db_path), "hitl", "answer", root_ref, "rework", "--group",
            "--text", "rework all", "--by", "owner"
        )
        self.assertEqual(code, 0)
        self.assertEqual({a["id"] for a in ans["data"]["answered"]}, {h1_new["id"], h2["id"]})
        self.assertEqual(ans["data"]["superseded_closed"], [h1_old["id"]])
        self.assertEqual(hitl.get(self.sr, h1_old["id"])["close_reason"], "superseded")
        self.assertEqual(hitl.get(self.sr, h1_new["id"])["answer"], "rework")
        self.assertEqual(hitl.get(self.sr, h2["id"])["answer"], "rework")

        code, listed = self.run_cli("--db", str(self.db_path), "hitl", "list", "--grouped")
        self.assertEqual(code, 0)
        self.assertEqual(listed["data"]["items"], [])
        self.assertEqual(listed["data"]["h4_groups"], [])

    def test_cli_list_without_grouped_and_single_accept_closes_superseded(self):
        root_id, _root_ref, h1_old, h1_new, h2 = self._seed_store_and_runs()

        # Without --grouped, `items` retains all open items including superseded ones while returning h4_groups.
        code, out = self.run_cli("--db", str(self.db_path), "hitl", "list")
        self.assertEqual(code, 0)
        self.assertEqual({i["id"] for i in out["data"]["items"]}, {h1_old["id"], h1_new["id"], h2["id"]})
        self.assertEqual(len(out["data"]["h4_groups"]), 1)
        self.assertEqual(out["data"]["h4_groups"][0]["root_work_item"]["id"], root_id)

        # Single-item accept on the active H4 item auto-closes its superseded duplicate.
        code, ans = self.run_cli("--db", str(self.db_path), "hitl", "answer", h1_new["id"], "accept", "--by", "owner")
        self.assertEqual(code, 0)
        self.assertEqual(ans["data"]["superseded_closed"], [h1_old["id"]])
        self.assertEqual(hitl.get(self.sr, h1_old["id"])["close_reason"], "superseded")
        self.assertEqual(hitl.get(self.sr, h2["id"])["status"], "open")

    def test_cli_group_answer_error_paths_exit_nonzero(self):
        _root_id, root_ref, h1_old, h1_new, h2 = self._seed_store_and_runs()

        # 1. Unknown group -> not_found (exit != 0)
        code, out = self.run_cli("--db", str(self.db_path), "hitl", "answer", "WI-NOPE", "accept", "--group", "--by", "owner")
        self.assertNotEqual(code, 0)
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["code"], "not_found")

        # 2. Invalid choice -> usage (exit != 0), nothing mutated
        code, out = self.run_cli("--db", str(self.db_path), "hitl", "answer", root_ref, "bogus", "--group", "--by", "owner")
        self.assertNotEqual(code, 0)
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["code"], "usage")
        self.assertEqual(hitl.get(self.sr, h1_new["id"])["status"], "open")
        self.assertEqual(hitl.get(self.sr, h2["id"])["status"], "open")

        # 3. --answer rejected with --group -> usage (exit != 0)
        code, out = self.run_cli(
            "--db", str(self.db_path), "hitl", "answer", root_ref, "accept", "--group", "--by", "owner", "--answer", "q1=yes"
        )
        self.assertNotEqual(code, 0)
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["code"], "usage")

        # 4. Blank --by rejected -> usage (exit != 0)
        code, out = self.run_cli("--db", str(self.db_path), "hitl", "answer", root_ref, "accept", "--group", "--by", "   ")
        self.assertNotEqual(code, 0)
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["code"], "usage")
        self.assertEqual(hitl.get(self.sr, h1_old["id"])["status"], "open")

    def test_landscape_snapshot_to_dashboard_and_http_post_actions(self):
        root_id, root_ref, h1_old, h1_new, h2 = self._seed_store_and_runs()
        db = data_mod.Data(self.db_path)

        # End-to-end landscape.snapshot() -> dashboard.from_snapshot() with real persisted review verdicts
        rev_dir = self.sr / "local" / "autopilot" / "reviews"
        rev_dir.mkdir(parents=True, exist_ok=True)
        (rev_dir / "sub1.json").write_text(json.dumps({"code": "clean"}), encoding="utf-8")
        (rev_dir / "sub2.json").write_text(json.dumps({"code": "clean"}), encoding="utf-8")
        store = RunStore(default_db_path(self.sr))
        store.set_fields("run-sub1-v2", start_args=json.dumps({
            "autopilot": {"review": "local/autopilot/reviews/sub1.json"},
        }))
        store.set_fields("run-sub2", start_args=json.dumps({
            "autopilot": {"review": "local/autopilot/reviews/sub2.json"},
        }))

        snap = landscape.snapshot(self.sr, db=db)
        self.assertEqual(len(snap["h4_groups"]), 1)
        self.assertEqual(snap["h4_groups"][0]["root_work_item"]["id"], root_id)
        self.assertEqual(snap["h4_groups"][0]["summary"]["review"], "pass")
        for rows in snap["runs"].values():
            for row in rows:
                self.assertNotIn("start_args", row)
        vm = dashboard.from_snapshot(snap, self.sr)
        self.assertEqual(len(vm["h4_groups"]), 1)
        self.assertEqual(vm["h4_groups"][0]["superseded_ids"], [h1_old["id"]])
        self.assertEqual(vm["h4_groups"][0]["summary"]["review"], "pass")
        self.assertIn("ungroupedNeeds", workbench_server.INDEX_HTML)

        # Real HTTP POST /api/actions on WorkbenchHTTPServer
        srv = workbench_server.WorkbenchHTTPServer(
            ("127.0.0.1", 0),
            state_root=self.sr,
            db=db,
            db_path=str(self.db_path),
        )
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
        port = srv.server_address[1]

        def post(payload: dict):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/actions",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                return err.code, json.loads(err.read().decode("utf-8"))

        # Error path: invalid choice returns non-200 HTTP status
        err_status, err_body = post({"action": "hitl_answer_group", "group_key": root_ref, "choice": "invalid"})
        self.assertGreaterEqual(err_status, 400)
        self.assertFalse(err_body.get("ok"))

        # Success path: valid group accept returns HTTP 200 and closes active + superseded items
        ok_status, ok_body = post({"action": "hitl_answer_group", "group_key": root_ref, "choice": "accept"})
        self.assertEqual(ok_status, 200)
        self.assertTrue(ok_body.get("ok"))
        self.assertEqual(hitl.get(self.sr, h1_old["id"])["close_reason"], "superseded")
        self.assertEqual(hitl.get(self.sr, h1_new["id"])["answer"], "accept")
        self.assertEqual(hitl.get(self.sr, h2["id"])["answer"], "accept")

    def test_cli_group_answer_partial_failure_reports_answered_and_errors(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        import delivery as delivery_mod

        _root_id, root_ref, _h1_old, h1_new, h2 = self._seed_store_and_runs()
        orig_answer = hitl.answer

        def flaky_answer(sr, item_id, choice, **kwargs):
            if item_id == h2["id"]:
                raise hitl.HitlError("already closed with 'rework'", "conflict")
            return orig_answer(sr, item_id, choice, **kwargs)

        args = SimpleNamespace(
            hitlcmd="answer", item_id=root_ref, choice="accept", group=True,
            by="owner", text=None, answer=None, confirm=False, db=str(self.db_path), config=None,
        )
        old_sr = os.environ.get("LOOME_STATE_ROOT")
        os.environ["LOOME_STATE_ROOT"] = str(self.sr)
        try:
            with patch.object(delivery_mod.hitl_items, "answer", side_effect=flaky_answer):
                with self.assertRaises(hitl.HitlError) as ctx:
                    delivery_mod.run_hitl(args)
        finally:
            if old_sr is None:
                os.environ.pop("LOOME_STATE_ROOT", None)
            else:
                os.environ["LOOME_STATE_ROOT"] = old_sr

        err = ctx.exception.extra
        self.assertEqual(ctx.exception.code, "conflict")
        self.assertEqual([a["id"] for a in err["answered"]], [h1_new["id"]])
        self.assertEqual([e["id"] for e in err["errors"]], [h2["id"]])
        self.assertEqual(hitl.get(self.sr, h1_new["id"])["status"], "closed")
        self.assertEqual(hitl.get(self.sr, h2["id"])["status"], "open")

    def test_cli_group_answer_fails_closed_on_corrupt_store_while_list_warns(self):
        _root_id, root_ref, _h1_old, h1_new, h2 = self._seed_store_and_runs()
        runs_db = default_db_path(self.sr)
        runs_db.write_bytes(b"not a sqlite database")

        # Read-only hitl list degrades with a warning in the envelope
        code, list_out = self.run_cli("--db", str(self.db_path), "hitl", "list")
        self.assertEqual(code, 0)
        self.assertTrue(list_out["ok"])
        self.assertTrue(any("run store" in w for w in list_out.get("warnings", [])))

        # Write hitl answer --group fails closed instead of degrading
        code, ans_out = self.run_cli(
            "--db", str(self.db_path), "hitl", "answer", root_ref, "accept", "--group", "--by", "owner"
        )
        self.assertNotEqual(code, 0)
        self.assertFalse(ans_out["ok"])
        self.assertEqual(ans_out["error"]["code"], "error")
        self.assertEqual(hitl.get(self.sr, h1_new["id"])["status"], "open")
        self.assertEqual(hitl.get(self.sr, h2["id"])["status"], "open")

        # Single-item H4 accept also fails closed on corrupt run store
        code, single_out = self.run_cli(
            "--db", str(self.db_path), "hitl", "answer", h1_new["id"], "accept", "--by", "owner"
        )
        self.assertNotEqual(code, 0)
        self.assertFalse(single_out["ok"])
        self.assertEqual(single_out["error"]["code"], "error")
        self.assertEqual(hitl.get(self.sr, h1_new["id"])["status"], "open")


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
    {{ id: 'H-new1', status: 'open', hitl_type: 'acceptance_release', gate: 'H4', title: 'Branch ready for WI-C1', choices: ['accept', 'rework'], origin: {{ kind: 'run', mode: 'question', run_id: 'r1-new' }}, created_at: '2026-12-24T02:00:00Z' }},
    {{ id: 'H-sub2', status: 'open', hitl_type: 'acceptance_release', gate: 'H4', title: 'Branch ready for WI-C2', choices: ['accept', 'rework'], origin: {{ kind: 'run', mode: 'question', run_id: 'r2' }}, created_at: '2026-12-24T02:30:00Z' }},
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
const serverSample = Object.assign({{}}, sample, {{
  loome: Object.assign({{}}, sample.loome, {{
    h4_groups: [{{
      group_key: 'wi-srv',
      root_work_item: {{ id: 'wi-srv', ref: 'WI-SRV', title: 'Server Root', repos: ['r-a', 'r-b'] }},
      superseded_ids: ['H-old1'],
      items: [
        {{ item_id: 'H-new1', work_item_ref: 'WI-C1', branch: 'feat/c1-srv', test_status: 'pass', review_status: 'pass', superseded_ids: ['H-old1'] }},
        {{ item_id: 'H-sub2', work_item_ref: 'WI-C2', branch: 'feat/c2-srv', test_status: 'fail', review_status: 'pass', superseded_ids: [] }},
      ],
    }}],
  }}),
}});
const srvGroups = sandbox.window.WBQuestions.groupH4(serverSample);
console.log(JSON.stringify({{ normIds: norm.map(q => q.id), groups, srvGroups }}));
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
        self.assertEqual(g["summary"]["tests"], "unknown")
        self.assertEqual(g["summary"]["review"], "unknown")
        self.assertEqual(set(g["branches"]), {"feat/c1-new", "feat/c2"})

        sg = res["srvGroups"][0]
        self.assertEqual(sg["group_key"], "wi-srv")
        self.assertEqual(sg["summary"]["tests"], "fail")
        self.assertEqual(sg["summary"]["review"], "pass")


if __name__ == "__main__":
    unittest.main()
