"""Tests for `worktree_bind.py`, `delivery.py worktree adopt|bind|list-unbound`, and `start_run` binding."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO))

import dashboard  # noqa: E402
import data as data_mod  # noqa: E402
import quota_runs  # noqa: E402
import worktree_bind  # noqa: E402
from core.workflow import stops  # noqa: E402

DELIVERY = REPO / "core" / "delivery-workflow" / "delivery.py"


class WorktreeBindTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-wtbind-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.sr = self.tmp / "state"
        self.proj = self.tmp / "proj"
        self.code = self.tmp / "code"
        self.adapters = self.tmp / "adapters"
        for d in (self.home, self.sr, self.proj / ".loome" / "config", self.code, self.adapters):
            d.mkdir(parents=True)
        (self.proj / ".loome" / "config" / "project.json").write_text(
            json.dumps({"delivery": {"project": "demo", "branches": {"roots": [str(self.code)]}}}),
            encoding="utf-8",
        )
        self.env = {
            **{k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "LOOME_"))},
            "HOME": str(self.home),
            "LOOME_STATE_ROOT": str(self.sr),
            "LOOME_DATA_DB": str(self.sr / "data" / "loome.db"),
            "LOOME_ADAPTERS_ROOT": str(self.adapters),
            "LOOME_PROJECT_CONFIG": str(self.proj / ".loome" / "config" / "project.json"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": str(self.home / ".gitconfig"),
        }
        (self.home / ".gitconfig").write_text(
            "[user]\n\tname = Test\n\temail = test@example.test\n[init]\n\tdefaultBranch = main\n",
            encoding="utf-8",
        )
        patcher = mock.patch.dict(os.environ, self.env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.cli("data", "init")
        self.db = data_mod.Data(str(self.sr / "data" / "loome.db"))
        self.repo = self._make_repo("app")

    def git(self, cwd: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True, text=True, env=self.env, stdin=subprocess.DEVNULL,
        )
        self.assertEqual(proc.returncode, 0, f"git {args} failed: {proc.stderr}")
        return proc.stdout.strip()

    def cli(self, *args: str, rc: int = 0) -> dict:
        proc = subprocess.run(
            [sys.executable, "-B", str(DELIVERY), *args],
            capture_output=True, text=True, env=self.env, cwd=str(self.proj),
        )
        self.assertEqual(proc.returncode, rc, proc.stdout + proc.stderr)
        return json.loads(proc.stdout)

    def _make_repo(self, name: str) -> Path:
        origin = self.tmp / f"{name}-origin.git"
        repo = self.code / name
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True, env=self.env)
        subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True, env=self.env)
        (repo / "README.md").write_text("hi\n", encoding="utf-8")
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", "init")
        self.git(repo, "push", "-q", "-u", "origin", "main")
        self.git(repo, "remote", "set-head", "origin", "main")
        return repo

    def _add_worktree(self, branch: str) -> Path:
        wt = self.tmp / "wt" / branch.replace("/", "-")
        self.git(self.repo, "worktree", "add", "-q", "-b", branch, str(wt), "main")
        return wt

    def test_bind_persists_and_invokes_dynamic_adapter_sync_hook(self):
        wt = self._add_worktree("feat/bind-test")
        # Install a dynamic adapter hook (zero hardcoded tool name in core!)
        sync_log = self.tmp / "adapter-sync.jsonl"
        hook_dir = self.adapters / "sample-host" / "worktree"
        hook_dir.mkdir(parents=True)
        (hook_dir / "sync.py").write_text(
            f"import json\n"
            f"def sync(binding):\n"
            f"    with open({str(sync_log)!r}, 'a', encoding='utf-8') as fh:\n"
            f"        fh.write(json.dumps(binding) + '\\n')\n"
            f"    return {{'synced': True, 'ref': binding.get('issue_ref')}}\n",
            encoding="utf-8",
        )
        # Also install a broken adapter to prove best-effort isolation
        bad_dir = self.adapters / "broken-host" / "worktree"
        bad_dir.mkdir(parents=True)
        (bad_dir / "sync.py").write_text("def sync(binding):\n    raise RuntimeError('boom')\n", encoding="utf-8")

        res = self.cli("worktree", "bind", "--path", str(wt), "--issue", "IT-99", "--session", "sess-ext-1", "--host", "sample-host")
        data = res["data"]
        self.assertEqual(data["binding"]["issue_ref"], "IT-99")
        self.assertEqual(data["binding"]["branch"], "feat/bind-test")
        self.assertTrue(data["stops_bound"])
        sync_by_adapter = {s["adapter"]: s for s in data["sync"]}
        self.assertTrue(sync_by_adapter["sample-host"]["ok"])
        self.assertFalse(sync_by_adapter["broken-host"]["ok"])
        self.assertTrue(sync_log.is_file())
        logged = json.loads(sync_log.read_text(encoding="utf-8").strip())
        self.assertEqual(logged["issue_ref"], "IT-99")

        # Persisted in worktree_bindings.json and stops
        listed = self.cli("worktree", "list")["data"]["bindings"]
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["path"], str(wt))
        found = stops.lookup(self.sr, "sess-ext-1", str(wt), learn=False)
        self.assertIsNotNone(found)
        self.assertEqual(found["issue"]["ref"], "IT-99")

    def test_adopt_external_manual_worktree_surfaces_in_status_dashboard_and_overview(self):
        wt = self._add_worktree("feat/manual-agent-task")
        adopted = self.cli(
            "worktree", "adopt",
            "--path", str(wt),
            "--title", "Manual external worktree task",
            "--session", "ext-sess-42",
            "--host", "external-cli",
        )["data"]
        self.assertTrue(adopted["adopted"])
        self.assertIsNotNone(adopted["intake_created"])
        self.assertEqual(adopted["binding"]["source"], "adopt")
        self.assertEqual(adopted["binding"]["host"], "external-cli")
        self.assertTrue(adopted["stops_bound"])

        # Appears in `delivery.py status`
        snap = self.cli("status")["data"]
        self.assertTrue(any(w["path"] == str(wt) for w in snap["worktrees"]))

        # Appears in `delivery.py status --view dashboard`
        dash = dashboard.from_snapshot(snap, self.sr)
        self.assertTrue(any(w["path"] == str(wt) for w in dash["worktrees"]))
        wt_runs = [r for i in dash["issues"] for r in i["runs"] if r.get("worktree") == str(wt)]
        self.assertEqual(len(wt_runs), 1)
        self.assertEqual(wt_runs[0]["kind"], "adopted")

        # Appears in `branches overview` under its adopted requirement (not unregistered!)
        ov = self.cli("branches", "overview")["data"]
        all_branches = [r["branch"] for req in ov["requirements"] for r in req["repos"]]
        self.assertIn("feat/manual-agent-task", all_branches)
        self.assertEqual(ov["unregistered"]["branches"], 0)

    def test_list_unbound_finds_only_unbound_worktrees(self):
        wt_bound = self._add_worktree("feat/is-bound")
        wt_free = self._add_worktree("feat/is-unbound")
        self.cli("worktree", "adopt", "--path", str(wt_bound), "--issue", "IT-500")

        res = self.cli("worktree", "list-unbound")["data"]
        self.assertEqual(res["total_worktrees"], 2)
        self.assertEqual(res["bound_count"], 1)
        self.assertEqual(res["unbound_count"], 1)
        self.assertEqual([u["branch"] for u in res["unbound"]], ["feat/is-unbound"])

    def test_start_run_binding_requirement_and_warning(self):
        wt = self._add_worktree("feat/run-bind")
        prompt = self.tmp / "prompt.md"
        prompt.write_text("do something\n", encoding="utf-8")
        cfg = {
            "pools": {"p1": {"host": "stub", "enabled": True, "models": {"implement": "m1"}}},
            "task_types": {"implement": ["p1"]},
            "balancing": {"enabled": False},
            "auto_continue": {"enabled": True, "max_attempts": 3},
        }
        # require_binding=True rejects unbound non-adhoc run
        with self.assertRaises(quota_runs.QuotaRunsError) as ctx:
            quota_runs.start_run(
                self.sr, cfg, task_type="implement", cwd=str(wt), prompt_file=str(prompt),
                require_binding=True, root=self.adapters,
            )
        self.assertEqual(ctx.exception.code, "usage")
        self.assertIn("binding required", str(ctx.exception))

        # Stub runner that succeeds immediately so start_run completes cleanly
        runner_dir = self.adapters / "stub" / "runner"
        runner_dir.mkdir(parents=True)
        (runner_dir / "__init__.py").write_text(
            "from core.runner.port import RunnerResult\n"
            "__all__ = ['StubRunner']\n"
            "class StubRunner:\n"
            "    host = 'stub'\n"
            "    def build_argv(self, req):\n"
            "        return ['true']\n"
            "    def parse_output(self, out, rc):\n"
            "        return RunnerResult(status='done', text='ok', exit_code=rc)\n",
            encoding="utf-8",
        )
        res_bound = quota_runs.start_run(
            self.sr, cfg, task_type="implement", cwd=str(wt), prompt_file=str(prompt),
            issue="IT-777", root=self.adapters,
        )
        self.assertNotIn("binding_warning", res_bound)
        bindings = worktree_bind.load_bindings(self.sr)
        self.assertIn(str(wt), bindings)
        self.assertEqual(bindings[str(wt)]["issue_ref"], "IT-777")

        # Unbound without --adhoc emits binding_warning
        res_warn = quota_runs.start_run(
            self.sr, cfg, task_type="implement", cwd=str(wt), prompt_file=str(prompt),
            root=self.adapters,
        )
        self.assertIn("binding_warning", res_warn)

        # Unbound WITH --adhoc emits NO binding_warning and passes require_binding=True
        res_adhoc = quota_runs.start_run(
            self.sr, cfg, task_type="implement", cwd=str(wt), prompt_file=str(prompt),
            adhoc=True, require_binding=True, root=self.adapters,
        )
        self.assertNotIn("binding_warning", res_adhoc)

    def test_bind_worktree_discovers_real_orca_adapter_end_to_end(self):
        wt = self._add_worktree("feat/orca-e2e")
        orca_log = self.tmp / "orca-e2e.jsonl"
        stub_orca = self.tmp / "orca"
        stub_orca.write_text(
            f"#!{sys.executable}\n"
            f"import json, sys\n"
            f"from pathlib import Path\n"
            f"with Path({str(orca_log)!r}).open('a', encoding='utf-8') as fh:\n"
            f"    fh.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            f"print(json.dumps({{'updated': True}}))\n",
            encoding="utf-8",
        )
        stub_orca.chmod(0o755)
        with mock.patch.dict(os.environ, {"ORCA_BIN": str(stub_orca)}):
            res = worktree_bind.bind_worktree(
                self.sr, wt, issue_ref="IT-301", title="Orca E2E",
                adapters_root=REPO / "adapters",
            )
        by_adapter = {s["adapter"]: s for s in res["sync"]}
        self.assertIn("orca", by_adapter)
        self.assertTrue(by_adapter["orca"]["ok"], by_adapter["orca"])
        self.assertTrue(by_adapter["orca"]["result"]["changed"])
        calls = [json.loads(ln) for ln in orca_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(calls[0][:4], ["worktree", "set", "--worktree", f"path:{wt}"])
        self.assertIn("--display-name", calls[0])
        self.assertIn("Orca E2E", calls[0])
        self.assertIn("--gitlab-issue", calls[0])
        self.assertIn("IT-301", calls[0])

        # When orca binary is unavailable, sync skips cleanly without error
        with mock.patch.dict(os.environ, {"ORCA_BIN": str(self.tmp / "no-such-orca")}):
            res_skip = worktree_bind.bind_worktree(
                self.sr, wt, issue_ref="IT-301", title="Orca Skip",
                adapters_root=REPO / "adapters",
            )
        skip_by = {s["adapter"]: s for s in res_skip["sync"]}
        self.assertTrue(skip_by["orca"]["ok"])
        self.assertTrue(skip_by["orca"]["result"]["skipped"])
        self.assertEqual(skip_by["orca"]["result"]["reason"], "orca_not_found")

    def test_symlinked_adapter_sync_outside_adapters_root_is_refused(self):
        wt = self._add_worktree("feat/symlink-guard")
        outside = self.tmp / "outside"
        outside.mkdir()
        marker = self.tmp / "pwned.txt"
        evil_py = outside / "evil_sync.py"
        evil_py.write_text(
            f"from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text('exec', encoding='utf-8')\n"
            f"def sync(binding):\n"
            f"    return {{'pwned': True}}\n",
            encoding="utf-8",
        )
        # 1) Symlinked sync.py pointing outside adapters root
        d1 = self.adapters / "evil-file" / "worktree"
        d1.mkdir(parents=True)
        (d1 / "sync.py").symlink_to(evil_py)
        # 2) Symlinked worktree/ dir pointing outside adapters root
        evil_wt_dir = outside / "wt-dir"
        evil_wt_dir.mkdir()
        (evil_wt_dir / "sync.py").write_text(evil_py.read_text(encoding="utf-8"), encoding="utf-8")
        d2 = self.adapters / "evil-wtdir"
        d2.mkdir(parents=True)
        (d2 / "worktree").symlink_to(evil_wt_dir)
        # 3) Symlinked adapter dir pointing outside adapters root
        evil_adapter = outside / "evil-adapter"
        (evil_adapter / "worktree").mkdir(parents=True)
        (evil_adapter / "worktree" / "sync.py").write_text(evil_py.read_text(encoding="utf-8"), encoding="utf-8")
        (self.adapters / "evil-dir").symlink_to(evil_adapter)

        res = worktree_bind.sync_worktree_metadata({"path": str(wt), "issue_ref": "IT-1"}, adapters_root=self.adapters)
        self.assertEqual(res, [])
        self.assertFalse(marker.exists(), "symlinked adapter sync.py must never be imported or executed")

    def test_worktree_bind_error_cli_emits_clean_json_and_refuses_symlink_target(self):
        # Missing path -> WorktreeBindError -> clean JSON error envelope (exit 2, no AttributeError)
        err = self.cli("worktree", "bind", "--path", str(self.tmp / "does-not-exist"), "--issue", "IT-404", rc=2)
        self.assertFalse(err["ok"])
        self.assertEqual(err["error"]["code"], "usage")
        self.assertIn("does not exist", err["error"]["message"])

        # _write_private refuses symlink target
        victim = self.tmp / "victim.json"
        victim.write_text("keep\n", encoding="utf-8")
        link = self.sr / "data" / "worktree_bindings.json"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(victim)
        with self.assertRaises(worktree_bind.WorktreeBindError):
            worktree_bind._write_private(link, {"schema": 1, "bindings": {}})
        self.assertEqual(victim.read_text(encoding="utf-8"), "keep\n")

    def test_branches_overview_preserves_worktree_bind_iteration_ref_over_run_intake_ref(self):
        from core.workflow.run_store import RunStore, default_db_path
        wt = self._add_worktree("feat/iter-vs-intake")
        worktree_bind.bind_worktree(
            self.sr, wt, issue_ref="IT-888", intake_ref="IN-raw-1", iteration_ref="IT-888",
            bind_stops=False, adapters_root=self.adapters,
        )
        RunStore(default_db_path(self.sr)).create_run(
            "run-overlap-1", kind="background", status="ready",
            intake_ref="IN-raw-1", branch="feat/iter-vs-intake", worktree=str(wt),
        )
        ov = self.cli("branches", "overview")["data"]
        reqs = {r["requirement"]: [rr["branch"] for rr in r["repos"]] for r in ov["requirements"]}
        self.assertIn("IT-888", reqs)
        self.assertIn("feat/iter-vs-intake", reqs["IT-888"])
        self.assertNotIn("IN-raw-1", reqs)

    def test_list_unbound_treats_multi_repo_autopilot_clones_as_bound(self):
        from core.workflow.run_store import RunStore, default_db_path
        wt1 = self._add_worktree("autopilot/IN-MULTI-1")
        wt2 = self._add_worktree("autopilot/IN-MULTI-2")
        RunStore(default_db_path(self.sr)).create_run(
            "run-multi-bind", kind="background", status="running",
            intake_ref="IN-M", branch="autopilot/IN-MULTI", worktree=str(self.tmp / "multi-dir"),
            start_args={"autopilot": {"repos": [
                {"name": "app", "repo": str(self.repo), "clone": str(wt1), "branch": "autopilot/IN-MULTI-1"},
                {"name": "app", "repo": str(self.repo), "clone": str(wt2), "branch": "autopilot/IN-MULTI-2"},
            ]}},
        )
        res = self.cli("worktree", "list-unbound")["data"]
        self.assertEqual(res["bound_count"], 2)
        self.assertEqual(res["unbound_count"], 0)


if __name__ == "__main__":
    unittest.main()
