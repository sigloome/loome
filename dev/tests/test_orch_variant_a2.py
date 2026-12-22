"""Tests for Orchestration Variant A2: core/orchestration port + adapters/orca/orchestration plugin.

Uses fake state roots, temporary git/worktree dirs, and executable stub `orca` binaries;
never invokes real Orca or writes to real HOME.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
ORCA_DIR = REPO / "adapters" / "orca"
sys.path.insert(0, str(REPO))

from adapters.orca.orchestration.bridge import (  # noqa: E402
    launch_governed_worker,
    poll_governed_worker,
    release_governed_worker,
    stop_governed_worker,
)
from adapters.orca.orchestration.executor import OrcaOrchestrationExecutor  # noqa: E402
from core.orchestration import (  # noqa: E402
    ExecutorPreflight,
    MailboxEvent,
    OrchestrationError,
    OrchestrationExecutor,
    UnsupportedRequest,
    WorkerHandle,
    WorkerSpec,
    WorkerStatus,
)
from core.workflow import plugins  # noqa: E402
from core.workflow.registry import EXCLUSIVE_PORTS, PLUGIN_API, PORTS  # noqa: E402
from core.workflow.run_store import RunStore, default_db_path  # noqa: E402


def _make_stub_orca(tmp: Path) -> tuple[Path, Path]:
    """Create an executable stub `orca` CLI modeling Orca 1.4.318 JSON schemas."""
    log = tmp / "orca-calls.jsonl"
    bin_path = tmp / "orca"
    script = f"""#!{sys.executable}
import json, os, sys
from pathlib import Path

log = Path({str(log)!r})
args = sys.argv[1:]
stdin_data = sys.stdin.read() if "--spec-file" in args and "-" in args else ""
with log.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"args": args, "stdin": stdin_data}}) + "\\n")

def emit_ok(result):
    print(json.dumps({{"id": "req-1", "ok": True, "result": result, "_meta": {{"runtimeId": "rt-1"}}}}))

def emit_err(code, message, data=None, exit_code=1):
    print(json.dumps({{
        "id": "req-1",
        "ok": False,
        "error": {{"code": code, "message": message, "data": data or {{}}}},
    }}))
    sys.exit(exit_code)

if os.environ.get("STUB_ORCA_FAIL_CMD") == (args[1] if len(args) > 1 else args[0]):
    emit_err("simulated_failure", "stub failure requested")

cmd = args[0] if args else ""
sub = args[1] if cmd == "orchestration" and len(args) > 1 else ""

if cmd == "status":
    state = os.environ.get("STUB_ORCA_RUNTIME_STATE", "ready")
    emit_ok({{
        "target": {{"kind": "local"}},
        "app": {{"running": True, "pid": 73297}},
        "runtime": {{"state": state, "reachable": state == "ready", "connectionState": "connected"}},
        "graph": {{"state": state}},
    }})
elif cmd == "agent" and len(args) > 1 and args[1] == "installed":
    raw_agents = os.environ.get("STUB_ORCA_AGENTS", "codex,antigravity")
    agents = [{{"id": a.strip(), "name": a.strip().title(), "default": i == 0}}
              for i, a in enumerate(raw_agents.split(",")) if a.strip()]
    emit_ok({{"agents": agents}})
elif sub == "run-create":
    obj = args[args.index("--objective") + 1]
    emit_ok({{"run": {{"id": "run_stub_001", "objective": obj, "consumer_generation": 1}}}})
elif sub == "task-create":
    run_id = args[args.index("--run") + 1]
    title = args[args.index("--task-title") + 1] if "--task-title" in args else ""
    emit_ok({{"task": {{"id": "task_stub_001", "run_id": run_id, "task_title": title, "status": "ready"}}}})
elif sub == "worker-start":
    wt_val = args[args.index("--worktree") + 1] if "--worktree" in args else "path:/tmp/wt-default"
    wt_clean = wt_val.split(":", 1)[1] if wt_val.startswith("path:") else wt_val
    receipt_mode = os.environ.get("STUB_ORCA_RECEIPT_MODE", "")
    res = {{
        "state": "ready",
        "runId": args[args.index("--run") + 1] if "--run" in args else "run_stub_001",
        "taskId": args[args.index("--task") + 1] if "--task" in args else "task_stub_001",
        "dispatchId": "ctx_stub_001",
        "stage": "input_accepted",
        "turnStart": "observed",
        "mode": {{"mode": "structured", "preferred": "structured"}},
        "effects": [
            {{"kind": "worktree", "action": "reused", "id": f"repo-1::{{wt_clean}}"}},
            {{"kind": "terminal", "role": "agent", "action": "created", "id": "structworker_stub_1"}},
        ],
        "next": "Orca wakes you when workers report; end your turn when you're done.",
    }}
    if receipt_mode:
        res["receiptMode"] = receipt_mode
    emit_ok(res)
elif sub == "worker-show":
    did = args[args.index("--dispatch") + 1]
    mode = os.environ.get("STUB_ORCA_SHOW_MODE", "live_structured")
    if mode == "live_pty":
        emit_ok({{
            "dispatch": {{"id": did, "runId": "run_stub_001", "taskId": "task_stub_001", "status": "dispatched"}},
            "worker": {{"dispatchId": did, "state": "ready", "stage": "input_accepted", "agentTerminalHandle": "term_1"}},
            "terminal": {{"handle": "term_1", "pid": 43210}},
            "projection": {{"liveness": {{"verdict": "live"}}, "outcome": "in_progress", "resource": {{"terminalState": "retained"}}}},
            "observation": {{"status": "live", "exactWorker": True}},
        }})
    elif mode == "exited_stopped":
        emit_ok({{
            "dispatch": {{"id": did, "runId": "run_stub_001", "taskId": "task_stub_001", "status": "failed", "lastFailure": "stopped"}},
            "worker": {{"dispatchId": did, "state": "stopped", "stage": "process_stopped"}},
            "terminal": None,
            "projection": {{"liveness": {{"verdict": "exited"}}, "outcome": "stopped", "resource": {{"terminalState": "released"}}}},
            "observation": {{"status": "exited", "exactWorker": True}},
        }})
    elif mode == "exited_done":
        emit_ok({{
            "dispatch": {{"id": did, "runId": "run_stub_001", "taskId": "task_stub_001", "status": "done"}},
            "worker": {{"dispatchId": did, "state": "done", "stage": "completed"}},
            "terminal": None,
            "projection": {{"liveness": {{"verdict": "exited"}}, "outcome": "succeeded", "resource": {{"terminalState": "released"}}}},
            "observation": {{"status": "exited", "exactWorker": True}},
        }})
    elif mode == "unverifiable":
        emit_ok({{
            "dispatch": {{"id": did, "runId": "run_stub_001", "taskId": "task_stub_001", "status": "dispatched"}},
            "worker": {{"dispatchId": did, "state": "ready"}},
            "terminal": None,
            "projection": {{"liveness": {{"verdict": "unverifiable"}}, "outcome": "in_progress"}},
            "observation": {{"status": "unverifiable"}},
        }})
    else:
        emit_ok({{
            "dispatch": {{"id": did, "runId": "run_stub_001", "taskId": "task_stub_001", "status": "dispatched"}},
            "worker": {{"dispatchId": did, "state": "ready", "stage": "input_accepted", "agentTerminalHandle": "structworker_stub_1"}},
            "terminal": None,
            "terminalResource": {{"releaseState": "retained", "terminalHandle": "structworker_stub_1"}},
            "projection": {{"liveness": {{"verdict": "live"}}, "outcome": "in_progress", "resource": {{"terminalState": "retained"}}}},
            "observation": {{"status": "live", "exactWorker": True}},
        }})
elif sub == "worker-read":
    did = args[args.index("--dispatch") + 1]
    emit_ok({{
        "dispatchId": did,
        "source": "transcript",
        "cursor": "cur-2",
        "status": {{"worker": "ready", "terminal": "running", "liveness": "live"}},
        "transcript": {{
            "messages": [
                {{"id": "m1", "role": "assistant", "blocks": [{{"type": "text", "text": "Working on task"}}]}},
            ],
            "nextCursor": "cur-2",
        }},
    }})
elif sub == "worker-list":
    emit_ok({{
        "workers": [
            {{
                "dispatchId": "ctx_stub_001",
                "taskId": "task_stub_001",
                "runId": "run_stub_001",
                "workerState": "ready",
                "dispatchStatus": "dispatched",
                "agentTerminalHandle": "structworker_stub_1",
                "terminalState": "retained",
                "projection": {{"liveness": {{"verdict": "live"}}, "outcome": "in_progress"}},
            }},
        ],
    }})
elif sub == "send":
    mode = os.environ.get("STUB_ORCA_SEND_MODE", "follow_up")
    emit_ok({{
        "receiptMode": mode,
        "message": {{
            "id": "msg_stub_1",
            "run_id": "run_stub_001",
            "delivery_contract": "current_delivery",
            "subject": args[args.index("--subject") + 1],
            "body": args[args.index("--body") + 1],
        }},
        "next": "Delivered to worker.",
    }})
elif sub == "check":
    if "--wait" in args:
        print(json.dumps({{"_keepalive": True}}))
    emit_ok({{
        "runId": "run_stub_001",
        "messages": [{{
            "id": "msg_done_1",
            "type": "worker_done",
            "run_id": "run_stub_001",
            "from_handle": "dispatch:ctx_stub_001",
            "subject": "done",
            "body": "finished cleanly",
            "payload": {{"taskId": "task_stub_001", "dispatchId": "ctx_stub_001", "outcome": "succeeded"}},
            "created_at": "2026-12-22T10:00:00Z",
        }}],
        "count": 1,
    }})
elif sub == "worker-stop":
    did = args[args.index("--dispatch") + 1]
    emit_ok({{"dispatchId": did, "state": "stopped", "alreadySettled": False, "processAction": "closed_agent_terminal"}})
elif sub == "worker-abandon":
    did = args[args.index("--dispatch") + 1]
    emit_ok({{"dispatchId": did, "state": "abandoned", "processAction": "none"}})
elif sub == "worker-release":
    did = args[args.index("--dispatch") + 1]
    emit_ok({{"dispatchId": did, "state": "released", "processAction": "none", "terminalState": "released"}})
else:
    emit_ok({{"args": args}})
"""
    bin_path.write_text(script, encoding="utf-8")
    bin_path.chmod(bin_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return bin_path, log


class CoreOrchestrationNeutralityTests(unittest.TestCase):
    FORBIDDEN = ("orca", "claude", "codex", "dingtalk", "tapd", "figma", "gitlab")

    def test_core_orchestration_names_no_tools(self):
        for path in sorted((REPO / "core" / "orchestration").rglob("*.py")):
            text = path.read_text(encoding="utf-8").lower()
            for tool in self.FORBIDDEN:
                with self.subTest(file=path.relative_to(REPO).as_posix(), tool=tool):
                    self.assertNotIn(tool, text)

    def test_port_registration_and_plugin_loading(self):
        self.assertEqual(PLUGIN_API, 1)
        self.assertIn("orchestration", EXCLUSIVE_PORTS)
        self.assertIn("orchestration", PORTS)

        plugin = plugins.read_manifest(ORCA_DIR, "adapters")
        self.assertIsNotNone(plugin)
        self.assertEqual(plugin.reasons, [])

        res = plugins.load(
            [("adapters", REPO / "adapters")],
            [plugins.Layer(plugins.PROJECT, "project.json", {"enabled": ["orca"]})],
        )
        self.assertEqual(res.problems, [])
        self.assertEqual(len(res.providers["orchestration"]), 1)
        pid, cls = res.providers["orchestration"][0]
        self.assertEqual(pid, "orca")
        instance = cls()
        self.assertIsInstance(instance, OrchestrationExecutor)
        self.assertEqual(instance.host, "orca")

    def test_exclusive_orchestration_port_conflict_requires_selection(self):
        root = Path(tempfile.mkdtemp(prefix="loome-orch-port-")).resolve()
        self.addCleanup(shutil.rmtree, root, True)
        for pid in ("orch-a", "orch-b"):
            d = root / pid
            d.mkdir()
            (d / "impl.py").write_text("class E:\n    host = 'x'\n", encoding="utf-8")
            (d / "plugin.json").write_text(json.dumps({
                "name": pid,
                "version": "0.1.0",
                "extensions": {"loome": {
                    "id": pid,
                    "requires_core": ">=1,<2",
                    "provides": [{"provider": "orchestration", "impl": "impl:E"}],
                }},
            }), encoding="utf-8")

        res = plugins.load([("test", root)], [plugins.Layer(plugins.PROJECT, "p.json", {"enabled": ["orch-a", "orch-b"]})])
        self.assertEqual(res.providers["orchestration"], [])
        self.assertTrue(any("providers.orchestration" in p for p in res.problems))

        res_sel = plugins.load([("test", root)], [
            plugins.Layer(plugins.PROJECT, "p.json", {
                "enabled": ["orch-a", "orch-b"],
                "providers": {"orchestration": "orch-b"},
            })
        ])
        self.assertEqual(res_sel.problems, [])
        self.assertEqual([p for p, _ in res_sel.providers["orchestration"]], ["orch-b"])


class OrcaOrchestrationExecutorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-orch-a2-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.stub, self.log = _make_stub_orca(self.tmp)
        self.exec = OrcaOrchestrationExecutor(orca_bin=self.stub, environment="local")

    def _calls(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_preflight_checks_binary_runtime_and_installed_agents(self):
        missing = OrcaOrchestrationExecutor(orca_bin=self.tmp / "missing-orca").preflight(agent="codex")
        self.assertFalse(missing.ok)
        self.assertEqual((missing.kind, missing.cause), ("config", "orca_not_found"))

        ok_codex = self.exec.preflight(agent="codex", environment="local")
        self.assertTrue(ok_codex.ok)
        self.assertTrue(ok_codex.agent_installed)
        self.assertEqual(ok_codex.installed_agents, ("codex", "antigravity"))
        self.assertEqual(ok_codex.runtime_state, "ready")

        no_claude = self.exec.preflight(agent="claude", environment="local")
        self.assertFalse(no_claude.ok)
        self.assertEqual((no_claude.kind, no_claude.cause), ("config", "agent_not_installed"))
        self.assertFalse(no_claude.agent_installed)
        self.assertEqual(no_claude.installed_agents, ("codex", "antigravity"))

        prev_rt = os.environ.get("STUB_ORCA_RUNTIME_STATE")
        prev_serve = os.environ.get("ORCA_SERVE_RUNTIME")
        os.environ["STUB_ORCA_RUNTIME_STATE"] = "starting"
        os.environ["ORCA_SERVE_RUNTIME"] = "orcad"
        try:
            not_ready = self.exec.preflight(agent="codex")
            self.assertFalse(not_ready.ok)
            self.assertEqual((not_ready.kind, not_ready.cause), ("transient", "runtime_not_ready"))
            self.assertEqual(not_ready.detail.get("serve_runtime"), "orcad")
        finally:
            if prev_rt is None:
                os.environ.pop("STUB_ORCA_RUNTIME_STATE", None)
            else:
                os.environ["STUB_ORCA_RUNTIME_STATE"] = prev_rt
            if prev_serve is None:
                os.environ.pop("ORCA_SERVE_RUNTIME", None)
            else:
                os.environ["ORCA_SERVE_RUNTIME"] = prev_serve

    def test_run_and_task_create_with_deps(self):
        run = self.exec.create_run("Implement feature X", environment="local")
        self.assertEqual(run["run_id"], "run_stub_001")

        task = self.exec.create_task(run["run_id"], "Do step 2", deps=("task_0",), title="step-2")
        self.assertEqual(task["task_id"], "task_stub_001")
        calls = self._calls()
        self.assertEqual(calls[0]["args"][:4], ["orchestration", "run-create", "--objective", "Implement feature X"])
        self.assertIn("--environment", calls[0]["args"])
        self.assertEqual(calls[1]["args"][:4], ["orchestration", "task-create", "--run", "run_stub_001"])
        self.assertIn("--deps", calls[1]["args"])
        self.assertEqual(calls[1]["args"][calls[1]["args"].index("--deps") + 1], '["task_0"]')
        self.assertIn("--task-title", calls[1]["args"])

    def test_start_worker_refuses_read_only_and_supports_local_and_remote_placement(self):
        with self.assertRaises(UnsupportedRequest) as ctx:
            self.exec.start_worker(WorkerSpec(prompt="review diff", agent="codex", write_access=False))
        self.assertIn("read_only_tools", str(ctx.exception))
        self.assertEqual(self._calls(), [])  # never invokes CLI when refused

        with self.assertRaises(UnsupportedRequest):
            self.exec.start_worker(WorkerSpec(prompt="work", agent="codex", placement="macmini", worktree="current"))

        local_clone = self.tmp / "stripped-clone"
        local_clone.mkdir()
        h_local = self.exec.start_worker(WorkerSpec(
            prompt="fix bug",
            run_id="run_stub_001",
            agent="codex",
            model="gpt-5.6-luna",
            effort="low",
            worktree=local_clone,
            keep_open=True,
        ))
        self.assertIsInstance(h_local, WorkerHandle)
        self.assertEqual(h_local.dispatch_id, "ctx_stub_001")
        self.assertEqual(h_local.worktree, str(local_clone))
        self.assertEqual(h_local.terminal, "structworker_stub_1")
        self.assertEqual(h_local.receipt_mode, "started_fresh")

        argv_local = self._calls()[-1]["args"]
        self.assertEqual(argv_local[argv_local.index("--worktree") + 1], f"path:{local_clone}")
        self.assertEqual(argv_local[argv_local.index("--environment") + 1], "local")
        self.assertIn("--keep-open", argv_local)

        prev_rm = os.environ.get("STUB_ORCA_RECEIPT_MODE")
        os.environ["STUB_ORCA_RECEIPT_MODE"] = "reopened"
        try:
            h_remote = self.exec.start_worker(WorkerSpec(
                task_id="task_stub_001",
                run_id="run_stub_001",
                agent="codex",
                placement="macmini",
                worktree="new-top-level",
                repo="name:loome",
            ))
        finally:
            if prev_rm is None:
                os.environ.pop("STUB_ORCA_RECEIPT_MODE", None)
            else:
                os.environ["STUB_ORCA_RECEIPT_MODE"] = prev_rm

        self.assertEqual(h_remote.placement, "macmini")
        self.assertEqual(h_remote.receipt_mode, "reopened")
        argv_remote = self._calls()[-1]["args"]
        self.assertEqual(argv_remote[argv_remote.index("--on") + 1], "macmini")
        self.assertEqual(argv_remote[argv_remote.index("--environment") + 1], "local")

    def test_show_read_list_send_check_stop_abandon_release(self):
        st_live = self.exec.show_worker("ctx_stub_001")
        self.assertIsInstance(st_live, WorkerStatus)
        self.assertEqual(st_live.liveness, "live")
        self.assertIsNone(st_live.os_pid)
        self.assertEqual(st_live.state, "ready")

        for mode, want_live, want_pid, want_err in (
            ("live_pty", "live", 43210, ""),
            ("exited_stopped", "exited", None, "stopped"),
            ("unverifiable", "unverifiable", None, ""),
        ):
            os.environ["STUB_ORCA_SHOW_MODE"] = mode
            try:
                st = self.exec.show_worker("ctx_stub_001")
            finally:
                os.environ.pop("STUB_ORCA_SHOW_MODE", None)
            self.assertEqual((st.liveness, st.os_pid, st.error_code), (want_live, want_pid, want_err))

        rd = self.exec.read_worker("ctx_stub_001", limit=10)
        self.assertEqual(rd["source"], "transcript")
        self.assertEqual(rd["next_cursor"], "cur-2")
        self.assertIn("Working on task", rd["text"])

        listed = self.exec.list_workers(run_id="run_stub_001")
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0].dispatch_id, "ctx_stub_001")
        self.assertEqual(listed[0].liveness, "live")

        sent_q = self.exec.send_message("ctx_stub_001", "note", "please check", interrupt=False)
        self.assertEqual(sent_q["receipt_mode"], "follow_up")
        self.assertNotIn("--interrupt", self._calls()[-1]["args"])

        os.environ["STUB_ORCA_SEND_MODE"] = "reopened"
        try:
            sent_int = self.exec.send_message("ctx_stub_001", "urgent", "stop now", interrupt=True)
        finally:
            os.environ.pop("STUB_ORCA_SEND_MODE", None)
        self.assertEqual(sent_int["receipt_mode"], "reopened")
        self.assertIn("--interrupt", self._calls()[-1]["args"])

        events = self.exec.check_mailbox(run_id="run_stub_001", wait=True, peek=True)
        self.assertEqual(len(events), 1)
        self.assertIsInstance(events[0], MailboxEvent)
        self.assertEqual((events[0].event_type, events[0].outcome, events[0].task_id),
                         ("worker_done", "succeeded", "task_stub_001"))

        stopped = self.exec.stop_worker("ctx_stub_001")
        self.assertEqual((stopped.state, stopped.liveness, stopped.stop_reason),
                         ("stopped", "exited", "closed_agent_terminal"))

        abandoned = self.exec.abandon_worker("ctx_stub_001")
        self.assertEqual((abandoned.state, abandoned.liveness), ("abandoned", "unverifiable"))

        released = self.exec.release_worker("ctx_stub_001")
        self.assertEqual((released.state, released.liveness, released.terminal_state),
                         ("released", "exited", "released"))


class OrcaBridgeIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-orch-bridge-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state_root = self.tmp / "state"
        self.state_root.mkdir()
        self.stub, self.log = _make_stub_orca(self.tmp)
        self.exec = OrcaOrchestrationExecutor(orca_bin=self.stub, environment="local")
        self.ok_reader = lambda state_root: {
            "disk_free": 100 * 1024 ** 3,
            "disk_total": 200 * 1024 ** 3,
            "compressed": 1 * 1024 ** 3,
            "ram": 32 * 1024 ** 3,
            "swap_used": 0,
            "pressure": "normal",
        }
        self.cfg = {
            "slots": {"background": 1},
            "admission": {
                "disk_free_min_gib": 10,
                "disk_free_min_pct": 5,
                "compressed_max_pct_of_ram": None,
                "swap_growth_gib": 2,
                "swap_window_min": 15,
                "pause_on_pressure": "critical",
            },
        }

    def test_admission_preflight_slots_and_run_store_lifecycle(self):
        # 1. Admission blocks when memory pressure is critical.
        crit = launch_governed_worker(
            WorkerSpec(prompt="build", agent="codex", worktree=self.tmp),
            state_root=self.state_root,
            executor=self.exec,
            admission_config=self.cfg,
            admission_reader=lambda state_root: {**self.ok_reader(state_root), "pressure": "critical"},
        )
        self.assertFalse(crit["ok"])
        self.assertEqual(crit["blocked_by"], "admission")

        # 2. Preflight blocks unconfigured agent (e.g. claude on a host with only codex/antigravity).
        pre_fail = launch_governed_worker(
            WorkerSpec(prompt="build", agent="claude", worktree=self.tmp),
            state_root=self.state_root,
            executor=self.exec,
            admission_config=self.cfg,
            admission_reader=self.ok_reader,
        )
        self.assertFalse(pre_fail["ok"])
        self.assertEqual((pre_fail["blocked_by"], pre_fail["cause"]), ("preflight", "agent_not_installed"))

        # 3. Read-only refusal does not leak a RunStore slot.
        with self.assertRaises(UnsupportedRequest):
            launch_governed_worker(
                WorkerSpec(prompt="review", agent="codex", write_access=False),
                state_root=self.state_root,
                executor=self.exec,
                admission_config=self.cfg,
                admission_reader=self.ok_reader,
            )

        # 4. Successful governed start acquires slot and records RunStore row.
        launched = launch_governed_worker(
            WorkerSpec(prompt="implement", agent="codex", worktree=self.tmp),
            state_root=self.state_root,
            executor=self.exec,
            loome_run_id="run-a2-1",
            objective="Governed A2 run",
            admission_config=self.cfg,
            admission_reader=self.ok_reader,
        )
        self.assertTrue(launched["ok"], launched)
        self.assertEqual(launched["dispatch_id"], "ctx_stub_001")
        self.assertEqual(launched["orca_run_id"], "run_stub_001")

        store = RunStore(default_db_path(self.state_root))
        row = store.get_run("run-a2-1")
        self.assertEqual((row["status"], row["host"], row["session_id"]), ("running", "orca", "ctx_stub_001"))
        self.assertEqual(row["start_args"]["orca"]["dispatch_id"], "ctx_stub_001")

        # 5. Second launch while slot is occupied is blocked by slots.
        second = launch_governed_worker(
            WorkerSpec(prompt="second", agent="codex", worktree=self.tmp),
            state_root=self.state_root,
            executor=self.exec,
            loome_run_id="run-a2-2",
            admission_config=self.cfg,
            admission_reader=self.ok_reader,
        )
        self.assertFalse(second["ok"])
        self.assertEqual(second["blocked_by"], "slots")

        # 6. Poll syncs os_pid when present, and completion frees the slot.
        os.environ["STUB_ORCA_SHOW_MODE"] = "live_pty"
        try:
            polled = poll_governed_worker(
                state_root=self.state_root,
                loome_run_id="run-a2-1",
                dispatch_id="ctx_stub_001",
                executor=self.exec,
            )
        finally:
            os.environ.pop("STUB_ORCA_SHOW_MODE", None)
        self.assertEqual(polled["os_pid"], 43210)
        self.assertEqual(store.get_run("run-a2-1")["pid"], 43210)

        stopped = stop_governed_worker(
            state_root=self.state_root,
            loome_run_id="run-a2-1",
            dispatch_id="ctx_stub_001",
            executor=self.exec,
        )
        self.assertEqual(stopped["liveness"], "exited")
        self.assertEqual(store.get_run("run-a2-1")["status"], "failed")
        self.assertEqual(store.count("background", "running"), 0)

        released = release_governed_worker(
            state_root=self.state_root,
            loome_run_id="run-a2-1",
            dispatch_id="ctx_stub_001",
            executor=self.exec,
        )
        self.assertEqual(released["terminal_state"], "released")

    def test_executor_failure_transitions_claimed_slot_to_failed(self):
        os.environ["STUB_ORCA_FAIL_CMD"] = "worker-start"
        try:
            res = launch_governed_worker(
                WorkerSpec(prompt="fail start", agent="codex", worktree=self.tmp),
                state_root=self.state_root,
                executor=self.exec,
                loome_run_id="run-a2-fail",
                admission_config=self.cfg,
                admission_reader=self.ok_reader,
            )
        finally:
            os.environ.pop("STUB_ORCA_FAIL_CMD", None)
        self.assertFalse(res["ok"])
        self.assertEqual((res["blocked_by"], res["error_code"]), ("executor", "simulated_failure"))
        store = RunStore(default_db_path(self.state_root))
        self.assertEqual(store.get_run("run-a2-fail")["status"], "failed")
        self.assertEqual(store.count("background", "running"), 0)

    def test_bridge_cli_preflight_and_read_only_refusal(self):
        bridge_py = ORCA_DIR / "orchestration" / "bridge.py"
        p = subprocess.run(
            [sys.executable, "-B", str(bridge_py), "--orca-bin", str(self.stub), "preflight", "--agent", "codex"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        data = json.loads(p.stdout)
        self.assertTrue(data["ok"])
        self.assertTrue(data["agent_installed"])

        p_ro = subprocess.run(
            [
                sys.executable, "-B", str(bridge_py), "--orca-bin", str(self.stub),
                "start", "--state-root", str(self.state_root),
                "--prompt", "review", "--agent", "codex", "--read-only",
            ],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(p_ro.returncode, 1)
        self.assertEqual(json.loads(p_ro.stdout)["error_code"], "unsupported_request")


if __name__ == "__main__":
    unittest.main()
