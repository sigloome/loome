"""Tests for review-desk plugin tools: PRD build, sanitizer, server, sync, and md_reader."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import build_specs  # noqa: E402
import check_data  # noqa: E402
import import_sample_specs  # noqa: E402
import md_reader  # noqa: E402
import record_decision  # noqa: E402
import serve  # noqa: E402
import sync_anchors  # noqa: E402


class BuildSpecsTest(unittest.TestCase):
    def test_sample_builds(self):
        data = build_specs.build(ROOT / "prd" / "sample")
        self.assertEqual([b["id"] for b in data["books"]], ["KC", "SC"])
        kc01 = data["specs"]["KC-01"]
        self.assertTrue(kc01["key"])
        self.assertEqual([s["key"] for s in kc01["sections"]], ["rules", "admin", "app"])
        self.assertEqual(kc01["tests"][0]["id"], "KC-01-T01")
        self.assertIn("mini", data["books"][1]["flow"])

    def test_html_is_escaped_and_traversal_rejected(self):
        html = build_specs.to_html(["<script>alert(1)</script> **b**"], "/prd/x")
        self.assertNotIn("<script>", html)
        self.assertIn("<strong>b</strong>", html)
        with self.assertRaises(build_specs.SourceError):
            build_specs.inline("![x](../../etc/passwd)", "/prd/x")

    def test_structured_markdown_builds_and_handles_missing_sips(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            edu_dir = root / "PRD分册"
            img_dir = root / "原型图"
            edu_dir.mkdir(parents=True)
            img_dir.mkdir(parents=True)
            (img_dir / "demo.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
            (edu_dir / "01_示例.md").write_text(
                "# 示例班级\n\n"
                "## 1. 功能总览\n\n"
                "| 编号 | 功能点 | 类型 | 原来的功能 | 本次要求 |\n"
                "| --- | --- | --- | --- | --- |\n"
                "| BJ-01 | 创建班级 | 新增 | 原页 | 新要求 |\n\n"
                "## 2. 共用业务规则\n\n"
                "### 2.5 分功能规则\n\n"
                "#### BJ-01 创建班级\n\n- 规则一。\n\n"
                "## 3. 管理后台\n\n"
                "### 3.1 班级管理\n\n#### BJ-01 创建班级｜新增\n\n![后台](../原型图/demo.png)\n\n"
                "## 5. 验收要点\n\n"
                "| 用例／功能 | 数据与前提 | 操作 | 预期结果 | 状态 |\n"
                "| --- | --- | --- | --- | --- |\n"
                "| BJ-01-T01 | 前提 | 操作 | 预期 | 待执行 |\n",
                encoding="utf-8",
            )
            asset_out = root / "out_img"
            data, warnings, img_count = build_specs.build_real_prds(
                edu_dir=edu_dir,
                asset_out=asset_out,
                asset_url="/local/prd/img",
                strict=True,
                use_sips=False,
            )
            self.assertEqual(warnings, [])
            self.assertEqual(img_count, 1)
            self.assertIn("BJ-01", data["specs"])
            self.assertEqual(len(list(asset_out.glob("edu01-*.png"))), 1)


class SanitizerTest(unittest.TestCase):
    def test_sanitize_html_strips_scripts_handlers_and_bad_uris(self):
        dirty = (
            '<p onclick="evil()">hi</p>'
            '<script>alert(1)</script>'
            '<a href="javascript:alert(2)">bad</a>'
            '<img src="data:image/png;base64,AAA" onerror="x">'
        )
        clean = import_sample_specs.sanitize_html(dirty)
        self.assertNotIn("<script>", clean)
        self.assertNotIn("onclick", clean)
        self.assertNotIn("onerror", clean)
        self.assertNotIn("javascript:", clean)
        self.assertIn("data:image/png;base64,AAA", clean)


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = serve.make_server("127.0.0.1", 0, stub=True, shell_origin="")
        cls.stub_base = f"http://127.0.0.1:{cls.stub.server_port}"
        cls.shell = serve.make_server("127.0.0.1", 0, stub=False, shell_origin="", stub_origin=cls.stub_base)
        cls.shell_base = f"http://127.0.0.1:{cls.shell.server_port}"
        cls.shell.RequestHandlerClass.func.shell_origin = cls.shell_base
        cls.stub.RequestHandlerClass.func.shell_origin = cls.shell_base
        for srv in (cls.shell, cls.stub):
            threading.Thread(target=srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        for srv in (cls.shell, cls.stub):
            srv.shutdown()
            srv.server_close()

    def get(self, url: str) -> tuple[int, str, dict]:
        req = urllib.request.Request(url)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=5) as r:
                return r.status, r.read().decode("utf-8"), dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8"), dict(e.headers)

    def test_shell_stub_and_traversal_block(self):
        st, body, hdrs = self.get(self.shell_base + "/")
        self.assertEqual(st, 200)
        self.assertIn("/shell/shell.js", body)
        self.assertIn("script-src 'self'", hdrs.get("Content-Security-Policy", ""))

        st, body, _ = self.get(self.stub_base + "/")
        self.assertEqual(st, 200)
        self.assertIn(self.shell_base, body)

        st, body, _ = self.get(self.shell_base + "/api/info")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body)["stub_origin"], self.stub_base)

        for forbidden in ("/tools/serve.py", "/plugin.json", "/data/%2e%2e/tools/serve.py"):
            self.assertEqual(self.get(self.shell_base + forbidden)[0], 404, forbidden)


class SyncAnchorsCliTest(unittest.TestCase):
    def test_cli_with_config_and_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            specs_file = root / "specs.json"
            specs_file.write_text(json.dumps({"specs": {"KC-01": {"name": "课程"}, "SC-01": {"name": "商城"}}}), encoding="utf-8")
            admin_src = root / "SampleAdmin" / "src"
            mini_src = root / "SampleMini" / "src"
            admin_src.mkdir(parents=True)
            mini_src.mkdir(parents=True)
            (admin_src / "Course.tsx").write_text("pid('kc01.course.new');", encoding="utf-8")
            (mini_src / "Shop.tsx").write_text("pid('sc01.shop.list');", encoding="utf-8")
            cfg_file = root / "sync.json"
            cfg_file.write_text(json.dumps({
                "surfaces": {
                    "admin": {"repo": "SampleAdmin", "sub_path": "src", "expected_specs": ["KC-01"]},
                    "mini": {"repo": "SampleMini", "sub_path": "src", "expected_specs": ["SC-01"]},
                }
            }), encoding="utf-8")
            out_dir = root / "anchors"
            rc = sync_anchors.main([
                "--specs", str(specs_file),
                "--config", str(cfg_file),
                "--repos-root", str(root),
                "--out-dir", str(out_dir),
                "--strict",
                "--check-surface-parity",
            ])
            self.assertEqual(rc, 0)
            self.assertTrue((out_dir / "admin.json").is_file())
            self.assertTrue((out_dir / "mini.json").is_file())


class MdReaderTest(unittest.TestCase):
    def test_generates_offline_html_with_toc_and_local_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            docs = root / "docs"
            img = docs / "img"
            img.mkdir(parents=True)
            (img / "ok.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
            doc = docs / "sample.md"
            doc.write_text("# Heading\n\n![ok](img/ok.png)\n\n| A | B |\n| - | - |\n| 1 | 2 |\n", encoding="utf-8")
            out_root = root / "out"
            rc = md_reader.main([str(doc), "--title", "Sample", "--collection", "demo", "--out", str(out_root)])
            self.assertEqual(rc, 0)
            index_html = (out_root / "demo" / "index.html").read_text(encoding="utf-8")
            self.assertIn("Heading", index_html)
            self.assertIn("<table>", index_html)
            self.assertEqual(len(list((out_root / "demo" / "assets").glob("*.png"))), 1)


if __name__ == "__main__":
    unittest.main()
