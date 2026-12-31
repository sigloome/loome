"""Tests for WI-5160de9a: automatic parent/derived_from linking and workbench exposure."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core" / "delivery-workflow"))

import autopilot  # noqa: E402
import landscape  # noqa: E402
import work_items  # noqa: E402


def _make_store(tmp: Path) -> work_items.Data:
    db_path = tmp / "loome.db"
    db = work_items.Data(db=str(db_path), home=tmp)
    db.ensure()
    return db


def _add_wi(
    db: work_items.Data,
    *,
    title: str,
    wtype: str = "feature",
    status: str = "in_progress",
    visibility: str = "shared",
    project: str = "proj-a",
    number: str | None = None,
    full_number: str | None = None,
    parent: str | None = None,
    bucket: str = "work",
    summary: str | None = None,
) -> dict:
    payload = {
        "title": title,
        "type": wtype,
        "status": status,
        "visibility": visibility,
        "bucket": bucket,
        "project": project,
        "received_at": "2026-12-24T00:00:00+00:00",
        "updated_at": "2026-12-24T00:00:00+00:00",
    }
    if parent:
        payload["parent"] = parent
    if full_number:
        payload["legacy"] = [full_number]
        payload["ref"] = full_number
    elif number:
        payload["legacy"] = [number]
        payload["ref"] = number
    if summary:
        payload["summary"] = summary
    return db.add("work_item", payload)["record"]


class FindStructuralParentTest(unittest.TestCase):
    def _cand(
        self,
        wid: str,
        number: str,
        *,
        wtype: str = "epic",
        vis: str = "shared",
        project: str = "proj-a",
        parent: str | None = None,
        status: str = "in_progress",
        title: str = "synthetic parent",
    ) -> dict:
        return {
            "_id": wid,
            "_alias": f"WI-{wid[-8:]}",
            "_numbers": {"number": number, "full_number": number},
            "type": wtype,
            "visibility": vis,
            "project": project,
            "parent": parent,
            "status": status,
            "bucket": "work",
            "title": title,
        }

    def test_protocol_prefix_match(self):
        p = self._cand("wi-123", "1.2.3", title="Release 1.2.3 epic")
        child = {
            "_id": "wi-t15",
            "_numbers": {"number": "T-15", "full_number": "1.2.3/T-15"},
            "type": "task",
            "visibility": "shared",
            "project": "proj-a",
            "bucket": "work",
            "title": "Sample task",
        }
        m = work_items.find_structural_parent(child, [p, child])
        self.assertIsNotNone(m)
        self.assertEqual(m["target"]["_id"], "wi-123")
        self.assertEqual(m["match_type"], "protocol_prefix")

    def test_title_number_ref_match(self):
        p = self._cand("wi-123", "1.2.3", title="Release 1.2.3 epic")
        child = {
            "_id": "wi-sub1",
            "type": "feature",
            "visibility": "shared",
            "project": "proj-a",
            "bucket": "work",
            "title": "1.2.3 checkout flow adjustment",
        }
        m = work_items.find_structural_parent(child, [p, child])
        self.assertIsNotNone(m)
        self.assertEqual(m["target"]["_id"], "wi-123")
        self.assertEqual(m["match_type"], "number_ref")

    def test_summary_fallback_and_decision_ref_ignored(self):
        p = self._cand("wi-123", "1.2.3", title="Release 1.2.3 epic")
        child_ok = {
            "_id": "wi-sub2",
            "type": "task",
            "visibility": "shared",
            "project": "proj-a",
            "bucket": "work",
            "title": "Retry handler update",
            "summary": "1.2.3 follow-up verification",
        }
        m = work_items.find_structural_parent(child_ok, [p, child_ok])
        self.assertIsNotNone(m)
        self.assertEqual(m["target"]["_id"], "wi-123")

        child_dec = {
            "_id": "wi-dec",
            "type": "bug",
            "visibility": "private",
            "project": "proj-a",
            "bucket": "work",
            "title": "[decision_conflict] item linked to superseded decision 1.2.3/D-101",
        }
        self.assertIsNone(work_items.find_structural_parent(child_dec, [p, child_dec]))

    def test_multi_version_combo_and_ambiguity_skipped(self):
        p1 = self._cand("wi-122", "1.2.2", title="1.2.2")
        p2 = self._cand("wi-123", "1.2.3", title="1.2.3")
        combo = {
            "_id": "wi-combo",
            "type": "feature",
            "visibility": "shared",
            "project": "proj-a",
            "bucket": "work",
            "title": "1.2.2+1.2.3 release checklist",
        }
        self.assertIsNone(work_items.find_structural_parent(combo, [p1, p2, combo]))

        ambig = {
            "_id": "wi-ambig",
            "type": "feature",
            "visibility": "shared",
            "project": "proj-a",
            "bucket": "work",
            "title": "1.2.2 and 1.2.3 shared rollout",
        }
        self.assertIsNone(work_items.find_structural_parent(ambig, [p1, p2, ambig]))

    def test_epic_tie_break_project_boundary_status_and_multi_hop_cycle(self):
        non_epic = self._cand("wi-ne", "1.2.3", wtype="feature", title="1.2.3 feature")
        epic = self._cand("wi-ep", "1.2.3", wtype="epic", title="1.2.3 epic")
        child = {
            "_id": "wi-ch",
            "type": "task",
            "visibility": "shared",
            "project": "proj-a",
            "bucket": "work",
            "title": "1.2.3 worker fix",
        }
        m = work_items.find_structural_parent(child, [non_epic, epic, child])
        self.assertIsNotNone(m)
        self.assertEqual(m["target"]["_id"], "wi-ep")

        # Cross-project candidate must be skipped.
        other_proj = self._cand("wi-other", "1.2.3", project="proj-b", title="1.2.3 other")
        self.assertIsNone(work_items.find_structural_parent(child, [other_proj, child]))

        # Invalid closed statuses must be skipped.
        for bad_status in ("duplicate", "declined", "cancelled"):
            bad_parent = self._cand(f"wi-{bad_status}", "1.2.3", status=bad_status)
            self.assertIsNone(work_items.find_structural_parent(child, [bad_parent, child]))

        # Multi-hop cycle (a -> b -> c, trying to set c -> a) must be skipped.
        pa = self._cand("wi-a", "1.2.3", wtype="feature", parent="wi-b")
        pb = self._cand("wi-b", "1.2.4", wtype="feature", parent="wi-c")
        pc = {
            "_id": "wi-c",
            "type": "feature",
            "visibility": "shared",
            "project": "proj-a",
            "bucket": "work",
            "title": "1.2.3 cycle candidate",
        }
        self.assertIsNone(work_items.find_structural_parent(pc, [pa, pb, pc]))

    def test_telemetry_epic_existing_parent_and_privacy_guarded(self):
        p_priv = self._cand("wi-123p", "1.2.3", vis="private", title="1.2.3")
        p_pub = self._cand("wi-123", "1.2.3", vis="shared", title="1.2.3")
        shared_child = {
            "_id": "wi-sc", "type": "feature", "visibility": "shared", "project": "proj-a",
            "bucket": "work", "title": "1.2.3 child",
        }
        self.assertIsNone(work_items.find_structural_parent(shared_child, [p_priv, shared_child]))

        priv_child = {
            "_id": "wi-pc", "type": "feature", "visibility": "private", "project": "proj-a",
            "bucket": "work", "title": "1.2.3 child",
        }
        m = work_items.find_structural_parent(priv_child, [p_pub, priv_child])
        self.assertIsNotNone(m)
        self.assertEqual(m["target"]["_id"], "wi-123")

        telemetry = {
            "_id": "wi-tel", "type": "bug", "visibility": "private", "project": "proj-a",
            "bucket": "telemetry", "title": "1.2.3 error",
        }
        self.assertIsNone(work_items.find_structural_parent(telemetry, [p_pub, telemetry]))

        epic = {
            "_id": "wi-ep", "type": "epic", "visibility": "shared", "project": "proj-a",
            "bucket": "work", "title": "1.2.3 extra epic",
        }
        self.assertIsNone(work_items.find_structural_parent(epic, [p_pub, epic]))

        already = {
            "_id": "wi-al", "type": "feature", "visibility": "shared", "project": "proj-a",
            "bucket": "work", "title": "1.2.3 child", "parent": "wi-other",
        }
        self.assertIsNone(work_items.find_structural_parent(already, [p_pub, already]))

    def test_sanitize_prep_data_digest_parent(self):
        item = {"id": "wi-1", "prep_kind": "feature", "type": "feature"}
        res = autopilot._sanitize_prep_data(
            {"type": "feature", "summary": "belongs to 1.2.3", "digest": {"parent": "  1.2.3  "}},
            item, "research/work-items/WI-1/prep.md", None,
        )
        self.assertIsNotNone(res)
        self.assertEqual(res["digest"]["parent"], "1.2.3")

        res_blank = autopilot._sanitize_prep_data(
            {"type": "feature", "summary": "no parent", "digest": {"parent": "   "}},
            item, "research/work-items/WI-1/prep.md", None,
        )
        self.assertIsNotNone(res_blank)
        self.assertNotIn("parent", res_blank.get("digest", {}))


class AutoLinkAndLandscapeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = _make_store(self.root)
        self.q = work_items.WorkItems(self.db, None, None)

    def tearDown(self):
        self.tmp.cleanup()

    def test_auto_link_parents_dry_run_apply_and_idempotent(self):
        p = _add_wi(self.db, title="Release 1.2.3 epic", wtype="epic", status="in_progress", number="1.2.3")
        c1 = _add_wi(self.db, title="1.2.3 migration checklist", wtype="feature", status="in_progress")
        c2 = _add_wi(self.db, title="Batch importer task", wtype="task", status="ready", full_number="1.2.3/T-15")
        unrelated = _add_wi(self.db, title="Independent tool tweak", wtype="improvement", status="in_progress")

        dry = self.q.auto_link_parents(dry_run=True)
        self.assertEqual({r["id"] for r in dry}, {c1["id"], c2["id"]})
        self.assertTrue(all(r["parent"] == p["id"] for r in dry))
        self.assertIsNone(self.db.get(c1["id"])["data"].get("parent"))

        applied = self.q.auto_link_parents(dry_run=False)
        self.assertEqual({r["id"] for r in applied}, {c1["id"], c2["id"]})
        self.assertEqual(self.db.get(c1["id"])["data"].get("parent"), p["id"])
        self.assertEqual(self.db.get(c2["id"])["data"].get("parent"), p["id"])
        self.assertIsNone(self.db.get(unrelated["id"])["data"].get("parent"))

        # Second pass is a no-op.
        self.assertEqual(self.q.auto_link_parents(dry_run=False), [])

    def test_cli_work_item_auto_link(self):
        p = _add_wi(self.db, title="Release 1.2.3 epic", wtype="epic", status="in_progress", number="1.2.3")
        c = _add_wi(self.db, title="1.2.3 CLI child item", wtype="feature", status="in_progress")
        cmd_base = [
            sys.executable, "-B", str(ROOT / "core" / "delivery-workflow" / "delivery.py"),
            "--db", str(self.db.db), "work-item", "auto-link", "--no-sync",
        ]
        env = {"HOME": str(self.root), "PATH": "/usr/bin:/bin"}
        dry_proc = subprocess.run([*cmd_base, "--dry-run"], capture_output=True, text=True, env=env, check=True)
        dry_env = json.loads(dry_proc.stdout)
        self.assertTrue(dry_env["ok"])
        self.assertTrue(dry_env["data"]["dry_run"])
        self.assertEqual(dry_env["data"]["count"], 1)
        self.assertEqual(dry_env["data"]["linked"][0]["id"], c["id"])
        self.assertEqual(dry_env["data"]["linked"][0]["parent"], p["id"])
        self.assertIsNone(self.db.get(c["id"])["data"].get("parent"))

        run_proc = subprocess.run([*cmd_base, "--by", "test:cli"], capture_output=True, text=True, env=env, check=True)
        run_env = json.loads(run_proc.stdout)
        self.assertTrue(run_env["ok"])
        self.assertFalse(run_env["data"]["dry_run"])
        self.assertEqual(run_env["data"]["count"], 1)
        self.assertEqual(self.db.get(c["id"])["data"].get("parent"), p["id"])

    def test_prep_apply_supports_digest_parent_and_guards(self):
        p = _add_wi(self.db, title="Release 1.2.3 epic", wtype="epic", status="in_progress", number="1.2.3")
        child = _add_wi(self.db, title="Edge case fix", wtype="feature", status="intake", visibility="private")
        self.q.prep_record(SimpleNamespace(
            id=child["id"],
            by="autopilot:prep",
            data={
                "type": "feature",
                "summary": "Belongs under 1.2.3 epic",
                "confidence": "high",
                "digest": {"parent": p["id"]},
            },
        ))
        # Dry-run reports plan without mutating.
        dry = self.q.prep_apply(SimpleNamespace(
            id=child["id"], by="owner", decision=None, priority=None, reason=None, dry_run=True,
        ))
        self.assertIn(f"parent {p['number']}", dry["applied"])
        self.assertIsNone(self.db.get(child["id"])["data"].get("parent"))

        res = self.q.prep_apply(SimpleNamespace(
            id=child["id"], by="owner", decision=None, priority=None, reason=None, dry_run=False,
        ))
        self.assertIn(f"parent {p['number']}", res["applied"])
        self.assertEqual(self.db.get(child["id"])["data"].get("parent"), p["id"])

        # Existing parent is preserved.
        other_p = _add_wi(self.db, title="Other epic", wtype="epic", status="in_progress", number="2.0.0")
        self.q.prep_record(SimpleNamespace(
            id=child["id"],
            by="autopilot:prep",
            data={"type": "feature", "summary": "Reparent attempt", "confidence": "high",
                  "digest": {"parent": other_p["id"]}},
        ))
        self.q.prep_apply(SimpleNamespace(
            id=child["id"], by="owner", decision=None, priority=None, reason=None, dry_run=False,
        ))
        self.assertEqual(self.db.get(child["id"])["data"].get("parent"), p["id"])

        # Shared item under private parent is skipped.
        priv_parent = _add_wi(self.db, title="Private epic", wtype="epic", status="in_progress", visibility="private")
        shared_item = _add_wi(self.db, title="Shared item", wtype="feature", status="intake", visibility="shared")
        self.q.prep_record(SimpleNamespace(
            id=shared_item["id"],
            by="autopilot:prep",
            data={"type": "feature", "summary": "priv parent", "confidence": "high",
                  "digest": {"parent": priv_parent["id"]}},
        ))
        self.q.prep_apply(SimpleNamespace(
            id=shared_item["id"], by="owner", decision=None, priority=None, reason=None, dry_run=False,
        ))
        self.assertIsNone(self.db.get(shared_item["id"])["data"].get("parent"))

        # Multi-hop cycle (a -> b, b -> a) is rejected by prep_record (_check_digest_refs).
        node_a = _add_wi(self.db, title="Cycle A", wtype="feature", status="intake", visibility="private")
        node_b = _add_wi(self.db, title="Cycle B", wtype="feature", status="intake", visibility="private",
                         parent=node_a["id"])
        with self.assertRaises(work_items.WorkItemError) as ctx:
            self.q.prep_record(SimpleNamespace(
                id=node_a["id"],
                by="autopilot:prep",
                data={"type": "feature", "summary": "cycle", "confidence": "high",
                      "digest": {"parent": node_b["id"]}},
            ))
        self.assertEqual(ctx.exception.code, "invalid")

        # Direct self-parent is rejected.
        with self.assertRaises(work_items.WorkItemError) as ctx_self:
            self.q.prep_record(SimpleNamespace(
                id=node_a["id"],
                by="autopilot:prep",
                data={"type": "feature", "summary": "self", "confidence": "high",
                      "digest": {"parent": node_a["id"]}},
            ))
        self.assertEqual(ctx_self.exception.code, "usage")

        # Non-work_item parent is rejected.
        dec = self.db.add("decision", {"title": "Sample decision", "decision": "ok", "status": "decided",
                                       "project": "proj-a"})["record"]
        with self.assertRaises(work_items.WorkItemError) as ctx_kind:
            self.q.prep_record(SimpleNamespace(
                id=node_a["id"],
                by="autopilot:prep",
                data={"type": "feature", "summary": "wrong kind", "confidence": "high",
                      "digest": {"parent": dec["id"]}},
            ))
        self.assertEqual(ctx_kind.exception.code, "usage")

    def test_landscape_exposes_derived_from_and_referenced_parent(self):
        p = _add_wi(self.db, title="Release 1.2.3 epic", wtype="epic", status="done", number="1.2.3")
        up = _add_wi(self.db, title="Original request", wtype="feature", status="done")
        child = _add_wi(self.db, title="1.2.3 follow-up", wtype="improvement", status="in_progress", parent=p["id"])
        self.db.link(child["id"], "derived_from", up["id"])

        wi_view = landscape._work_items(self.db, None, full=False, keep=set())
        open_by_id = {row["id"]: row for row in wi_view["open"]}
        ref_by_id = {row["id"]: row for row in wi_view.get("referenced", [])}
        self.assertIn(child["id"], open_by_id)
        self.assertEqual(open_by_id[child["id"]].get("parent"), p["id"])
        self.assertEqual(open_by_id[child["id"]].get("derived_from"), [up["id"]])
        self.assertIn(p["id"], ref_by_id)
        self.assertIn(up["id"], ref_by_id)

    def test_landscape_includes_truncated_live_derived_from_target(self):
        old_cap = landscape.WORK_ITEMS_PER_STATE
        landscape.WORK_ITEMS_PER_STATE = 1
        try:
            shown_wi = _add_wi(self.db, title="Shown item", wtype="feature", status="in_progress")
            # Force later timestamp/id so the second open item is truncated out of `shown`.
            trunc_wi = self.db.add("work_item", {
                "title": "Truncated live upstream",
                "type": "feature",
                "status": "in_progress",
                "visibility": "shared",
                "project": "proj-a",
                "received_at": "2026-12-28T00:00:00+00:00",
                "updated_at": "2026-12-28T00:00:00+00:00",
            })["record"]
            self.db.link(shown_wi["id"], "derived_from", trunc_wi["id"])

            wi_view = landscape._work_items(self.db, None, full=False, keep=set())
            open_ids = {row["id"] for row in wi_view["open"]}
            ref_ids = {row["id"] for row in wi_view.get("referenced", [])}
            self.assertIn(shown_wi["id"], open_ids)
            self.assertNotIn(trunc_wi["id"], open_ids)
            self.assertIn(trunc_wi["id"], ref_ids)
        finally:
            landscape.WORK_ITEMS_PER_STATE = old_cap


if __name__ == "__main__":
    unittest.main()
