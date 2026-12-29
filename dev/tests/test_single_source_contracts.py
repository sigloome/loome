"""Contract and sociable integration tests for WI-50851460: single-source repo:branch /
scope@branch parsing, enum reuse from core/store/model.py, branch stage derivation,
and branch protection wiring.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core" / "store"))
sys.path.insert(0, str(ROOT / "core" / "delivery-workflow"))

import autopilot  # noqa: E402
import branch_push  # noqa: E402
import branch_sync  # noqa: E402
import branches  # noqa: E402
import checks  # noqa: E402
import config as delivery_cfg_mod  # noqa: E402
import delivery  # noqa: E402
import model  # noqa: E402
import ops  # noqa: E402
import personal_main  # noqa: E402
import testing  # noqa: E402
import work_items  # noqa: E402
import worktree_gc  # noqa: E402
from adapters.sqlite.store.backend import open_memory, open_store  # noqa: E402


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _init_git_repo(path: Path, branch: str = "main") -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", branch, str(path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "t@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "T"], check=True, capture_output=True)
    (path / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "init"], check=True, capture_output=True)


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
        self.assertTrue(work_items._repos_match_filter(["app:proto/x"], ["app:"]))
        self.assertTrue(work_items._repos_match_filter([" app : proto/x "], ["app"]))
        self.assertFalse(work_items._repos_match_filter(["app:proto/x"], ["app:proto/y"]))
        self.assertFalse(work_items._repos_match_filter(["other:proto/x"], ["app"]))

    def test_work_items_list_and_next_match_repo_branch(self):
        class FakeData:
            def __init__(self, recs):
                self._recs = recs

            def q(self, kind=None, project=None, limit=None):
                return [r for r in self._recs if kind is None or r["kind"] == kind]

            def get_many(self, idents):
                wanted = set(idents)
                return [r for r in self._recs if r["id"] in wanted]

            def get(self, ident):
                for r in self._recs:
                    if r["id"] == ident:
                        return r
                raise work_items.DataError("not_found", ident, 1)

        rec = {
            "id": "wi-11111111-1111-7111-8111-111111111111",
            "kind": "work_item",
            "alias": "WI-11111111",
            "rev": 1,
            "data": {
                "title": "Proto item",
                "type": "feature",
                "status": "ready",
                "visibility": "shared",
                "bucket": "work",
                "project": "demo",
                "auto_start": True,
                "priority": "P1",
                "repos": ["myapp:proto/edu-1"],
            },
            "links": {"out": [], "in": []},
        }
        wi = work_items.WorkItems(FakeData([rec]), "demo", None)
        listed = wi.list(statuses=["ready"], assignees=None, repos=["myapp"])
        self.assertEqual([i["id"] for i in listed], [rec["id"]])
        nxt = wi.next(repos=["myapp"])
        self.assertIsNotNone(nxt)
        self.assertEqual(nxt["id"], rec["id"])
        self.assertIsNone(wi.next(repos=["other"]))

    def test_delivery_resolve_repo_strips_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "proj"
            sibling = Path(tmp) / "myapp"
            root.mkdir()
            sibling.mkdir()
            self.assertEqual(delivery.resolve_repo(root, "myapp:proto/demo"), sibling.resolve())
            self.assertIsNone(delivery.resolve_repo(root, ":proto/demo"))

    def test_autopilot_unresolved_repos_and_row_touches_repo_strip_branch(self):
        seen: list[str] = []

        def fake_resolve(name: str) -> Path | None:
            seen.append(name)
            return Path("/tmp/fake") if name == "myapp" else None

        unresolved = autopilot._unresolved_repos(fake_resolve, {"repos": ["myapp:proto/demo", "missing:feat/x"]})
        self.assertEqual(seen, ["myapp", "missing"])
        self.assertEqual(unresolved, ["missing:feat/x"])
        row = {"start_args": {"autopilot": {"item": {"repos": ["myapp:proto/demo"]}}}}
        self.assertTrue(autopilot._row_touches_repo(row, "myapp", Path("/tmp/other")))
        self.assertFalse(autopilot._row_touches_repo(row, "other", Path("/tmp/other")))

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

    def test_derive_stage_top_level_branch_and_cross_stage_update(self):
        self.assertEqual(model.derive_stage("work_item", {"branch": "proto/edu-1"}), "prototype")
        self.assertEqual(model.derive_stage("work_item", {"branch": "feat/auth"}), "dev")
        # testrun carries top-level `branch` and must NOT be stamped with `stage`.
        self.assertIsNone(model.derive_stage("testrun", {"branch": "proto/edu-1"}))
        with self.assertRaises(model.ModelError):
            model.derive_stage("work_item", {"branch": "proto/edu-1", "repos": ["app:main"]})

        db = open_memory("test-dev")
        with db.tx():
            created = ops.add(db, "work_item", {
                "title": "Cross-stage branch item",
                "branch": "proto/edu-1",
                "project": "demo",
            })
            ident = created["record"]["id"]
            self.assertEqual(created["record"]["data"].get("stage"), "prototype")
            updated = ops.update(db, ident, {"branch": "feat/edu-1"}, expect_rev=None)
            self.assertEqual(updated["record"]["data"].get("stage"), "dev")
            tr = ops.add(db, "testrun", {"title": "Run on proto", "branch": "proto/edu-1"})
            self.assertNotIn("stage", tr["record"]["data"])

    def test_delivery_autopilot_hooks_repo_branches_glob(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "project.json"
            cfg_path.write_text(
                json.dumps({"delivery": {"project": "demo", "branches": {"requirements": {"R-1": ["my-*:feat/req-1"]}}}}),
                encoding="utf-8",
            )
            args = SimpleNamespace(config=str(cfg_path), db=str(Path(tmp) / "loome.db"))
            hooks = delivery.autopilot_hooks(args)
            self.assertIn("feat/req-1", hooks["repo_branches"]("my-app:proto/x"))
            self.assertNotIn("feat/req-1", hooks["repo_branches"]("other-app"))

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

        self.assertIs(work_items.STATES, work_items.store_model.WORK_ITEM_STATES)
        self.assertIs(work_items.TYPES, work_items.store_model.WORK_ITEM_TYPES)
        self.assertIs(work_items.BUCKETS, work_items.store_model.WORK_ITEM_BUCKETS)
        self.assertIs(work_items.VISIBILITIES, work_items.store_model.WORK_ITEM_VISIBILITIES)
        self.assertIs(work_items.PROMOTED_STATES, work_items.store_model.PROMOTED_WORK_ITEM_STATES)
        self.assertIs(work_items.PRIVATE_ONLY_FIELDS, work_items.store_model.PRIVATE_ONLY_WORK_ITEM_FIELDS)
        self.assertEqual(work_items.STATES, model.WORK_ITEM_STATES)
        self.assertEqual(work_items.TYPES, model.WORK_ITEM_TYPES)
        self.assertEqual(work_items.BUCKETS, model.WORK_ITEM_BUCKETS)
        self.assertEqual(work_items.VISIBILITIES, model.WORK_ITEM_VISIBILITIES)
        self.assertEqual(work_items.PROMOTED_STATES, model.PROMOTED_WORK_ITEM_STATES)
        self.assertEqual(work_items.PRIVATE_ONLY_FIELDS, model.PRIVATE_ONLY_WORK_ITEM_FIELDS)

        self.assertIs(importer.VALID_TYPES, model.DECISION_TYPES)
        self.assertIs(importer.VALID_WORK_ITEM_TYPES, model.WORK_ITEM_TYPES)
        self.assertIs(importer.PRIVATE_FEEDBACK_FIELDS, model.PRIVATE_ONLY_WORK_ITEM_FIELDS)
        for st in model.WORK_ITEM_STATES:
            self.assertEqual(importer.LEGACY_STATE_MAP[st], st)

        for col in renderer._WI_COLUMNS:
            self.assertIn(col, model.WORK_ITEM_STATES)

    # -- F-18: is_branch_protected & real entrypoints -------------------------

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
        # branches._blocked uses is_branch_protected(..., include_requirements=True).
        conf = SimpleNamespace(delivery=dcfg)
        opts = branches.Options(conf)
        reasons = branches._blocked(
            "api", Path("/tmp/nonexistent"), [], None,
            {"branch": "req/r1", "tree": None}, opts, SimpleNamespace(of=lambda *_: []), {},
        )
        self.assertEqual([r["code"] for r in reasons], ["protected"])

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

    def test_branch_push_and_delivery_fail_closed_on_corrupt_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "myapp"
            _init_git_repo(repo)
            dcfg = {"branches": {"protect": ["feat/hold-*"]}}
            with self.assertRaises(branches.BranchesError) as ctx:
                branch_push.push(
                    Path(tmp) / "sr", None, repo_arg=str(repo), branch="feat/hold-99",
                    delivery_cfg=dcfg,
                )
            self.assertEqual(ctx.exception.code, "refused")

            corrupt_cfg = Path(tmp) / "bad.json"
            corrupt_cfg.write_text("{not-json", encoding="utf-8")
            sr = Path(tmp) / "sr"
            sr.mkdir()
            with mock.patch.object(delivery_cfg_mod, "state_root", return_value=sr):
                push_args = SimpleNamespace(
                    brcmd="push", config=str(corrupt_cfg), db=None, repo=str(repo),
                    branch="feat/ok", remote="origin", run=None, dry_run=True,
                )
                with self.assertRaises(delivery_cfg_mod.ConfigError):
                    delivery.run_branches(push_args)
                gc_args = SimpleNamespace(
                    wtcmd="gc", config=str(corrupt_cfg), db=None, apply=False, dry_run=True,
                    root=None, stale_days=None, artifact_days=None,
                )
                with self.assertRaises(delivery_cfg_mod.ConfigError):
                    delivery.run_worktree(gc_args)

    def test_autopilot_worktree_gc_phase_passes_delivery_cfg_and_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp) / "sr"
            sr.mkdir()
            proj = Path(tmp) / "proj"
            _init_git_repo(proj)
            (proj / ".loome" / "config").mkdir(parents=True)
            dcfg = {"branches": {"protect": ["feat/hold-*"]}}
            (proj / ".loome" / "config" / "project.json").write_text(
                json.dumps({"delivery": dcfg}), encoding="utf-8",
            )
            now = dt.datetime(2026, 12, 25, 12, 0, tzinfo=dt.timezone.utc)
            out: dict = {}
            captured: dict = {}

            def fake_gc(sr_arg, **kwargs):
                captured.update(kwargs)
                return {"counts": {}, "roots": []}

            home = Path(tmp) / "home"
            home.mkdir()
            env_patch = {"HOME": str(home), "LOOME_PROJECT_CONFIG": ""}
            with (
                mock.patch.dict("os.environ", env_patch, clear=False),
                mock.patch.object(autopilot.worktree_gc, "gc", side_effect=fake_gc),
            ):
                autopilot._worktree_gc_phase(sr, {}, now, out, db=None, project_root=lambda: proj)
            self.assertEqual(captured.get("delivery_cfg"), dcfg)

            # Corrupt project.json must fail closed instead of silently dropping delivery_cfg.
            (proj / ".loome" / "config" / "project.json").write_text("{corrupt", encoding="utf-8")
            with (
                mock.patch.dict("os.environ", env_patch, clear=False),
                mock.patch.object(autopilot, "_periodic_due", return_value=True),
            ):
                with self.assertRaises(delivery_cfg_mod.ConfigError):
                    autopilot._worktree_gc_phase(sr, {}, now, {}, db=None, project_root=lambda: proj)

    def test_branch_sync_does_not_skip_protected_default_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            remote = Path(tmp) / "origin.git"
            subprocess.run(["git", "init", "--bare", "-b", "main", str(remote)], check=True, capture_output=True)
            work = Path(tmp) / "myapp"
            _init_git_repo(work)
            subprocess.run(["git", "-C", str(work), "remote", "add", "origin", str(remote)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(work), "push", "-u", "origin", "main"], check=True, capture_output=True)
            res = branch_sync.sync_repo(work, check_only=True)
            self.assertEqual(res["status"], "up_to_date")
            self.assertEqual(res["default_branch"], "main")

    def test_ops_update_preserves_explicit_stage_on_branchless_repos_update(self):
        db = open_memory("test-stage-preserve")
        with db.tx():
            created = ops.add(db, "work_item", {
                "title": "Proto item",
                "status": "intake",
                "stage": "prototype",
                "repos": ["app"],
                "project": "demo",
            })
            ident = created["record"]["id"]
            self.assertEqual(created["record"]["data"].get("stage"), "prototype")
            updated = ops.update(db, ident, {"repos": ["app", "web"]}, expect_rev=None)
            self.assertEqual(updated["record"]["data"].get("stage"), "prototype")
            rederived = ops.update(db, ident, {"repos": ["app:release/v1"]}, expect_rev=None)
            self.assertEqual(rederived["record"]["data"].get("stage"), "online")
            # Single-string repos/scopes must normalize cleanly before derive_stage.
            single_str = ops.update(db, ident, {"repos": "app:proto/x"}, expect_rev=None)
            self.assertEqual(single_str["record"]["data"].get("repos"), ["app:proto/x"])
            self.assertEqual(single_str["record"]["data"].get("stage"), "prototype")
            # Invalid repos type must raise ModelError("invalid", ...), not TypeError.
            with self.assertRaises(model.ModelError) as cm:
                ops.update(db, ident, {"repos": 123}, expect_rev=None)
            self.assertEqual(cm.exception.code, "invalid")

    def test_work_items_edit_stage_rederivation_and_model_error_wrapping(self):
        import work_items
        from data import Data
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            sr = Path(tmp) / "sr"
            sr.mkdir()
            db_path = Path(tmp) / "store.db"
            data = Data(db=str(db_path), home=home, no_sync=True)
            data.run("init")
            wi = work_items.WorkItems(data, "demo", None, state_root=sr)
            created = data.add("work_item", {
                "title": "Edit stage item",
                "status": "intake",
                "stage": "prototype",
                "repos": ["app"],
                "project": "demo",
            })
            ident = created["record"]["id"]
            # Branchless repo edit preserves explicit stage.
            args_branchless = SimpleNamespace(
                id=ident, title=None, type=None, repo=["app", "web"], branch=None,
                due=None, assignee=None, trigger=None, unblock_delay=None, fixed_in=None,
                link=None, attachment=None, parent=None, clear_trigger=False,
                clear_unblock_delay=False, source_ref="test", note=None, retry=False,
                summary=None, requester=None, clear_due=False, clear_assignee=False,
                clear_fixed_in=False, priority=None, project=None, review=False, by="test",
            )
            wi.edit(args_branchless)
            self.assertEqual(data.get(ident)["data"].get("stage"), "prototype")
            # Cross-stage branch+repo edit on branchless item raises WorkItemError, not raw ModelError.
            c2 = data.add("work_item", {
                "title": "Conflict edit",
                "status": "intake",
                "repos": ["app"],
                "project": "demo",
            })
            wi2_id = c2["record"]["id"]
            args_conflict = SimpleNamespace(**{
                **vars(args_branchless),
                "id": wi2_id,
                "branch": "proto/x",
                "repo": ["app:main"],
            })
            with self.assertRaises(work_items.WorkItemError):
                wi.edit(args_conflict)
            # Valid cross-stage branch update re-derives stage.
            args_valid = SimpleNamespace(**{
                **vars(args_branchless),
                "id": ident,
                "branch": "feat/new",
                "repo": ["app"],
            })
            wi.edit(args_valid)
            self.assertEqual(data.get(ident)["data"].get("stage"), "dev")
            # Conflicting edit on an already-branched item must also raise WorkItemError (no short-circuit).
            args_conflict_branched = SimpleNamespace(**{
                **vars(args_branchless),
                "id": ident,
                "branch": "proto/x",
                "repo": ["app:main"],
            })
            with self.assertRaises(work_items.WorkItemError):
                wi.edit(args_conflict_branched)

    def test_personal_main_status_excludes_protected_branch_on_git_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            fake_home.mkdir()
            remote = Path(tmp) / "origin.git"
            subprocess.run(["git", "init", "--bare", "-b", "main", str(remote)], check=True, capture_output=True)
            work = Path(tmp) / "myapp"
            _init_git_repo(work)
            subprocess.run(["git", "-C", str(work), "remote", "add", "origin", str(remote)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(work), "push", "-u", "origin", "main"], check=True, capture_output=True)
            for br, fname in (("feat/hold-1", "hold.txt"), ("feat/normal", "normal.txt")):
                subprocess.run(["git", "-C", str(work), "checkout", "-b", br, "main"], check=True, capture_output=True)
                (work / fname).write_text(f"{br}\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(work), "add", fname], check=True, capture_output=True)
                subprocess.run(["git", "-C", str(work), "commit", "-m", br], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(work), "checkout", "main"], check=True, capture_output=True)
            conf = delivery_cfg_mod.Config(
                data={"delivery": {"branches": {"protect": ["feat/hold-*"]}}}, path=None, root=work,
            )
            with mock.patch.dict("os.environ", {"HOME": str(fake_home)}, clear=False):
                st = personal_main.status(conf, repo_arg=str(work))
            st_dict = st[0] if isinstance(st, tuple) else st
            names = [b["name"] for b in (st_dict.get("branches") or [])]
            self.assertIn("feat/normal", names)
            self.assertNotIn("feat/hold-1", names)

    def test_worktree_gc_preserves_branch_matched_by_delivery_protect(self):
        import worktree_gc
        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp) / "sr"
            sr.mkdir()
            repo = Path(tmp) / "repo"
            _init_git_repo(repo)
            wt_root = Path(tmp) / "wts"
            wt_root.mkdir()
            wt = wt_root / "wt-hold"
            subprocess.run(["git", "-C", str(repo), "worktree", "add", "-b", "feat/hold-gc", str(wt)],
                           check=True, capture_output=True)
            empty_home = Path(tmp) / "home"
            empty_home.mkdir()
            res = worktree_gc.gc(
                sr, roots=[wt_root], home=empty_home, apply=True, stale_days=0.001,
                now=dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1),
                delivery_cfg={"branches": {"protect": ["feat/hold-*"]}},
            )
            matched = [e for e in (res.get("reclaimed") or []) if Path(e.get("path", "")).resolve() == wt.resolve()]
            self.assertTrue(matched, f"expected {wt} in {res.get('reclaimed')!r}")
            self.assertFalse(matched[0].get("branch_deleted"))
            branch_list = subprocess.run(
                ["git", "-C", str(repo), "branch", "--list", "feat/hold-gc"],
                check=True, capture_output=True, text=True,
            ).stdout
            self.assertIn("feat/hold-gc", branch_list)

    def test_legacy_stage_conflict_repair_and_safe_backfill(self):
        """Repairing conflicting legacy repos+branch succeeds in ops.update and WorkItems.edit,
        and repro_result/prep_record skip stage-conflicting backfills while still succeeding."""
        from data import Data

        def _inject_legacy_conflict(store_db, ref, branch="feat/x"):
            rec = store_db.get_record(ref)
            cur = store_db.get_version(rec["head"])
            legacy_data = {**cur["data"], "branch": branch}
            v = model.make_version(
                ref, "work_item", [cur["hash"]], [cur["rev"]],
                legacy_data, store_db.device_id(), context=True,
            )
            store_db.put_version(v)
            store_db.set_head(ref, "work_item", rec["alias"], v["hash"])

        # (1) ops.update: both matched-branch repair and branchless repair succeed.
        db = open_memory("dev-test")
        try:
            added = ops.add(
                db, "work_item",
                {"title": "Legacy item", "status": "intake", "repos": ["app:proto/edu-1"], "stage": "prototype"},
            )
            ref = added["record"]["id"]
            _inject_legacy_conflict(db, ref, branch="feat/x")
            repaired = ops.update(db, ref, {"branch": "proto/edu-1"}, expect_rev=None)
            self.assertEqual(repaired["record"]["data"]["stage"], "prototype")
            self.assertEqual(repaired["record"]["data"]["branch"], "proto/edu-1")

            # Branchless post-edit state hits `if derive_stage(rec["kind"], clean) is None:`
            # and guards pre-edit derivation against ModelError.
            added_bl = ops.add(
                db, "work_item",
                {"title": "Legacy branchless", "status": "intake", "repos": ["app:proto/edu-1"], "stage": "prototype"},
            )
            ref_bl = added_bl["record"]["id"]
            _inject_legacy_conflict(db, ref_bl, branch="feat/x")
            cleared = ops.update(db, ref_bl, {"repos": ["app"], "branch": None}, expect_rev=None)
            self.assertIsNone(cleared["record"]["data"].get("stage"))
            self.assertIsNone(cleared["record"]["data"].get("branch"))
            self.assertEqual(cleared["record"]["data"]["repos"], ["app"])
        finally:
            db.close()

        # (2) WorkItems.edit legacy-conflict repair & (3) repro_result/prep_record safe backfill.
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            sr = Path(tmp) / "sr"
            sr.mkdir()
            db_path = Path(tmp) / "store.db"
            data = Data(db=str(db_path), home=home, no_sync=True)
            data.run("init")
            wi = work_items.WorkItems(data, "demo", None, state_root=sr)

            # (2) WorkItems.edit repairing conflicting legacy repos+branch.
            c_edit = data.add("work_item", {
                "title": "Legacy edit item",
                "status": "intake",
                "repos": ["app:proto/edu-1"],
                "stage": "prototype",
                "project": "demo",
            })
            edit_id = c_edit["record"]["id"]
            file_db = open_store(db_path)
            try:
                with file_db.tx():
                    _inject_legacy_conflict(file_db, edit_id, branch="feat/x")
            finally:
                file_db.close()

            args_repair = SimpleNamespace(
                id=edit_id, title=None, type=None, repo=None, branch="proto/edu-1",
                due=None, assignee=None, trigger=None, unblock_delay=None, fixed_in=None,
                link=None, attachment=None, parent=None, clear_trigger=False,
                clear_unblock_delay=False, source_ref="test", note=None, retry=False,
                summary=None, requester=None, clear_due=False, clear_assignee=False,
                clear_fixed_in=False, priority=None, project=None, review=False, by="test",
            )
            wi.edit(args_repair)
            repaired_item = data.get(edit_id)["data"]
            self.assertEqual(repaired_item.get("stage"), "prototype")
            self.assertEqual(repaired_item.get("branch"), "proto/edu-1")

            # (3a) repro_result skips conflicting branch backfill and still records reproduced.
            c_repro_br = data.add("work_item", {
                "title": "Repro branch conflict",
                "type": "bug",
                "status": "intake",
                "repos": ["app:proto/edu-1"],
                "project": "demo",
            })
            repro_br_id = c_repro_br["record"]["id"]
            res_br = wi.repro_result(
                repro_br_id,
                {"outcome": "reproduced", "run_id": "run-br-1", "evidence": "repro ok"},
                by="test",
                branch="feat/x",
            )
            self.assertTrue(res_br["recorded"])
            repro_br_data = data.get(repro_br_id)["data"]
            self.assertNotIn("branch", repro_br_data)
            self.assertEqual(repro_br_data.get("repos"), ["app:proto/edu-1"])

            # (3b) repro_result skips conflicting repos backfill and still records reproduced.
            c_repro_repo = data.add("work_item", {
                "title": "Repro repo conflict",
                "type": "bug",
                "status": "intake",
                "branch": "proto/edu-1",
                "project": "demo",
            })
            repro_repo_id = c_repro_repo["record"]["id"]
            res_repo = wi.repro_result(
                repro_repo_id,
                {"outcome": "reproduced", "run_id": "run-repo-1", "evidence": "repro ok"},
                by="test",
                repos=["app:main"],
            )
            self.assertTrue(res_repo["recorded"])
            repro_repo_data = data.get(repro_repo_id)["data"]
            self.assertEqual(repro_repo_data.get("repos"), [])
            self.assertEqual(repro_repo_data.get("branch"), "proto/edu-1")

            # (3c) prep_record skips conflicting repos/branch backfill and still records prep.
            c_prep_br = data.add("work_item", {
                "title": "Prep branch conflict",
                "status": "intake",
                "repos": ["app:proto/edu-1"],
                "project": "demo",
            })
            prep_br_id = c_prep_br["record"]["id"]
            prep_br_res = wi.prep_record(SimpleNamespace(
                id=prep_br_id,
                by="test",
                data=json.dumps({"type": "feature", "summary": "prep ok", "branch": "feat/x"}),
            ))
            self.assertEqual(prep_br_res["prep_state"], "fresh")
            prep_br_data = data.get(prep_br_id)["data"]
            self.assertNotIn("branch", prep_br_data)
            self.assertEqual(prep_br_data.get("repos"), ["app:proto/edu-1"])

            c_prep_repo = data.add("work_item", {
                "title": "Prep repo conflict",
                "status": "intake",
                "branch": "proto/edu-1",
                "project": "demo",
            })
            prep_repo_id = c_prep_repo["record"]["id"]
            prep_repo_res = wi.prep_record(SimpleNamespace(
                id=prep_repo_id,
                by="test",
                data=json.dumps({"type": "feature", "summary": "prep ok", "repos": ["app:main"]}),
            ))
            self.assertEqual(prep_repo_res["prep_state"], "fresh")
            prep_repo_data = data.get(prep_repo_id)["data"]
            self.assertEqual(prep_repo_data.get("repos"), [])
            self.assertEqual(prep_repo_data.get("branch"), "proto/edu-1")


if __name__ == "__main__":
    unittest.main()
