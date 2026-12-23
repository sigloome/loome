"""Tests for Clean Three-Layer Thin-Seam Variant A2 (`core/orchestration` + `adapters/orca/orchestration/`).

Uses temporary git repositories and executable stub `orca` binaries; never invokes real Orca
or writes to real HOME.
"""

from __future__ import annotations

import ast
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

from adapters.orca.orchestration.executor import OrcaOrchestrationExecutor  # noqa: E402
from adapters.orca.orchestration.seam import (  # noqa: E402
    DispatchPointer,
    HandoffOutcome,
    collect_outcome,
    dispatch_item,
    request_rework,
)
from core.orchestration import (  # noqa: E402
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
    agents = [{{"id": a.strip(), "name": a.strip().title(), "default": a.strip() == "antigravity"}}
              for a in raw_agents.split(",") if a.strip()]
    emit_ok({{"agents": agents}})
elif cmd == "terminal" and len(args) > 1 and args[1] == "list":
    if os.environ.get("STUB_ORCA_EXISTING_TERM"):
        emit_ok({{"terminals": [{{"handle": "term_coord_1", "title": "loome-coordinator"}}]}})
    else:
        emit_ok({{"terminals": []}})
elif cmd == "terminal" and len(args) > 1 and args[1] == "create":
    emit_ok({{"terminal": {{"handle": "term_coord_1", "title": "loome-coordinator"}}}})
elif cmd == "worktree" and len(args) > 1 and args[1] == "rm":
    emit_ok({{"removed": True, "branchDeleted": True}})
elif sub == "run-create":
    obj = args[args.index("--objective") + 1]
    emit_ok({{"run": {{"id": "run_stub_001", "objective": obj, "consumer_generation": 1}}}})
elif sub == "task-create":
    run_id = args[args.index("--run") + 1]
    title = args[args.index("--task-title") + 1] if "--task-title" in args else ""
    emit_ok({{"task": {{"id": "task_stub_001", "run_id": run_id, "task_title": title, "status": "ready"}}}})
elif sub == "worker-start":
    fail_mode = os.environ.get("STUB_ORCA_START_RESIDUAL_FAIL", "")
    if fail_mode == "1":
        print(json.dumps({{
            "id": "req-1",
            "ok": False,
            "result": {{
                "state": "failed",
                "stage": "dispatch_input",
                "failedStage": "dispatch_input",
                "dispatchId": "ctx_fail_99",
                "lastError": {{"code": "dispatch_input_failed", "message": "worker input rejected"}},
                "residualResources": [
                    {{"kind": "worktree", "action": "created_top_level", "id": "repo-1::/tmp/leak-wt"}},
                    {{"kind": "terminal", "role": "agent", "action": "created", "id": "structworker_leak_1"}},
                ],
            }},
        }}))
        sys.exit(1)
    elif fail_mode == "outcome_unknown":
        print(json.dumps({{
            "id": "req-1",
            "ok": False,
            "result": {{
                "state": "outcome_unknown",
                "stage": "dispatch_input",
                "dispatchId": "ctx_unknown_1",
                "residualResources": [
                    {{"kind": "worktree", "action": "created_top_level", "id": "repo-1::/tmp/unk-wt"}},
                ],
            }},
        }}))
        sys.exit(1)
    elif fail_mode == "conflict_error_data":
        emit_err(
            "worker_busy",
            "unrelated active dispatch",
            data={{"dispatchId": "ctx_other_worker", "residualResources": [{{"kind": "worktree", "action": "created_top_level", "id": "repo-1::/tmp/other-wt"}}]}},
        )
    wt_val = args[args.index("--worktree") + 1] if "--worktree" in args else "new-top-level"
    wt_out = os.environ.get("STUB_ORCA_WORKTREE_OUT") or (
        wt_val.split(":", 1)[1] if wt_val.startswith("path:") else f"/tmp/orca-wt/{{wt_val}}"
    )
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
            {{"kind": "worktree", "action": "created_top_level", "id": f"repo-1::{{wt_out}}"}},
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
    wt_show = os.environ.get("STUB_ORCA_WORKTREE_OUT", "/tmp/orca-wt/default")
    if mode == "live_pty":
        emit_ok({{
            "dispatch": {{"id": did, "runId": "run_stub_001", "taskId": "task_stub_001", "status": "dispatched"}},
            "worker": {{"dispatchId": did, "state": "ready", "stage": "input_accepted",
                        "worktreeId": f"repo-1::{{wt_show}}", "agentTerminalHandle": "term_1"}},
            "terminal": {{"handle": "term_1", "pid": 43210}},
            "projection": {{"liveness": {{"verdict": "live"}}, "outcome": "in_progress",
                           "resource": {{"terminalState": "retained"}}}},
            "observation": {{"status": "live", "exactWorker": True}},
        }})
    elif mode == "exited_stopped":
        emit_ok({{
            "dispatch": {{"id": did, "runId": "run_stub_001", "taskId": "task_stub_001",
                         "status": "failed", "lastFailure": "stopped"}},
            "worker": {{"dispatchId": did, "state": "stopped", "stage": "process_stopped",
                        "worktreeId": f"repo-1::{{wt_show}}"}},
            "terminal": None,
            "projection": {{"liveness": {{"verdict": "exited"}}, "outcome": "stopped",
                           "resource": {{"terminalState": "released"}}}},
            "observation": {{"status": "exited", "exactWorker": True}},
        }})
    elif mode == "exited_done":
        emit_ok({{
            "dispatch": {{"id": did, "runId": "run_stub_001", "taskId": "task_stub_001", "status": "done"}},
            "worker": {{"dispatchId": did, "state": "done", "stage": "completed",
                        "worktreeId": f"repo-1::{{wt_show}}"}},
            "terminal": None,
            "projection": {{"liveness": {{"verdict": "exited"}}, "outcome": "succeeded",
                           "resource": {{"terminalState": "released"}}}},
            "observation": {{"status": "exited", "exactWorker": True}},
        }})
    elif mode == "unverifiable":
        emit_ok({{
            "dispatch": {{"id": did, "runId": "run_stub_001", "taskId": "task_stub_001", "status": "dispatched"}},
            "worker": {{"dispatchId": did, "state": "ready", "worktreeId": f"repo-1::{{wt_show}}"}},
            "terminal": None,
            "projection": {{"liveness": {{"verdict": "unverifiable"}}, "outcome": "in_progress"}},
            "observation": {{"status": "unverifiable"}},
        }})
    else:
        emit_ok({{
            "dispatch": {{"id": did, "runId": "run_stub_001", "taskId": "task_stub_001", "status": "dispatched"}},
            "worker": {{"dispatchId": did, "state": "ready", "stage": "input_accepted",
                        "worktreeId": f"repo-1::{{wt_show}}", "agentTerminalHandle": "structworker_stub_1"}},
            "terminal": None,
            "terminalResource": {{"releaseState": "retained", "terminalHandle": "structworker_stub_1"}},
            "projection": {{"liveness": {{"verdict": "live"}}, "outcome": "in_progress",
                           "resource": {{"terminalState": "retained"}}}},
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
                {{"id": "m1", "role": "assistant", "blocks": [{{"type": "text", "text": "Implemented change"}}]}},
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
    key = os.environ.get("STUB_ORCA_SEND_KEY", "receiptMode")
    payload = {{
        "message": {{
            "id": "msg_stub_1",
            "run_id": "run_stub_001",
            "delivery_contract": "current_delivery",
            "subject": args[args.index("--subject") + 1],
            "body": args[args.index("--body") + 1],
        }},
        "next": "Delivered to worker.",
    }}
    if key == "delivery_dict":
        payload["delivery"] = {{"mode": mode}}
    elif key != "none":
        payload[key] = mode
    emit_ok(payload)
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
    FORBIDDEN_RUNTIME_IMPORTS = (
        "admission",
        "slots",
        "slot_sizing",
        "run_store",
        "quota_runs",
        "scheduling",
        "env_health",
    )

    def test_core_orchestration_names_no_tools(self):
        for path in sorted((REPO / "core" / "orchestration").rglob("*.py")):
            text = path.read_text(encoding="utf-8").lower()
            for tool in self.FORBIDDEN:
                with self.subTest(file=path.relative_to(REPO).as_posix(), tool=tool):
                    self.assertNotIn(tool, text)

    def test_thin_seam_has_zero_loome_runtime_coupling(self):
        orch_dir = ORCA_DIR / "orchestration"
        self.assertFalse((orch_dir / "bridge.py").exists())
        for path in sorted(orch_dir.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            imported: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported.update(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom):
                    if node.module:
                        imported.add(node.module)
                    imported.update(alias.name for alias in node.names)
            joined = " ".join(sorted(imported))
            for mod in self.FORBIDDEN_RUNTIME_IMPORTS:
                with self.subTest(file=path.name, module=mod):
                    self.assertNotIn(mod, joined)

    def test_port_registration_and_plugin_loading(self):
        self.assertEqual(PLUGIN_API, 1)
        self.assertIn("orchestration", EXCLUSIVE_PORTS)
        self.assertIn("orchestration", PORTS)

        plugin = plugins.read_manifest(ORCA_DIR, "adapters")
        self.assertIsNotNone(plugin)
        self.assertEqual(plugin.reasons, [])

        raw_manifest = json.loads((ORCA_DIR / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(raw_manifest["capabilities"]["orchestration_seam"], "orchestration/seam.py")
        self.assertNotIn("orchestration_bridge", raw_manifest["capabilities"])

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

    def test_preflight_checks_binary_runtime_installed_agents_and_ambient_env(self):
        missing = OrcaOrchestrationExecutor(orca_bin=self.tmp / "missing-orca").preflight(agent="codex")
        self.assertFalse(missing.ok)
        self.assertEqual((missing.kind, missing.cause), ("config", "orca_not_found"))

        ok_codex = self.exec.preflight(agent="codex", environment="local")
        self.assertTrue(ok_codex.ok)
        self.assertTrue(ok_codex.agent_installed)
        self.assertEqual(ok_codex.installed_agents, ("codex", "antigravity"))
        self.assertEqual(ok_codex.detail.get("default_agent"), "antigravity")

        no_claude = self.exec.preflight(agent="claude", environment="local")
        self.assertFalse(no_claude.ok)
        self.assertEqual((no_claude.kind, no_claude.cause), ("config", "agent_not_installed"))

        prev_rt = os.environ.get("STUB_ORCA_RUNTIME_STATE")
        prev_serve = os.environ.get("ORCA_SERVE_RUNTIME")
        os.environ["STUB_ORCA_RUNTIME_STATE"] = "starting"
        os.environ["ORCA_SERVE_RUNTIME"] = "orcad"
        try:
            not_ready = self.exec.preflight(agent="codex")
            self.assertFalse(not_ready.ok)
            self.assertEqual((not_ready.kind, not_ready.cause), ("transient", "runtime_not_ready"))
            self.assertEqual(not_ready.detail.get("serve_runtime"), "orcad")
            self.assertEqual(not_ready.detail.get("ambient_env", {}).get("ORCA_SERVE_RUNTIME"), "orcad")
        finally:
            if prev_rt is None:
                os.environ.pop("STUB_ORCA_RUNTIME_STATE", None)
            else:
                os.environ["STUB_ORCA_RUNTIME_STATE"] = prev_rt
            if prev_serve is None:
                os.environ.pop("ORCA_SERVE_RUNTIME", None)
            else:
                os.environ["ORCA_SERVE_RUNTIME"] = prev_serve

    def test_start_worker_refuses_read_only_and_supports_orca_worktrees_and_on_server(self):
        with self.assertRaises(UnsupportedRequest) as ctx:
            self.exec.start_worker(WorkerSpec(prompt="review diff", agent="codex", write_access=False))
        self.assertIn("read_only_tools", str(ctx.exception))
        self.assertEqual(self._calls(), [])

        h = self.exec.start_worker(WorkerSpec(
            prompt="fix bug",
            run_id="run_stub_001",
            agent="codex",
            worktree="new-top-level",
            repo="name:loome",
            placement="macmini",
        ))
        self.assertIsInstance(h, WorkerHandle)
        self.assertEqual(h.dispatch_id, "ctx_stub_001")
        self.assertEqual(h.worktree, "/tmp/orca-wt/new-top-level")
        argv = self._calls()[-1]["args"]
        self.assertEqual(argv[argv.index("--worktree") + 1], "new-top-level")
        self.assertEqual(argv[argv.index("--repo") + 1], "name:loome")
        self.assertEqual(argv[argv.index("--on") + 1], "macmini")
        self.assertEqual(argv[argv.index("--environment") + 1], "local")

    def test_show_read_list_send_check_stop_abandon_release(self):
        st_live = self.exec.show_worker("ctx_stub_001")
        self.assertEqual((st_live.liveness, st_live.os_pid, st_live.state, st_live.stage),
                         ("live", None, "ready", "input_accepted"))
        self.assertEqual(st_live.worktree, "/tmp/orca-wt/default")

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

        events = self.exec.check_mailbox(run_id="run_stub_001", wait=True, peek=True)
        self.assertEqual(len(events), 1)
        self.assertIsInstance(events[0], MailboxEvent)
        self.assertEqual(events[0].outcome, "succeeded")

        self.assertEqual(self.exec.stop_worker("ctx_stub_001").liveness, "exited")
        self.assertEqual(self.exec.abandon_worker("ctx_stub_001").liveness, "unverifiable")
        self.assertEqual(self.exec.release_worker("ctx_stub_001").terminal_state, "released")


class OrcaThinSeamTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-orch-seam-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.stub, self.log = _make_stub_orca(self.tmp)
        self.exec = OrcaOrchestrationExecutor(orca_bin=self.stub, environment="local")

    def _calls(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _init_temp_repo(self) -> tuple[Path, str]:
        repo = self.tmp / "wt-repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-b", "feat/a2-demo", str(repo)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "a2@example.com"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "A2"], check=True, capture_output=True)
        (repo / "README.md").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "base"], check=True, capture_output=True)
        base_sha = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        (repo / "feature.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "feature.py"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "add feature"], check=True, capture_output=True)
        (repo / "scratch.txt").write_text("untracked\n", encoding="utf-8")
        return repo, base_sha

    def test_dispatch_item_renders_spec_uses_deps_and_orca_worktree(self):
        spec_dir = self.tmp / "specs"
        ptr = dispatch_item(
            self.exec,
            item_ref="IN-101",
            objective="Implement feature X",
            repo="name:loome",
            decisions=("D-1234: keep core neutral",),
            acceptance=("Tests pass", "No push without approval"),
            constraints=("Touch only adapters/orca/",),
            deps=("task_prev_1",),
            worktree_mode="new-child",
            name="in-101-child",
            on_server="macmini",
            keep_open=True,
            spec_dir=spec_dir,
        )
        self.assertIsInstance(ptr, DispatchPointer)
        self.assertEqual(ptr.item_ref, "IN-101")
        self.assertEqual(ptr.run_id, "run_stub_001")
        self.assertEqual(ptr.task_id, "task_stub_001")
        self.assertEqual(ptr.dispatch_id, "ctx_stub_001")
        self.assertEqual(ptr.agent, "antigravity")  # resolved default agent via preflight
        self.assertEqual(ptr.on_server, "macmini")
        self.assertEqual(ptr.worktree, "/tmp/orca-wt/new-child")
        self.assertTrue(ptr.spec_path.is_file())

        spec_md = ptr.spec_path.read_text(encoding="utf-8")
        for needle in (
            "# IN-101: Implement feature X",
            "D-1234: keep core neutral",
            "- [ ] Tests pass",
            "commit-gate",
            "rm-guard",
            "secret-guard",
            "Touch only adapters/orca/",
        ):
            self.assertIn(needle, spec_md)

        calls = self._calls()
        cmds = [" ".join(c["args"][:2]) for c in calls]
        self.assertEqual(cmds, [
            "status --environment",
            "agent installed",
            "orchestration run-create",
            "orchestration task-create",
            "orchestration worker-start",
        ])
        task_args = calls[3]["args"]
        self.assertEqual(task_args[task_args.index("--deps") + 1], '["task_prev_1"]')
        start_args = calls[4]["args"]
        self.assertEqual(start_args[start_args.index("--task") + 1], "task_stub_001")
        self.assertEqual(start_args[start_args.index("--worktree") + 1], "new-child")
        self.assertEqual(start_args[start_args.index("--on") + 1], "macmini")
        self.assertIn("--keep-open", start_args)

        # No runs.db created anywhere in tmp.
        self.assertEqual(list(self.tmp.rglob("runs.db")), [])

    def test_dispatch_item_refuses_read_only(self):
        with self.assertRaises(UnsupportedRequest):
            dispatch_item(
                self.exec,
                item_ref="IN-RO",
                objective="Review PR",
                repo="name:loome",
                agent="codex",
                write_access=False,
            )
        self.assertEqual(self._calls(), [])

    def test_collect_outcome_performs_observed_git_verification(self):
        repo, base_sha = self._init_temp_repo()
        os.environ["STUB_ORCA_WORKTREE_OUT"] = str(repo)
        os.environ["STUB_ORCA_SHOW_MODE"] = "exited_done"
        try:
            ptr = DispatchPointer(
                item_ref="IN-202",
                run_id="run_stub_001",
                task_id="task_stub_001",
                dispatch_id="ctx_stub_001",
                worktree=str(repo),
                agent="codex",
            )
            outcome = collect_outcome(self.exec, ptr, base_ref=base_sha)
        finally:
            os.environ.pop("STUB_ORCA_WORKTREE_OUT", None)
            os.environ.pop("STUB_ORCA_SHOW_MODE", None)

        self.assertIsInstance(outcome, HandoffOutcome)
        self.assertEqual((outcome.dispatch_id, outcome.liveness, outcome.state, outcome.stage),
                         ("ctx_stub_001", "exited", "done", "completed"))
        self.assertEqual(outcome.failure_reason, "")
        self.assertIn("Implemented change", outcome.transcript_tail)
        self.assertIsNotNone(outcome.observed_git)
        self.assertEqual(outcome.observed_git["branch"], "feat/a2-demo")
        self.assertEqual(outcome.observed_git["commits_ahead"], 1)
        self.assertTrue(outcome.observed_git["dirty"])
        self.assertEqual(outcome.observed_git["status_porcelain"], ["?? scratch.txt"])

        # Stopped worker surfaces failure_reason cleanly.
        os.environ["STUB_ORCA_SHOW_MODE"] = "exited_stopped"
        try:
            stopped = collect_outcome(self.exec, "ctx_stub_001", worktree_path=repo)
        finally:
            os.environ.pop("STUB_ORCA_SHOW_MODE", None)
        self.assertEqual((stopped.liveness, stopped.state, stopped.failure_reason),
                         ("exited", "stopped", "stopped"))

    def test_request_rework_returns_continuation_receipt(self):
        os.environ["STUB_ORCA_SEND_MODE"] = "reopened"
        try:
            receipt = request_rework(
                self.exec,
                "ctx_stub_001",
                feedback="Add unit test for edge case",
                interrupt=True,
            )
        finally:
            os.environ.pop("STUB_ORCA_SEND_MODE", None)
        self.assertEqual(receipt["receipt_mode"], "reopened")
        self.assertEqual(receipt["message_id"], "msg_stub_1")
        self.assertIn("--interrupt", self._calls()[-1]["args"])

    def test_seam_cli_drives_dispatch_collect_rework_and_lifecycle(self):
        seam_py = ORCA_DIR / "orchestration" / "seam.py"
        repo, base_sha = self._init_temp_repo()
        spec_dir = self.tmp / "cli-specs"

        def run_cli(*args: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess:
            env = {**os.environ, **(env_extra or {})}
            return subprocess.run(
                [sys.executable, "-B", str(seam_py), "--orca-bin", str(self.stub), *args],
                capture_output=True, text=True, check=False, env=env,
            )

        p_pre = run_cli("preflight", "--agent", "codex")
        self.assertEqual(p_pre.returncode, 0, p_pre.stderr)
        self.assertTrue(json.loads(p_pre.stdout)["ok"])

        p_ro = run_cli("dispatch", "--item-ref", "IN-1", "--objective", "rev", "--repo", "name:loome", "--read-only")
        self.assertEqual(p_ro.returncode, 1)
        self.assertEqual(json.loads(p_ro.stdout)["error_code"], "unsupported_request")

        p_dp = run_cli(
            "dispatch",
            "--item-ref", "IN-303",
            "--objective", "Fix bug",
            "--repo", "name:loome",
            "--decision", "D-9: thin seam",
            "--acceptance", "All tests pass",
            "--worktree-mode", "new-top-level",
            "--agent", "codex",
            "--spec-dir", str(spec_dir),
        )
        self.assertEqual(p_dp.returncode, 0, p_dp.stderr)
        dp_data = json.loads(p_dp.stdout)
        self.assertEqual((dp_data["ok"], dp_data["dispatch_id"]), (True, "ctx_stub_001"))

        p_col = run_cli(
            "collect", "--dispatch-id", "ctx_stub_001",
            "--worktree-path", str(repo), "--base-ref", base_sha,
            env_extra={"STUB_ORCA_SHOW_MODE": "exited_done"},
        )
        self.assertEqual(p_col.returncode, 0, p_col.stderr)
        col_data = json.loads(p_col.stdout)
        self.assertEqual(col_data["observed_git"]["commits_ahead"], 1)

        p_rw = run_cli("rework", "--dispatch-id", "ctx_stub_001", "--feedback", "Fix lint", "--interrupt")
        self.assertEqual(p_rw.returncode, 0, p_rw.stderr)
        self.assertEqual(json.loads(p_rw.stdout)["receipt_mode"], "follow_up")

        for act in ("stop", "abandon", "release"):
            p_act = run_cli(act, "--dispatch-id", "ctx_stub_001")
            self.assertEqual(p_act.returncode, 0, p_act.stderr)
            self.assertTrue(json.loads(p_act.stdout)["ok"])

        p_ec = run_cli("ensure-coordinator", "--worktree", "name:loome")
        self.assertEqual(p_ec.returncode, 0, p_ec.stderr)
        self.assertEqual(json.loads(p_ec.stdout)["handle"], "term_coord_1")

    def test_send_and_rework_read_delivery_field_accurately(self):
        os.environ["STUB_ORCA_SEND_KEY"] = "delivery"
        for mode in ("follow_up", "reopened", "started_fresh"):
            os.environ["STUB_ORCA_SEND_MODE"] = mode
            try:
                res = request_rework(self.exec, "ctx_stub_001", feedback="please fix")
            finally:
                os.environ.pop("STUB_ORCA_SEND_MODE", None)
            self.assertEqual(res["receipt_mode"], mode)
        os.environ.pop("STUB_ORCA_SEND_KEY", None)

    def test_failed_worker_start_parses_residual_and_cleans_up(self):
        os.environ["STUB_ORCA_START_RESIDUAL_FAIL"] = "1"
        try:
            with self.assertRaises(OrchestrationError) as ctx:
                dispatch_item(
                    self.exec,
                    item_ref="IN-LEAK",
                    objective="Fail start cleanly",
                    repo="name:loome",
                    agent="codex",
                    spec_dir=self.tmp / "specs-fail",
                    cleanup_on_start_failure=True,
                )
        finally:
            os.environ.pop("STUB_ORCA_START_RESIDUAL_FAIL", None)

        err = ctx.exception
        self.assertEqual(err.code, "dispatch_input_failed")
        self.assertEqual(err.dispatch_id, "ctx_fail_99")
        self.assertEqual(len(err.residual_resources), 2)
        cleanup = err.detail.get("cleanup", {})
        self.assertTrue(cleanup.get("stopped"))
        self.assertTrue(cleanup.get("released"))
        self.assertEqual(cleanup.get("removed_worktrees"), ["id:repo-1::/tmp/leak-wt"])

        calls = [c["args"][:3] for c in self._calls()]
        self.assertIn(["orchestration", "worker-stop", "--dispatch"], calls)
        self.assertIn(["orchestration", "worker-release", "--dispatch"], calls)
        self.assertIn(["worktree", "rm", "--worktree"], calls)

        # Opting out of cleanup preserves error metadata without calling stop/release/rm.
        self.log.unlink()
        os.environ["STUB_ORCA_START_RESIDUAL_FAIL"] = "1"
        try:
            with self.assertRaises(OrchestrationError) as ctx_no_clean:
                dispatch_item(
                    self.exec,
                    item_ref="IN-NOCLEAN",
                    objective="No cleanup",
                    repo="name:loome",
                    agent="codex",
                    spec_dir=self.tmp / "specs-noclean",
                    cleanup_on_start_failure=False,
                )
        finally:
            os.environ.pop("STUB_ORCA_START_RESIDUAL_FAIL", None)
        self.assertEqual(ctx_no_clean.exception.dispatch_id, "ctx_fail_99")
        self.assertNotIn("cleanup", ctx_no_clean.exception.detail)
        cmds_only = [c["args"][:2] for c in self._calls()]
        self.assertNotIn(["orchestration", "worker-stop"], cmds_only)

    def test_ensure_coordinator_terminal_reuses_and_passes_from_handle(self):
        h1 = self.exec.ensure_coordinator_terminal("name:loome")
        self.assertEqual(h1, "term_coord_1")
        calls1 = [c["args"][:2] for c in self._calls()]
        self.assertEqual(calls1, [["terminal", "list"], ["terminal", "create"]])

        self.log.unlink()
        os.environ["STUB_ORCA_EXISTING_TERM"] = "1"
        try:
            h2 = self.exec.ensure_coordinator_terminal("name:loome")
        finally:
            os.environ.pop("STUB_ORCA_EXISTING_TERM", None)
        self.assertEqual(h2, "term_coord_1")
        calls2 = [c["args"][:2] for c in self._calls()]
        self.assertEqual(calls2, [["terminal", "list"]])  # reused without create

        self.log.unlink()
        ptr = dispatch_item(
            self.exec,
            item_ref="IN-HEADLESS",
            objective="Headless run",
            repo="name:loome",
            deps=("task_0",),
            agent="codex",
            ensure_coordinator=True,
            coordinator_worktree="name:loome",
            spec_dir=self.tmp / "specs-headless",
        )
        self.assertEqual(ptr.from_handle, "term_coord_1")
        for call in self._calls():
            sub_args = call["args"]
            if sub_args[:2] in (
                ["orchestration", "run-create"],
                ["orchestration", "task-create"],
                ["orchestration", "worker-start"],
            ):
                self.assertEqual(sub_args[sub_args.index("--from") + 1], "term_coord_1")

    def test_cleanup_residual_resources_enforces_terminal_and_worktree_safety(self):
        # 1. Terminals: reused, missing action, and keepOpen/keptOpen are NOT closed; created term_ IS closed.
        summary = self.exec.cleanup_residual_resources(
            None,
            [
                {"kind": "terminal", "action": "reused", "id": "term_reused_1"},
                {"kind": "terminal", "id": "term_no_action_1"},
                {"kind": "terminal", "action": "created", "id": "term_keep_1", "keepOpen": True},
                {"kind": "terminal", "action": "created", "id": "term_kept_2", "keptOpen": True},
                {"kind": "terminal", "action": "created", "id": "term_created_ok"},
            ],
        )
        self.assertEqual(summary["closed_terminals"], ["term_created_ok"])
        self.assertEqual(len(summary["errors"]), 4)
        closed_cmds = [c["args"] for c in self._calls() if c["args"][:2] == ["terminal", "close"]]
        self.assertEqual(len(closed_cmds), 1)
        self.assertIn("term_created_ok", closed_cmds[0])

        # 2. Worktrees: reused and loose selectors (branch:, name:, path:, folder:, issue:, current, active) are refused.
        self.log.unlink()
        wt_summary = self.exec.cleanup_residual_resources(
            None,
            [
                {"kind": "worktree", "action": "reused", "id": "repo-1::/tmp/reused"},
                {"kind": "worktree", "action": "created_top_level", "id": "branch:main"},
                {"kind": "worktree", "action": "created_top_level", "id": "name:loome"},
                {"kind": "worktree", "action": "created_top_level", "id": "path:/tmp/x"},
                {"kind": "worktree", "action": "created_top_level", "id": "folder:f1"},
                {"kind": "worktree", "action": "created_top_level", "id": "issue:42"},
                {"kind": "worktree", "action": "created_top_level", "id": "current"},
                {"kind": "worktree", "action": "created_top_level", "id": "active"},
                {"kind": "worktree", "action": "created_child", "id": "identity:wt2:local:abc"},
                {"kind": "worktree", "action": "created_top_level", "id": "repo-1::/tmp/strict-ok"},
            ],
        )
        self.assertEqual(
            wt_summary["removed_worktrees"],
            ["identity:wt2:local:abc", "id:repo-1::/tmp/strict-ok"],
        )
        self.assertEqual(len(wt_summary["errors"]), 7)
        rm_cmds = [c["args"] for c in self._calls() if c["args"][:2] == ["worktree", "rm"]]
        self.assertEqual(len(rm_cmds), 2)

        # 3. When worker-stop fails (stop_unknown), worktree rm --force is skipped.
        self.log.unlink()
        os.environ["STUB_ORCA_FAIL_CMD"] = "worker-stop"
        try:
            stop_fail_summary = self.exec.cleanup_residual_resources(
                "ctx_stop_fail",
                [{"kind": "worktree", "action": "created_top_level", "id": "repo-1::/tmp/still-busy"}],
            )
        finally:
            os.environ.pop("STUB_ORCA_FAIL_CMD", None)
        self.assertFalse(stop_fail_summary["stopped"])
        self.assertEqual(stop_fail_summary["removed_worktrees"], [])
        self.assertTrue(any("skipped worktree-rm" in e for e in stop_fail_summary["errors"]))
        self.assertEqual([c["args"] for c in self._calls() if c["args"][:2] == ["worktree", "rm"]], [])

    def test_auto_cleanup_skips_outcome_unknown_conflict_data_and_remote_on_server(self):
        # 1. state == "outcome_unknown" never triggers automatic cleanup.
        os.environ["STUB_ORCA_START_RESIDUAL_FAIL"] = "outcome_unknown"
        try:
            with self.assertRaises(OrchestrationError) as ctx_unk:
                dispatch_item(
                    self.exec,
                    item_ref="IN-UNK",
                    objective="Unknown outcome",
                    repo="name:loome",
                    agent="codex",
                    spec_dir=self.tmp / "specs-unk",
                )
        finally:
            os.environ.pop("STUB_ORCA_START_RESIDUAL_FAIL", None)
        self.assertEqual(ctx_unk.exception.detail.get("state"), "outcome_unknown")
        self.assertIsNone(ctx_unk.exception.dispatch_id)
        self.assertEqual(ctx_unk.exception.residual_resources, [])
        self.assertNotIn("cleanup", ctx_unk.exception.detail)
        self.assertNotIn(["orchestration", "worker-stop"], [c["args"][:2] for c in self._calls()])

        # 2. error.data.dispatchId-only conflict error does NOT populate cleanable dispatch_id or run cleanup.
        self.log.unlink()
        os.environ["STUB_ORCA_START_RESIDUAL_FAIL"] = "conflict_error_data"
        try:
            with self.assertRaises(OrchestrationError) as ctx_busy:
                dispatch_item(
                    self.exec,
                    item_ref="IN-BUSY",
                    objective="Busy error",
                    repo="name:loome",
                    agent="codex",
                    spec_dir=self.tmp / "specs-busy",
                )
        finally:
            os.environ.pop("STUB_ORCA_START_RESIDUAL_FAIL", None)
        self.assertEqual(ctx_busy.exception.code, "worker_busy")
        self.assertIsNone(ctx_busy.exception.dispatch_id)
        self.assertEqual(ctx_busy.exception.residual_resources, [])
        self.assertNotIn("cleanup", ctx_busy.exception.detail)
        self.assertNotIn(["orchestration", "worker-stop"], [c["args"][:2] for c in self._calls()])

        # 3. Remote on_server start skips local destructive cleanup even when state == "failed".
        self.log.unlink()
        os.environ["STUB_ORCA_START_RESIDUAL_FAIL"] = "1"
        try:
            with self.assertRaises(OrchestrationError) as ctx_remote:
                dispatch_item(
                    self.exec,
                    item_ref="IN-REM",
                    objective="Remote start fail",
                    repo="name:loome",
                    agent="codex",
                    on_server="macmini",
                    spec_dir=self.tmp / "specs-rem",
                )
        finally:
            os.environ.pop("STUB_ORCA_START_RESIDUAL_FAIL", None)
        self.assertEqual(ctx_remote.exception.dispatch_id, "ctx_fail_99")
        self.assertEqual(len(ctx_remote.exception.residual_resources), 2)
        self.assertNotIn("cleanup", ctx_remote.exception.detail)
        self.assertNotIn(["orchestration", "worker-stop"], [c["args"][:2] for c in self._calls()])

    def test_extract_receipt_mode_ignores_delivery_contract_and_handles_delivery_dict(self):
        os.environ["STUB_ORCA_SEND_KEY"] = "none"
        try:
            q = self.exec.send_message("ctx_stub_001", "subj", "body", interrupt=False)
            it = self.exec.send_message("ctx_stub_001", "subj", "body", interrupt=True)
        finally:
            os.environ.pop("STUB_ORCA_SEND_KEY", None)
        self.assertEqual(q["receipt_mode"], "queued")
        self.assertEqual(it["receipt_mode"], "interrupted")

        os.environ["STUB_ORCA_SEND_KEY"] = "delivery_dict"
        os.environ["STUB_ORCA_SEND_MODE"] = "follow_up"
        try:
            dd = request_rework(self.exec, "ctx_stub_001", feedback="fix")
        finally:
            os.environ.pop("STUB_ORCA_SEND_KEY", None)
            os.environ.pop("STUB_ORCA_SEND_MODE", None)
        self.assertEqual(dd["receipt_mode"], "follow_up")


if __name__ == "__main__":
    unittest.main()
