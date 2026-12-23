"""Tests for the expanded Orca adapter (`adapters/orca/`) per D-4904b03c and D-9e917fe7.

Uses stub executable `orca` scripts in temporary directories; never invokes real Orca or touches real HOME.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
ORCA_DIR = REPO / "adapters" / "orca"
sys.path.insert(0, str(REPO))

from core.workflow import plugins  # noqa: E402
from install.loome_install import common as install_common  # noqa: E402

WORKBENCH_PLUGIN_DIR = ORCA_DIR / "workbench-plugin"


def _load(rel: str, name: str):
    path = ORCA_DIR / rel
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_stub_orca(tmp: Path) -> tuple[Path, Path]:
    """Create an executable stub `orca` script that logs argv and emits JSON fixtures."""
    log = tmp / "orca-calls.jsonl"
    bin_path = tmp / "orca"
    script = f"""#!{sys.executable}
import json, os, sys
from pathlib import Path

log = Path({str(log)!r})
args = sys.argv[1:]
with log.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")

if os.environ.get("STUB_ORCA_FAIL"):
    sys.stderr.write("stub orca error\\n")
    sys.exit(1)

if args[:2] == ["worktree", "list"]:
    print(json.dumps({{
        "worktrees": [
            {{"id": "repo::/tmp/wt-known", "path": "/tmp/wt-known", "branch": "feat/known"}},
            {{"id": "repo::/tmp/wt-manual", "path": "/tmp/wt-manual", "branch": "feat/manual"}},
        ]
    }}))
elif args[:2] == ["worktree", "set"]:
    print(json.dumps({{"updated": True, "argv": args}}))
elif args[:2] == ["reference", "add"]:
    print(json.dumps({{"attached": True, "argv": args}}))
elif args[:2] == ["tab", "create"]:
    print(json.dumps({{"page": "page-42", "url": args[args.index("--url") + 1]}}))
elif args[:2] == ["tab", "list"]:
    print(json.dumps({{"tabs": [{{"page": "page-42", "url": "http://127.0.0.1:7742"}}]}}))
elif args[:2] == ["tab", "close"]:
    print(json.dumps({{"closed": True}}))
elif args[:1] == ["goto"]:
    print(json.dumps({{"ok": True, "page": "page-42", "url": args[args.index("--url") + 1]}}))
elif args[:1] == ["snapshot"]:
    print(json.dumps({{"snapshot": "document 'loome Workbench' [heading 'Needs Me']"}}))
elif args[:1] == ["eval"]:
    expr = args[args.index("--expression") + 1]
    if expr == "document.title":
        print(json.dumps({{"value": "loome Workbench"}}))
    elif expr == "false":
        print(json.dumps({{"value": False}}))
    elif expr == "1":
        print(json.dumps({{"value": 1}}))
    elif expr == "0":
        print(json.dumps({{"value": 0}}))
    else:
        print(json.dumps({{"value": True}}))
else:
    print(json.dumps({{"argv": args}}))
"""
    bin_path.write_text(script, encoding="utf-8")
    bin_path.chmod(bin_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return bin_path, log


class OrcaPluginManifestTests(unittest.TestCase):
    def test_plugin_manifest_validates_with_loome_plugin_loader(self):
        plugin = plugins.read_manifest(ORCA_DIR, "adapters")
        self.assertIsNotNone(plugin)
        self.assertEqual(plugin.id, "orca")
        self.assertEqual(plugin.version, "0.1.0")
        self.assertEqual(plugin.reasons, [])

        raw = json.loads((ORCA_DIR / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(raw["extensions"]["loome"]["requires_core"], ">=1,<2")
        for cap in ("workbench_links", "diff_review", "worktree_sync", "browser_verify", "cockpit_ui", "workbench_plugin"):
            self.assertIn(cap, raw["capabilities"])
            self.assertTrue((ORCA_DIR / raw["capabilities"][cap]).is_file())


class OrcaWorkbenchPluginTests(unittest.TestCase):
    def test_workbench_plugin_manifest_and_pages_present(self):
        manifest_path = WORKBENCH_PLUGIN_DIR / "orca-plugin.json"
        self.assertTrue(manifest_path.is_file())
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["manifestVersion"], 2)
        self.assertEqual(manifest["id"], "orca-loome-workbench")
        self.assertEqual(manifest["execution"], "trusted-worker")
        self.assertTrue((WORKBENCH_PLUGIN_DIR / manifest["main"]).is_file())

        panels = manifest.get("contributes", {}).get("panels", [])
        self.assertTrue(panels)
        for panel in panels:
            self.assertTrue((WORKBENCH_PLUGIN_DIR / panel["entry"]).is_file())

        wb_dir = WORKBENCH_PLUGIN_DIR / "src" / "wb"
        for page in ("overview.html", "decide.html", "work-items.html", "swarm.html", "graph.html"):
            page_path = wb_dir / page
            self.assertTrue(page_path.is_file(), f"missing {page}")
            self.assertIn("wb-bridge.js", page_path.read_text(encoding="utf-8"))
        for asset in ("index.html", "wb-bridge.js", "linear.css", "nav.js", "questions.js", "vendor/cytoscape.min.js"):
            self.assertTrue((wb_dir / asset).is_file(), f"missing {asset}")

    def test_workbench_plugin_has_no_hardcoded_user_paths(self):
        for path in sorted(ORCA_DIR.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(ORCA_DIR)
            if ".orca" in rel.parts or "node_modules" in rel.parts or "__pycache__" in rel.parts:
                continue
            if path.suffix in {".min.js"} or "vendor" in rel.parts:
                continue
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("/Users/", text, f"hardcoded /Users/ path in {rel}")

    def test_install_excludes_orca_and_node_modules(self):
        self.assertIn(".orca", install_common.EXCLUDED_NAMES)
        self.assertIn("node_modules", install_common.EXCLUDED_NAMES)
        self.assertTrue(install_common.is_excluded(Path("adapters/orca/workbench-plugin/.orca/types/tsconfig.json")))
        self.assertTrue(install_common.is_excluded(Path("adapters/orca/workbench-plugin/node_modules/pkg/index.js")))


class OrcaWorkbenchLinksTests(unittest.TestCase):
    def setUp(self):
        self.links = _load("workbench/links.py", "orca_links_test")

    def test_backwards_compatible_worktree_only_link(self):
        self.assertEqual(self.links.open_with({"run_id": "r1", "host": "codex"}), [])
        links = self.links.open_with({"run_id": "r2", "worktree": " /tmp/wt dir "})
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0]["label"], "open worktree in Orca")
        self.assertEqual(links[0]["command"], "orca worktree activate --worktree 'path:/tmp/wt dir'")

    def test_branch_diff_file_and_cockpit_links(self):
        links = self.links.open_with({
            "run_id": "r3",
            "worktree": "/tmp/my wt",
            "branch": "feat/demo",
            "diff_file": "src/app.py",
            "workbench_url": "http://127.0.0.1:7742/",
        })
        by_label = {item["label"]: item["command"] for item in links}
        self.assertEqual(by_label["open worktree in Orca"], "orca worktree activate --worktree 'path:/tmp/my wt'")
        self.assertEqual(
            by_label["open diff in Orca"],
            "orca file open-changed --mode diff --worktree 'path:/tmp/my wt' --focus",
        )
        self.assertEqual(
            by_label["open file diff in Orca"],
            "orca file diff --path src/app.py --worktree 'path:/tmp/my wt' --focus",
        )
        self.assertEqual(
            by_label["open workbench in Orca"],
            "orca tab create --url http://127.0.0.1:7742/ --worktree 'path:/tmp/my wt' --focus",
        )

    def test_branch_without_worktree_path_uses_branch_selector(self):
        links = self.links.open_with({"run_id": "r4", "branch": "fix/login"})
        by_label = {item["label"]: item["command"] for item in links}
        self.assertEqual(by_label["open worktree in Orca"], "orca worktree activate --worktree branch:fix/login")
        self.assertEqual(
            by_label["open diff in Orca"],
            "orca file open-changed --mode diff --worktree branch:fix/login --focus",
        )


class OrcaWorktreeSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-orca-sync-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.stub, self.log = _make_stub_orca(self.tmp)
        self.sync = _load("worktree/sync.py", "orca_sync_test")

    def test_is_available_and_build_set_command_flags(self):
        self.assertTrue(self.sync.is_available(self.stub))
        self.assertFalse(self.sync.is_available(self.tmp / "nonexistent-orca"))
        non_exec = self.tmp / "orca-nonexec"
        non_exec.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        non_exec.chmod(0o644)
        self.assertFalse(self.sync.is_available(non_exec))

        cmd = self.sync.build_set_command(
            "/tmp/wt-a",
            title="Fix billing",
            issue_url="https://gitlab.example/team/app/-/issues/42",
            mr_url="https://gitlab.example/team/app/-/merge_requests/99",
            workspace_status="in-review",
            unread=True,
            orca_bin="orca",
        )
        self.assertEqual(
            cmd,
            [
                "orca", "worktree", "set", "--worktree", "path:/tmp/wt-a",
                "--display-name", "Fix billing",
                "--gitlab-issue", "https://gitlab.example/team/app/-/issues/42",
                "--gitlab-mr", "https://gitlab.example/team/app/-/merge_requests/99",
                "--workspace-status", "in-review",
                "--unread", "--json",
            ],
        )

        gh_cmd = self.sync.build_set_command(
            "branch:feat/gh",
            issue_url="https://github.com/acme/repo/issues/17",
            mr_url="https://github.com/acme/repo/pull/18",
            unread=False,
        )
        self.assertIn("--issue", gh_cmd)
        self.assertIn("17", gh_cmd)
        self.assertIn("--pr", gh_cmd)
        self.assertIn("18", gh_cmd)
        self.assertIn("--read", gh_cmd)

    def test_sync_metadata_attach_references_and_discover_adoptable(self):
        res = self.sync.sync_worktree_metadata(
            "/tmp/wt-a",
            title="Track L2",
            issue_url="https://gitlab.example/org/proj/-/issues/7",
            mr_url="https://gitlab.example/org/proj/-/merge_requests/8",
            orca_bin=self.stub,
        )
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["changed"])
        self.assertEqual(res["worktree"], "path:/tmp/wt-a")

        noop = self.sync.sync_worktree_metadata("/tmp/wt-a", orca_bin=self.stub)
        self.assertTrue(noop["ok"])
        self.assertFalse(noop["changed"])

        ref_res = self.sync.attach_references(
            "/tmp/wt-a",
            ["https://gitlab.example/org/proj/-/issues/7"],
            orca_bin=self.stub,
        )
        self.assertTrue(ref_res["ok"], ref_res)

        listed = self.sync.list_orca_worktrees(repo="name:loome", limit=10, orca_bin=self.stub)
        self.assertTrue(listed["ok"], listed)
        self.assertEqual(len(listed["worktrees"]), 2)

        adopt = self.sync.discover_adoptable_worktrees(["/tmp/wt-known"], orca_bin=self.stub)
        self.assertTrue(adopt["ok"])
        self.assertEqual([w["branch"] for w in adopt["adoptable"]], ["feat/manual"])

        missing = self.sync.sync_worktree_metadata("/tmp/wt-a", title="X", orca_bin=self.tmp / "nope")
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["error"], "orca_not_found")

    def test_sync_hook_contract_delegates_and_skips_cleanly(self):
        # Missing worktree -> skipped cleanly
        self.assertEqual(self.sync.sync({"title": "No path"})["skipped"], True)
        # No URL/title -> skipped cleanly
        self.assertEqual(self.sync.sync({"path": "/tmp/wt-a", "orca_bin": str(self.stub)})["reason"], "nothing_to_sync")
        # Unavailable orca -> skipped cleanly (not an error)
        unavail = self.sync.sync({"path": "/tmp/wt-a", "issue_ref": "IT-1", "orca_bin": str(self.tmp / "nope")})
        self.assertTrue(unavail["ok"])
        self.assertTrue(unavail["skipped"])
        self.assertEqual(unavail["reason"], "orca_not_found")

        # Delegates with worktree/path, issue_url/issue_ref, mr_url, title
        res = self.sync.sync({
            "path": "/tmp/wt-hook",
            "issue_url": "https://gitlab.example/org/proj/-/issues/12",
            "mr_url": "https://gitlab.example/org/proj/-/merge_requests/34",
            "title": "Hook Sync",
            "orca_bin": str(self.stub),
        })
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["changed"])
        self.assertEqual(res["worktree"], "path:/tmp/wt-hook")
        calls = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(calls[-1][:4], ["worktree", "set", "--worktree", "path:/tmp/wt-hook"])
        self.assertIn("--display-name", calls[-1])
        self.assertIn("Hook Sync", calls[-1])
        self.assertIn("--gitlab-issue", calls[-1])
        self.assertIn("--gitlab-mr", calls[-1])


class OrcaBrowserVerifyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-orca-browser-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.stub, self.log = _make_stub_orca(self.tmp)
        self.browser = _load("verify/browser.py", "orca_browser_test")

    def test_open_snapshot_eval_and_verify_page(self):
        res = self.browser.verify_page(
            "http://127.0.0.1:7742/",
            checks=[
                {"name": "title", "expression": "document.title", "expected": "loome Workbench"},
                "document.body !== null",
            ],
            create_tab=True,
            headless=True,
            worktree="/tmp/wt-a",
            orca_bin=self.stub,
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["page"], "page-42")
        self.assertEqual(res["passed"], 2)
        self.assertEqual(res["failed"], 0)
        self.assertIn("loome Workbench", res["snapshot"]["snapshot"])

        tabs = self.browser.list_tabs(worktree="all", orca_bin=self.stub)
        self.assertTrue(tabs["ok"])
        self.assertEqual(len(tabs["tabs"]), 1)

        closed = self.browser.close_tab(page="page-42", worktree="/tmp/wt-a", orca_bin=self.stub)
        self.assertTrue(closed["ok"])

        calls = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(calls[0][:4], ["tab", "create", "--url", "http://127.0.0.1:7742/"])
        self.assertIn("--headless", calls[0])
        self.assertEqual(calls[1][0], "snapshot")
        self.assertIn("--page", calls[1])
        self.assertEqual(calls[2][:3], ["eval", "--expression", "document.title"])

    def test_verify_page_reports_failed_assertion_and_validates_flags(self):
        res = self.browser.verify_page(
            "http://127.0.0.1:7742/",
            checks=[
                {"name": "wrong_title", "expression": "document.title", "expected": "Other"},
                "false",
            ],
            snapshot=False,
            orca_bin=self.stub,
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["passed"], 0)
        self.assertEqual(res["failed"], 2)
        self.assertIn("expected 'Other'", res["checks"][0]["error"])
        self.assertIn("falsy", res["checks"][1]["error"])

        with self.assertRaises(ValueError):
            self.browser.capture_snapshot(delta=True, full=True, orca_bin=self.stub)

        prev = os.environ.get("STUB_ORCA_FAIL")
        os.environ["STUB_ORCA_FAIL"] = "1"
        try:
            fail_res = self.browser.open_url("http://127.0.0.1:7742/", orca_bin=self.stub)
            self.assertFalse(fail_res["ok"])
            self.assertIn("stub orca error", fail_res["error"])
        finally:
            if prev is None:
                os.environ.pop("STUB_ORCA_FAIL", None)
            else:
                os.environ["STUB_ORCA_FAIL"] = prev

    def test_resolve_orca_bin_requires_executable(self):
        non_exec = self.tmp / "orca-browser-nonexec"
        non_exec.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        non_exec.chmod(0o644)
        self.assertIsNone(self.browser.resolve_orca_bin(non_exec))
        self.assertFalse(self.browser.is_available(non_exec))

    def test_verify_page_handles_empty_expression_and_strict_bool_int_equality(self):
        res = self.browser.verify_page(
            "http://127.0.0.1:7742/",
            checks=[
                {"name": "empty_expr", "expression": ""},
                {"name": "none_expr", "expression": None},
                "   ",
                {"name": "int_vs_true", "expression": "1", "expected": True},
                {"name": "zero_vs_false", "expression": "0", "expected": False},
                {"name": "true_vs_one", "expression": "true", "expected": 1},
                {"name": "int_matches_int", "expression": "1", "expected": 1},
                {"name": "bool_matches_bool", "expression": "true", "expected": True},
            ],
            snapshot=False,
            orca_bin=self.stub,
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["passed"], 2)
        self.assertEqual(res["failed"], 6)
        by_name = {c["name"]: c for c in res["checks"]}
        self.assertFalse(by_name["empty_expr"]["ok"])
        self.assertIn("non-empty", by_name["empty_expr"]["error"])
        self.assertFalse(by_name["none_expr"]["ok"])
        self.assertFalse(by_name["check_3"]["ok"])
        self.assertFalse(by_name["int_vs_true"]["ok"])
        self.assertFalse(by_name["zero_vs_false"]["ok"])
        self.assertFalse(by_name["true_vs_one"]["ok"])
        self.assertTrue(by_name["int_matches_int"]["ok"])
        self.assertTrue(by_name["bool_matches_bool"]["ok"])


if __name__ == "__main__":
    unittest.main()
