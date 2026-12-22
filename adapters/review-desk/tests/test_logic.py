"""Logic tests for review-desk plugin tools and data wiring (project-neutral)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import check_data  # noqa: E402
import serve  # noqa: E402
import sync_anchors  # noqa: E402


class SpecIdMappingTest(unittest.TestCase):
    VALID = {"KC-01", "KC-05", "KC-05A", "KX-03", "KX-03A", "SC-05", "XY-04"}
    SUB_RULES = [
        {"prefix": "kc05", "area_contains": "homework", "spec": "KC-05A"},
        {"prefix": "kx03", "area_contains": "class-ledger", "spec": "KX-03A"},
    ]

    def test_prefix_maps_to_spec_id(self):
        self.assertEqual(sync_anchors.map_spec_id("kc01.course.new", self.VALID), "KC-01")
        self.assertEqual(sync_anchors.map_spec_id("xy04.list.search", self.VALID), "XY-04")

    def test_sub_specs_win_over_parent_prefix(self):
        self.assertEqual(
            sync_anchors.map_spec_id("kc05.homework-form.save", self.VALID, self.SUB_RULES),
            "KC-05A",
        )
        self.assertEqual(
            sync_anchors.map_spec_id("kx03.class-ledger.open", self.VALID, self.SUB_RULES),
            "KX-03A",
        )
        self.assertEqual(
            sync_anchors.map_spec_id("kc05.course.open", self.VALID, self.SUB_RULES),
            "KC-05",
        )

    def test_sub_spec_needs_valid_spec(self):
        self.assertEqual(
            sync_anchors.map_spec_id("kc05.homework-form.save", {"KC-05"}, self.SUB_RULES),
            "KC-05",
        )

    def test_unknown_or_malformed_ids_are_skipped(self):
        for pid in ("zz99.a.b", "kc01.only-two", "kc01", "KC01.a.b", "kc.a.b", "kc99.a.b"):
            self.assertIsNone(sync_anchors.map_spec_id(pid, self.VALID), pid)


class ClassificationAndScanTest(unittest.TestCase):
    def test_classify_page_uses_ordered_rules_and_default(self):
        rules = [
            {"needles": ["student/trial/"], "page": "student-trial"},
            {"needles": ["student/"], "page": "student"},
        ]
        self.assertEqual(sync_anchors.classify_page("pages/student/trial/index.tsx", rules, "home"), "student-trial")
        self.assertEqual(sync_anchors.classify_page("pages/student/list.tsx", rules, "home"), "student")
        self.assertEqual(sync_anchors.classify_page("pages/other.tsx", rules, "home"), "home")

    def test_needs_action_and_precondition_note(self):
        drawer_rules = [{"needles": ["composecourse"], "hint": "打开新增抽屉"}]
        self.assertEqual(
            sync_anchors.needs_action("kc01.course-form.name", "pages/composecourse/x.tsx", drawer_path_rules=drawer_rules),
            "打开新增抽屉",
        )
        self.assertIsNone(
            sync_anchors.needs_action("kc01.course.new", "pages/list/index.tsx", drawer_path_rules=drawer_rules),
        )
        self.assertIsNotNone(sync_anchors.needs_action("kc01.order-detail.row"))
        self.assertIsNone(sync_anchors.needs_action("kc01.course.new"))
        self.assertIn("行内操作", sync_anchors.precondition_note("kc05.course.open", "pages/x.tsx", True))
        self.assertIsNone(sync_anchors.precondition_note("kc05.course.open", "pages/x.tsx", False))

    def test_scan_pids_ignores_tests_skip_dirs_and_other_extensions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a").mkdir()
            (root / "a" / "x.tsx").write_text("pid('kc01.course.new'); pid(\"kc01.course.new\"); pid('kc01.bad')", encoding="utf-8")
            (root / "a" / "x.test.tsx").write_text("pid('kc02.skipped.test')", encoding="utf-8")
            (root / "a" / "notes.md").write_text("pid('kc03.skipped.md')", encoding="utf-8")
            (root / "node_modules").mkdir()
            (root / "node_modules" / "y.js").write_text("pid('kc04.skipped.dep')", encoding="utf-8")
            self.assertEqual(sync_anchors.scan_pids(root), [("kc01.course.new", "a/x.tsx")])
            self.assertEqual(sync_anchors.scan_pids(root / "missing"), [])

    def test_row_keyed_pids_and_build_surface_anchors(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            d = root / "course" / "compose"
            d.mkdir(parents=True)
            (d / "form.tsx").write_text("pid('kc01.course-form.name'); pid('zz01.skipped.one')", encoding="utf-8")
            c = root / "course" / "list"
            c.mkdir(parents=True)
            (c / "index.tsx").write_text("pid('kc01.course.new'); pid('kc01.course.toggle', row.id)", encoding="utf-8")
            cfg = {
                "pages": {"course-list": "课程管理"},
                "default_page": "course-list",
                "drawer_path_rules": [{"needles": ["compose"], "hint": "打开新增抽屉"}],
            }
            table, skipped = sync_anchors.build_surface_anchors("admin", root, {"KC-01": {"name": "Course"}}, cfg)
            self.assertEqual(skipped, 1)
            self.assertEqual(set(table), {"pages", "routes", "globalPids", "anchors"})
            by_id = {a["id"]: a for a in table["anchors"]}
            self.assertEqual(set(by_id), {"kc01.course-form.name", "kc01.course.new", "kc01.course.toggle"})
            self.assertEqual(by_id["kc01.course-form.name"]["state"], "drawer")
            self.assertEqual(by_id["kc01.course.new"]["state"], "page")
            self.assertIn("note", by_id["kc01.course.toggle"])


class RepoResolutionAndAttributionTest(unittest.TestCase):
    TABLE = (
        "# title\n"
        "| 区块 / 功能点 | 本次要求 | 我自行补充 | 理由一行 |\n"
        "| --- | --- | --- | --- |\n"
        "| KC-01 课程列表 | 新建课程入口 | 无 | 需求 |\n"
        "| 全局壳层 | — | 增加面包屑 | 导航 |\n"
        "| not a row |\n"
    )

    def test_resolve_repo_root_and_sub_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "SampleRepo-proto-1").mkdir()
            self.assertEqual(sync_anchors.resolve_repo_root(None, root, "SampleRepo"), root / "SampleRepo-proto-1")
            (root / "SampleRepo" / "src").mkdir(parents=True)
            self.assertEqual(sync_anchors.resolve_repo_root(None, root, "SampleRepo"), root / "SampleRepo")
            self.assertEqual(
                sync_anchors.resolve_repo_path(None, root, "SampleRepo", "src"),
                root / "SampleRepo" / "src",
            )
            self.assertEqual(
                sync_anchors.resolve_repo_path(None, root, "SampleRepo", "missing"),
                root / "SampleRepo",
            )

    def test_parse_and_sync_attributions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for repo in ("A", "B"):
                d = root / repo / ".proto" / "it-1"
                d.mkdir(parents=True)
                (d / "attribution.md").write_text(self.TABLE, encoding="utf-8")
            out = root / "out" / "attribution.json"
            n = sync_anchors.sync_attributions([("admin", "A", root / "A"), ("app", "B", root / "B")], out)
            self.assertEqual(n, 4)
            data = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(data["requirement"], "it-1")
            self.assertEqual({i["surface"] for i in data["items"]}, {"admin", "app"})


class ServeDataSelectionTest(unittest.TestCase):
    def test_surfaces_fill_role_presets_an_older_local_copy_lacks(self):
        committed = {s["id"]: s for s in json.loads((ROOT / "data" / "surfaces.json").read_text(encoding="utf-8"))["surfaces"]}
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / "surfaces.json"
            with mock.patch.object(serve, "LOCAL_SURFACES", local):
                self.assertEqual(serve.load_surfaces()["surfaces"], list(committed.values()))
                local.write_text(json.dumps({"surfaces": [
                    {"id": "admin", "liveUrl": "http://localhost:9"}, {"id": "app", "rolePresets": []}, {"id": "other"}]}),
                    encoding="utf-8")
                admin, app, other = serve.load_surfaces()["surfaces"]
                self.assertEqual((admin["liveUrl"], admin["rolePresets"]),
                                 ("http://localhost:9", committed["admin"]["rolePresets"]))
                self.assertEqual(app["rolePresets"], [])
                self.assertNotIn("rolePresets", other)

    def test_project_config_prefers_env_and_data_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp)
            (cfg_dir / "review-desk.json").write_text(json.dumps({"loome_project": "dir-proj"}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"REVIEW_DESK_DATA_DIR": str(cfg_dir)}, clear=False):
                os.environ.pop("REVIEW_DESK_PROJECT", None)
                os.environ.pop("REVIEW_DESK_CONFIG", None)
                self.assertEqual(serve.project_config()["loome_project"], "dir-proj")
            with mock.patch.dict(os.environ, {"REVIEW_DESK_PROJECT": "env-proj"}, clear=False):
                self.assertEqual(serve.project_config()["loome_project"], "env-proj")

    def test_role_presets_live_in_surfaces_config_not_shell_js(self):
        src = (ROOT / "shell" / "shell.js").read_text(encoding="utf-8")
        self.assertNotIn("var ROLE_PRESETS", src)
        data = json.loads((ROOT / "data" / "surfaces.json").read_text(encoding="utf-8"))
        for s in data["surfaces"]:
            presets = [it["value"] for it in s.get("rolePresets", [])]
            self.assertGreaterEqual(len(presets), 2)
            self.assertEqual(presets[0], "")

    def test_check_data_validates_committed_sample_and_flags_errors(self):
        self.assertEqual(check_data.check(ROOT, committed_only=True), [])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "data" / "anchors").mkdir(parents=True)
            (root / "data" / "surfaces.json").write_text(json.dumps({"surfaces": [{"id": "admin"}]}), encoding="utf-8")
            (root / "data" / "specs.json").write_text(json.dumps({"specs": {"KC-01": {}}}), encoding="utf-8")
            (root / "data" / "anchors" / "admin.json").write_text(json.dumps({
                "pages": {"p": "P"},
                "anchors": [
                    {"id": "kc01.a.b", "page": "p", "spec": "KC-01", "title": "ok"},
                    {"id": "kc01.a.b", "page": "p", "spec": "KC-01", "title": "dup"},
                    {"id": "kc01.a.c", "page": "nope", "spec": "KC-01", "title": "bad page"},
                    {"id": "kc01.a.d", "page": "p", "spec": "KC-09", "title": "bad spec"},
                    {"id": "Bad Id", "page": "p", "spec": "KC-01", "title": "bad id", "selector": "#x"},
                ],
            }), encoding="utf-8")
            text = "\n".join(check_data.check(root))
            for needle in ("duplicate id 'kc01.a.b'", "page 'nope' not in pages", "spec 'KC-09'", "not a valid data-pid",
                           "unknown fields ['selector']"):
                self.assertIn(needle, text)


if __name__ == "__main__":
    unittest.main()
