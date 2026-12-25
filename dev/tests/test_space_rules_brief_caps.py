"""Tests for WI-d384529d: multi-project filtering, brief projection, Rules v2, actor/source normalization, spawn, and query caps."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "core" / "store"))
sys.path.insert(0, str(ROOT / "core" / "delivery-workflow"))

from core.store import model as store_model  # noqa: E402
from core.store import ops as store_ops  # noqa: E402
import branches as branches_mod  # noqa: E402
import landscape as landscape_mod  # noqa: E402
import stops as stops_mod  # noqa: E402
import work_items  # noqa: E402


class FakeData:
    """Minimal in-memory Data adapter recording query calls."""

    def __init__(self, records: list[dict] | None = None):
        self.records: dict[str, dict] = {}
        self.links: list[dict] = []
        self.q_calls: list[dict] = []
        self._seq = 0
        for rec in records or []:
            self.records[rec["id"]] = rec

    def ensure(self):
        return None

    def q(self, **filters):
        self.q_calls.append(dict(filters))
        kind = filters.get("kind")
        limit = filters.get("limit", 0)
        rows = [r for r in self.records.values() if kind is None or r.get("kind") == kind]
        if limit:
            rows = rows[:limit]
        return rows

    def get(self, ref: str):
        for rec in self.records.values():
            if ref in (rec["id"], rec.get("alias")):
                return rec
        raise KeyError(ref)

    def get_many(self, refs: list[str]):
        return [self.get(r) for r in refs]

    def add(self, kind: str, data: dict, op_id: str | None = None, key: str | None = None):
        self._seq += 1
        prefix = "fb" if kind == "feedback" else "wi"
        alias_prefix = "FB" if kind == "feedback" else "WI"
        rid = f"{prefix}-{self._seq:08d}-0000-0000-0000-000000000000"
        alias = f"{alias_prefix}-{self._seq:08d}"
        rec = {"id": rid, "alias": alias, "kind": kind, "rev": 1, "data": dict(data), "links": {"in": [], "out": []}}
        self.records[rid] = rec
        return {"record": rec}

    def update(self, ref: str, data: dict, expect_rev: int | None = None, replace: bool = False):
        rec = self.get(ref)
        rec["data"] = dict(data) if replace else {**rec["data"], **data}
        rec["rev"] = rec.get("rev", 1) + 1
        return rec

    def link(self, src: str, rel: str, dst: str):
        self.links.append({"src": src, "rel": rel, "dst": dst})
        if src in self.records:
            self.records[src].setdefault("links", {"in": [], "out": []})["out"].append({"rel": rel, "dst": dst})
        if dst in self.records:
            self.records[dst].setdefault("links", {"in": [], "out": []})["in"].append({"rel": rel, "src": src})


class SpaceRulesBriefCapsTest(unittest.TestCase):
    def test_matches_project_and_personal_space(self):
        self.assertTrue(store_model.matches_project({"project": "space-a"}, "space-a"))
        self.assertTrue(store_model.matches_project({"project": "space-b", "projects": ["space-a", "space-b"]}, "space-a"))
        self.assertFalse(store_model.matches_project({"project": "space-b"}, "space-a"))
        self.assertTrue(store_model.matches_project({"title": "unscoped"}, "space-a", allow_unscoped=True))
        self.assertFalse(store_model.matches_project({"title": "unscoped"}, "space-a", allow_unscoped=False))
        self.assertFalse(store_model.matches_project({"projects": ["space-b"]}, "space-a", allow_unscoped=True))

        validated = store_model.validate("work_item", {"title": "private note", "project": "personal", "status": "ready"})
        self.assertEqual(validated["visibility"], "private")
        with self.assertRaises(store_model.ModelError):
            store_model.validate(
                "work_item",
                {"title": "bad share", "project": "personal", "status": "ready", "visibility": "shared"},
            )

    def test_parse_repo_ref_actor_and_source_normalization(self):
        self.assertEqual(store_model.parse_repo_ref("app:proto/demo"), ("app", "proto/demo"))
        self.assertEqual(store_model.parse_repo_ref("api"), ("api", None))

        aliases = {"alice_old": "alice", "alice_mid": "alice_old"}
        self.assertEqual(store_model.normalize_actor("alice_mid", aliases), "alice")
        self.assertEqual(store_model.normalize_actor("SYSTEM:telemetry", aliases), "system:telemetry")
        self.assertEqual(store_model.normalize_actor("Agent:drift-scan", aliases), "agent:drift-scan")
        self.assertTrue(store_model.is_non_human_actor("system:telemetry"))
        self.assertTrue(store_model.is_non_human_actor("agent:bot"))
        self.assertFalse(store_model.is_non_human_actor("alice"))

        self.assertEqual(store_model.normalize_source("Self_Proposed"), "self-proposed")
        self.assertEqual(store_model.normalize_source("  TAPD "), "tapd")

    def test_rules_v2_two_layer_guardrails_and_split_conditions(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / "env-rules.json"
            proj_path = Path(tmp) / "proj-rules.json"
            env_path.write_text(json.dumps({
                "schema_version": 2,
                "owner": "owner_u",
                "actor_aliases": {"owner_alias": "owner_u"},
                "rules": [
                    {
                        "id": "guard-prototype-triage",
                        "when": {"lane": ["prototype"]},
                        "then": {"action": "triage"},
                    },
                    {
                        "id": "guard-self-proposed-no-auto",
                        "when": {"source": ["self-proposed"]},
                        "then": {"action": "block_auto_start"},
                    },
                ],
            }), encoding="utf-8")
            proj_path.write_text(json.dumps({
                "schema_version": 2,
                "owner": "owner_u",
                "rules": [
                    {
                        "id": "space-repo-bug",
                        "when": {"project": ["space-a"], "repo": ["app"], "type": ["bug"]},
                        "then": {"priority": "P1", "auto_start": True},
                    },
                    {
                        "id": "owner-any",
                        "when": {"requester": ["$owner"]},
                        "then": {"auto_start": True},
                    },
                ],
            }), encoding="utf-8")
            env_rules = work_items.load_env_rules(env_path)
            rules = work_items.load_rules(proj_path, env_rules=env_rules)

            # Layer-1 triage guardrail beats permissive owner-any.
            proto_item = {
                "title": "Proto review",
                "status": "intake",
                "lane": "prototype",
                "source": "manual",
                "requester": "owner_alias",
                "history": [],
            }
            self.assertIsNone(work_items.apply_rules(proto_item, rules))
            self.assertEqual(proto_item["status"], "intake")
            self.assertEqual(proto_item["rule_match"]["action"], "triage")

            # Layer-1 block_auto_start forces auto_start=False even when owner-any matches.
            self_item = {
                "title": "Idea",
                "status": "intake",
                "source": "self_proposed",
                "requester": "owner_u",
                "history": [],
            }
            self.assertEqual(work_items.apply_rules(self_item, rules), "owner-any")
            self.assertEqual(self_item["status"], "ready")
            self.assertFalse(self_item["auto_start"])

            # v2 when.project matches actual Space and when.repo strips :branch.
            bug_item = {
                "title": "Crash",
                "status": "intake",
                "project": "space-a",
                "repos": ["app:proto/exp"],
                "type": "bug",
                "repro": "steps",
                "source": "manual",
                "requester": "someone",
                "history": [],
            }
            self.assertEqual(work_items.apply_rules(bug_item, rules), "space-repo-bug")
            self.assertEqual(bug_item["priority"], "P1")
            self.assertTrue(bug_item["auto_start"])

            # Legacy v1 rule keeps when.project -> repos semantics.
            v1_rule = {"id": "legacy-v1", "when": {"project": ["app"]}}
            self.assertTrue(work_items.rule_matches(v1_rule, {"repos": ["app:feat/x"], "project": "other"}, "owner_u", schema_version=1))
            self.assertFalse(work_items.rule_matches(v1_rule, {"repos": ["app"], "project": "other"}, "owner_u", schema_version=2))

    def test_brief_projection_alignment(self):
        rec = {
            "id": "wi-00000001-0000-0000-0000-000000000001",
            "alias": "WI-1",
            "number": "WI-1",
            "full_number": "space-a/WI-1",
            "kind": "work_item",
            "rev": 3,
            "data": {
                "title": "Align brief",
                "summary": "Long summary text",
                "status": "ready",
                "type": "improvement",
                "visibility": "shared",
                "bucket": "work",
                "project": "space-a",
                "lane": "delivery",
                "stage": "dev",
                "phase": "selected",
                "priority": "P1",
                "repos": ["loome"],
            },
        }
        ops_b = store_ops.brief(rec, clip=0)
        norm_item, _ = work_items.normalize(rec)
        wi_b = work_items.brief(norm_item)
        ls_b = landscape_mod._work_item_brief(norm_item)
        for key in ("status", "type", "visibility", "bucket", "project", "lane", "stage", "phase", "priority", "repos"):
            self.assertEqual(ops_b.get(key), wi_b.get(key), key)
            self.assertEqual(wi_b.get(key), ls_b.get(key), key)
        self.assertEqual(wi_b["id"], rec["id"])
        self.assertNotIn("id", ops_b)  # lookup brief uses number/full_number

    def test_work_items_all_stops_and_branches_no_hard_caps(self):
        rows = [
            {
                "id": f"wi-{i:08d}-0000-0000-0000-000000000000",
                "alias": f"WI-{i}",
                "kind": "work_item",
                "rev": 1,
                "data": {
                    "title": f"Item {i}",
                    "status": "ready",
                    "type": "task",
                    "project": "other" if i % 2 else "space-a",
                    "projects": ["space-a", "other"] if i == 1 else [],
                },
            }
            for i in range(2050)
        ]
        db = FakeData(rows)
        # branches._records handles > 2000 items with limit=0.
        got = branches_mod._records(db)
        self.assertEqual(len(got), 2050)
        self.assertEqual(db.q_calls[-1]["limit"], 0)

        # WorkItems.all() uses limit=0 and includes multi-project record i==1.
        wi = work_items.WorkItems(db, "space-a", None)
        matched = wi.all()
        ids = {m["_id"] for m in matched}
        self.assertIn("wi-00000001-0000-0000-0000-000000000000", ids)
        self.assertTrue(any(c.get("kind") == "work_item" and c.get("limit") == 0 for c in db.q_calls))
        self.assertTrue(any(c.get("kind") == "feedback" and c.get("limit") == 0 for c in db.q_calls))

        # stops._work_item accepts multi-project record.
        rec = stops_mod._work_item(db, "WI-1", "space-a")
        self.assertEqual(rec["id"], "wi-00000001-0000-0000-0000-000000000000")

    def test_cross_space_spawn_sanitizes_and_links_sidecar(self):
        src_rec = {
            "id": "wi-10000000-0000-0000-0000-000000000000",
            "alias": "WI-src",
            "kind": "work_item",
            "rev": 1,
            "data": {
                "title": "Secret customer issue",
                "summary": "Contains private business context",
                "status": "ready",
                "type": "improvement",
                "project": "demo-workspace",
                "requester": "owner_u",
                "ref": "chat:secret-1",
                "links": ["https://internal.example/doc"],
            },
        }
        db = FakeData([src_rec])
        wi = work_items.WorkItems(db, "demo-workspace", None)
        res = wi.spawn(
            "WI-src",
            to_space="loome",
            title="Generic harness fix",
            summary="Public-safe summary",
            repos=["loome"],
            by="owner_u",
        )
        new_id = res["spawned"]["id"]
        new_rec = db.get(new_id)
        self.assertEqual(new_rec["data"]["project"], "loome")
        self.assertEqual(new_rec["data"]["title"], "Generic harness fix")
        self.assertEqual(new_rec["data"]["summary"], "Public-safe summary")
        self.assertNotIn("private business context", json.dumps(new_rec["data"]))
        fb_rec = db.get(res["feedback_id"])
        self.assertEqual(fb_rec["kind"], "feedback")
        self.assertEqual(fb_rec["data"]["raw_context"]["raw_summary"], "Contains private business context")
        self.assertIn({"src": new_id, "rel": "derived_from", "dst": src_rec["id"]}, db.links)
        self.assertIn({"src": src_rec["id"], "rel": "depends_on", "dst": new_id}, db.links)


if __name__ == "__main__":
    unittest.main()
