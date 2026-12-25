"""Contract tests for WI-50851460: single-source repo:branch / scope@branch parsing,
enum reuse from core/store/model.py, branch stage derivation, and branch protection.
"""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core" / "store"))
sys.path.insert(0, str(ROOT / "core" / "delivery-workflow"))

import autopilot  # noqa: E402
import branch_push  # noqa: E402
import branch_sync  # noqa: E402
import branches  # noqa: E402
import checks  # noqa: E402
import delivery  # noqa: E402
import model  # noqa: E402
import ops  # noqa: E402
import personal_main  # noqa: E402
import testing  # noqa: E402
import work_items  # noqa: E402
import worktree_gc  # noqa: E402


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


class TestSingleSourceContracts(unittest.TestCase):
    """[WI-50851460] F-05, F-06, F-07, F-12, F-18 contract checks."""

    # -- F-05: parse_repo_ref -------------------------------------------------

    def test_parse_repo_ref_variants(self):
        self.assertEqual(model.parse_repo_ref("app"), ("app", None))
        self.assertEqual(model.parse_repo_ref("app:proto/x"), ("app", "proto/x"))
        self.assertEqual(model.parse_repo_ref("app:a:b"), ("app", "a:b"))
        self.assertEqual(model.parse_repo_ref(" app : feat/y "), ("app", "feat/y"))
        self.assertEqual(model.parse_repo_ref("app:"), ("app", None))
        self.assertEqual(model.parse_repo_ref(""), ("", None))

    def test_ops_in_repo_uses_parse_repo_ref_and_scope(self):
        self.assertTrue(ops._in_repo({"repos": ["app:proto/x"]}, "app"))
        self.assertTrue(ops._in_repo({"scopes": ["app@proto/x:src/*.py"]}, "app"))
        self.assertFalse(ops._in_repo({"repos": ["other:proto/x"]}, "app"))

    def test_work_items_repo_filter_matches_repo_branch(self):
        self.assertTrue(work_items._repos_match_filter(["app:proto/x"], ["app"]))
        self.assertTrue(work_items._repos_match_filter(["app:proto/x"], ["app:proto/x"]))
        self.assertFalse(work_items._repos_match_filter(["app:proto/x"], ["app:proto/y"]))
        self.assertFalse(work_items._repos_match_filter(["other:proto/x"], ["app"]))

    def test_delivery_resolve_repo_strips_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "proj"
            sibling = Path(tmp) / "myapp"
            root.mkdir()
            sibling.mkdir()
            self.assertEqual(delivery.resolve_repo(root, "myapp:proto/demo"), sibling.resolve())
            self.assertIsNone(delivery.resolve_repo(root, ":proto/demo"))

    def test_autopilot_unresolved_repos_strips_branch(self):
        seen: list[str] = []

        def fake_resolve(name: str) -> Path | None:
            seen.append(name)
            return Path("/tmp/fake") if name == "myapp" else None

        unresolved = autopilot._unresolved_repos(fake_resolve, {"repos": ["myapp:proto/demo", "missing:feat/x"]})
        self.assertEqual(seen, ["myapp", "missing"])
        self.assertEqual(unresolved, ["missing:feat/x"])

    # -- F-06: parse_scope ----------------------------------------------------

    def test_parse_scope_variants(self):
        self.assertEqual(model.parse_scope("app:src/*.py"), ("app", None, "src/*.py"))
        self.assertEqual(model.parse_scope("app@proto/x:src/**/*.ts"), ("app", "proto/x", "src/**/*.ts"))
        self.assertEqual(model.parse_scope("app@main:"), ("app", "main", ""))
        self.assertEqual(model.parse_scope("app"), ("app", None, ""))

    def test_checks_and_testing_support_branch_qualified_scopes(self):
        self.assertEqual(checks._parse_scope("app@proto/x:src/**/*.ts"), ("app", "src/**/*.ts"))
        self.assertFalse(checks._scope_wider(["app@proto/x:src/a.ts"], ["app:src/**"]))
        self.assertTrue(checks._scopes_overlap(["app@proto/x:src/*.ts"], ["app:src/a.ts"]))
        self.assertTrue(testing.scope_matches(["app@proto/x:src/**/*.ts"], "app", "src/ui/a.ts"))
        self.assertFalse(testing.scope_matches(["app@proto/x:src/**/*.ts"], "other", "src/ui/a.ts"))

    # -- F-07: top-level branch stage derivation & req glob matching ----------

    def test_derive_stage_uses_top_level_branch(self):
        self.assertEqual(model.derive_stage("work_item", {"branch": "proto/edu-1"}), "prototype")
        self.assertEqual(model.derive_stage("work_item", {"branch": "feat/auth"}), "dev")
        with self.assertRaises(model.ModelError):
            model.derive_stage("work_item", {"branch": "proto/edu-1", "repos": ["app:main"]})

    def test_linked_requirement_branches_supports_repo_glob(self):
        class FakeDB:
            def get(self, _id):
                raise delivery.data_mod.DataError("not_found", "missing", 1)

        conf = SimpleNamespace(
            delivery={"branches": {"requirements": {"REQ-1": ["my-*:feat/req-1"]}}}
        )
        rec = {"id": "wi-1", "kind": "work_item", "alias": "WI-1", "data": {"legacy": ["REQ-1"]}, "links": {"out": []}}
        got = delivery._linked_requirement_branches_for(conf, FakeDB(), rec, repo_names=["my-app:proto/x"])
        self.assertEqual(got, ["feat/req-1"])
        got_miss = delivery._linked_requirement_branches_for(conf, FakeDB(), rec, repo_names=["other-app"])
        self.assertEqual(got_miss, [])

    # -- F-12: single-source enum reuse ---------------------------------------

    def test_enum_single_source(self):
        importer = _load_module("iter_importer_wi50851460", ROOT / "adapters" / "iteration-record" / "store" / "importer.py")
        renderer = _load_module("mermaid_renderer_wi50851460", ROOT / "adapters" / "mermaid" / "workbench" / "renderer.py")

        self.assertIs(work_items.STATES, model.WORK_ITEM_STATES)
        self.assertIs(work_items.TYPES, model.WORK_ITEM_TYPES)
        self.assertIs(work_items.BUCKETS, model.WORK_ITEM_BUCKETS)
        self.assertIs(work_items.VISIBILITIES, model.WORK_ITEM_VISIBILITIES)
        self.assertIs(work_items.PROMOTED_STATES, model.PROMOTED_WORK_ITEM_STATES)
        self.assertIs(work_items.PRIVATE_ONLY_FIELDS, model.PRIVATE_ONLY_WORK_ITEM_FIELDS)

        self.assertIs(importer.VALID_TYPES, model.DECISION_TYPES)
        self.assertIs(importer.VALID_WORK_ITEM_TYPES, model.WORK_ITEM_TYPES)
        self.assertIs(importer.PRIVATE_FEEDBACK_FIELDS, model.PRIVATE_ONLY_WORK_ITEM_FIELDS)
        for st in model.WORK_ITEM_STATES:
            self.assertEqual(importer.LEGACY_STATE_MAP[st], st)

        for col in renderer._WI_COLUMNS:
            self.assertIn(col, model.WORK_ITEM_STATES)

    # -- F-18: is_branch_protected --------------------------------------------

    def test_is_branch_protected_and_consumers(self):
        dcfg = {
            "branches": {
                "protect": ["feat/hold-*", "web-*:spike/*"],
                "requirements": {"R1": ["api:req/r1"]},
            }
        }
        self.assertTrue(model.is_branch_protected("any", "feat/hold-123", dcfg))
        self.assertTrue(model.is_branch_protected("web-app", "spike/test", dcfg))
        self.assertFalse(model.is_branch_protected("api", "spike/test", dcfg))
        self.assertFalse(model.is_branch_protected("api", "req/r1", dcfg))
        self.assertTrue(model.is_branch_protected("api", "req/r1", dcfg, include_requirements=True))

        self.assertTrue(branches._matches("web-app", "spike/test", "web-*:spike/*"))
        self.assertTrue(
            personal_main._is_excluded_branch(
                "feat/hold-123", "loome/u/master", "main", "loome", "u",
                repo_name="api", delivery_cfg=dcfg,
            )
        )
        self.assertFalse(
            personal_main._is_excluded_branch(
                "feat/normal", "loome/u/master", "main", "loome", "u",
                repo_name="api", delivery_cfg=dcfg,
            )
        )
        self.assertTrue(branch_push.is_release_branch("feat/hold-123", repo_name="api", delivery_cfg=dcfg))
        self.assertFalse(branch_push.is_release_branch("feat/normal", repo_name="api", delivery_cfg=dcfg))
        self.assertTrue(worktree_gc._is_branch_protected_gc(Path("/tmp/api"), "feat/hold-123", dcfg))
        self.assertFalse(worktree_gc._is_branch_protected_gc(Path("/tmp/api"), "feat/normal", dcfg))


if __name__ == "__main__":
    unittest.main()
