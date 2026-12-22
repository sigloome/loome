"""Tests for the review-desk loome plugin (D-e03790a2, D-9e917fe7)."""

from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
PLUGIN_DIR = ROOT / "adapters" / "review-desk"

sys.path.insert(0, str(ROOT))

from core.workflow import plugins  # noqa: E402

_SCRUB_ENV_EXACT = {
    "CLAUDE_CONFIG_DIR",
    "ANTIGRAVITY_HOME",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
}


def _isolated_env(home: Path, **extra: str) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("LOOME_", "REVIEW_DESK_")) and k not in _SCRUB_ENV_EXACT
    }
    env.update({
        "HOME": str(home),
        "CODEX_HOME": str(home / ".codex"),
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    env.update(extra)
    return env


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _http_get(port: int, path: str) -> tuple[int, bytes, dict[str, str]]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", path, headers={"Host": f"127.0.0.1:{port}"})
        resp = conn.getresponse()
        body = resp.read()
        headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, body, headers
    finally:
        conn.close()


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
        sample_surfaces = json.loads(
            (PLUGIN_DIR / "data" / "surfaces.json").read_text(encoding="utf-8")
        )["surfaces"]
        valid = self._load({
            "enabled": ["review-desk"],
            "config": {
                "review-desk": {
                    "project": "demo-project",
                    "host": "localhost",
                    "port": 4410,
                    "stub_port": 4411,
                    "surfaces": sample_surfaces,
                }
            },
        })
        self.assertEqual(valid.problems, [])
        self.assertTrue(valid.plugins["review-desk"].loaded)
        self.assertEqual(valid.plugins["review-desk"].config["project"], "demo-project")
        self.assertEqual(
            valid.plugins["review-desk"].config["surfaces"][0]["viewports"][0],
            {"label": "1440×900", "w": 1440, "h": 900},
        )

        for bad_cfg, bad_key in (
            ({"host": "0.0.0.0"}, "host"),
            ({"port": 80}, "port"),
            ({"unknown_key": True}, "unknown_key"),
            (
                {"surfaces": [{"id": "admin", "title": "Admin", "viewports": [{"label": "bad", "w": 0, "h": 800}]}]},
                "viewports[0].w",
            ),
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
            env = _isolated_env(home)
            for cmd in (
                [sys.executable, "-B", str(work / "tools" / "build_specs.py")],
                [sys.executable, "-B", str(work / "tools" / "check_data.py")],
                [sys.executable, "-B", "-m", "unittest", "discover", "-s", str(work / "tests")],
            ):
                proc = subprocess.run(cmd, cwd=str(work), env=env, capture_output=True, text=True, timeout=60)
                self.assertEqual(proc.returncode, 0, f"{cmd} failed:\n{proc.stdout}\n{proc.stderr}")

    def test_serve_resolves_external_data_dir_and_blocks_traversal(self):
        with tempfile.TemporaryDirectory(prefix="loome-review-desk-ext-") as tmp:
            base = Path(tmp)
            home = base / "home"
            home.mkdir()
            secret = base / "outside-secret.txt"
            secret.write_text("TOP-SECRET", encoding="utf-8")

            ext_dir = base / "workspace-data"
            (ext_dir / "anchors").mkdir(parents=True)
            (ext_dir / "prd" / "img").mkdir(parents=True)
            (ext_dir / "review-desk.json").write_text(
                json.dumps({"loome_project": "ext-proj"}), encoding="utf-8"
            )
            (ext_dir / "specs.json").write_text(
                json.dumps({"books": [], "specs": {"EX-01": {"name": "External Direct Spec"}}}),
                encoding="utf-8",
            )
            (ext_dir / "surfaces.json").write_text(
                json.dumps({
                    "surfaces": [{
                        "id": "ext-admin",
                        "title": "External Admin",
                        "url": "http://localhost:5999/",
                        "viewports": [{"label": "1280×800", "w": 1280, "h": 800}],
                    }]
                }),
                encoding="utf-8",
            )
            (ext_dir / "anchors" / "ext-admin.json").write_text(
                json.dumps({
                    "pages": {"home": "Home"},
                    "anchors": [{"id": "ex01.home.btn", "page": "home", "spec": "EX-01", "title": "Btn"}],
                }),
                encoding="utf-8",
            )
            (ext_dir / "attribution.json").write_text(
                json.dumps({
                    "requirement": "ext-it-1",
                    "items": [{"spec": "EX-01", "surface": "ext-admin", "requested": "A", "added": "B"}],
                }),
                encoding="utf-8",
            )
            direct_png = b"\x89PNG\r\n\x1a\ndirect-asset"
            (ext_dir / "prd" / "img" / "demo.png").write_bytes(direct_png)
            os.symlink(secret, ext_dir / "prd" / "escape.txt")

            port = _free_loopback_port()
            env = _isolated_env(home)
            proc = subprocess.Popen(
                [
                    sys.executable, "-B", str(PLUGIN_DIR / "tools" / "serve.py"),
                    "--host", "127.0.0.1",
                    "--port", str(port),
                    "--stub-port", "0",
                    "--data-dir", str(ext_dir),
                ],
                cwd=str(PLUGIN_DIR),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.time() + 10.0
                ready = False
                while time.time() < deadline:
                    if proc.poll() is not None:
                        out, err = proc.communicate(timeout=2)
                        self.fail(f"serve.py exited early ({proc.returncode}):\n{out}\n{err}")
                    try:
                        st, _, _ = _http_get(port, "/api/info")
                        if st == 200:
                            ready = True
                            break
                    except OSError:
                        time.sleep(0.05)
                self.assertTrue(ready, "serve.py did not become ready in time")

                # Shell still served from built-in plugin ROOT.
                st, body, _ = _http_get(port, "/")
                self.assertEqual(st, 200)
                self.assertIn(b"/shell/shell.js", body)

                # Direct <data_dir>/... overrides.
                st, body, _ = _http_get(port, "/data/specs.json")
                self.assertEqual(st, 200)
                self.assertIn("EX-01", json.loads(body)["specs"])

                # ?stub=1 still returns built-in plugin sample specs.
                st, body, _ = _http_get(port, "/data/specs.json?stub=1")
                self.assertEqual(st, 200)
                self.assertIn("KC-01", json.loads(body)["specs"])

                st, body, _ = _http_get(port, "/data/surfaces.json")
                self.assertEqual(st, 200)
                self.assertEqual(json.loads(body)["surfaces"][0]["id"], "ext-admin")

                st, body, _ = _http_get(port, "/data/anchors/ext-admin.json")
                self.assertEqual(st, 200)
                self.assertEqual(json.loads(body)["anchors"][0]["id"], "ex01.home.btn")

                st, body, _ = _http_get(port, "/api/attribution?spec=EX-01")
                self.assertEqual(st, 200)
                attr = json.loads(body)
                self.assertTrue(attr["ok"])
                self.assertEqual(attr["requirement"], "ext-it-1")
                self.assertEqual(len(attr["items"]), 1)

                # External PRD asset served under both /prd/... and /local/prd/...
                st, body, _ = _http_get(port, "/prd/img/demo.png")
                self.assertEqual(st, 200)
                self.assertEqual(body, direct_png)

                st, body, _ = _http_get(port, "/local/prd/img/demo.png")
                self.assertEqual(st, 200)
                self.assertEqual(body, direct_png)

                # Built-in PRD sample fallback when not present in data_dir.
                st, body, _ = _http_get(port, "/prd/sample/prds.json")
                self.assertEqual(st, 200)
                self.assertIn("demo", json.loads(body))

                # <data_dir>/local/... takes precedence over direct <data_dir>/...
                (ext_dir / "local" / "anchors").mkdir(parents=True)
                (ext_dir / "local" / "prd" / "img").mkdir(parents=True)
                (ext_dir / "local" / "specs.json").write_text(
                    json.dumps({"books": [], "specs": {"LX-01": {"name": "External Local Spec"}}}),
                    encoding="utf-8",
                )
                (ext_dir / "local" / "surfaces.json").write_text(
                    json.dumps({"surfaces": [{"id": "local-admin", "title": "Local Admin"}]}),
                    encoding="utf-8",
                )
                (ext_dir / "local" / "anchors" / "ext-admin.json").write_text(
                    json.dumps({"pages": {"p": "P"}, "anchors": [{"id": "lx01.p.btn", "page": "p", "spec": "LX-01", "title": "L"}]}),
                    encoding="utf-8",
                )
                (ext_dir / "local" / "attribution.json").write_text(
                    json.dumps({"requirement": "local-it-2", "items": [{"spec": "LX-01", "surface": "local-admin"}]}),
                    encoding="utf-8",
                )
                local_png = b"\x89PNG\r\n\x1a\nlocal-override"
                (ext_dir / "local" / "prd" / "img" / "demo.png").write_bytes(local_png)

                st, body, _ = _http_get(port, "/data/specs.json")
                self.assertEqual(st, 200)
                self.assertIn("LX-01", json.loads(body)["specs"])

                st, body, _ = _http_get(port, "/local/specs.json")
                self.assertEqual(st, 200)
                self.assertIn("LX-01", json.loads(body)["specs"])

                st, body, _ = _http_get(port, "/data/surfaces.json")
                self.assertEqual(st, 200)
                self.assertEqual(json.loads(body)["surfaces"][0]["id"], "local-admin")

                st, body, _ = _http_get(port, "/data/anchors/ext-admin.json")
                self.assertEqual(st, 200)
                self.assertEqual(json.loads(body)["anchors"][0]["id"], "lx01.p.btn")

                st, body, _ = _http_get(port, "/api/attribution?spec=LX-01")
                self.assertEqual(st, 200)
                self.assertEqual(json.loads(body)["requirement"], "local-it-2")

                st, body, _ = _http_get(port, "/prd/img/demo.png")
                self.assertEqual(st, 200)
                self.assertEqual(body, local_png)

                st, body, _ = _http_get(port, "/local/prd/img/demo.png")
                self.assertEqual(st, 200)
                self.assertEqual(body, local_png)

                # Strict path-traversal and symlink containment checks.
                for forbidden in (
                    "/prd/../outside-secret.txt",
                    "/prd/../../outside-secret.txt",
                    "/prd/%2e%2e/outside-secret.txt",
                    "/prd/%2e%2e/review-desk.json",
                    "/local/prd/%2e%2e/%2e%2e/outside-secret.txt",
                    "/local/prd/../../outside-secret.txt",
                    "/data/%2e%2e/tools/serve.py",
                    "/data/../tools/serve.py",
                    "/local/review-desk.json",
                    "/data/review-desk.json",
                    "/prd/escape.txt",
                    "/local/prd/escape.txt",
                    "/tools/serve.py",
                    "/plugin.json",
                ):
                    st, body, _ = _http_get(port, forbidden)
                    self.assertEqual(st, 404, f"expected 404 for {forbidden}, got {st}")
                    self.assertNotIn(b"TOP-SECRET", body, forbidden)
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                if proc.stdout is not None:
                    proc.stdout.close()
                if proc.stderr is not None:
                    proc.stderr.close()

    def test_record_and_query_prototype_decision_with_scratch_store(self):
        loome_data_py = ROOT / "core" / "store" / "loome_data.py"
        with tempfile.TemporaryDirectory(prefix="loome-review-desk-store-") as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            db_path = Path(tmp) / "scratch.sqlite3"
            env = _isolated_env(
                home,
                LOOME_DATA_PY=str(loome_data_py),
                LOOME_DATA_DB=str(db_path),
                REVIEW_DESK_PROJECT="sample-proj",
            )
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
