"""Tests for the review-desk loome plugin (D-e03790a2, D-9e917fe7)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
PLUGIN_DIR = ROOT / "adapters" / "review-desk"

sys.path.insert(0, str(ROOT))

from core.workflow import plugins  # noqa: E402


class ReviewDeskPluginManifestTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="loome-review-desk-home-")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.enterContext(
            mock.patch.dict(os.environ, {"HOME": tmp.name, "CODEX_HOME": str(self.home / ".codex")})
        )

    def _load(self, section: dict):
        layer = plugins.Layer(plugins.PROJECT, "project.json", section)
        return plugins.load([("adapters", ROOT / "adapters")], [layer])

    def test_manifest_conforms_to_plugin_contract_and_loads(self):
        plugin = plugins.read_manifest(PLUGIN_DIR, "adapters")
        self.assertIsNotNone(plugin)
        self.assertEqual(plugin.id, "review-desk")
        self.assertEqual(plugin.version, "0.1.0")
        self.assertEqual(plugin.reasons, [])

        raw = json.loads((PLUGIN_DIR / "plugin.json").read_text(encoding="utf-8"))
        loome_ns = raw["extensions"]["loome"]
        self.assertEqual(loome_ns["id"], "review-desk")
        self.assertEqual(loome_ns["requires_core"], ">=1,<2")
        self.assertEqual(loome_ns["config_schema"], "config.schema.json")
        self.assertIsInstance(loome_ns["provides"], list)

        res = self._load({"enabled": ["review-desk"]})
        self.assertEqual(res.problems, [])
        loaded = res.plugins["review-desk"]
        self.assertTrue(loaded.enabled)
        self.assertTrue(loaded.loaded)
        self.assertEqual(loaded.config["host"], "127.0.0.1")
        self.assertEqual(loaded.config["port"], 4310)
        self.assertEqual(loaded.config["stub_port"], 4311)

    def test_config_schema_validation_and_disable(self):
        valid = self._load({
            "enabled": ["review-desk"],
            "config": {
                "review-desk": {
                    "project": "demo-project",
                    "host": "localhost",
                    "port": 4410,
                    "stub_port": 4411,
                }
            },
        })
        self.assertEqual(valid.problems, [])
        self.assertTrue(valid.plugins["review-desk"].loaded)
        self.assertEqual(valid.plugins["review-desk"].config["project"], "demo-project")

        for bad_cfg, bad_key in (
            ({"host": "0.0.0.0"}, "host"),
            ({"port": 80}, "port"),
            ({"unknown_key": True}, "unknown_key"),
        ):
            bad = self._load({"enabled": ["review-desk"], "config": {"review-desk": bad_cfg}})
            self.assertFalse(bad.plugins["review-desk"].loaded, bad_cfg)
            self.assertTrue(any(bad_key in p for p in bad.problems), bad.problems)

        disabled = self._load({"enabled": ["review-desk"], "disabled": ["review-desk"]})
        self.assertFalse(disabled.plugins["review-desk"].loaded)

    def test_plugin_directory_contains_no_project_specific_leaks(self):
        forbidden = [
            re.compile(r"demo-app", re.I),
            re.compile(r"example-corp", re.I),
            re.compile(r"company:(?:129|511)\b"),
            re.compile(r"localdb"),
            re.compile(r"review-desk\.json\"?\s*:\s*\"?demo-app", re.I),
            re.compile(r"示例家长端"),
            re.compile(r"示例成员"),
            re.compile(r"/Users/"),
        ]
        self.assertFalse((PLUGIN_DIR / "local").exists())
        self.assertFalse((PLUGIN_DIR / "localdb").exists())
        self.assertFalse((PLUGIN_DIR / "review-desk.json").exists())
        for path in sorted(PLUGIN_DIR.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            rel = path.relative_to(PLUGIN_DIR).as_posix()
            for rx in forbidden:
                self.assertIsNone(rx.search(text), f"forbidden pattern {rx.pattern!r} found in {rel}")


class ReviewDeskToolsIsolatedTests(unittest.TestCase):
    def test_tools_python_unit_tests_pass_in_isolated_temp_copy(self):
        with tempfile.TemporaryDirectory(prefix="loome-review-desk-run-") as tmp:
            work = Path(tmp) / "review-desk"
            home = Path(tmp) / "home"
            home.mkdir()
            shutil.copytree(PLUGIN_DIR, work, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            env = {
                **os.environ,
                "HOME": str(home),
                "CODEX_HOME": str(home / ".codex"),
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            for cmd in (
                [sys.executable, "-B", str(work / "tools" / "build_specs.py")],
                [sys.executable, "-B", str(work / "tools" / "check_data.py")],
                [sys.executable, "-B", "-m", "unittest", "discover", "-s", str(work / "tests")],
            ):
                proc = subprocess.run(cmd, cwd=str(work), env=env, capture_output=True, text=True, timeout=60)
                self.assertEqual(proc.returncode, 0, f"{cmd} failed:\n{proc.stdout}\n{proc.stderr}")

    def test_record_and_query_prototype_decision_with_scratch_store(self):
        loome_data_py = ROOT / "core" / "store" / "loome_data.py"
        with tempfile.TemporaryDirectory(prefix="loome-review-desk-store-") as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            db_path = Path(tmp) / "scratch.sqlite3"
            env = {
                **os.environ,
                "HOME": str(home),
                "CODEX_HOME": str(home / ".codex"),
                "LOOME_DATA_PY": str(loome_data_py),
                "LOOME_DATA_DB": str(db_path),
                "REVIEW_DESK_PROJECT": "sample-proj",
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            init_proc = subprocess.run(
                [sys.executable, "-B", str(loome_data_py), "--db", str(db_path), "init"],
                cwd=str(PLUGIN_DIR),
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(init_proc.returncode, 0, init_proc.stdout + init_proc.stderr)
            rec_proc = subprocess.run(
                [
                    sys.executable, "-B", str(PLUGIN_DIR / "tools" / "record_decision.py"),
                    "--spec", "KC-01",
                    "--type", "product",
                    "--title", "Sample prototype decision",
                    "--question", "Keep default?",
                    "--recommendation", "Yes",
                ],
                cwd=str(PLUGIN_DIR),
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(rec_proc.returncode, 0, rec_proc.stdout + rec_proc.stderr)
            payload = json.loads(rec_proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["data"]["record"]["data"]["title"], "[KC-01] Sample prototype decision")

            query_code = (
                f"import json, sys; sys.path.insert(0, {str(PLUGIN_DIR / 'tools')!r}); "
                "import serve; print(json.dumps(serve.query_decisions('KC-01')))"
            )
            q_proc = subprocess.run(
                [sys.executable, "-B", "-c", query_code],
                cwd=str(PLUGIN_DIR),
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(q_proc.returncode, 0, q_proc.stdout + q_proc.stderr)
            res = json.loads(q_proc.stdout)
            self.assertTrue(res["ok"])
            self.assertEqual(res["project"], "sample-proj")
            self.assertEqual(len(res["items"]), 1)
            self.assertEqual(res["items"][0]["stage"], "prototype")


if __name__ == "__main__":
    unittest.main()
