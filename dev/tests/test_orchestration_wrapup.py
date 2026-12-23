"""Tests for D-1f62f793 orchestration wrap-up:

1. LocalOrchestrationExecutor implementing OrchestrationExecutor on shared core/workflow primitives.
2. Host-neutral orchestration backend resolution via `plugins.providers.orchestration`.
3. Default crash-protection admission (`enabled: True`) + opt-out (`enabled: False`) with `tick()`/`status()`
   preserving `slots.<kind>` `mode == "auto"` device RAM bounds and early-pressure AIMD halving.
4. `autopilot.status()` and `delivery.py autopilot status` surfacing the active orchestration backend.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
DELIVERY = REPO / "core" / "delivery-workflow" / "delivery.py"
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO))

import autopilot  # noqa: E402
import scheduling  # noqa: E402
from core.orchestration import (  # noqa: E402
    ExecutorPreflight,
    LocalOrchestrationExecutor,
    MailboxEvent,
    OrchestrationError,
    OrchestrationExecutor,
    UnsupportedRequest,
    WorkerHandle,
    WorkerSpec,
    WorkerStatus,
    resolve_backend_id,
    resolve_executor,
)
from core.workflow import admission, autopilot_config, liveness, plugins, slot_sizing, wake  # noqa: E402
from core.workflow.run_store import RunStore, default_db_path  # noqa: E402


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", "-C", str(cwd), *args],
        capture_output=True, text=True, check=True,
    )


def _init_git_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    (path / "a.txt").write_text("base\n", encoding="utf-8")
    _git(path, "add", "a.txt")
    _git(path, "commit", "-q", "-m", "init")
    return _git(path, "rev-parse", "HEAD").stdout.strip()


class LocalOrchestrationExecutorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-orch-local-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.sr = self.tmp / "state"
        self.sr.mkdir()
        self.empty_adapters = self.tmp / "no-adapters"
        self.empty_adapters.mkdir()
        self.launched: list[tuple[WorkerSpec, str]] = []
        self.exec = LocalOrchestrationExecutor(
            state_root=self.sr,
            adapters_root=self.empty_adapters,
            launcher=lambda spec, did: self.launched.append((spec, did)) or None,
        )

    def test_protocol_and_preflight_zero_external_deps(self):
        self.assertIsInstance(self.exec, OrchestrationExecutor)
        self.assertEqual(self.exec.host, "local")

        with mock.patch.dict(os.environ, {"PATH": ""}):
            pf = self.exec.preflight()
        self.assertIsInstance(pf, ExecutorPreflight)
        self.assertTrue(pf.ok)
        self.assertEqual(pf.runtime_state, "ready")
        self.assertEqual(pf.installed_agents, ())

        missing_agent = self.exec.preflight(agent="nonexistent-agent")
        self.assertFalse(missing_agent.ok)
        self.assertEqual((missing_agent.kind, missing_agent.cause), ("config", "agent_not_installed"))

        runner_dir = self.empty_adapters / "synth" / "runner"
        runner_dir.mkdir(parents=True)
        (runner_dir / "__init__.py").write_text(
            "class SynthRunner:\n"
            "    host = 'synth'\n"
            "    def build_argv(self, req):\n"
            "        return ['echo']\n"
            "__all__ = ['SynthRunner']\n",
            encoding="utf-8",
        )
        pf_synth = self.exec.preflight(agent="synth")
        self.assertTrue(pf_synth.ok)
        self.assertTrue(pf_synth.agent_installed)
        self.assertIn("synth", pf_synth.installed_agents)

    def test_start_worker_fails_closed_without_launcher_or_read_only_support(self):
        no_launcher = LocalOrchestrationExecutor(state_root=self.sr, adapters_root=self.empty_adapters)
        with self.assertRaises(OrchestrationError) as no_l_err:
            no_launcher.start_worker(WorkerSpec(prompt="do work"))
        self.assertEqual(no_l_err.exception.code, "no_launcher")
        self.assertFalse(default_db_path(self.sr).exists())

        with self.assertRaises(UnsupportedRequest):
            self.exec.start_worker(WorkerSpec(prompt="review only", write_access=False))
        self.assertFalse(default_db_path(self.sr).exists())

        ro_exec = LocalOrchestrationExecutor(
            state_root=self.sr,
            adapters_root=self.empty_adapters,
            launcher=lambda spec, did: None,
            supports_read_only=True,
        )
        h = ro_exec.start_worker(WorkerSpec(prompt="review only", write_access=False))
        self.assertEqual(h.state, "running")

    def test_run_task_dag_and_dependency_gating(self):
        run = self.exec.create_run("Build feature", environment="local", from_handle="coord-1")
        run_id = run["run_id"]
        self.assertTrue(run_id.startswith("run-"))

        t1 = self.exec.create_task(run_id, "step 1", title="First")
        t2 = self.exec.create_task(run_id, "step 2", deps=[t1["task_id"]], title="Second")
        t1_id, t2_id = t1["task_id"], t2["task_id"]

        with self.assertRaises(OrchestrationError) as pending_ctx:
            self.exec.start_worker(WorkerSpec(task_id=t2_id, run_id=run_id))
        self.assertEqual(pending_ctx.exception.code, "deps_pending")
        self.assertTrue(pending_ctx.exception.retryable)

        with self.assertRaises(OrchestrationError) as bad_dep:
            self.exec.create_task(run_id, "bad", deps=["task-missing"])
        self.assertEqual(bad_dep.exception.code, "invalid_deps")

        h1 = self.exec.start_worker(WorkerSpec(task_id=t1_id, run_id=run_id))
        self.assertIsInstance(h1, WorkerHandle)
        self.assertEqual((h1.dispatch_id, h1.run_id, h1.task_id, h1.state), (t1_id, run_id, t1_id, "running"))

        store = RunStore(default_db_path(self.sr))
        self.assertTrue(store.transition(t1_id, ["running"], "done"))

        h2 = self.exec.start_worker(WorkerSpec(task_id=t2_id, run_id=run_id))
        self.assertEqual(h2.dispatch_id, t2_id)
        self.assertEqual(self.exec.show_worker(t2_id).state, "running")

        t3 = self.exec.create_task(run_id, "step 3", deps=[t2_id], title="Third")
        self.exec.abandon_worker(t2_id)
        with self.assertRaises(OrchestrationError) as blocked_ctx:
            self.exec.start_worker(WorkerSpec(task_id=t3["task_id"], run_id=run_id))
        self.assertEqual(blocked_ctx.exception.code, "dep_blocked")
        self.assertFalse(blocked_ctx.exception.retryable)

    def test_worker_lifecycle_launcher_liveness_chronological_read_mailbox_and_followup(self):
        with self.assertRaises(UnsupportedRequest):
            self.exec.start_worker(WorkerSpec(prompt="hi", placement="remote-box"))

        run_id = self.exec.create_run("Coordinate workers")["run_id"]
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        self.addCleanup(lambda: (proc.kill(), proc.wait()) if proc.poll() is None else None)

        exec_live = LocalOrchestrationExecutor(
            state_root=self.sr,
            adapters_root=self.empty_adapters,
            launcher=lambda spec, did: proc.pid,
        )
        wt = self.tmp / "wt"
        wt.mkdir()
        handle = exec_live.start_worker(WorkerSpec(prompt="implement X", run_id=run_id, worktree=wt, model="m1"))
        did = handle.dispatch_id

        st_live = exec_live.show_worker(did)
        self.assertIsInstance(st_live, WorkerStatus)
        self.assertEqual((st_live.liveness, st_live.os_pid, st_live.state), ("live", proc.pid, "running"))

        # Interrupt is refused cleanly as UnsupportedRequest.
        with self.assertRaises(UnsupportedRequest):
            exec_live.send_message(did, "Interrupt", "Stop now", interrupt=True)

        # Chronological message ordering (even when sha256 hashes would invert order).
        exec_live.send_message(did, "S1", "zzzz-first-message")
        time.sleep(0.01)
        exec_live.send_message(did, "S2", "aaaa-second-message")
        read_all = exec_live.read_worker(did)
        self.assertLess(read_all["text"].index("zzzz-first-message"), read_all["text"].index("aaaa-second-message"))
        self.assertEqual(len(exec_live.read_worker(did, limit=1)["entries"]), 1)
        self.assertIn("aaaa-second-message", exec_live.read_worker(did, limit=1)["text"])

        # Launcher PID liveness when row["pid"] is None or exited.
        l_proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        self.addCleanup(lambda: (l_proc.kill(), l_proc.wait()) if l_proc.poll() is None else None)
        l_started = liveness.process_started_at(l_proc.pid)
        store = RunStore(default_db_path(self.sr))
        store.create_run(
            "disp-launcher-only",
            kind="background",
            status="running",
            start_args={"autopilot": {"launcher": {"pid": l_proc.pid, "started_at": l_started}}},
        )
        self.assertEqual(exec_live.show_worker("disp-launcher-only").liveness, "live")
        l_proc.kill()
        l_proc.wait(timeout=5)
        self.assertEqual(exec_live.show_worker("disp-launcher-only").liveness, "exited")

        # waiting(wait_reason="human") rejects send_message.
        store.create_run("disp-human", kind="background", status="waiting", wait_reason="human")
        with self.assertRaises(OrchestrationError) as hum_err:
            exec_live.send_message("disp-human", "Reply", "hi")
        self.assertEqual(hum_err.exception.code, "waiting_on_human")

        # done follow-up requires session_id + worktree, and transitions done -> queued.
        store.create_run("disp-done-bare", kind="background", status="done")
        with self.assertRaises(OrchestrationError) as bare_err:
            exec_live.send_message("disp-done-bare", "More", "do more")
        self.assertEqual(bare_err.exception.code, "not_resumable")

        store.create_run(
            "disp-done-resumable",
            kind="background",
            status="done",
            session_id="sess-1",
            worktree=str(wt),
        )
        fu = exec_live.send_message("disp-done-resumable", "Follow", "polish tests")
        self.assertEqual(fu["receipt_mode"], "follow_up")
        self.assertEqual(store.get_run("disp-done-resumable")["status"], "queued")

        # ready follow-up calls mark_ready_follow_up.
        store.create_run("disp-ready", kind="background", status="ready", session_id="sess-2", worktree=str(wt))
        fu_r = exec_live.send_message("disp-ready", "Follow", "polish copy")
        self.assertEqual(fu_r["receipt_mode"], "follow_up")
        self.assertTrue(store.get_run("disp-ready")["start_args"]["autopilot"]["follow_up"])

        # check_mailbox skips corrupt non-dict payload and handles peek/consume/wait.
        evt = exec_live.post_mailbox_event(event_type="worker_note", run_id=run_id, dispatch_id=did, subject="p", body="b")
        self.assertIsInstance(evt, MailboxEvent)
        (self.sr / "orchestration" / "mailbox" / "000-corrupt.json").write_text(
            json.dumps({"event_type": "bad", "run_id": run_id, "payload": ["not", "a", "dict"]}),
            encoding="utf-8",
        )
        peeked = exec_live.check_mailbox(run_id=run_id, peek=True)
        self.assertEqual([e.event_id for e in peeked], [evt.event_id])
        self.assertEqual(len(exec_live.check_mailbox(run_id=run_id, peek=False)), 1)
        self.assertEqual(exec_live.check_mailbox(run_id=run_id), [])

        def delayed_post():
            time.sleep(0.05)
            exec_live.post_mailbox_event(event_type="worker_done", run_id=run_id, dispatch_id=did, outcome="succeeded")

        t = threading.Thread(target=delayed_post)
        t.start()
        waited = exec_live.check_mailbox(run_id=run_id, wait=True, timeout_ms=1000)
        t.join()
        self.assertEqual(len(waited), 1)
        self.assertEqual(waited[0].outcome, "succeeded")

        # Stop terminates process -> release succeeds.
        stopped = exec_live.stop_worker(did)
        self.assertEqual((stopped.state, stopped.terminal_state, stopped.liveness), ("stopped", "stopped", "exited"))
        self.assertIsNotNone(proc.wait(timeout=5))
        released = exec_live.release_worker(did)
        self.assertEqual(released.state, "released")
        self.assertEqual(exec_live.release_worker(did).state, "released")

    def test_hardening_edges_symlinks_mailbox_nolock_stop_unknown_and_multi_repo_release(self):
        # 1. check_mailbox with wait=False on missing mailbox dir creates nothing (neither peek=True nor peek=False).
        self.assertEqual(self.exec.check_mailbox(peek=True), [])
        self.assertEqual(self.exec.check_mailbox(peek=False), [])
        self.assertFalse((self.sr / "orchestration" / "mailbox").exists())

        # 2. Symlinked parent directory (`orchestration/` or `autopilot/`) is refused.
        evil_target = self.tmp / "evil-target"
        evil_target.mkdir()
        (self.sr / "orchestration").symlink_to(evil_target)
        with self.assertRaises(OrchestrationError) as sym_err:
            self.exec.create_run("should fail")
        self.assertEqual(sym_err.exception.code, "security")
        (self.sr / "orchestration").unlink()

        store = RunStore(default_db_path(self.sr))
        store.create_run("disp-sym", kind="background", status="running")
        (self.sr / "autopilot").mkdir()
        (self.sr / "autopilot" / "inbox").symlink_to(evil_target)
        with self.assertRaises(OrchestrationError) as inbox_sym_err:
            self.exec.read_worker("disp-sym")
        self.assertEqual(inbox_sym_err.exception.code, "security")
        (self.sr / "autopilot" / "inbox").unlink()

        # 3. Mismatched run_id on task_id start and stop_unknown / send_message on stopped worker.
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        self.addCleanup(lambda: (proc.kill(), proc.wait()) if proc.poll() is None else None)
        exec_live = LocalOrchestrationExecutor(
            state_root=self.sr,
            adapters_root=self.empty_adapters,
            launcher=lambda spec, did: proc.pid,
        )
        run_a = exec_live.create_run("Run A")["run_id"]
        run_b = exec_live.create_run("Run B")["run_id"]
        task_a = exec_live.create_task(run_a, "task spec")["task_id"]

        with self.assertRaises(OrchestrationError) as mismatch_err:
            exec_live.start_worker(WorkerSpec(task_id=task_a, run_id=run_b))
        self.assertEqual(mismatch_err.exception.code, "run_mismatch")

        h = exec_live.start_worker(WorkerSpec(task_id=task_a, run_id=run_a))
        with mock.patch.object(liveness, "process_started_at", return_value=None):
            st_stop = exec_live.stop_worker(h.dispatch_id)
        self.assertEqual((st_stop.liveness, st_stop.error_code), ("unverifiable", "stop_unknown"))
        shown = exec_live.show_worker(h.dispatch_id)
        self.assertEqual((shown.liveness, shown.error_code), ("unverifiable", "stop_unknown"))

        stopped = exec_live.stop_worker(h.dispatch_id)
        self.assertEqual(stopped.state, "stopped")
        with self.assertRaises(OrchestrationError) as stopped_send:
            exec_live.send_message(h.dispatch_id, "late", "cannot message stopped worker")
        self.assertEqual(stopped_send.exception.code, "invalid_custody")

        # 4. release_worker fences before git checks and refuses multi-repo dirty worktrees / unpushed commits.
        wt1 = self.tmp / "multi-r1"
        wt2 = self.tmp / "multi-r2"
        base1 = _init_git_repo(wt1)
        base2 = _init_git_repo(wt2)
        store.create_run(
            "disp-multi",
            kind="background",
            status="done",
            start_args={
                "autopilot": {
                    "repos": [
                        {"name": "r1", "repo": str(wt1), "clone": str(wt1), "base": base1},
                        {"name": "r2", "repo": str(wt2), "clone": str(wt2), "base": base2},
                    ]
                }
            },
        )
        # Dirty sub-repo r2 -> unsaved_work, and custody must revert cleanly (not stuck in 'releasing').
        (wt2 / "a.txt").write_text("dirty in r2\n", encoding="utf-8")
        with self.assertRaises(OrchestrationError) as dirty_multi:
            exec_live.release_worker("disp-multi")
        self.assertEqual(dirty_multi.exception.code, "unsaved_work")
        self.assertIsNone(store.get_run("disp-multi")["start_args"]["autopilot"].get("custody"))

        # Clean dirty file, add unpushed commit in r2 ahead of base2 -> unsaved_work.
        _git(wt2, "checkout", "-q", "--", "a.txt")
        (wt2 / "b.txt").write_text("committed unpushed\n", encoding="utf-8")
        _git(wt2, "add", "b.txt")
        _git(wt2, "commit", "-q", "-m", "ahead")
        with self.assertRaises(OrchestrationError) as ahead_err:
            exec_live.release_worker("disp-multi")
        self.assertEqual(ahead_err.exception.code, "unsaved_work")
        self.assertIsNone(store.get_run("disp-multi")["start_args"]["autopilot"].get("custody"))

        # Mark brought_back -> release succeeds cleanly.
        sa_multi = store.get_run("disp-multi")["start_args"]
        sa_multi["autopilot"]["brought_back"] = True
        store.set_fields("disp-multi", start_args=sa_multi)
        self.assertEqual(exec_live.release_worker("disp-multi").state, "released")


class PluginProviderResolverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-orch-resolve-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.sr = self.tmp / "state"
        self.sr.mkdir()

    def _write_orch_plugin(self, root: Path, pid: str, *, impl_code: str | None = None, impl_ref: str = "impl:FakeExecutor") -> None:
        pdir = root / pid
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "plugin.json").write_text(
            json.dumps({
                "name": pid,
                "version": "0.1.0",
                "extensions": {
                    "loome": {
                        "id": pid,
                        "requires_core": ">=1,<2",
                        "provides": [{"provider": "orchestration", "impl": impl_ref}],
                    }
                },
            }),
            encoding="utf-8",
        )
        if impl_code is not None:
            (pdir / "impl.py").write_text(impl_code, encoding="utf-8")

    def test_plugin_contract_provider_selection_and_local_fallback(self):
        # Empty / omitted plugin config -> falls back to LocalOrchestrationExecutor.
        local_exec = resolve_executor(state_root=self.sr)
        self.assertIsInstance(local_exec, LocalOrchestrationExecutor)
        self.assertEqual(resolve_backend_id(), "local")

        plugin_root = self.tmp / "plugins"
        fake_impl = (
            "class FakeExecutor:\n"
            "    host = 'fake-orch'\n"
            "    def __init__(self, tag='ok'):\n"
            "        if tag == 'bad-val': raise ValueError('bad tag')\n"
            "        if tag == 'boom': raise RuntimeError('init boom')\n"
            "        self.tag = tag\n"
            "    def preflight(self, agent=None, environment=None): return None\n"
            "    def create_run(self, objective, environment=None, *, from_handle=None): return {}\n"
            "    def create_task(self, run_id, spec, deps=(), title=None, *, from_handle=None): return {}\n"
            "    def start_worker(self, spec): return None\n"
            "    def show_worker(self, dispatch_id): return None\n"
            "    def read_worker(self, dispatch_id, limit=None): return {}\n"
            "    def list_workers(self, run_id=None): return []\n"
            "    def send_message(self, dispatch_id, subject, body, interrupt=False): return {}\n"
            "    def check_mailbox(self, run_id=None, wait=False, peek=False): return []\n"
            "    def stop_worker(self, dispatch_id): return None\n"
            "    def abandon_worker(self, dispatch_id): return None\n"
            "    def release_worker(self, dispatch_id): return None\n"
        )
        self._write_orch_plugin(plugin_root, "fake-orch", impl_code=fake_impl)
        self._write_orch_plugin(plugin_root, "fake-orch-2", impl_code=fake_impl.replace("'fake-orch'", "'fake-orch-2'"))

        # Two orchestration plugins enabled without `plugins.providers.orchestration` -> orchestration_provider_not_selected.
        with self.assertRaises(OrchestrationError) as ambig_err:
            resolve_executor(
                plugin_roots=[("test", plugin_root)],
                plugin_layers=[plugins.Layer(plugins.PROJECT, "p.json", {"enabled": ["fake-orch", "fake-orch-2"]})],
            )
        self.assertEqual(ambig_err.exception.code, "orchestration_provider_not_selected")

        # Explicit `plugins.providers.orchestration = "local"` works even when two orchestration plugins are enabled.
        layers_local = [plugins.Layer(plugins.PROJECT, "p.json", {
            "enabled": ["fake-orch", "fake-orch-2"],
            "providers": {"orchestration": "local"},
        })]
        res_local = plugins.load([("test", plugin_root)], layers_local)
        self.assertEqual(res_local.problems, [])
        self.assertEqual(resolve_backend_id(res_local), "local")
        exec_local = resolve_executor(res_local, state_root=self.sr)
        self.assertIsInstance(exec_local, LocalOrchestrationExecutor)

        # Explicit `plugins.providers.orchestration = "fake-orch"` selects fake-orch.
        layers_fake = [plugins.Layer(plugins.PROJECT, "p.json", {
            "enabled": ["fake-orch", "fake-orch-2"],
            "providers": {"orchestration": "fake-orch"},
        })]
        resolved = resolve_executor(
            plugin_roots=[("test", plugin_root)],
            plugin_layers=layers_fake,
            executor_kwargs={"tag": "custom"},
        )
        self.assertIsInstance(resolved, OrchestrationExecutor)
        self.assertEqual((resolved.host, resolved.tag), ("fake-orch", "custom"))

        # ValueError / TypeError during plugin init -> invalid_orchestration_config; RuntimeError -> init_failed.
        with self.assertRaises(OrchestrationError) as val_err:
            resolve_executor(plugin_roots=[("test", plugin_root)], plugin_layers=layers_fake, executor_kwargs={"tag": "bad-val"})
        self.assertEqual(val_err.exception.code, "invalid_orchestration_config")
        with self.assertRaises(OrchestrationError) as type_err:
            resolve_executor(plugin_roots=[("test", plugin_root)], plugin_layers=layers_fake, executor_kwargs={"unknown": 1})
        self.assertEqual(type_err.exception.code, "invalid_orchestration_config")
        with self.assertRaises(OrchestrationError) as boom_err:
            resolve_executor(plugin_roots=[("test", plugin_root)], plugin_layers=layers_fake, executor_kwargs={"tag": "boom"})
        self.assertEqual(boom_err.exception.code, "orchestration_plugin_init_failed")

        # Pre-instantiated provider rejects non-empty executor_kwargs instead of ignoring them.
        fake_res = plugins.load([("test", plugin_root)], layers_fake)
        fake_res.providers["orchestration"] = [("fake-orch", resolved)]
        with self.assertRaises(OrchestrationError) as pre_err:
            resolve_executor(fake_res, executor_kwargs={"tag": "ignored"})
        self.assertEqual(pre_err.exception.code, "invalid_orchestration_config")

        # Missing, disabled, broken, and unavailable errors.
        with self.assertRaises(OrchestrationError) as dis_err:
            resolve_executor(
                plugin_roots=[("test", plugin_root)],
                plugin_layers=[plugins.Layer(plugins.PROJECT, "p.json", {"providers": {"orchestration": "fake-orch"}})],
            )
        self.assertEqual(dis_err.exception.code, "orchestration_plugin_disabled")

        with self.assertRaises(OrchestrationError) as miss_err:
            resolve_executor(
                plugin_roots=[("test", plugin_root)],
                plugin_layers=[plugins.Layer(plugins.PROJECT, "p.json", {"providers": {"orchestration": "no-such"}})],
            )
        self.assertEqual(miss_err.exception.code, "orchestration_plugin_not_found")

        with self.assertRaises(OrchestrationError) as unavail_err:
            resolve_executor(plugin_layers=[plugins.Layer(plugins.PROJECT, "p.json", {"providers": {"orchestration": "fake-orch"}})])
        self.assertEqual(unavail_err.exception.code, "orchestration_plugin_unavailable")

        self._write_orch_plugin(plugin_root, "broken-orch", impl_ref="missing_mod:Cls")
        with self.assertRaises(OrchestrationError) as load_err:
            resolve_executor(
                plugin_roots=[("test", plugin_root)],
                plugin_layers=[plugins.Layer(plugins.PROJECT, "p.json", {
                    "enabled": ["broken-orch"],
                    "providers": {"orchestration": "broken-orch"},
                })],
            )
        self.assertEqual(load_err.exception.code, "orchestration_plugin_load_failed")

    def test_resolve_real_orca_plugin_via_plugin_loader(self):
        res = plugins.load(
            [("adapters", REPO / "adapters")],
            [plugins.Layer(plugins.PROJECT, "project.json", {
                "enabled": ["orca"],
                "providers": {"orchestration": "orca"},
            })],
        )
        self.assertEqual(resolve_backend_id(res), "orca")
        resolved = resolve_executor(res)
        self.assertIsInstance(resolved, OrchestrationExecutor)
        self.assertEqual(resolved.host, "orca")


class AdmissionOptOutAndAutoSlotTickTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-orch-defaults-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.sr = self.tmp / "state"
        self.sr.mkdir()
        env = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)

    def test_defaults_keep_crash_protection_and_opt_out_works_with_auto_slots_in_tick(self):
        cfg = autopilot_config.load(self.sr)
        self.assertTrue(cfg["admission"]["enabled"])
        self.assertEqual(cfg["slots"], {"background": 1, "chat": 2, "scheduled": 1})
        self.assertFalse(slot_sizing.any_auto(cfg))
        self.assertFalse(json.loads(scheduling.DEFAULT_PATH.read_text(encoding="utf-8"))["balancing"]["enabled"])

        # Opt-out via admission.enabled = False skips reader/samples even with no reader installed.
        cfg_path = autopilot_config.config_path(self.sr)
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        for bad_enabled in ("yes", 1, [], {}):
            cfg_path.write_text(json.dumps({"admission": {"enabled": bad_enabled}}), encoding="utf-8")
            with self.subTest(bad_enabled=bad_enabled), self.assertRaises(autopilot_config.AutopilotConfigError):
                autopilot_config.load(self.sr)
        cfg_path.write_text(json.dumps({"admission": {"enabled": False}}), encoding="utf-8")
        empty_adapters = self.tmp / "empty-adapters"
        empty_adapters.mkdir()
        env = {k: v for k, v in os.environ.items() if k != admission.READER_ENV}
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(admission, "LOOME_ROOT", empty_adapters.parent / "missing"):
            d = admission.check("background", state_root=self.sr)
        self.assertTrue(d.admit)
        self.assertEqual(d.notes, ["admission disabled"])
        self.assertFalse((self.sr / "workflow").exists())

        # Regression for ORCH-WRAP-RV1 & _tick() c.readings:
        # With `admission.enabled: false` AND `slots.background: {"mode": "auto", ...}`,
        # status() and tick() must still fetch real readings so device RAM caps and early-pressure
        # halving are enforced when launching new work!
        gib = 1024 ** 3

        class LowRamCriticalReader:
            def read(self):
                return {
                    "disk_free": 200 * gib,
                    "disk_total": 500 * gib,
                    "compressed": 0,
                    "ram": 24 * gib,  # reserve 16 GiB, default_run_gib 6 -> device limit = 1
                    "swap_used": 0,
                    "pressure": "critical",
                }

        reader = LowRamCriticalReader()
        cfg_path.write_text(
            json.dumps({
                "enabled": True,
                "admission": {"enabled": False},
                "slots": {"background": {"mode": "auto", "min": 1, "max": 8, "grow_after_ticks": 1}},
            }),
            encoding="utf-8",
        )
        # Pre-seed AIMD feedback level=4 so ONLY the device RAM bound (1) + early-pressure halving (4 -> 2) restrict slots.
        slot_sizing.state_path(self.sr).parent.mkdir(parents=True, exist_ok=True)
        slot_sizing.state_path(self.sr).write_text(
            json.dumps({"levels": {"background": {"level": 4, "healthy": 0}}}),
            encoding="utf-8",
        )
        st = autopilot.status(self.sr, reader=reader)
        self.assertFalse(st["admission"]["enabled"])
        self.assertTrue(st["admission"]["admit"])
        self.assertEqual(st["slots"]["background"]["limit"], 1)
        self.assertEqual(st["slots"]["background"]["bound"], "device")

        # Two queued background runs: tick() must enforce c.readings device limit=1 (starting ONLY 1)
        # AND halve AIMD feedback level from 4 -> 2 due to critical pressure.
        store = RunStore(default_db_path(self.sr))
        for rid in ("q1", "q2"):
            store.create_run(
                rid, kind="background", status="queued",
                start_args={"cwd": str(self.tmp), "prompt_file": "p", "task_type": "implement"},
            )
        launched = []
        tick_out = autopilot.tick(
            self.sr,
            reader=reader,
            launcher=lambda args, name: launched.append(name) or os.getpid(),
            sched_cfg={"kind_task_type": {"feature": "implement"}},
        )
        self.assertEqual(tick_out["admission"], {"enabled": False, "admit": True, "reasons": []})
        self.assertEqual(len(launched), 1)
        after_level = json.loads(slot_sizing.state_path(self.sr).read_text(encoding="utf-8"))["levels"]["background"]["level"]
        self.assertEqual(after_level, 2)

    def test_autopilot_status_and_cli_surface_orchestration_plugin_provider(self):
        st_default = autopilot.status(self.sr)
        self.assertEqual(st_default["orchestration"], {"backend": "local"})
        self.assertTrue(st_default["admission"]["enabled"])
        self.assertIn("orchestration: local", st_default["text"])
        self.assertEqual(st_default["warnings"], [])

        # Configure non-local provider via machine layer environment.json (`plugins.providers.orchestration`).
        (self.sr / "environment.json").write_text(
            json.dumps({"plugins": {"enabled": ["orca"], "providers": {"orchestration": "orca"}}}),
            encoding="utf-8",
        )
        st_orca = autopilot.status(self.sr)
        self.assertEqual(st_orca["orchestration"], {"backend": "orca"})
        self.assertIn("orchestration: orca", st_orca["text"])
        self.assertTrue(any("plugins.providers.orchestration" in w and "orca" in w for w in st_orca["warnings"]))

        env = {**os.environ, "HOME": str(self.home), "LOOME_STATE_ROOT": str(self.sr)}
        proc = subprocess.run(
            [sys.executable, "-B", str(DELIVERY), "autopilot", "status"],
            capture_output=True, text=True, env=env, cwd=str(self.tmp),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["data"]["orchestration"], {"backend": "orca"})
        self.assertTrue(any("orca" in w for w in payload["data"]["warnings"]))


if __name__ == "__main__":
    unittest.main()
