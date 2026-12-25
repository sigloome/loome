"""Tests for per-repo worktree bootstrap and GitLab bug-repro attachment fetching (WI-923767c3)."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
WORKFLOW_DIR = REPO / "core" / "delivery-workflow"

for _p in (str(REPO), str(WORKFLOW_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import worktree_bootstrap  # noqa: E402


def _load_attachments_mod():
    path = REPO / "adapters" / "gitlab" / "intake" / "attachments.py"
    spec = importlib.util.spec_from_file_location("loome_test_gitlab_attachments", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class WorktreeBootstrapTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-wt-bootstrap-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.src = self.tmp / "src_repo"
        self.wt = self.tmp / "wt_repo"
        self.src.mkdir()
        self.wt.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.wt, check=True)
        (self.src / "node_modules" / "pkg").mkdir(parents=True)
        (self.src / "node_modules" / "pkg" / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")

    def test_symlinks_excluded_from_git_status_and_traversal_rejected(self) -> None:
        res = worktree_bootstrap.apply_repo_bootstrap(
            self.src,
            self.wt,
            {
                "symlinks": ["node_modules", "../escape", "/etc/passwd", ".git/config"],
            },
        )
        self.assertEqual(res["symlinks"], ["node_modules"])
        wt_nm = self.wt / "node_modules"
        self.assertTrue(wt_nm.is_symlink())
        self.assertEqual(wt_nm.resolve(), (self.src / "node_modules").resolve())
        self.assertTrue((wt_nm / "pkg" / "index.js").is_file())
        self.assertEqual(len(res["warnings"]), 3)

        # Symlinked node_modules must be excluded from git status.
        st = subprocess.run(["git", "status", "--porcelain"], cwd=self.wt, capture_output=True, text=True, check=True)
        self.assertEqual(st.stdout.strip(), "")

    def test_commands_run_in_worktree_and_report_failures(self) -> None:
        res = worktree_bootstrap.apply_repo_bootstrap(
            self.src,
            self.wt,
            {
                "commands": [
                    [sys.executable, "-c", "import os; open('boot.txt', 'w').write(os.environ['BOOT_FLAG'])"],
                    [sys.executable, "-c", "import sys; sys.exit(3)"],
                ],
                "env": {"BOOT_FLAG": "ok"},
                "timeout": 15,
            },
        )
        self.assertEqual((self.wt / "boot.txt").read_text(encoding="utf-8"), "ok")
        self.assertEqual(len(res["commands"]), 2)
        self.assertTrue(res["commands"][0]["ok"])
        self.assertFalse(res["commands"][1]["ok"])
        self.assertEqual(res["commands"][1]["returncode"], 3)
        self.assertTrue(any("exited 3" in w for w in res["warnings"]))


class GitLabAttachmentFetchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-gl-att-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_extract_upload_paths_filters_traversal(self) -> None:
        mod = _load_attachments_mod()
        text = (
            "See ![shot](/uploads/abc123/screen.png) and "
            "[log](/uploads/def456/app.log) and ![bad](/uploads/../etc/passwd) "
            "and [dup](/uploads/abc123/screen.png)."
        )
        paths = mod.extract_upload_paths(text)
        self.assertEqual(paths, ["/uploads/abc123/screen.png", "/uploads/def456/app.log"])

    def test_fetch_attachments_downloads_privately_and_skips_without_config(self) -> None:
        mod = _load_attachments_mod()
        seen_paths: list[str] = []
        seen_tokens: list[str | None] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                seen_paths.append(self.path)
                seen_tokens.append(self.headers.get("PRIVATE-TOKEN"))
                payload = b"\x89PNG\r\n\x1a\nfake"
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format, *args):  # noqa: A002
                return

        server = HTTPServer(("127.0.0.1", 0), Handler)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        def fake_runner(cmd, **kwargs):
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps({"description": "Screenshot: ![bug](/uploads/hash1/repro.png)"}),
                "",
            )

        item = {"source": "gitlab", "ref": "group/proj#42", "summary": "Broken UI"}
        dest = self.tmp / "att"

        # Without REST config: clean non-fatal skip.
        skipped = mod.fetch_attachments(item, dest, runner=fake_runner, env={})
        self.assertEqual(skipped["files"], [])
        self.assertEqual(skipped["skipped"], "no_rest_config")

        # With REST config: downloads file into 0o700 dir with 0o600 file mode.
        fetched = mod.fetch_attachments(
            item,
            dest,
            runner=fake_runner,
            env={
                "GITLAB_URL": f"http://127.0.0.1:{server.server_port}",
                "GITLAB_TOKEN": "secret-tok",
            },
        )
        self.assertEqual(fetched["warnings"], [])
        self.assertEqual(len(fetched["files"]), 1)
        self.assertEqual(seen_paths, ["/group/proj/uploads/hash1/repro.png"])
        self.assertEqual(seen_tokens, ["secret-tok"])
        local_file = Path(fetched["files"][0]["local_path"])
        self.assertTrue(local_file.is_file())
        self.assertEqual(local_file.read_bytes(), b"\x89PNG\r\n\x1a\nfake")
        self.assertEqual(stat.S_IMODE(os.stat(dest).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(local_file).st_mode), 0o600)


if __name__ == "__main__":
    unittest.main()
