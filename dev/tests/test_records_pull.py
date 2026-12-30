"""Sociable tests for git adapter TTL auto-pull on read ([WI-b94f3c51]).

Covers `adapters/git/records_pull.py`, `core/store/loome_data.py`, `core/delivery-workflow/data.py`,
`core/delivery-workflow/work_item_sync.py`, `core/delivery-workflow/workbench_server.py`, and
`core/delivery-workflow/delivery.py` (`status`, `work-item`, `workbench render`) using real SQLite
stores, real bare git remotes, and isolated fake HOMEs.
"""

from __future__ import annotations

import json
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

import acceptance  # noqa: E402
import data as data_mod  # noqa: E402
import delivery as delivery_mod  # noqa: E402
import stops as stops_mod  # noqa: E402
import work_item_sync  # noqa: E402
import workbench_server  # noqa: E402


class RecordsPullTestCase(SyncTestCase):
    def setUp(self):
        super().setUp()
        self.first_machine()
        rules_path = self.target / "project" / "delivery" / "intake-rules.json"
        rules_path.parent.mkdir(parents=True, exist_ok=True)
        rules_path.write_text(json.dumps({
            "schema_version": 1,
            "owner": "alice",
            "default_priority": "P2",
            "rules": [],
        }, indent=2) + "\n", encoding="utf-8")
        proj_cfg_path = self.target / ".loome" / "config" / "project.json"
        proj_cfg = json.loads(proj_cfg_path.read_text(encoding="utf-8"))
        proj_cfg.setdefault("paths", {})["intake_rules"] = "project/delivery/intake-rules.json"
        proj_cfg_path.write_text(json.dumps(proj_cfg, indent=2) + "\n", encoding="utf-8")
        self.g(self.target, "add", "project/delivery/intake-rules.json", ".loome/config/project.json")
        self.g(self.target, "commit", "-qm", "add intake rules")
        self.g(self.target, "push", "-q")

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

    def delivery(self, cwd: Path, env: dict, *args: str, expect: int = 0) -> dict:
        script = Path(env["HOME"]) / ".loome" / "core" / "delivery-workflow" / "delivery.py"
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

        # --no-sync disables auto-pull even with TTL=0 (both top-level and leaf-subcommand).
        res_flag = self.data_cli(
            target_b, dict(env_b, LOOME_RECORDS_PULL_TTL="0"),
            "--no-sync", "q", "--kind", "note",
        )
        self.assertNotIn(note2["id"], {r["id"] for r in res_flag["data"]})
        res_leaf_q = self.data_cli(
            target_b, dict(env_b, LOOME_RECORDS_PULL_TTL="0"),
            "q", "--no-sync", "--kind", "note",
        )
        self.assertNotIn(note2["id"], {r["id"] for r in res_leaf_q["data"]})
        res_leaf_get = self.data_cli(
            target_b, dict(env_b, LOOME_RECORDS_PULL_TTL="0"),
            "get", "--no-sync", note1["id"],
        )
        self.assertEqual(res_leaf_get["data"]["id"], note1["id"])
        res_leaf_hist = self.data_cli(
            target_b, dict(env_b, LOOME_RECORDS_PULL_TTL="0"),
            "history", "--no-sync", note1["id"],
        )
        self.assertTrue(res_leaf_hist["ok"])
        res_leaf_proj = self.data_cli(
            target_b, dict(env_b, LOOME_RECORDS_PULL_TTL="0"),
            "projects", "--no-sync",
        )
        self.assertTrue(res_leaf_proj["ok"])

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
        mod = work_item_sync.load_records_pull()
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

    def test_effective_ttl_rejects_non_finite_and_async_start_error_resets_flag(self):
        """[WI-b94f3c51] `effective_ttl` ignores `inf`/`nan`, and `thread.start()` failure resets `_async_in_flight`."""
        mod = work_item_sync.load_records_pull()
        with mock.patch.dict("os.environ", {"LOOME_RECORDS_PULL_TTL": "inf"}):
            self.assertEqual(mod.effective_ttl({"pull_ttl_seconds": 42}), 42.0)

        class FakeSync:
            @staticmethod
            def upstream(_repo):
                return "origin/main"

            @staticmethod
            def read_records_sync_state(_user):
                return {}

        fake_ctx = (object(), "local", {"pull_ttl_seconds": 60.0}, [Path("/tmp/fake")], FakeSync())
        with mock.patch.object(mod, "resolve_context", return_value=(fake_ctx, [])), \
                mock.patch.object(mod.threading.Thread, "start", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                mod.pull_if_stale_async()
            with mod._async_lock:
                self.assertFalse(mod._async_in_flight)

    def test_workbench_server_build_dashboard_uses_no_sync_real_store(self):
        """[WI-b94f3c51] `WorkbenchHTTPServer.build_dashboard()` reads local SQLite via `no_sync` without blocking on git pull."""
        home_b, env_b, target_b, _env_repo_b = self.setup_machine("home-rp-wb")
        self.set_sync_cfg(home_b, {"auto": True, "push": True, "pull_ttl_seconds": 0})

        # Machine A adds a private work_item (pushed to env_remote by `records_sync`) and syncs.
        wi = self.data_cli(
            self.target, self.env, "add", "work_item",
            "--project", "loome", "--type", "feature", "--visibility", "private",
            "--status", "ready", "--title", "Remote dashboard item",
        )["data"]["record"]
        self.ok(self.loome("sync", "--records-only", env=self.env))

        db_path = home_b / ".loome" / "local" / "data" / "loome.db"
        state_root = home_b / ".loome" / "local"
        real_db = data_mod.Data(str(db_path))
        srv = workbench_server.create_server(
            state_root=state_root, port=0, db=real_db, project="loome", db_path=str(db_path),
        )
        try:
            self.assertTrue(srv.db.no_sync)
            mod = work_item_sync.load_records_pull()
            with mock.patch.dict("os.environ", env_b, clear=True), \
                    mock.patch.object(mod, "pull_if_stale_async", return_value=True) as async_mock:
                snap = srv.build_dashboard()
            async_mock.assert_called_once_with(str(db_path))
            # Because `srv.db.no_sync` is True, `build_dashboard()` did NOT synchronously pull `wi`.
            issue_ids = {item.get("id") for item in snap.get("issues", [])}
            self.assertNotIn(wi["id"], issue_ids)
            local_items = self.data_cli(
                target_b, dict(env_b, LOOME_RECORDS_SYNC="0"), "q", "--kind", "work_item",
            )["data"]
            self.assertNotIn(wi["id"], {r["id"] for r in local_items})

            # By contrast, a `no_sync=False` read with `env_b` active DOES pull `wi`.
            with mock.patch.dict("os.environ", env_b, clear=True):
                pulled_items = data_mod.Data(str(db_path), no_sync=False).q(kind="work_item")
            self.assertIn(wi["id"], {r["id"] for r in pulled_items})
        finally:
            srv.server_close()

    def test_wi02f44072_pull_if_stale_failure_cooldown_and_autopilot_hooks_dedup(self):
        """[WI-02f44072][D-b316daef] pull_if_stale backs off after failure when ttl>0, and autopilot_hooks pulls at most once per tick."""
        from types import SimpleNamespace

        mod = work_item_sync.load_records_pull()
        state: dict = {}
        sync_calls: list[bool] = []

        class FailingSync:
            @staticmethod
            def upstream(_repo):
                return "origin/main"

            @staticmethod
            def read_records_sync_state(_user):
                return dict(state)

            @staticmethod
            def write_records_sync_state(_user, **updates):
                state.update(updates)
                return dict(state)

            @staticmethod
            def records_sync(_user, pull_only=True):
                sync_calls.append(pull_only)
                state["last_error"] = "records.loome.jsonl: truncated"
                return {"pulled": False, "problems": ["records.loome.jsonl: truncated"], "needs": []}

        fake_ctx = (object(), "local", {"pull_ttl_seconds": 60.0}, [Path("/tmp/fake")], FailingSync())
        with mock.patch.object(mod, "resolve_context", return_value=(fake_ctx, [])):
            pulled1, warn1 = mod.pull_if_stale()
            self.assertFalse(pulled1)
            self.assertTrue(any("truncated" in w for w in warn1))
            self.assertEqual(len(sync_calls), 1)

            # Second call within cooldown skips records_sync and returns cached warning immediately.
            pulled2, warn2 = mod.pull_if_stale()
            self.assertFalse(pulled2)
            self.assertTrue(any("recent pull failed" in w for w in warn2))
            self.assertEqual(len(sync_calls), 1)

            # Explicit TTL=0 still forces a fresh attempt.
            with mock.patch.dict("os.environ", {"LOOME_RECORDS_PULL_TTL": "0"}):
                mod.pull_if_stale()
            self.assertEqual(len(sync_calls), 2)

        # Exception cooldown path: records_sync raising persists last_pull_attempt_at + last_error and suppresses immediate retry.
        exc_state: dict = {}
        exc_calls: list[bool] = []

        class RaisingSync:
            @staticmethod
            def upstream(_repo):
                return "origin/main"

            @staticmethod
            def read_records_sync_state(_user):
                return dict(exc_state)

            @staticmethod
            def write_records_sync_state(_user, **updates):
                exc_state.update(updates)
                return dict(exc_state)

            @staticmethod
            def records_sync(_user, pull_only=True):
                exc_calls.append(pull_only)
                raise RuntimeError("network down")

        exc_ctx = (object(), "local", {"pull_ttl_seconds": 60.0}, [Path("/tmp/fake")], RaisingSync())
        with mock.patch.object(mod, "resolve_context", return_value=(exc_ctx, [])):
            pulled_e1, warn_e1 = mod.pull_if_stale()
            self.assertFalse(pulled_e1)
            self.assertTrue(any("network down" in w for w in warn_e1))
            self.assertEqual(len(exc_calls), 1)
            self.assertIn("last_pull_attempt_at", exc_state)
            self.assertIn("network down", exc_state.get("last_error", ""))

            pulled_e2, warn_e2 = mod.pull_if_stale()
            self.assertFalse(pulled_e2)
            self.assertTrue(any("recent pull failed" in w for w in warn_e2))
            self.assertEqual(len(exc_calls), 1)

        # autopilot_hooks shares one pull-once guard across auto_dedup, archive_stale, and intake_ready.
        db_path = Path(self.env["HOME"]) / ".loome" / "local" / "data" / "loome.db"
        hooks = delivery_mod.autopilot_hooks(
            SimpleNamespace(config=str(self.target / ".loome" / "config" / "project.json"), db=str(db_path))
        )
        with mock.patch.dict("os.environ", self.env, clear=True), \
                mock.patch.object(delivery_mod.work_item_sync, "pull_if_stale", return_value=(False, [])) as mock_pull:
            hooks["intake_auto_dedup"]()
            hooks["intake_archive_stale"]()
            hooks["intake_ready"]()
        self.assertEqual(mock_pull.call_count, 1)

    def test_autopilot_hooks_respects_intake_auto_false(self):
        """[WI-b94f3c51] `autopilot_hooks()` uses `no_sync=True` on Data clients so `intake_auto: false` is honored."""
        home_b, env_b, target_b, _env_repo_b = self.setup_machine("home-rp-aphooks")
        self.set_sync_cfg(home_b, {"auto": True, "intake_auto": False, "push": True, "pull_ttl_seconds": 0})
        wi = self.delivery(
            self.target, self.env, "work-item", "--no-sync", "add",
            "--source", "manual", "--ref", "ap-hook-1", "--title", "Remote hook item",
        )["data"]
        self.delivery(
            self.target, self.env, "work-item", "--no-sync", "decide", wi["alias"],
            "--decision", "accept", "--priority", "P1", "--by", "alice",
        )
        self.ok(self.loome("sync", "--records-only", env=self.env))

        db_path = home_b / ".loome" / "local" / "data" / "loome.db"
        cfg_path = target_b / ".loome" / "config" / "project.json"
        args = delivery_mod.build_parser().parse_args([
            "--config", str(cfg_path), "--db", str(db_path), "status",
        ])
        with mock.patch.dict("os.environ", env_b, clear=True):
            hooks = delivery_mod.autopilot_hooks(args)
            self.assertTrue(hooks["ready_reconcile_db"].no_sync)
            ready_items = hooks["intake_ready"]()
        self.assertNotIn(wi["id"], {r["id"] for r in ready_items})
        local_items = self.data_cli(
            target_b, dict(env_b, LOOME_RECORDS_SYNC="0"), "q", "--kind", "work_item",
        )["data"]
        self.assertNotIn(wi["id"], {r["id"] for r in local_items})

    def test_pull_if_stale_async_ttl_before_upstream_and_failure_cooldown(self):
        """[WI-b94f3c51] `pull_if_stale_async()` checks TTL before `sync.upstream()` and cools down after failure."""
        mod = work_item_sync.load_records_pull()
        upstream_calls: list[Path] = []
        sync_calls: list[bool] = []

        class FreshSync:
            @staticmethod
            def upstream(repo):
                upstream_calls.append(repo)
                return "origin/main"

            @staticmethod
            def read_records_sync_state(_user):
                return {"last_pull_at": time.time()}

            @staticmethod
            def records_sync(_user, pull_only=True):
                sync_calls.append(pull_only)
                return {"pulled": False, "problems": ["offline"], "needs": []}

        fake_ctx = (object(), "local", {"pull_ttl_seconds": 300}, [Path("/tmp/fake")], FreshSync())
        with mock.patch.object(mod, "_async_last_error_at", None), \
                mock.patch.object(mod, "resolve_context", return_value=(fake_ctx, [])):
            self.assertFalse(mod.pull_if_stale_async())
            self.assertEqual(upstream_calls, [])
            pulled, warns = mod.pull_if_stale()
            self.assertFalse(pulled)
            self.assertEqual(warns, [])
            self.assertEqual(upstream_calls, [])

        class FailingSync(FreshSync):
            @staticmethod
            def read_records_sync_state(_user):
                return {}

        failing_ctx = (object(), "local", {"pull_ttl_seconds": 0}, [Path("/tmp/fake")], FailingSync())
        with mock.patch.object(mod, "_async_last_error_at", None), \
                mock.patch.object(mod, "resolve_context", return_value=(failing_ctx, [])):
            self.assertTrue(mod.pull_if_stale_async())
            for _ in range(50):
                with mod._async_lock:
                    if not mod._async_in_flight:
                        break
                time.sleep(0.02)
            self.assertEqual(len(sync_calls), 1)
            # Second call immediately after failure is suppressed by cooldown without touching upstream/sync.
            self.assertFalse(mod.pull_if_stale_async())
            self.assertEqual(len(sync_calls), 1)
            self.assertEqual(len(upstream_calls), 1)

    def test_data_home_disables_records_auto_pull(self):
        """[WI-b94f3c51] `Data(home=...)` sets `LOOME_RECORDS_SYNC=0` so owner evidence reads stay isolated."""
        home_b, _env_b, _target_b, _env_repo_b = self.setup_machine("home-rp-isolated")
        self.set_sync_cfg(home_b, {"auto": True, "push": True, "pull_ttl_seconds": 0})
        note = self.data_cli(self.target, self.env, "add", "note", "--title", "Remote isolated note")["data"]["record"]
        self.ok(self.loome("sync", "--records-only", env=self.env))

        isolated = data_mod.Data(home=home_b)
        self.assertEqual(isolated.where["env"]["LOOME_RECORDS_SYNC"], "0")
        notes = isolated.q(kind="note")
        self.assertNotIn(note["id"], {r["id"] for r in notes})

    def test_delivery_status_no_sync_and_intake_auto_false(self):
        """[WI-b94f3c51] `delivery.py status`, `work-item --no-sync`, and `intake_auto: false` do not pull."""
        home_b, env_b, target_b, _env_repo_b = self.setup_machine("home-rp-optout")
        self.set_sync_cfg(home_b, {"auto": True, "intake_auto": False, "push": True, "pull_ttl_seconds": 0})
        wi = self.delivery(
            self.target, self.env, "work-item", "--no-sync", "add",
            "--source", "manual", "--ref", "optout-1", "--title", "Remote gated item",
        )["data"]
        self.delivery(
            self.target, self.env, "work-item", "--no-sync", "decide", wi["alias"],
            "--decision", "accept", "--priority", "P1", "--by", "alice",
        )
        self.ok(self.loome("sync", "--records-only", env=self.env))

        # `delivery.py status` never pulls even when sync.auto is True and TTL=0.
        status_out = self.delivery(target_b, env_b, "status")
        self.assertTrue(status_out["ok"])
        self.assertNotIn(wi["id"], {r["id"] for r in self.data_cli(target_b, dict(env_b, LOOME_RECORDS_SYNC="0"), "q", "--kind", "work_item")["data"]})

        # `delivery.py work-item list` respects `intake_auto: false` even when `sync.auto: true`.
        wi_list = self.delivery(target_b, env_b, "work-item", "list")
        self.assertNotIn(wi["id"], {r["id"] for r in wi_list["data"]})

        # Even with `intake_auto: true`, `--no-sync` skips pulling.
        self.set_sync_cfg(home_b, {"auto": True, "intake_auto": True, "push": True, "pull_ttl_seconds": 0})
        wi_list_nosync = self.delivery(target_b, env_b, "work-item", "list", "--no-sync")
        self.assertNotIn(wi["id"], {r["id"] for r in wi_list_nosync["data"]})

        # Without `--no-sync` and with `intake_auto: true`, it DOES pull.
        wi_list_sync = self.delivery(target_b, env_b, "work-item", "list")
        self.assertIn(wi["id"], {r["id"] for r in wi_list_sync["data"]})

    def test_claim_start_detects_remote_claim_when_ttl_stale(self):
        """[WI-b94f3c51] `work-item start` detects remote `in_progress` claim even when TTL is expired."""
        self.ok(self.loome("sync", "--central-from", str(self.target), "--no-push", env=self.env))
        self.ok(self.loome("sync", env=self.env))
        home_b, env_b, target_b, _env_repo_b = self.setup_machine("home-rp-claim")
        self.ok(self.loome("sync", "--central-from", str(target_b), "--no-push", env=env_b))
        self.set_sync_cfg(home_b, {"auto": True, "intake_auto": True, "push": True, "pull_ttl_seconds": 0})
        wi = self.delivery(
            self.target, self.env, "work-item", "--no-sync", "add",
            "--source", "manual", "--ref", "claim-race-1", "--title", "Race item",
        )["data"]
        self.delivery(
            self.target, self.env, "work-item", "--no-sync", "decide", wi["alias"],
            "--decision", "accept", "--priority", "P1", "--by", "alice",
        )
        self.ok(self.loome("sync", "--records-only", env=self.env))

        # Machine B pulls while item is still `ready`, then its TTL stays 0 (stale).
        listed = self.delivery(target_b, env_b, "work-item", "list")["data"]
        self.assertIn(wi["id"], {r["id"] for r in listed})
        # Machine A claims the item (`in_progress`) and syncs.
        won_a = self.delivery(self.target, self.env, "work-item", "start", wi["id"], "--by", "alice")["data"]
        self.assertTrue(won_a["claim"]["pushed"])

        # Machine B attempts `work-item start` with stale TTL=0: pre-pull read must stay local (`ready`)
        # so post-pull `in_progress` is detected as `claimed` (exit 3) instead of double-claiming.
        proc = subprocess.run(
            [sys.executable, "-B", str(home_b / ".loome" / "core" / "delivery-workflow" / "delivery.py"),
             "work-item", "start", wi["id"], "--by", "bob"],
            cwd=target_b, env=env_b, capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["code"], "claimed")

    def test_work_item_sync_honors_loome_records_env_vars(self):
        """[WI-b94f3c51] `work_item_sync` honors `LOOME_RECORDS_SYNC=0` and `LOOME_RECORDS_PULL_TTL`."""
        self.assertIn("LOOME_RECORDS_SYNC", work_item_sync._WI_ENV_VARS)
        self.assertIn("LOOME_RECORDS_PULL_TTL", work_item_sync._WI_TTL_VARS)
        with mock.patch.dict("os.environ", {"LOOME_RECORDS_SYNC": "0"}):
            ctx, warns = work_item_sync.resolve_context(None)
            self.assertIsNone(ctx)
            self.assertEqual(warns, [])
        with mock.patch.dict("os.environ", {"LOOME_RECORDS_PULL_TTL": "15"}):
            self.assertEqual(work_item_sync._effective_ttl({"pull_ttl_seconds": 300}), 15.0)

    def test_bot_env_skip_policy_for_pull_if_stale_and_async(self):
        """[WI-b94f3c51] `bot` env skips `pull_if_stale`/`pull_if_stale_async` by default (`skip_bot=True`), but allows `skip_bot=False`."""
        mod = work_item_sync.load_records_pull()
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
                return {"pulled": True, "problems": [], "needs": []}

        fake_ctx = (object(), "bot", {"pull_ttl_seconds": 0}, [Path("/tmp/fake")], FakeSync())
        with mock.patch.object(mod, "resolve_context", return_value=(fake_ctx, [])):
            pulled_default, warns_default = mod.pull_if_stale()
            self.assertFalse(pulled_default)
            self.assertEqual(warns_default, [])
            self.assertFalse(mod.pull_if_stale_async())
            self.assertEqual(calls, [])

            pulled_wi, warns_wi = mod.pull_if_stale(skip_bot=False)
            self.assertTrue(pulled_wi)
            self.assertEqual(warns_wi, [])
            self.assertTrue(mod.pull_if_stale_async(skip_bot=False))
            for _ in range(50):
                with mod._async_lock:
                    if not mod._async_in_flight:
                        break
                time.sleep(0.02)
            self.assertEqual(calls, [True, True])

    def test_delivery_workbench_render_stale_and_offline(self):
        """[WI-b94f3c51] `delivery.py workbench render` pulls once when stale and degrades gracefully offline."""
        home_b, env_b, target_b, env_repo_b = self.setup_machine("home-rp-render")
        self.set_sync_cfg(home_b, {"auto": True, "push": True, "pull_ttl_seconds": 0})
        note = self.data_cli(self.target, self.env, "add", "note", "--title", "Render remote note")["data"]["record"]
        self.ok(self.loome("sync", "--records-only", env=self.env))

        out_html = self.tmp / "workbench.html"
        render_ok = self.delivery(target_b, env_b, "workbench", "render", "--out", str(out_html))
        self.assertTrue(render_ok["ok"])
        self.assertTrue(out_html.is_file())
        # Verify the pull actually happened during `workbench render`.
        local_notes = self.data_cli(target_b, dict(env_b, LOOME_RECORDS_SYNC="0"), "q", "--kind", "note")["data"]
        self.assertIn(note["id"], {r["id"] for r in local_notes})

        # Offline: broken remote URL still renders HTML with a single pull warning.
        self.g(env_repo_b, "remote", "set-url", "origin", str(self.tmp / "missing.git"), env=env_b)
        render_offline = self.delivery(target_b, env_b, "workbench", "render", "--out", str(out_html))
        self.assertTrue(render_offline["ok"])
        self.assertTrue(render_offline["warnings"])

    def test_no_network_callers_skip_pull_when_ttl_stale(self):
        """[WI-b94f3c51] `stops.precheck()`, `branches overview`, `acceptance.resolver()`, and `check_gate` never pull when TTL=0."""
        home_b, env_b, target_b, _env_repo_b = self.setup_machine("home-rp-nonet")
        self.set_sync_cfg(home_b, {"auto": True, "push": True, "pull_ttl_seconds": 0})
        note = self.data_cli(self.target, self.env, "add", "note", "--title", "Remote nonet note")["data"]["record"]
        self.ok(self.loome("sync", "--records-only", env=self.env))

        sr_b = home_b / ".loome" / "local"
        db_b = sr_b / "data" / "loome.db"
        cfg_b = target_b / ".loome" / "config" / "project.json"

        # 1. `stops.precheck()` passes `no_sync=True` when refreshing stale index.
        with mock.patch.dict("os.environ", env_b, clear=True):
            pre = stops_mod.precheck(sr_b, db=str(db_b))
        self.assertIn("blocked", pre)

        # 2. `delivery.py branches overview` passes `no_sync=True`.
        overview = self.delivery(target_b, env_b, "branches", "overview")
        self.assertTrue(overview["ok"])

        # 3. `acceptance.resolver()` passes `no_sync=True`.
        with mock.patch.dict("os.environ", env_b, clear=True):
            verdict = acceptance.resolver(explicit=str(cfg_b), db=str(db_b))("WI-missing")
        self.assertEqual(verdict, "required")

        # 4. `check_gate.py` uses `no_sync=True` (both `RunLookup.open` and `evaluate_pre_release_gate`)
        # and `commit_gate.run_checker()` sets `LOOME_RECORDS_SYNC=0`.
        head_sha = subprocess.run(
            ["git", "-C", str(target_b), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        branch_name = subprocess.run(
            ["git", "-C", str(target_b), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        wi_rec = self.data_cli(
            target_b,
            dict(env_b, LOOME_RECORDS_SYNC="0"),
            "add", "work_item", "--title", "Nonet gate item", "--data", json.dumps({"kind": "feature"}),
        )["data"]["record"]
        run_rec = self.data_cli(
            target_b,
            dict(env_b, LOOME_RECORDS_SYNC="0"),
            "add", "testrun", "--data", json.dumps({
                "title": "nonet check_gate run",
                "repo": "project-repo",
                "mode": "full",
                "command": "python3 -m unittest",
                "exit_code": 0,
                "outcome": "passed",
                "counts": {"total": 1, "passed": 1},
                "source": "run",
                "dirty": False,
                "commit": head_sha,
                "root": str(target_b),
                "log": "/x.log",
                "verifies": [wi_rec["alias"]],
            }),
        )["data"]["record"]
        check_gate_script = REPO / "core" / "skills" / "development-workflow" / "scripts" / "check_gate.py"
        ev_path = self.tmp / "gate-evidence.json"
        passed_ev = {"status": "passed", "evidence": "see log"}
        ev_path.write_text(json.dumps({
            "schema_version": 1,
            "requirement_id": wi_rec["alias"],
            "phase": "merged",
            "branches": [branch_name],
            "evidence": {
                "tests": {**passed_ev, "runs": [run_rec["alias"]]},
                "review": passed_ev,
                "specs": passed_ev,
                "render": {**passed_ev, "no_ui_reason": "none"},
                "design_check": {**passed_ev, "no_ui_reason": "none"},
                "proposals": {**passed_ev, "no_ui_reason": "none"},
                "test_deploy": passed_ev,
                "human_acceptance": {**passed_ev, "person": "alice", "confirmed_at": "2026-12-24"},
                "merge": {**passed_ev, "commit": head_sha},
            },
        }), encoding="utf-8")
        for gate_phase in ("verified", "merged"):
            proc = subprocess.run(
                [sys.executable, "-B", str(check_gate_script), "--evidence", str(ev_path), "--phase", gate_phase],
                cwd=target_b, env=env_b, capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn(f"PASS {gate_phase}", proc.stdout)

        hooks_dir = str(REPO / "core" / "hooks")
        if hooks_dir not in sys.path:
            sys.path.insert(0, hooks_dir)
        import commit_gate  # noqa: PLC0415

        dummy_checker = self.tmp / "dummy_checker.py"
        dummy_checker.write_text(
            "import os, sys\nprint('PASS' if os.environ.get('LOOME_RECORDS_SYNC') == '0' else 'BLOCK')\n"
            "sys.exit(0 if os.environ.get('LOOME_RECORDS_SYNC') == '0' else 1)\n",
            encoding="utf-8",
        )
        ok, msg = commit_gate.run_checker(dummy_checker, ev_path)
        self.assertTrue(ok, msg)

        local_notes = self.data_cli(target_b, dict(env_b, LOOME_RECORDS_SYNC="0"), "q", "--kind", "note")["data"]
        self.assertNotIn(note["id"], {r["id"] for r in local_notes})

    def test_workbench_server_skips_pull_for_none_or_custom_db_without_db_path(self):
        """[WI-b94f3c51] `WorkbenchHTTPServer.build_dashboard()` skips pull for `db=None` and passes `db.db` for custom `Data`."""
        home_b, env_b, _target_b, _env_repo_b = self.setup_machine("home-rp-wb-db")
        self.set_sync_cfg(home_b, {"auto": True, "push": True, "pull_ttl_seconds": 0})
        note = self.data_cli(self.target, self.env, "add", "note", "--title", "Remote wb note")["data"]["record"]
        self.ok(self.loome("sync", "--records-only", env=self.env))

        sr_b = home_b / ".loome" / "local"
        mod = work_item_sync.load_records_pull()

        # 1. `db=None`, `db_path=None`: never invokes `pull_if_stale_async`.
        srv_none = workbench_server.create_server(state_root=sr_b, port=0, db=None)
        try:
            with mock.patch.object(mod, "pull_if_stale_async", side_effect=AssertionError("should not pull")) as _m:
                snap = srv_none.build_dashboard()
            self.assertIn("generated_at", snap)
        finally:
            srv_none.server_close()

        # 2. `db=Data('/custom/other.db')` without `db_path`: passes `self.db.db` so `resolve_context` skips default user repos.
        custom_db = data_mod.Data(str(self.tmp / "custom-other.db"))
        seen_args: list[str | None] = []
        orig_pull_async = mod.pull_if_stale_async

        def spy_pull_async(db_arg=None, **kwargs):
            seen_args.append(db_arg)
            return orig_pull_async(db_arg, **kwargs)

        srv_custom = workbench_server.create_server(state_root=sr_b, port=0, db=custom_db)
        try:
            with mock.patch.dict("os.environ", env_b, clear=True), \
                    mock.patch.object(mod, "pull_if_stale_async", side_effect=spy_pull_async):
                snap = srv_custom.build_dashboard()
            self.assertIn("generated_at", snap)
            self.assertEqual(seen_args, [custom_db.db])
        finally:
            srv_custom.server_close()

        # 3. Non-`Data` stub `db` with `db_path=None`: never invokes `pull_if_stale_async`.
        class _StubDB:
            def q(self, **_kwargs):
                return []

        srv_stub = workbench_server.create_server(state_root=sr_b, port=0, db=_StubDB())
        try:
            with mock.patch.object(mod, "pull_if_stale_async", side_effect=AssertionError("should not pull")):
                snap = srv_stub.build_dashboard()
            self.assertIn("generated_at", snap)
        finally:
            srv_stub.server_close()

        local_notes = self.data_cli(_target_b, dict(env_b, LOOME_RECORDS_SYNC="0"), "q", "--kind", "note")["data"]
        self.assertNotIn(note["id"], {r["id"] for r in local_notes})


if __name__ == "__main__":
    unittest.main()
