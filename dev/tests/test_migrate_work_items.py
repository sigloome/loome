"""Unit and integration tests for Scheme B hard-cut migration (`core/store/migrate_work_items.py`).

Uses only temporary directories, throwaway legacy SQLite databases, and fake HOME.
Never touches live `~/.loome/local`.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
MIGRATE_CLI = REPO / "core" / "store" / "migrate_work_items.py"
sys.path.insert(0, str(REPO / "core" / "store"))

import migrate_work_items as mwi  # noqa: E402
import model  # noqa: E402
import ops  # noqa: E402


def _legacy_alias(prefix_letter: str, ident: str) -> str:
    return f"{prefix_letter}-{ident.replace('-', '')[-8:]}"


class LegacyStoreBuilder:
    """Builds a valid schema-1 legacy loome SQLite store with intake/iteration/task/led_to."""

    def __init__(self, db_path: Path, device_id: str = "dev-test-0001"):
        self.db_path = db_path
        self.device_id = device_id
        self.adapter = mwi._load_sqlite_adapter()
        self.db = self.adapter.init(db_path, device_id)

    def add_record(
        self,
        kind: str,
        data: dict,
        *,
        ident: str | None = None,
        at: str = "2026-12-10T10:00:00.000Z",
        device: str | None = None,
    ) -> tuple[str, str, str]:
        prefix_map = {
            "intake": ("in", "IN"),
            "iteration": ("it", "IT"),
            "task": ("task", "T"),
            "decision": ("dec", "D"),
            "check": ("ck", "CK"),
            "testrun": ("tr", "TR"),
            "release": ("rel", "R"),
            "research": ("res", "RS"),
            "note": ("note", "N"),
        }
        pfx, letter = prefix_map[kind]
        if ident is None:
            ident = f"{pfx}-{uuid.uuid4()}"
        alias = _legacy_alias(letter, ident)
        dev = device or self.device_id
        h = model.version_hash(ident, kind, [], data, 1)
        v = {
            "hash": h,
            "id": ident,
            "kind": kind,
            "parents": [],
            "rev": 1,
            "data": data,
            "device": dev,
            "at": at,
        }
        with self.db.tx():
            self.db.put_version(v)
            self.db.set_head(ident, kind, alias, h)
        return ident, alias, h

    def add_link(
        self,
        src: str,
        rel: str,
        dst: str,
        *,
        op: str = "add",
        removes: list[str] | None = None,
        event_id: str | None = None,
        at: str = "2026-12-10T10:05:00.000Z",
    ) -> str:
        eid = event_id or f"lnk-{uuid.uuid4()}"
        with self.db.tx():
            self.db.put_link_event({
                "event_id": eid,
                "src": src,
                "rel": rel,
                "dst": dst,
                "op": op,
                "removes": removes or [],
                "device": self.device_id,
                "at": at,
            })
        return eid

    def close(self) -> None:
        self.db.close()


class TestMigrateWorkItems(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-migrate-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.adapter = mwi._load_sqlite_adapter()
        self.fake_home = self.tmp / "home"
        self.fake_home.mkdir()
        self.env = {k: v for k, v in os.environ.items() if k not in ("LOOME_DATA_DB", "LOOME_STATE_ROOT")}
        self.env["HOME"] = str(self.fake_home)

    def _build_rich_legacy_db(self, db_path: Path) -> dict[str, tuple[str, str]]:
        """Create a comprehensive legacy DB covering all migration topologies & edge cases."""
        b = LegacyStoreBuilder(db_path)
        ids: dict[str, tuple[str, str]] = {}

        # 1. 1:1 intake -> iteration pair with private fields + user number + self-link candidate
        in1_id, in1_al, _ = b.add_record(
            "intake",
            {
                "title": "Add course export",
                "status": "linked",
                "kind": "feature",
                "project": "proj-a",
                "priority": "P1",
                "auto_start": True,
                "due": "2026-12-30",
                "trigger": "after-release",
                "revisit_at": "2026-12-28",
                "repro": "click export button",
                "bucket": "work",
                "received_at": "2026-12-01T08:00:00Z",
                "decided_at": "2026-12-02T09:00:00Z",
                "done_at": None,
                "result": "started",
                "channel_origin": {"adapter": "dingtalk", "actor_slug": "alice", "conversation_id": "cid-secret"},
                "reports": [{"text": "raw chat msg"}],
                "prep": {"notes": "private prep"},
                "callbacks": [{"id": "cb-1"}],
                "rule_match": {"rule": "r1"},
                "repro_attempt": {"status": "ok"},
                "summary": "raw intake summary with requester details",
                "requester": "alice@example.com",
                "links": ["https://chat.example/123"],
                "source": "bot",
                "ref": "msg-999",
                "legacy": ["IN-20261201-001"],
            },
            at="2026-12-02T09:00:00.000Z",
        )
        it1_id, it1_al, _ = b.add_record(
            "iteration",
            {
                "title": "Course Export Iteration",
                "status": "draft",
                "phase": "selected",
                "project": "proj-a",
                "workdir": "local/requirements/course-export",
                "repos": ["web_demo"],
                "acceptance": ["CSV downloads cleanly"],
                "scope": "export page",
                "sources_of_truth": ["PRD-1"],
                "designs": ["figma://abc"],
                "release": "1.2.0",
                "review_gate": "required",
                "external_refs": ["TAPD-100"],
                "origin": {"accepted_by": "owner", "priority": "P1"},
                "sources": [in1_id],
                "legacy": ["REQ-101", in1_al],
            },
            at="2026-12-05T12:00:00.000Z",
        )
        b.add_link(in1_id, "led_to", it1_id)
        b.add_link(in1_id, "relates", it1_id)  # becomes self-link after merge -> must be dropped
        ids["in1"] = (in1_id, in1_al)
        ids["it1"] = (it1_id, it1_al)

        # 2. N:1 (2 intakes -> 1 epic iteration)
        epic_id, epic_al, _ = b.add_record(
            "iteration",
            {
                "title": "1.1.2 Course Mall",
                "status": "in_progress",
                "project": "proj-a",
                "legacy": ["1.1.2"],
            },
        )
        in_n1_a, in_n1_a_al, _ = b.add_record(
            "intake",
            {
                "title": "Mall sub-item A",
                "status": "linked",
                "kind": "feature",
                "project": "proj-a",
                "channel_origin": {"adapter": "dingtalk", "actor_slug": "bob"},
                "summary": "private sub A",
            },
        )
        in_n1_b, in_n1_b_al, _ = b.add_record(
            "intake",
            {
                "title": "Mall sub-item B (still new)",
                "status": "new",
                "kind": "bug",
                "project": "proj-a",
                "requester": "carol",
                "summary": "private sub B",
            },
        )
        b.add_link(in_n1_a, "led_to", epic_id)
        b.add_link(in_n1_b, "led_to", epic_id)
        ids["epic"] = (epic_id, epic_al)
        ids["in_n1_a"] = (in_n1_a, in_n1_a_al)
        ids["in_n1_b"] = (in_n1_b, in_n1_b_al)

        # 3. 1:N (1 intake -> 2 iterations)
        in_1n, in_1n_al, _ = b.add_record(
            "intake",
            {
                "title": "Callback Loop Parent",
                "status": "linked",
                "kind": "improvement",
                "project": "proj-b",
                "prep": {"plan": "split into 2"},
                "summary": "private parent summary",
            },
        )
        it_1n_a, it_1n_a_al, _ = b.add_record(
            "iteration",
            {
                "title": "Callback Loop Part 1",
                "status": "ready",
                "project": "proj-b",
                "legacy": [in_1n_al],  # intentionally collides with parent alias -> must be stripped
            },
        )
        it_1n_b, it_1n_b_al, _ = b.add_record(
            "iteration",
            {
                "title": "Callback Loop Part 2",
                "status": "verifying",
                "project": "proj-b",
            },
        )
        b.add_link(in_1n, "led_to", it_1n_a)
        b.add_link(in_1n, "led_to", it_1n_b)
        ids["in_1n"] = (in_1n, in_1n_al)
        ids["it_1n_a"] = (it_1n_a, it_1n_a_al)
        ids["it_1n_b"] = (it_1n_b, it_1n_b_al)

        # 4. Standalone intakes across statuses + duplicate + telemetry
        in_std_new, in_std_new_al, _ = b.add_record(
            "intake",
            {
                "title": "Standalone triage bug",
                "status": "new",
                "kind": "bug",
                "project": "proj-a",
                "priority": "P2",
                "channel_origin": {"adapter": "gitlab"},
                "prep": {"checked": True},
                "source": "gitlab",
                "requester": "dave",
            },
        )
        in_std_dup, in_std_dup_al, _ = b.add_record(
            "intake",
            {
                "title": "Duplicate of triage bug",
                "status": "duplicate",
                "kind": "bug",
                "project": "proj-a",
                "duplicate_of": in_std_new,
                "source": "manual",
            },
        )
        b.add_link(in_std_dup, "duplicate_of", in_std_new)
        in_std_acc, in_std_acc_al, _ = b.add_record(
            "intake",
            {
                "title": "Accepted standalone chore",
                "status": "accepted",
                "kind": "chore",
                "project": "proj-a",
                "source": "manual",
            },
        )
        in_tel, in_tel_al, _ = b.add_record(
            "intake",
            {
                "title": "Tool error telemetry",
                "status": "new",
                "kind": "bug",
                "project": "proj-a",
                "source": "telemetry",
                "summary": "command failed once",
                "reports": [],
                "callbacks": [],
            },
        )
        ids["in_std_new"] = (in_std_new, in_std_new_al)
        ids["in_std_dup"] = (in_std_dup, in_std_dup_al)
        ids["in_std_acc"] = (in_std_acc, in_std_acc_al)
        ids["in_tel"] = (in_tel, in_tel_al)

        # 5. Standalone iteration + task under epic
        it_std, it_std_al, _ = b.add_record(
            "iteration",
            {
                "title": "Standalone Iteration",
                "status": "draft",
                "phase": "prototype",
                "project": "proj-a",
            },
        )
        task1, task1_al, task1_h = b.add_record(
            "task",
            {
                "title": "Implement mall endpoint",
                "status": "draft",
                "parent": epic_id,
                "project": "proj-a",
                "type": "bug",
                "legacy": ["T-EXT-99"],
            },
        )
        ids["it_std"] = (it_std, it_std_al)
        ids["task1"] = (task1, task1_al)

        # 6. Non-work-item records (decision, check, testrun, release, research, note)
        dec1, dec1_al, _ = b.add_record(
            "decision",
            {
                "title": "Use CSV for course export",
                "status": "decided",
                "type": "technical",
                "scope": "project",
                "decided_by": "human:owner",
                "project": "proj-a",
                "import_links": [[f"dec-placeholder", "applies_to", it1_id]],
            },
        )
        ck1, ck1_al, _ = b.add_record(
            "check",
            {
                "title": "Export must escape commas",
                "status": "active",
                "kind": "test",
                "statement": "CSV fields with commas are quoted",
                "derived_from": [task1],
                "source_rev": {task1: task1_h},
                "source_links": {task1: [f"{task1}:relates:{epic_id}"]},
                "project": "proj-a",
            },
        )
        tr1, tr1_al, _ = b.add_record(
            "testrun",
            {
                "title": "Run export suite",
                "project": "proj-a",
            },
        )
        rel1, rel1_al, _ = b.add_record(
            "release",
            {
                "title": "Release 1.2.0",
                "project": "proj-a",
            },
        )
        note1, note1_al, _ = b.add_record(
            "note",
            {
                "title": "Private verification note",
                "project": "proj-a",
            },
        )
        b.add_link(dec1, "applies_to", it1_id)
        b.add_link(ck1, "derived_from", task1)
        b.add_link(tr1, "verifies", it1_id)
        b.add_link(it1_id, "ships_in", rel1)
        b.add_link(in_std_new, "blocks_release", epic_id)
        # External relative path link (must survive without dangling error)
        b.add_link(in_std_acc, "source", "project/iterations/1.1.2/decisions/decided.md#D-1")
        # Removed link event (should not count as active)
        dead_eid = b.add_link(in_std_acc, "relates", it_std)
        b.add_link(in_std_acc, "relates", it_std, op="remove", removes=[dead_eid])
        ids["dec1"] = (dec1, dec1_al)
        ids["ck1"] = (ck1, ck1_al)
        ids["tr1"] = (tr1, tr1_al)
        ids["rel1"] = (rel1, rel1_al)
        ids["note1"] = (note1, note1_al)

        # 7. Purged team-x fixtures (including dangling led_to and child task)
        tx_in, tx_in_al, _ = b.add_record(
            "intake",
            {"title": "Claimable 1", "status": "linked", "project": "team-x"},
        )
        tx_it, tx_it_al, _ = b.add_record(
            "iteration",
            {"title": "Claimable 2", "status": "cancelled", "project": "team-x"},
        )
        tx_task, tx_task_al, _ = b.add_record(
            "task",
            {"title": "Orphaned team-x task", "status": "draft", "parent": tx_it},
        )
        tx_dec, tx_dec_al, _ = b.add_record(
            "decision",
            {"title": "team-x decision", "status": "rejected", "project": "team-x"},
        )
        b.add_link(tx_in, "led_to", f"it-{uuid.uuid4()}")  # dangling led_to on team-x
        b.add_link(tx_in, "relates", it1_id)  # link touching team-x -> must be dropped
        ids["tx_in"] = (tx_in, tx_in_al)
        ids["tx_it"] = (tx_it, tx_it_al)
        ids["tx_task"] = (tx_task, tx_task_al)
        ids["tx_dec"] = (tx_dec, tx_dec_al)

        b.close()
        return ids

    def test_dry_run_is_readonly_and_verifies_all_invariants(self):
        db_path = self.tmp / "loome.db"
        self._build_rich_legacy_db(db_path)
        before_bytes = db_path.read_bytes()

        report = mwi.run_migration(db_path, purge_projects=["team-x"], apply=False)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["mode"], "dry-run")
        self.assertTrue(report["verification"]["passed"])
        self.assertEqual(report["verification"]["errors"], [])
        self.assertEqual(len(report["migration"]["purged"]), 4)
        self.assertEqual(report["migration"]["counts"]["merged_1to1"], 1)
        self.assertEqual(report["migration"]["counts"]["n_to_1_epics"], 1)
        self.assertEqual(report["migration"]["counts"]["n_to_1_children"], 2)
        self.assertEqual(report["migration"]["counts"]["one_to_n_parents"], 1)
        self.assertEqual(report["migration"]["counts"]["one_to_n_children"], 2)
        self.assertEqual(report["migration"]["counts"]["tasks_migrated"], 1)
        self.assertEqual(report["migration"]["counts"]["standalone_iterations"], 1)
        self.assertEqual(report["migration"]["counts"]["standalone_telemetry_intakes"], 1)
        self.assertEqual(db_path.read_bytes(), before_bytes)

    def test_apply_migrates_all_topologies_privacy_links_and_exports(self):
        db_path = self.tmp / "loome.db"
        ids = self._build_rich_legacy_db(db_path)
        backup_dir = self.tmp / "backup"
        export_user = self.tmp / "exports" / "user.loome.jsonl"
        export_proj = self.tmp / "exports" / "projects"

        report = mwi.run_migration(
            db_path,
            export_user=export_user,
            export_project_dir=export_proj,
            purge_projects=["team-x"],
            apply=True,
            backup_dir=backup_dir,
        )
        self.assertTrue(report["ok"], report)
        self.assertTrue((backup_dir / "loome.db").is_file())
        self.assertTrue((backup_dir / "id_map.json").is_file())
        self.assertTrue(export_user.is_file())
        self.assertTrue((export_proj / "proj-a" / "records.loome.jsonl").is_file())
        self.assertTrue((export_proj / "proj-b" / "records.loome.jsonl").is_file())
        self.assertFalse((export_proj / "team-x").exists())

        id_map_doc = json.loads((backup_dir / "id_map.json").read_text(encoding="utf-8"))
        id_map = id_map_doc["id_map"]
        fb_map = id_map_doc["feedback_map"]

        db = self.adapter.open_store(db_path)
        try:
            with db.tx():
                # 1:1 merge verification
                wi1_id = id_map[ids["it1"][0]]
                self.assertEqual(wi1_id, id_map[ids["in1"][0]])
                self.assertEqual(ops.resolve(db, ids["in1"][1]), wi1_id)
                self.assertEqual(ops.resolve(db, ids["it1"][1]), wi1_id)
                self.assertEqual(ops.resolve(db, "REQ-101"), wi1_id)
                self.assertEqual(ops.resolve(db, "IN-20261201-001"), wi1_id)

                wi1 = ops.head_data(db, db.get_record(wi1_id))
                self.assertEqual(wi1["visibility"], "shared")
                self.assertEqual(wi1["status"], "ready")
                self.assertEqual(wi1["phase"], "selected")
                self.assertEqual(wi1["type"], "feature")
                self.assertEqual(wi1["priority"], "P1")
                self.assertTrue(wi1["auto_start"])
                self.assertEqual(wi1["due"], "2026-12-30")
                self.assertEqual(wi1["workdir"], "local/requirements/course-export")
                for pkey in model.PRIVATE_ONLY_WORK_ITEM_FIELDS:
                    self.assertNotIn(pkey, wi1)
                # Shared work_item with private chat/bot ref keeps source and drops raw provenance
                self.assertEqual(wi1["source"], "bot")
                for raw_key in ("requester", "links", "ref", "summary", "history"):
                    self.assertNotIn(raw_key, wi1)

                # Linked private feedback sidecar holds wi_id + all private fields
                fb1_id = fb_map[ids["in1"][0]]
                fb1 = ops.head_data(db, db.get_record(fb1_id))
                self.assertEqual(fb1["wi_id"], wi1_id)
                self.assertEqual(fb1["channel_origin"]["conversation_id"], "cid-secret")
                self.assertEqual(fb1["requester"], "alice@example.com")
                self.assertEqual(fb1["prep"]["notes"], "private prep")
                self.assertEqual(fb1["callbacks"], [{"id": "cb-1"}])
                fb1_links = ops.links_of(db, fb1_id)["out"]
                self.assertIn({"rel": "sources", "dst": wi1_id}, fb1_links)

                # N:1 epic + children
                epic_wi_id = id_map[ids["epic"][0]]
                epic_d = ops.head_data(db, db.get_record(epic_wi_id))
                self.assertEqual(epic_d["type"], "epic")
                self.assertEqual(epic_d["visibility"], "shared")
                child_a_d = ops.head_data(db, db.get_record(id_map[ids["in_n1_a"][0]]))
                child_b_d = ops.head_data(db, db.get_record(id_map[ids["in_n1_b"][0]]))
                self.assertEqual(child_a_d["parent"], epic_wi_id)
                self.assertEqual(child_a_d["visibility"], "shared")
                self.assertEqual(child_a_d["status"], "in_progress")
                self.assertEqual(child_b_d["parent"], epic_wi_id)
                self.assertEqual(child_b_d["visibility"], "private")
                self.assertEqual(child_b_d["status"], "intake")

                # 1:N parent + children
                p_1n_id = id_map[ids["in_1n"][0]]
                c_1n_a = ops.head_data(db, db.get_record(id_map[ids["it_1n_a"][0]]))
                c_1n_b = ops.head_data(db, db.get_record(id_map[ids["it_1n_b"][0]]))
                self.assertEqual(c_1n_a["parent"], p_1n_id)
                self.assertEqual(c_1n_b["parent"], p_1n_id)
                # Colliding parent alias was stripped from child legacy so resolve is unique
                self.assertEqual(ops.resolve(db, ids["in_1n"][1]), p_1n_id)
                self.assertEqual(ops.resolve(db, ids["it_1n_a"][1]), id_map[ids["it_1n_a"][0]])

                # Standalone private intake can be promoted to shared in place (clean DAG!)
                std_new_wi_id = id_map[ids["in_std_new"][0]]
                std_new_d = ops.head_data(db, db.get_record(std_new_wi_id))
                self.assertEqual(std_new_d["visibility"], "private")
                self.assertEqual(std_new_d["status"], "intake")
                res = ops.update(db, std_new_wi_id, {"status": "ready", "visibility": "shared"}, None)
                self.assertTrue(res["changed"])
                self.assertEqual(res["record"]["data"]["visibility"], "shared")

                # Duplicate intake remapped duplicate_of field + duplicate_of link
                dup_wi_id = id_map[ids["in_std_dup"][0]]
                dup_d = ops.head_data(db, db.get_record(dup_wi_id))
                self.assertEqual(dup_d["status"], "duplicate")
                self.assertEqual(dup_d["duplicate_of"], std_new_wi_id)
                self.assertIn({"rel": "duplicate_of", "dst": std_new_wi_id}, ops.links_of(db, dup_wi_id)["out"])

                # Telemetry intake normalized with bucket="telemetry", no junk FB created
                tel_wi_id = id_map[ids["in_tel"][0]]
                tel_d = ops.head_data(db, db.get_record(tel_wi_id))
                self.assertEqual(tel_d["bucket"], "telemetry")
                self.assertEqual(tel_d["visibility"], "private")
                self.assertNotIn(ids["in_tel"][0], fb_map)
                self.assertTrue(ops.is_local_only_telemetry(db, db.get_record(tel_wi_id)))

                # Task migrated with type="task", parent=epic_wi_id, status="ready"
                task_wi_id = id_map[ids["task1"][0]]
                task_d = ops.head_data(db, db.get_record(task_wi_id))
                self.assertEqual(task_d["type"], "task")
                self.assertEqual(task_d["visibility"], "shared")
                self.assertEqual(task_d["parent"], epic_wi_id)
                self.assertEqual(task_d["status"], "ready")
                self.assertEqual(ops.resolve(db, "T-EXT-99"), task_wi_id)
                self.assertEqual(ops.resolve(db, ids["task1"][1]), task_wi_id)

                # Check source_rev & source_links remapped to new task WI id
                ck_d = ops.head_data(db, db.get_record(ids["ck1"][0]))
                self.assertIn(task_wi_id, ck_d["source_rev"])
                self.assertNotIn(ids["task1"][0], ck_d["source_rev"])
                self.assertIn(task_wi_id, ck_d["source_links"])
                self.assertIn(epic_wi_id, ck_d["source_links"][task_wi_id][0])

                # Decision import_links remapped + applies_to link remapped
                dec_d = ops.head_data(db, db.get_record(ids["dec1"][0]))
                self.assertEqual(dec_d["import_links"][0][2], wi1_id)
                self.assertIn({"rel": "applies_to", "dst": wi1_id}, ops.links_of(db, ids["dec1"][0])["out"])

                # Project export privacy check: zero feedback, zero note, zero private work_item
                proj_a_lines = [
                    json.loads(line)
                    for line in (export_proj / "proj-a" / "records.loome.jsonl").read_text(encoding="utf-8").splitlines()
                    if line.strip()
                ]
                for obj in proj_a_lines:
                    if obj["type"] in ("head", "version"):
                        self.assertNotIn(obj["kind"], ("feedback", "note", "intake", "iteration", "task"))
                    if obj["type"] == "version" and obj["kind"] == "work_item":
                        self.assertEqual(obj["data"]["visibility"], "shared")
                        for pkey in model.PRIVATE_ONLY_WORK_ITEM_FIELDS:
                            self.assertNotIn(pkey, obj["data"])
                    if obj["type"] == "link_event":
                        self.assertNotEqual(obj["rel"], "sources")
                        self.assertNotEqual(obj["rel"], "led_to")
        finally:
            db.close()

    def test_state_root_migration_and_backup(self):
        sr = self.tmp / "state"
        db_path = sr / "data" / "loome.db"
        ids = self._build_rich_legacy_db(db_path)
        in1_id, in1_al = ids["in1"]
        it1_id, it1_al = ids["it1"]
        in_std_id, in_std_al = ids["in_std_new"]
        tx_in_id, tx_in_al = ids["tx_in"]

        # Create auxiliary state files
        (sr / "hitl").mkdir(parents=True)
        (sr / "hitl" / "items.jsonl").write_text(
            json.dumps({
                "ev": "open",
                "id": "H-1",
                "set": {"origin": {"kind": "record", "record_kind": "intake", "ref": in1_id}},
            }) + "\n",
            encoding="utf-8",
        )

        # workflow/runs.db
        (sr / "workflow").mkdir(parents=True)
        runs_db = sr / "workflow" / "runs.db"
        con = sqlite3.connect(str(runs_db))
        con.execute("CREATE TABLE runs (run_id TEXT PRIMARY KEY, intake_ref TEXT, branch TEXT, start_args TEXT)")
        con.execute(
            "INSERT INTO runs VALUES (?, ?, ?, ?)",
            (
                "run-1",
                in1_id,
                f"autopilot/{in1_al}",
                json.dumps({"autopilot": {"item": {"id": in1_id, "alias": in1_al}}}),
            ),
        )
        con.commit()
        con.close()

        # autopilot json / jsonl / reviews
        (sr / "autopilot" / "reviews").mkdir(parents=True)
        (sr / "autopilot" / "runs.jsonl").write_text(
            json.dumps({"run_id": "r-2", "intake_ref": in_std_id}) + "\n", encoding="utf-8"
        )
        (sr / "autopilot" / "repro-attempts.json").write_text(
            json.dumps({in1_id: {"at": "2026-12-10Z"}, tx_in_id: {"at": "2026-12-01Z"}}), encoding="utf-8"
        )
        (sr / "autopilot" / "reviews" / "rev1.json").write_text(
            json.dumps({"intake_ref": in1_id, "verdict": "pass"}), encoding="utf-8"
        )

        # stops
        (sr / "stops").mkdir(parents=True)
        (sr / "stops" / "index.json").write_text(
            json.dumps({
                "schema": 1,
                "issues": [
                    {"ref": it1_al, "id": it1_id, "keys": [it1_al], "kind": "iteration"},
                    {"ref": tx_in_al, "id": tx_in_id, "keys": [tx_in_al], "kind": "intake"},
                ],
            }),
            encoding="utf-8",
        )
        (sr / "stops" / "records.jsonl").write_text(
            json.dumps({"issue": in1_al, "decision": "pass"}) + "\n", encoding="utf-8"
        )
        (sr / "data" / "stops").mkdir(parents=True)
        (sr / "data" / "stops" / "issues.json").write_text(
            json.dumps({"schema": 1, "issues": {in1_id: {"ref": in1_id, "status": "ready"}}}),
            encoding="utf-8",
        )

        # worktree bindings
        (sr / "data" / "worktree_bindings.json").write_text(
            json.dumps({
                "schema": 1,
                "bindings": {
                    "/tmp/wt-1": {
                        "path": "/tmp/wt-1",
                        "branch": f"autopilot/{in1_al}",
                        "issue_ref": in1_id,
                        "intake_ref": in1_id,
                        "iteration_ref": it1_id,
                        "title": in1_id,
                    }
                },
            }),
            encoding="utf-8",
        )

        # research/intake/<alias>
        (sr / "research" / "intake" / in1_al).mkdir(parents=True)
        (sr / "research" / "intake" / in1_al / "notes.md").write_text("research notes", encoding="utf-8")
        (sr / "research" / "intake" / tx_in_al).mkdir(parents=True)
        (sr / "research" / "intake" / tx_in_al / "trash.md").write_text("fixture", encoding="utf-8")

        # inputs & callbacks
        (sr / "inputs").mkdir(parents=True)
        (sr / "inputs" / "dispositions.json").write_text(
            json.dumps({"inp-1": {"promoted_to": in1_id}}), encoding="utf-8"
        )
        (sr / "callbacks").mkdir(parents=True)
        (sr / "callbacks" / "outbox.jsonl").write_text(
            json.dumps({"event": "intake.done", "intake_id": in1_id, "iteration_id": None, "unblocked": [in_std_id]})
            + "\n",
            encoding="utf-8",
        )

        backup_dir = self.tmp / "backup-state"
        report = mwi.run_migration(
            db_path,
            state_root=sr,
            purge_projects=["team-x"],
            apply=True,
            backup_dir=backup_dir,
        )
        self.assertTrue(report["ok"])
        id_map = json.loads((backup_dir / "id_map.json").read_text(encoding="utf-8"))["id_map"]
        wi1_id = id_map[in1_id]
        wi1_al = model.alias_of(wi1_id)
        wi_std_id = id_map[in_std_id]

        # Verify backup preserved original state
        self.assertTrue((backup_dir / "state" / "hitl" / "items.jsonl").is_file())
        self.assertTrue((backup_dir / "state" / "research" / "intake" / in1_al / "notes.md").is_file())

        # Verify HITL
        hitl_row = json.loads((sr / "hitl" / "items.jsonl").read_text(encoding="utf-8").strip())
        self.assertEqual(hitl_row["set"]["origin"]["record_kind"], "work_item")
        self.assertEqual(hitl_row["set"]["origin"]["ref"], wi1_id)

        # Verify workflow/runs.db (remapped work_item_ref, active git branch untouched)
        con = sqlite3.connect(str(runs_db))
        row = con.execute("SELECT work_item_ref, branch, start_args FROM runs WHERE run_id='run-1'").fetchone()
        con.close()
        self.assertEqual(row[0], wi1_id)
        self.assertEqual(row[1], f"autopilot/{in1_al}")
        self.assertEqual(json.loads(row[2])["autopilot"]["item"]["id"], wi1_id)

        # Verify autopilot files
        run_line = json.loads((sr / "autopilot" / "runs.jsonl").read_text(encoding="utf-8").strip())
        self.assertEqual(run_line["work_item_ref"], wi_std_id)
        self.assertNotIn("intake_ref", run_line)
        repro = json.loads((sr / "autopilot" / "repro-attempts.json").read_text(encoding="utf-8"))
        self.assertIn(wi1_id, repro)
        self.assertNotIn(tx_in_id, repro)
        rev1 = json.loads((sr / "autopilot" / "reviews" / "rev1.json").read_text(encoding="utf-8"))
        self.assertEqual(rev1["work_item_ref"], wi1_id)

        # Verify worktree bindings (single work_item_ref, active branch untouched)
        wb = json.loads((sr / "data" / "worktree_bindings.json").read_text(encoding="utf-8"))
        b1 = wb["bindings"]["/tmp/wt-1"]
        self.assertEqual(b1["work_item_ref"], wi1_id)
        self.assertEqual(b1["branch"], f"autopilot/{in1_al}")
        for old_k in ("issue_ref", "intake_ref", "iteration_ref"):
            self.assertNotIn(old_k, b1)

        # Verify stops
        idx = json.loads((sr / "stops" / "index.json").read_text(encoding="utf-8"))
        self.assertEqual(len(idx["issues"]), 1)
        self.assertEqual(idx["issues"][0]["id"], wi1_id)
        self.assertEqual(idx["issues"][0]["kind"], "work_item")
        self.assertIn(wi1_al, idx["issues"][0]["keys"])
        stop_rec = json.loads((sr / "stops" / "records.jsonl").read_text(encoding="utf-8").strip())
        self.assertEqual(stop_rec["issue"], wi1_al)

        # Verify research/intake -> research/work-items
        self.assertTrue((sr / "research" / "work-items" / wi1_al / "notes.md").is_file())
        self.assertFalse((sr / "research" / "work-items" / tx_in_al).exists())
        self.assertFalse((sr / "research" / "intake").exists())

        # Verify inputs & callbacks
        disp = json.loads((sr / "inputs" / "dispositions.json").read_text(encoding="utf-8"))
        self.assertEqual(disp["inp-1"]["promoted_to"], wi1_id)
        cb = json.loads((sr / "callbacks" / "outbox.jsonl").read_text(encoding="utf-8").strip())
        self.assertEqual(cb["work_item_id"], wi1_id)
        self.assertEqual(cb["unblocked"], [wi_std_id])
        self.assertNotIn("intake_id", cb)

    def test_apply_requires_backup_dir_and_fails_closed_on_invariant_error(self):
        db_path = self.tmp / "loome.db"
        self._build_rich_legacy_db(db_path)
        before_bytes = db_path.read_bytes()

        # CLI --apply without --backup-dir fails with usage exit code 2
        proc = subprocess.run(
            [sys.executable, str(MIGRATE_CLI), "--db", str(db_path), "--apply"],
            capture_output=True, text=True, env=self.env,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(db_path.read_bytes(), before_bytes)

        # Simulated post-migration verification failure leaves target DB untouched
        backup_dir = self.tmp / "backup-fail"
        with mock.patch.object(
            mwi,
            "verify_migrated_store",
            return_value={"passed": False, "errors": ["synthetic invariant failure"]},
        ):
            with self.assertRaises(mwi.MigrationError) as ctx:
                mwi.run_migration(db_path, purge_projects=["team-x"], apply=True, backup_dir=backup_dir)
            self.assertEqual(ctx.exception.code, "invariant_failed")

        self.assertEqual(db_path.read_bytes(), before_bytes)
        self.assertFalse((backup_dir / "id_map.json").exists())
        leftover_tmps = list(db_path.parent.glob("*.migrate.*.tmp"))
        self.assertEqual(leftover_tmps, [])

    def test_deterministic_ids_and_stable_exports_across_runs(self):
        db_a = self.tmp / "a.db"
        db_b = self.tmp / "b.db"
        self._build_rich_legacy_db(db_a)
        shutil.copy2(db_a, db_b)

        user_a = self.tmp / "ua.jsonl"
        user_b = self.tmp / "ub.jsonl"
        proj_a = self.tmp / "pa"
        proj_b = self.tmp / "pb"

        mwi.run_migration(
            db_a, export_user=user_a, export_project_dir=proj_a,
            purge_projects=["team-x"], apply=True, backup_dir=self.tmp / "ba",
        )
        mwi.run_migration(
            db_b, export_user=user_b, export_project_dir=proj_b,
            purge_projects=["team-x"], apply=True, backup_dir=self.tmp / "bb",
        )
        self.assertEqual(user_a.read_text(encoding="utf-8"), user_b.read_text(encoding="utf-8"))
        self.assertEqual(
            (proj_a / "proj-a" / "records.loome.jsonl").read_text(encoding="utf-8"),
            (proj_b / "proj-a" / "records.loome.jsonl").read_text(encoding="utf-8"),
        )

    def test_refuses_symlinks_and_handles_cli_dry_run(self):
        real_db = self.tmp / "real.db"
        self._build_rich_legacy_db(real_db)
        link_db = self.tmp / "link.db"
        link_db.symlink_to(real_db)

        with self.assertRaises(mwi.MigrationError) as ctx:
            mwi.run_migration(link_db, apply=False)
        self.assertEqual(ctx.exception.code, "security")

        proc = subprocess.run(
            [sys.executable, str(MIGRATE_CLI), "--db", str(real_db), "--dry-run"],
            capture_output=True, text=True, env=self.env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertTrue(out["ok"])
        self.assertEqual(out["mode"], "dry-run")

    def test_all_standalone_intake_statuses_mapped(self):
        db_path = self.tmp / "statuses.db"
        b = LegacyStoreBuilder(db_path)
        expected = {
            "new": "intake",
            "needs_info": "needs_info",
            "deferred": "deferred",
            "accepted": "ready",
            "linked": "in_progress",
            "done": "done",
            "declined": "declined",
            "duplicate": "duplicate",
            "archived": "archived",
        }
        old_ids = {}
        for old_st in expected:
            rid, _, _ = b.add_record("intake", {"title": f"Item {old_st}", "status": old_st, "project": "p1"})
            old_ids[old_st] = rid
        b.close()

        backup_dir = self.tmp / "bak-st"
        rep = mwi.run_migration(db_path, apply=True, backup_dir=backup_dir)
        self.assertTrue(rep["ok"])
        id_map = json.loads((backup_dir / "id_map.json").read_text(encoding="utf-8"))["id_map"]
        db = self.adapter.open_store(db_path)
        try:
            with db.tx():
                for old_st, new_st in expected.items():
                    wi_d = ops.head_data(db, db.get_record(id_map[old_ids[old_st]]))
                    self.assertEqual(wi_d["status"], new_st)
                    self.assertEqual(wi_d["visibility"], "private")
        finally:
            db.close()

    def test_verify_catches_invariant_violations(self):
        # 1. Parent cycle + dangling internal link + led_to link + leaked private-only field
        db = self.adapter.open_memory("verify-neg")
        try:
            wi_a = model.deterministic_id("work_item", "neg:a")
            wi_b = model.deterministic_id("work_item", "neg:b")
            data_a = {
                "title": "A",
                "status": "ready",
                "type": "feature",
                "visibility": "shared",
                "parent": wi_b,
                "channel_origin": {"leaked": True},
            }
            data_b = {
                "title": "B",
                "status": "ready",
                "type": "feature",
                "visibility": "shared",
                "parent": wi_a,
            }
            va = mwi._make_preserved_version(wi_a, "work_item", [], [], data_a, "dev", "2026-12-10T00:00:00Z")
            vb = mwi._make_preserved_version(wi_b, "work_item", [], [], data_b, "dev", "2026-12-10T00:00:00Z")
            with db.tx():
                db.put_version(va)
                db.set_head(wi_a, "work_item", model.alias_of(wi_a), va["hash"])
                db.put_version(vb)
                db.set_head(wi_b, "work_item", model.alias_of(wi_b), vb["hash"])
                db.put_link_event({
                    "event_id": "lnk-led",
                    "src": wi_a,
                    "rel": "led_to",
                    "dst": wi_b,
                    "op": "add",
                    "removes": [],
                    "device": "dev",
                    "at": "2026-12-10T00:00:00Z",
                })
                db.put_link_event({
                    "event_id": "lnk-dang",
                    "src": wi_a,
                    "rel": "relates",
                    "dst": f"wi-{uuid.uuid4()}",
                    "op": "add",
                    "removes": [],
                    "device": "dev",
                    "at": "2026-12-10T00:00:00Z",
                })
            res = mwi.verify_migrated_store(db, self.adapter)
            self.assertFalse(res["passed"])
            joined = "\n".join(res["errors"])
            self.assertIn("PRIVATE_ONLY", joined)
            self.assertIn("parent cycle", joined)
            self.assertIn("led_to", joined)
            self.assertIn("dangling link dst", joined)
        finally:
            db.close()

    def test_cli_no_purge_and_custom_purge_project(self):
        db_path = self.tmp / "purge.db"
        b = LegacyStoreBuilder(db_path)
        b.add_record("intake", {"title": "Keep team-x", "status": "new", "project": "team-x"})
        b.add_record("intake", {"title": "Drop custom", "status": "new", "project": "sandbox-tmp"})
        b.close()

        # --no-purge keeps both
        proc = subprocess.run(
            [sys.executable, str(MIGRATE_CLI), "--db", str(db_path), "--no-purge", "--dry-run"],
            capture_output=True, text=True, env=self.env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(len(out["migration"]["purged"]), 0)
        self.assertEqual(out["verification"]["total_records"], 2)

        # --purge-project sandbox-tmp drops only sandbox-tmp
        proc2 = subprocess.run(
            [
                sys.executable, str(MIGRATE_CLI),
                "--db", str(db_path),
                "--purge-project", "sandbox-tmp",
                "--dry-run",
            ],
            capture_output=True, text=True, env=self.env,
        )
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        out2 = json.loads(proc2.stdout)
        self.assertEqual(len(out2["migration"]["purged"]), 1)
        self.assertEqual(out2["migration"]["purged"][0]["title"], "Drop custom")

    def test_telemetry_with_private_fields_preserves_data_in_feedback_sidecar(self):
        db_path = self.tmp / "tel-priv.db"
        b = LegacyStoreBuilder(db_path)
        in_id, _, _ = b.add_record(
            "intake",
            {
                "title": "Telemetry with rule match",
                "status": "new",
                "source": "telemetry",
                "bucket": "telemetry",
                "rule_match": {"rule": "r-tel"},
                "project": "proj-a",
            },
        )
        b.close()
        bak = self.tmp / "bak-tel"
        rep = mwi.run_migration(db_path, apply=True, backup_dir=bak)
        self.assertTrue(rep["ok"])
        id_map_doc = json.loads((bak / "id_map.json").read_text(encoding="utf-8"))
        wi_id = id_map_doc["id_map"][in_id]
        fb_id = id_map_doc["feedback_map"][in_id]
        db = self.adapter.open_store(db_path)
        try:
            with db.tx():
                wi_d = ops.head_data(db, db.get_record(wi_id))
                fb_d = ops.head_data(db, db.get_record(fb_id))
                self.assertNotIn("rule_match", wi_d)
                self.assertEqual(fb_d["rule_match"], {"rule": "r-tel"})
                self.assertIn({"rel": "sources", "dst": wi_id}, ops.links_of(db, fb_id)["out"])
        finally:
            db.close()

    def test_research_release_note_and_check_derived_from_remapped(self):
        db_path = self.tmp / "others.db"
        b = LegacyStoreBuilder(db_path)
        it_id, _, _ = b.add_record("iteration", {"title": "Iter A", "status": "ready", "project": "proj-a"})
        res_id, _, _ = b.add_record("research", {"title": "Survey A", "project": "proj-a"})
        ck_id, _, _ = b.add_record(
            "check",
            {
                "title": "Guard A",
                "status": "active",
                "kind": "guard",
                "statement": "Must pass",
                "derived_from": [it_id],
                "project": "proj-a",
            },
        )
        b.add_link(res_id, "relates", it_id)
        b.close()

        bak = self.tmp / "bak-others"
        rep = mwi.run_migration(db_path, apply=True, backup_dir=bak)
        self.assertTrue(rep["ok"])
        wi_id = json.loads((bak / "id_map.json").read_text(encoding="utf-8"))["id_map"][it_id]
        db = self.adapter.open_store(db_path)
        try:
            with db.tx():
                ck_d = ops.head_data(db, db.get_record(ck_id))
                self.assertEqual(ck_d["derived_from"], [wi_id])
                self.assertIn({"rel": "relates", "dst": wi_id}, ops.links_of(db, res_id)["out"])
        finally:
            db.close()

    def test_mf1_migrated_feedback_sidecars_visible_in_work_items_all_and_show(self):
        """MF-1: migrated feedback sidecars write `wi_id` and are returned by WorkItems.all() and load_feedback_for()."""
        sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
        import data as dw_data  # noqa: PLC0415
        import work_items as dw_wi  # noqa: PLC0415

        db_path = self.tmp / "mf1.db"
        b = LegacyStoreBuilder(db_path)
        in_id, in_al, _ = b.add_record(
            "intake",
            {
                "title": "Feedback visibility bug",
                "status": "new",
                "kind": "bug",
                "project": "proj-a",
                "source": "chat",
                "ref": "msg-mf1",
                "channel_origin": {"adapter": "dingtalk", "actor_slug": "alice"},
                "reports": [{"source": "chat", "ref": "msg-mf1", "note": "first report"}],
                "prep": {"type": "bug", "summary": "investigated", "path": "research/intake/IN-deadbeef/notes.md"},
                "rule_match": {"rule": "r-bug"},
                "repro_attempt": {"outcome": "blocked", "needs": "account"},
            },
        )
        b.close()

        bak = self.tmp / "bak-mf1"
        rep = mwi.run_migration(db_path, apply=True, backup_dir=bak)
        self.assertTrue(rep["ok"], rep)
        id_map_doc = json.loads((bak / "id_map.json").read_text(encoding="utf-8"))
        wi_id = id_map_doc["id_map"][in_id]
        fb_id = id_map_doc["feedback_map"][in_id]

        # Also add two fallback sidecars: one with only `target_work_item`, one with only a `sources` link.
        cli_db = dw_data.Data(db_path)
        wi_twi = cli_db.add("work_item", {"title": "TargetWI fallback", "status": "intake", "visibility": "private"})["record"]
        fb_twi = cli_db.add("feedback", {"title": "FB twi", "target_work_item": wi_twi["id"], "rule_match": {"rule": "r-twi"}})["record"]
        cli_db.link(fb_twi["id"], "sources", wi_twi["id"])

        wi_lnk = cli_db.add("work_item", {"title": "Sources-link fallback", "status": "intake", "visibility": "private"})["record"]
        fb_lnk = cli_db.add("feedback", {"title": "FB link", "rule_match": {"rule": "r-lnk"}})["record"]
        cli_db.link(fb_lnk["id"], "sources", wi_lnk["id"])

        q = dw_wi.WorkItems(cli_db, None, None)
        all_by_id = {i["_id"]: i for i in q.all()}
        self.assertIn(wi_id, all_by_id)
        migrated_item = all_by_id[wi_id]
        self.assertEqual(migrated_item["channel_origin"]["actor_slug"], "alice")
        self.assertEqual(migrated_item["rule_match"], {"rule": "r-bug"})
        self.assertEqual(migrated_item["repro_attempt"]["outcome"], "blocked")
        self.assertEqual(len(migrated_item["reports"]), 1)
        self.assertEqual(migrated_item["prep"]["path"], f"research/work-items/{model.alias_of(wi_id)}/notes.md")

        # Fallback lookups via target_work_item and sources link both work in WorkItems.all() and load_feedback_for()
        self.assertEqual(all_by_id[wi_twi["id"]]["rule_match"], {"rule": "r-twi"})
        self.assertEqual(all_by_id[wi_lnk["id"]]["rule_match"], {"rule": "r-lnk"})
        self.assertEqual(dw_wi.load_feedback_for(cli_db, wi_id)["id"], fb_id)
        self.assertEqual(dw_wi.load_feedback_for(cli_db, wi_twi["id"])["id"], fb_twi["id"])
        self.assertEqual(dw_wi.load_feedback_for(cli_db, wi_lnk["id"])["id"], fb_lnk["id"])

    def test_mf2_operational_fields_collector_dedup_and_no_shared_leak(self):
        """MF-2: 6 scheduling fields + private provenance + shared external dedup survive migration without leaking."""
        from types import SimpleNamespace  # noqa: PLC0415
        sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
        import data as dw_data  # noqa: PLC0415
        import work_items as dw_wi  # noqa: PLC0415

        db_path = self.tmp / "mf2.db"
        b = LegacyStoreBuilder(db_path)
        # 1. Private intake with all 6 previously dropped fields + operational provenance
        in_priv, _, _ = b.add_record(
            "intake",
            {
                "title": "Cannot reproduce gitlab bug",
                "status": "declined",
                "kind": "bug",
                "project": "proj-a",
                "source": "gitlab",
                "ref": "org/repo#42",
                "summary": "Private summary on intake",
                "requester": "bob",
                "links": ["https://gitlab.example/org/repo/-/issues/42"],
                "history": [{"at": "2026-12-01T10:00:00Z", "by": "collector", "state": "new"}],
                "waiting_on": "bob",
                "reason": "no repro steps",
                "reason_code": "cannot_reproduce",
                "repro_released": ["run-repro-1"],
                "input_ids": ["inp-101"],
                "pre_release_mode_reason": "auto P2 soft",
                "channel_origin": {"adapter": "gitlab"},
            },
        )
        # 2. Shared 1:1 merged gitlab intake -> iteration (must keep source/ref on shared WI for dedup,
        #    keep summary/requester/links/history ONLY on private FB, never in --project JSONL)
        in_sh, _, _ = b.add_record(
            "intake",
            {
                "title": "Shared gitlab issue",
                "status": "linked",
                "kind": "feature",
                "project": "proj-a",
                "source": "gitlab",
                "ref": "org/repo#99",
                "summary": "Sensitive chat discussion summary",
                "requester": "carol@private.example",
                "links": ["https://private.chat/msg/99"],
                "history": [{"at": "2026-12-02T10:00:00Z", "by": "carol", "state": "new"}],
                "channel_origin": {"adapter": "dingtalk", "conversation_id": "secret-conv"},
            },
        )
        it_sh, _, _ = b.add_record(
            "iteration",
            {"title": "Shared gitlab iteration", "status": "in_progress", "project": "proj-a"},
        )
        b.add_link(in_sh, "led_to", it_sh)
        b.close()

        bak = self.tmp / "bak-mf2"
        exp_proj = self.tmp / "exp-mf2-proj"
        rep = mwi.run_migration(db_path, export_project_dir=exp_proj, apply=True, backup_dir=bak)
        self.assertTrue(rep["ok"], rep)
        id_map = json.loads((bak / "id_map.json").read_text(encoding="utf-8"))["id_map"]
        priv_wi_id = id_map[in_priv]
        sh_wi_id = id_map[it_sh]

        # Project JSONL export must NOT leak private provenance of the shared 1:1 item.
        proj_jsonl = (exp_proj / "proj-a" / "records.loome.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("Sensitive chat discussion summary", proj_jsonl)
        self.assertNotIn("carol@private.example", proj_jsonl)
        self.assertNotIn("https://private.chat/msg/99", proj_jsonl)
        self.assertNotIn("secret-conv", proj_jsonl)
        self.assertIn("org/repo#99", proj_jsonl)  # non-private external collector ref preserved

        # WorkItems.all() and show() read all fields cleanly on both private and shared items.
        cli_db = dw_data.Data(db_path)
        q = dw_wi.WorkItems(cli_db, "proj-a", None)
        all_by_id = {i["_id"]: i for i in q.all()}

        priv_item = all_by_id[priv_wi_id]
        self.assertEqual(priv_item["waiting_on"], "bob")
        self.assertEqual(priv_item["reason"], "no repro steps")
        self.assertEqual(priv_item["reason_code"], "cannot_reproduce")
        self.assertEqual(priv_item["repro_released"], ["run-repro-1"])
        self.assertEqual(priv_item["input_ids"], ["inp-101"])
        self.assertEqual(priv_item["pre_release_mode_reason"], "auto P2 soft")
        self.assertEqual(priv_item["ref"], "org/repo#42")
        self.assertEqual(priv_item["summary"], "Private summary on intake")
        self.assertEqual(priv_item["requester"], "bob")
        self.assertEqual(len(priv_item["history"]), 1)

        sh_item = all_by_id[sh_wi_id]
        self.assertEqual(sh_item["ref"], "org/repo#99")
        self.assertEqual(sh_item["summary"], "Sensitive chat discussion summary")
        self.assertEqual(sh_item["requester"], "carol@private.example")
        self.assertEqual(len(sh_item["history"]), 1)
        sh_shown = q.show(sh_wi_id)
        self.assertEqual(sh_shown["summary"], "Sensitive chat discussion summary")
        self.assertEqual(sh_shown["requester"], "carol@private.example")

        # External collector dedup: re-adding existing gitlab ref must NOT create a duplicate!
        before_count = len(q.all())
        add_args = SimpleNamespace(
            source="gitlab", ref="org/repo#99", title="Shared gitlab issue",
            summary="re-polled", requester="carol", assignee=None, type="feature",
            repo=[], priority=None, link=[], received_at=None, due=None, by="collector",
        )
        dedup_res = q.add(add_args)
        self.assertEqual(dedup_res["id"], sh_wi_id)
        self.assertEqual(len(q.all()), before_count)

        # Mutating & saving the shared item must NEVER leak sidecar fallback provenance onto the shared DB record!
        raw_shared_after = cli_db.get(sh_wi_id)["data"]
        self.assertNotIn("summary", raw_shared_after)
        self.assertNotIn("requester", raw_shared_after)
        self.assertEqual(raw_shared_after.get("links") or [], [])
        self.assertEqual(raw_shared_after.get("history") or [], [])

    def test_mf3_prep_path_rewritten_and_verified(self):
        """MF-3: prep.path is rewritten from research/intake/<old> -> research/work-items/<WI-alias> and checked."""
        db_path = self.tmp / "mf3.db"
        b = LegacyStoreBuilder(db_path)
        in_id, in_al, _ = b.add_record(
            "intake",
            {
                "title": "Prep item",
                "status": "new",
                "project": "proj-a",
                "prep": {"type": "feature", "path": "research/intake/IN-11223344/details.md"},
            },
        )
        b.close()
        bak = self.tmp / "bak-mf3"
        rep = mwi.run_migration(db_path, apply=True, backup_dir=bak)
        self.assertTrue(rep["ok"], rep)
        id_map_doc = json.loads((bak / "id_map.json").read_text(encoding="utf-8"))
        wi_id = id_map_doc["id_map"][in_id]
        fb_id = id_map_doc["feedback_map"][in_id]

        db = self.adapter.open_store(db_path)
        try:
            with db.tx():
                fb_d = ops.head_data(db, db.get_record(fb_id))
                self.assertEqual(fb_d["prep"]["path"], f"research/work-items/{model.alias_of(wi_id)}/details.md")
                # Negative check: verify_migrated_store rejects any remaining research/intake/ prep.path
                ops.update(db, fb_id, {"prep": {"type": "feature", "path": "research/intake/IN-bad/x.md"}}, None)
            vres = mwi.verify_migrated_store(db, self.adapter)
            self.assertFalse(vres["passed"])
            self.assertTrue(any("legacy prep.path" in e for e in vres["errors"]), vres["errors"])
        finally:
            db.close()

    def test_mf4_remaps_testrun_verifies_check_derived_from_pre_release_modes_and_decision_intake(self):
        """MF-4: testrun.verifies, check.derived_from (ID + alias + :suffix/.suffix), pre_release_modes, decision.intake."""
        db_path = self.tmp / "mf4.db"
        b = LegacyStoreBuilder(db_path)
        it_id, it_al, _ = b.add_record("iteration", {"title": "Target Release", "status": "ready", "project": "proj-a"})
        task_id, task_al, _ = b.add_record("task", {"title": "Child Task", "status": "ready", "parent": it_id, "project": "proj-a"})
        tx_it, tx_it_al, _ = b.add_record("iteration", {"title": "Purged iter", "status": "ready", "project": "team-x"})
        in_pre, in_pre_al, _ = b.add_record(
            "intake",
            {
                "title": "Pre-release gate item",
                "status": "new",
                "project": "proj-a",
                "pre_release_modes": {
                    it_id: {"source": "explicit", "confirmed": True},
                    tx_it: {"source": "auto", "confirmed": False},
                },
            },
        )
        tr_list, _, _ = b.add_record(
            "testrun",
            {"title": "Suite list", "verifies": [it_al, task_al, tx_it_al], "project": "proj-a"},
        )
        tr_str, _, _ = b.add_record(
            "testrun",
            {"title": "Suite str", "verifies": task_al, "project": "proj-a"},
        )
        ck_alias, _, _ = b.add_record(
            "check",
            {
                "title": "Alias & suffix check",
                "status": "active",
                "kind": "test",
                "statement": "Verifies remapped aliases",
                "derived_from": [task_al, f"{task_al}:AC1", f"{it_al}.AC2", in_pre],
                "project": "proj-a",
            },
        )
        dec_in, _, _ = b.add_record(
            "decision",
            {
                "title": "Decision referencing intake & iteration",
                "status": "decided",
                "decided_by": "human:owner",
                "intake": in_pre_al,
                "iteration": it_id,
                "project": "proj-a",
            },
        )
        b.close()

        bak = self.tmp / "bak-mf4"
        rep = mwi.run_migration(db_path, purge_projects=["team-x"], apply=True, backup_dir=bak)
        self.assertTrue(rep["ok"], rep)
        id_map_doc = json.loads((bak / "id_map.json").read_text(encoding="utf-8"))
        id_map = id_map_doc["id_map"]
        alias_map = id_map_doc["alias_map"]

        wi_it = id_map[it_id]
        wi_task = id_map[task_id]
        wi_in = id_map[in_pre]

        db = self.adapter.open_store(db_path)
        try:
            with db.tx():
                prm = ops.head_data(db, db.get_record(wi_in))["pre_release_modes"]
                self.assertEqual(list(prm.keys()), [wi_it])
                self.assertNotIn(tx_it, prm)

                tr_list_d = ops.head_data(db, db.get_record(tr_list))
                self.assertEqual(tr_list_d["verifies"], [alias_map[it_al], alias_map[task_al]])
                tr_str_d = ops.head_data(db, db.get_record(tr_str))
                self.assertEqual(tr_str_d["verifies"], alias_map[task_al])

                ck_d = ops.head_data(db, db.get_record(ck_alias))
                self.assertEqual(
                    ck_d["derived_from"],
                    [alias_map[task_al], f"{alias_map[task_al]}:AC1", f"{alias_map[it_al]}.AC2", wi_in],
                )

                dec_d = ops.head_data(db, db.get_record(dec_in))
                self.assertEqual(dec_d["intake"], alias_map[in_pre_al])
                self.assertEqual(dec_d["iteration"], wi_it)
        finally:
            db.close()

    def test_mf5_wal_sqlite_backup_and_pre_mutation_cutover_ordering(self):
        """MF-5: WAL-mode SQLite backups capture uncheckpointed rows; backups happen before any mutation; DB replaced before exports."""
        sr = self.tmp / "state-mf5"
        db_path = sr / "data" / "loome.db"
        self._build_rich_legacy_db(db_path)

        # Put loome.db and workflow/runs.db into WAL mode with uncheckpointed WAL frames!
        (sr / "workflow").mkdir(parents=True, exist_ok=True)
        runs_db = sr / "workflow" / "runs.db"
        rcon = sqlite3.connect(str(runs_db))
        rcon.execute("PRAGMA journal_mode=WAL")
        rcon.execute("PRAGMA wal_autocheckpoint=0")
        rcon.execute("CREATE TABLE runs (run_id TEXT PRIMARY KEY, intake_ref TEXT, start_args TEXT)")
        rcon.execute("INSERT INTO runs VALUES ('run-wal-1', 'IN-11111111', '{}')")
        rcon.commit()
        # Keep a reader connection open while writing a second row so WAL cannot auto-checkpoint.
        rcon_reader = sqlite3.connect(str(runs_db))
        rcon_reader.execute("SELECT COUNT(*) FROM runs").fetchone()
        rcon.execute("INSERT INTO runs VALUES ('run-wal-2', 'IN-22222222', '{}')")
        rcon.commit()
        self.assertTrue(Path(str(runs_db) + "-wal").is_file())
        self.assertGreater(Path(str(runs_db) + "-wal").stat().st_size, 0)

        # Pre-existing export files that must be backed up BEFORE mutation.
        export_user = self.tmp / "mf5-exports" / "records.loome.jsonl"
        export_user.parent.mkdir(parents=True, exist_ok=True)
        export_user.write_text('{"sentinel": "pre-migration-user"}\n', encoding="utf-8")
        export_proj = self.tmp / "mf5-exports" / "projects"
        (export_proj / "proj-a").mkdir(parents=True, exist_ok=True)
        (export_proj / "proj-a" / "records.loome.jsonl").write_text('{"sentinel": "pre-migration-proj"}\n', encoding="utf-8")

        # Also plant a stale -wal file on loome.db to verify cutover cleans it up.
        lcon = sqlite3.connect(str(db_path))
        lcon.execute("PRAGMA journal_mode=WAL")
        lcon.execute("PRAGMA wal_autocheckpoint=0")
        lcon.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('wal_marker', 'in-wal')")
        lcon.commit()
        lcon.close()

        # Verify ordering: os.replace happens BEFORE _write_exports!
        events: list[str] = []
        orig_replace = os.replace
        orig_write_exports = mwi._write_exports

        def spy_replace(src, dst):
            if Path(dst) == db_path:
                events.append("replace_db")
            return orig_replace(src, dst)

        def spy_write_exports(*args, **kwargs):
            events.append("write_exports")
            return orig_write_exports(*args, **kwargs)

        bak = self.tmp / "bak-mf5"
        try:
            with mock.patch.object(mwi.os, "replace", side_effect=spy_replace), \
                 mock.patch.object(mwi, "_write_exports", side_effect=spy_write_exports):
                rep = mwi.run_migration(
                    db_path,
                    state_root=sr,
                    export_user=export_user,
                    export_project_dir=export_proj,
                    purge_projects=["team-x"],
                    apply=True,
                    backup_dir=bak,
                )
        finally:
            rcon_reader.close()
            rcon.close()

        self.assertTrue(rep["ok"], rep)
        self.assertEqual(events, ["replace_db", "write_exports"])

        # Backed-up runs.db MUST contain the uncheckpointed WAL row `run-wal-2`!
        bak_rcon = sqlite3.connect(str(bak / "state" / "workflow" / "runs.db"))
        try:
            bak_run_ids = {r[0] for r in bak_rcon.execute("SELECT run_id FROM runs").fetchall()}
        finally:
            bak_rcon.close()
        self.assertEqual(bak_run_ids, {"run-wal-1", "run-wal-2"})

        # Backed-up loome.db MUST contain the uncheckpointed WAL meta row!
        bak_lcon = sqlite3.connect(str(bak / "loome.db"))
        try:
            marker = bak_lcon.execute("SELECT value FROM meta WHERE key='wal_marker'").fetchone()
        finally:
            bak_lcon.close()
        self.assertEqual(marker, ("in-wal",))

        # Stale WAL/SHM sidecars of replaced loome.db were removed.
        self.assertFalse(Path(str(db_path) + "-wal").exists())
        self.assertFalse(Path(str(db_path) + "-shm").exists())

        # Prior exports were backed up before being overwritten.
        self.assertIn("pre-migration-user", (bak / "exports" / "records.loome.jsonl").read_text(encoding="utf-8"))
        self.assertIn(
            "pre-migration-proj",
            (bak / "exports" / "projects" / "proj-a" / "records.loome.jsonl").read_text(encoding="utf-8"),
        )

    def test_mf7_one_to_n_telemetry_intake_never_parents_shared_iterations(self):
        """MF-7: 1:N telemetry intake -> shared iterations yields standalone shared WIs + private child + relates."""
        db_path = self.tmp / "mf7.db"
        b = LegacyStoreBuilder(db_path)
        tel_in, tel_al, _ = b.add_record(
            "intake",
            {
                "title": "Telemetry spike causing 2 fixes",
                "status": "linked",
                "kind": "bug",
                "bucket": "telemetry",
                "source": "telemetry",
                "project": "proj-a",
            },
        )
        it_a, it_a_al, _ = b.add_record(
            "iteration",
            {"title": "Fix A", "status": "ready", "project": "proj-a", "legacy": [tel_al]},
        )
        it_b, it_b_al, _ = b.add_record(
            "iteration",
            {"title": "Fix B", "status": "in_progress", "project": "proj-a"},
        )
        b.add_link(tel_in, "led_to", it_a)
        b.add_link(tel_in, "led_to", it_b)
        b.close()

        bak = self.tmp / "bak-mf7"
        exp_proj = self.tmp / "exp-mf7-proj"
        rep = mwi.run_migration(db_path, export_project_dir=exp_proj, apply=True, backup_dir=bak)
        self.assertTrue(rep["ok"], rep)
        id_map = json.loads((bak / "id_map.json").read_text(encoding="utf-8"))["id_map"]
        wi_tel = id_map[tel_in]
        wi_a = id_map[it_a]
        wi_b = id_map[it_b]

        db = self.adapter.open_store(db_path)
        try:
            with db.tx():
                d_tel = ops.head_data(db, db.get_record(wi_tel))
                d_a = ops.head_data(db, db.get_record(wi_a))
                d_b = ops.head_data(db, db.get_record(wi_b))
                self.assertEqual(d_a["visibility"], "shared")
                self.assertIsNone(d_a.get("parent"))
                self.assertEqual(d_b["visibility"], "shared")
                self.assertIsNone(d_b.get("parent"))
                self.assertEqual(d_tel["visibility"], "private")
                first_target = id_map[min(it_a, it_b)]
                second_target = id_map[max(it_a, it_b)]
                self.assertEqual(d_tel["parent"], first_target)
                self.assertIn({"rel": "relates", "dst": second_target}, ops.links_of(db, wi_tel)["out"])

                # Negative check: verify_migrated_store rejects any shared work_item with a private parent.
                ops.update(db, second_target, {"parent": wi_tel}, None)
            vres = mwi.verify_migrated_store(db, self.adapter)
            self.assertFalse(vres["passed"])
            self.assertTrue(any("non-shared parent" in e for e in vres["errors"]), vres["errors"])
        finally:
            db.close()

    def test_stops_issues_purges_aliases_and_merges_1to1_collisions(self):
        """Non-blocking suggestion: _migrate_stops_issues drops purged aliases and merges 1:1 colliding entries."""
        p = self.tmp / "issues.json"
        p.write_text(
            json.dumps({
                "schema": 1,
                "issues": {
                    "IN-11111111": {"ref": "IN-11111111", "criteria": ["AC1"], "updated_at": "2026-12-01Z"},
                    "IT-22222222": {"ref": "IT-22222222", "criteria": ["AC2"], "updated_at": "2026-12-02Z"},
                    "IN-99999999": {"ref": "IN-99999999", "criteria": ["purged"]},
                },
            }),
            encoding="utf-8",
        )
        res = mwi._migrate_stops_issues(
            p,
            id_map={},
            alias_map={"IN-11111111": "WI-aaaaaaaa", "IT-22222222": "WI-aaaaaaaa"},
            purged_ids=set(),
            purged_aliases={"IN-99999999"},
            apply=True,
        )
        self.assertEqual(res["dropped_purged"], 1)
        out = json.loads(p.read_text(encoding="utf-8"))
        self.assertEqual(list(out["issues"].keys()), ["WI-aaaaaaaa"])
        self.assertEqual(out["issues"]["WI-aaaaaaaa"]["criteria"], ["AC1", "AC2"])
        self.assertEqual(out["issues"]["WI-aaaaaaaa"]["updated_at"], "2026-12-02Z")


if __name__ == "__main__":
    unittest.main()
