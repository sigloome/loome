"""Sociable tests for git adapter TTL auto-pull on read ([WI-b94f3c51]).

Covers `adapters/git/records_pull.py`, `core/store/loome_data.py`, `work_item_sync.py`,
`workbench_server.py`, and `delivery.py workbench render` using real SQLite stores,
real bare git remotes, and isolated fake HOMEs.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_install import REPO  # noqa: E402
from test_sync import SyncTestCase  # noqa: E402

if str(REPO / "core" / "delivery-workflow") not in sys.path:
    sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))

import workbench_server  # noqa: E402


def _load_records_pull():
    path = REPO / "adapters" / "git" / "records_pull.py"
    spec = importlib.util.spec_from_file_location("loome_git_records_pull_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class RecordsPullTestCase(SyncTestCase):
    def setUp(self):
        super().setUp()
        self.first_machine()

    def setup_machine(self, name: str, env_profile: str = "local") -> tuple[Path, dict, Path, Path]:
        home, env = self.home_env(name)
        target = home / "code" / "project-repo"
        p = self.loome(
            "init", "--env", env_profile, "--to", str(target),
            "--clone", str(self.project_remote),
            "--person", f"file://{self.env_remote}", "--yes", env=env,
        )
        self.assertIn(p.returncode, (0, 3), p.stdout + p.stderr)
        return home, env, target, home / "code" / "env"

    def set_sync_cfg(self, home: Path, cfg: dict) -> None:
        path = home / ".loome" / "config" / "loome.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["sync"] = cfg
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    def data_cli(self, cwd: Path, env: dict, *args: str, expect: int = 0) -> dict:
        script = Path(env["HOME"]) / ".loome" / "core" / "store" / "loome_data.py"
        proc = subprocess.run(
            [sys.executable, "-B", str(script), *args],
            cwd=cwd, env=env, capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, expect, f"{args}: {proc.stdout}\n{proc.stderr}")
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def test_loome_data_cli_auto_pulls_with_ttl_and_opt_outs(self):
        """[WI-b94f3c51] `loome_data.py q/get` auto-pulls user records when stale, skips within TTL, and respects opt-outs."""
        home_b, env_b, target_b, env_repo_b = self.setup_machine("home-rp-1")
        self.set_sync_cfg(home_b, {"auto": True, "push": True, "pull_ttl_seconds": 300})
        state_file = home_b / ".loome" / "local" / "records-sync-state.json"
        if state_file.exists():
            state_file.unlink()

        # Machine A adds a private note (user part -> env repo) and syncs.
        note1 = self.data_cli(self.target, self.env, "add", "note", "--title", "Remote note 1")["data"]["record"]
        self.ok(self.loome("sync", "--records-only", env=self.env))

        # Machine B's first read is stale -> auto-pulls note1.
        res1 = self.data_cli(target_b, env_b, "q", "--kind", "note")
        self.assertIn(note1["id"], {r["id"] for r in res1["data"]})

        # Machine A adds note2; B reads within 300s TTL -> does not pull note2.
        note2 = self.data_cli(self.target, self.env, "add", "note", "--title", "Remote note 2")["data"]["record"]
        self.ok(self.loome("sync", "--records-only", env=self.env))
        res2 = self.data_cli(target_b, env_b, "q", "--kind", "note")
        self.assertNotIn(note2["id"], {r["id"] for r in res2["data"]})

        # LOOME_RECORDS_SYNC=0 disables auto-pull even with TTL=0.
        res_off = self.data_cli(
            target_b, dict(env_b, LOOME_RECORDS_PULL_TTL="0", LOOME_RECORDS_SYNC="0"),
            "q", "--kind", "note",
        )
        self.assertNotIn(note2["id"], {r["id"] for r in res_off["data"]})

        # LOOME_SYNC_ACTIVE=1 prevents recursive pull inside `loome sync`.
        res_active = self.data_cli(
            target_b, dict(env_b, LOOME_RECORDS_PULL_TTL="0", LOOME_SYNC_ACTIVE="1"),
            "q", "--kind", "note",
        )
        self.assertNotIn(note2["id"], {r["id"] for r in res_active["data"]})

        # LOOME_RECORDS_PULL_TTL=0 forces immediate pull on `get`.
        res3 = self.data_cli(target_b, dict(env_b, LOOME_RECORDS_PULL_TTL="0"), "get", note2["id"])
        self.assertEqual(res3["data"]["id"], note2["id"])

        # Explicit non-default --db never touches git remote.
        other_db = self.tmp / "other.db"
        self.data_cli(target_b, env_b, "--db", str(other_db), "init")
        note3 = self.data_cli(self.target, self.env, "add", "note", "--title", "Remote note 3")["data"]["record"]
        self.ok(self.loome("sync", "--records-only", env=self.env))
        other_res = self.data_cli(
            target_b, dict(env_b, LOOME_RECORDS_PULL_TTL="0"),
            "--db", str(other_db), "q", "--kind", "note",
        )
        self.assertEqual(other_res["data"], [])
        self.assertNotIn(note3["id"], {r["id"] for r in other_res["data"]})

        # Offline degradation: broken remote URL still exits 0 with local records + warning.
        self.g(env_repo_b, "remote", "set-url", "origin", str(self.tmp / "missing.git"), env=env_b)
        offline = self.data_cli(target_b, dict(env_b, LOOME_RECORDS_PULL_TTL="0"), "q", "--kind", "note")
        self.assertTrue(offline["ok"])
        self.assertIn(note2["id"], {r["id"] for r in offline["data"]})
        self.assertTrue(offline["warnings"], "expected offline pull warning")

    def test_loome_data_cli_pulls_central_repo_when_env_has_no_upstream(self):
        """[WI-b94f3c51] Pulls central project records even when the env repo has no upstream."""
        home_b, env_b, target_b, env_repo_b = self.setup_machine("home-rp-central")
        # Set up a central repo worktree on both A and B from the project remote.
        self.ok(self.loome("sync", "--central-from", str(self.target), env=self.env))
        self.ok(self.loome("sync", "--central-from", str(target_b), env=env_b))
        # Remove env repo upstream on B so only central repo can pull.
        self.g(env_repo_b, "branch", "--unset-upstream", env=env_b)
        self.set_sync_cfg(home_b, {"auto": True, "push": True, "pull_ttl_seconds": 0})

        dec = self.data_cli(
            self.target, self.env, "add", "decision",
            "--project", "loome", "--scope", "loome", "--type", "technical",
            "--title", "Central pull test decision",
        )["data"]["record"]
        self.ok(self.loome("sync", "--records-only", env=self.env))

        res = self.data_cli(target_b, env_b, "q", "--kind", "decision", "--project", "loome")
        self.assertIn(dec["id"], {r["id"] for r in res["data"]})

    def test_pull_if_stale_async_is_non_blocking_and_deduplicated(self):
        """[WI-b94f3c51] `pull_if_stale_async` launches at most one background thread and does not block callers."""
        mod = _load_records_pull()
        started = threading.Event()
        release = threading.Event()
        calls: list[bool] = []

        class FakeSync:
            @staticmethod
            def upstream(_repo):
                return "origin/main"

            @staticmethod
            def read_records_sync_state(_user):
                return {}

            @staticmethod
            def records_sync(_user, pull_only=True):
                calls.append(pull_only)
                started.set()
                release.wait(timeout=5)
                return {"pulled": True, "problems": [], "needs": []}

        fake_ctx = (object(), "local", {"pull_ttl_seconds": 60.0}, [Path("/tmp/fake")], FakeSync())
        with mock.patch.object(mod, "resolve_context", return_value=(fake_ctx, [])):
            t0 = time.monotonic()
            first = mod.pull_if_stale_async()
            elapsed = time.monotonic() - t0
            self.assertTrue(first)
            self.assertLess(elapsed, 0.5)
            self.assertTrue(started.wait(timeout=2))
            # While the first refresh is still in flight, a second call is skipped.
            self.assertFalse(mod.pull_if_stale_async())
            release.set()
            # Wait briefly for daemon thread cleanup.
            for _ in range(50):
                with mod._async_lock:
                    if not mod._async_in_flight:
                        break
                time.sleep(0.02)
        self.assertEqual(calls, [True])

    def test_workbench_server_triggers_non_blocking_refresh(self):
        """[WI-b94f3c51] `WorkbenchHTTPServer.build_dashboard()` triggers async pull and returns snapshot."""
        srv = workbench_server.create_server(state_root=self.tmp / "sr", port=0, db=None, db_path="/tmp/x.db")
        try:
            fake_mod = mock.Mock()
            with mock.patch.object(workbench_server, "_load_records_pull", return_value=fake_mod), \
                    mock.patch.object(workbench_server.dashboard, "build", return_value={"ok": True}):
                out = srv.build_dashboard()
            self.assertEqual(out, {"ok": True})
            fake_mod.pull_if_stale_async.assert_called_once_with("/tmp/x.db")
        finally:
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
