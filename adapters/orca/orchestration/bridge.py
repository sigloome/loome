"""Loome-governed orchestration bridge for the Orca executor (standard library only).

Combines loome's `admission.check()`, `slots.acquire()`, and `RunStore` recording with
`OrcaOrchestrationExecutor` so benchmark and workflow callers get full admission/slot
governance and durable SQLite run records alongside Orca worker execution.
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from core.orchestration.port import (  # noqa: E402
    OrchestrationError,
    UnsupportedRequest,
    WorkerSpec,
    WorkerStatus,
)
from core.workflow import admission, autopilot_config, slots  # noqa: E402
from core.workflow.run_store import RunStore, default_db_path  # noqa: E402
if __package__:
    from .executor import OrcaOrchestrationExecutor  # noqa: E402
else:
    from adapters.orca.orchestration.executor import OrcaOrchestrationExecutor  # noqa: E402


def _resolved_slot_limit(state_root: Path, kind: str, config: dict[str, Any] | None) -> int:
    cfg = config if config is not None else autopilot_config.load(state_root)
    raw = (cfg.get("slots") or {}).get(kind, 1)
    parsed = autopilot_config.parse_slot(kind, raw)
    if parsed["mode"] == "fixed":
        return int(parsed["n"])
    return int(parsed["max"])


def launch_governed_worker(
    spec: WorkerSpec,
    *,
    state_root: Path | str,
    executor: OrcaOrchestrationExecutor | None = None,
    loome_run_id: str | None = None,
    kind: str = "background",
    task_type: str = "implement",
    intake_ref: str | None = None,
    objective: str | None = None,
    admission_config: dict[str, Any] | None = None,
    admission_reader: Any = None,
    record_admission: bool = True,
    slot_limit: int | None = None,
) -> dict[str, Any]:
    """Run admission check -> preflight -> slot acquisition -> Orca worker start -> RunStore record."""
    if spec.write_access is False:
        raise UnsupportedRequest(
            "Orca worker-start cannot enforce read_only_tools; route read-only reviews through core/runner"
        )

    sr = Path(state_root)
    exec_impl = executor or OrcaOrchestrationExecutor(environment=spec.environment)

    decision = admission.check(
        kind,
        state_root=sr,
        config=admission_config,
        reader=admission_reader,
        record=record_admission,
    )
    if not decision.admit:
        return {
            "ok": False,
            "blocked_by": "admission",
            "reasons": list(decision.reasons),
            "notes": list(decision.notes),
        }

    pre = exec_impl.preflight(agent=spec.agent or None, environment=spec.environment)
    if not pre.ok:
        return {
            "ok": False,
            "blocked_by": "preflight",
            "kind": pre.kind,
            "cause": pre.cause,
            "installed_agents": list(pre.installed_agents),
            "environment": pre.environment,
        }

    store = RunStore(default_db_path(sr))
    run_key = loome_run_id or f"orca-{uuid.uuid4().hex[:12]}"
    limit = slot_limit if slot_limit is not None else _resolved_slot_limit(sr, kind, admission_config)
    wt_str = str(spec.worktree) if spec.worktree is not None else None

    store.create_run(
        run_key,
        kind=kind,
        status="queued",
        channel="orchestration",
        mode="background",
        host="orca",
        model=spec.model or None,
        worktree=wt_str,
        intake_ref=intake_ref,
        task_type=task_type,
    )

    acquired = slots.acquire(
        store,
        run_key,
        kind,
        limit,
        host="orca",
        model=spec.model or None,
        worktree=wt_str,
    )
    if not acquired:
        return {
            "ok": False,
            "blocked_by": "slots",
            "loome_run_id": run_key,
            "slot_limit": limit,
            "queued": True,
        }

    effective_spec = spec
    try:
        if not spec.run_id and objective:
            created_run = exec_impl.create_run(objective, environment=spec.environment)
            effective_spec = WorkerSpec(
                **{
                    **{f.name: getattr(spec, f.name) for f in spec.__dataclass_fields__.values()},
                    "run_id": created_run["run_id"],
                }
            )
        handle = exec_impl.start_worker(effective_spec)
    except (OrchestrationError, UnsupportedRequest, ValueError) as exc:
        code = getattr(exc, "code", type(exc).__name__)
        retryable = bool(getattr(exc, "retryable", False))
        store.transition(
            run_key,
            ["running"],
            "failed",
            error_code=code,
            error_detail=str(exc),
            retryable=retryable,
        )
        return {
            "ok": False,
            "blocked_by": "executor",
            "loome_run_id": run_key,
            "error_code": code,
            "error": str(exc),
        }

    store.set_guarded(
        run_key,
        None,
        session_id=handle.dispatch_id,
        worktree=handle.worktree or wt_str,
        start_args={
            "orca": {
                "dispatch_id": handle.dispatch_id,
                "run_id": handle.run_id,
                "task_id": handle.task_id,
                "terminal": handle.terminal,
                "agent": handle.agent,
                "environment": handle.environment,
                "placement": handle.placement,
                "receipt_mode": handle.receipt_mode,
            }
        },
    )
    return {
        "ok": True,
        "loome_run_id": run_key,
        "dispatch_id": handle.dispatch_id,
        "orca_run_id": handle.run_id,
        "task_id": handle.task_id,
        "worktree": handle.worktree,
        "terminal": handle.terminal,
        "receipt_mode": handle.receipt_mode,
        "state": handle.state,
        "next": handle.next,
    }


def _sync_store_from_status(store: RunStore, loome_run_id: str, status: WorkerStatus) -> None:
    fields: dict[str, Any] = {}
    if status.os_pid is not None:
        fields["pid"] = status.os_pid
    if status.liveness == "exited":
        target = "failed" if status.error_code else "done"
        if not store.transition(
            loome_run_id,
            ["running", "queued"],
            target,
            error_code=status.error_code or None,
            error_detail=status.stop_reason or None,
            **fields,
        ):
            if fields:
                store.set_fields(loome_run_id, **fields)
    elif fields:
        store.set_guarded(loome_run_id, None, **fields)


def poll_governed_worker(
    *,
    state_root: Path | str,
    loome_run_id: str,
    dispatch_id: str,
    executor: OrcaOrchestrationExecutor | None = None,
) -> dict[str, Any]:
    """Poll Orca worker status and synchronize `RunStore` liveness/completion."""
    exec_impl = executor or OrcaOrchestrationExecutor()
    status = exec_impl.show_worker(dispatch_id)
    store = RunStore(default_db_path(Path(state_root)))
    _sync_store_from_status(store, loome_run_id, status)
    return {
        "ok": True,
        "loome_run_id": loome_run_id,
        "dispatch_id": status.dispatch_id,
        "liveness": status.liveness,
        "os_pid": status.os_pid,
        "state": status.state,
        "error_code": status.error_code,
        "stop_reason": status.stop_reason,
        "terminal_state": status.terminal_state,
        "next": status.next,
    }


def stop_governed_worker(
    *,
    state_root: Path | str,
    loome_run_id: str,
    dispatch_id: str,
    executor: OrcaOrchestrationExecutor | None = None,
) -> dict[str, Any]:
    """Stop an Orca worker and mark the `RunStore` row failed/stopped so the slot frees."""
    exec_impl = executor or OrcaOrchestrationExecutor()
    status = exec_impl.stop_worker(dispatch_id)
    store = RunStore(default_db_path(Path(state_root)))
    store.transition(
        loome_run_id,
        ["running", "queued"],
        "failed",
        error_code=status.error_code or "stopped",
        error_detail=status.stop_reason or "stopped",
    )
    return {
        "ok": True,
        "loome_run_id": loome_run_id,
        "dispatch_id": status.dispatch_id,
        "liveness": status.liveness,
        "state": status.state,
        "stop_reason": status.stop_reason,
    }


def release_governed_worker(
    *,
    state_root: Path | str,
    loome_run_id: str,
    dispatch_id: str,
    executor: OrcaOrchestrationExecutor | None = None,
) -> dict[str, Any]:
    """Release a settled Orca worker and finalize its `RunStore` state."""
    exec_impl = executor or OrcaOrchestrationExecutor()
    status = exec_impl.release_worker(dispatch_id)
    store = RunStore(default_db_path(Path(state_root)))
    _sync_store_from_status(store, loome_run_id, status)
    return {
        "ok": True,
        "loome_run_id": loome_run_id,
        "dispatch_id": status.dispatch_id,
        "liveness": status.liveness,
        "state": status.state,
        "terminal_state": status.terminal_state,
    }


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="orca-orchestration-bridge")
    p.add_argument("--orca-bin", help="Override Orca CLI binary path")
    p.add_argument("--environment", default="local", help="Orca environment selector (default: local)")
    sub = p.add_subparsers(dest="cmd", required=True)

    pf = sub.add_parser("preflight")
    pf.add_argument("--agent")

    st = sub.add_parser("start")
    st.add_argument("--state-root", required=True)
    st.add_argument("--prompt", default="")
    st.add_argument("--task-id")
    st.add_argument("--run-id")
    st.add_argument("--objective")
    st.add_argument("--agent", required=True)
    st.add_argument("--model", default="")
    st.add_argument("--effort", default="")
    st.add_argument("--worktree")
    st.add_argument("--placement")
    st.add_argument("--read-only", action="store_true", help="Sets write_access=False (refused safely)")

    for name in ("status", "stop", "release"):
        sp = sub.add_parser(name)
        sp.add_argument("--state-root", required=True)
        sp.add_argument("--loome-run-id", required=True)
        sp.add_argument("--dispatch-id", required=True)

    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    exec_impl = OrcaOrchestrationExecutor(orca_bin=args.orca_bin, environment=args.environment)
    if args.cmd == "preflight":
        pre = exec_impl.preflight(agent=args.agent, environment=args.environment)
        print(json.dumps({
            "ok": pre.ok,
            "kind": pre.kind,
            "cause": pre.cause,
            "agent": pre.agent,
            "agent_installed": pre.agent_installed,
            "installed_agents": list(pre.installed_agents),
            "environment": pre.environment,
            "runtime_state": pre.runtime_state,
        }))
        return 0 if pre.ok else 1

    if args.cmd == "start":
        spec = WorkerSpec(
            prompt=args.prompt,
            task_id=args.task_id,
            run_id=args.run_id,
            agent=args.agent,
            model=args.model,
            effort=args.effort,
            worktree=args.worktree,
            environment=args.environment,
            placement=args.placement,
            write_access=not args.read_only,
        )
        try:
            out = launch_governed_worker(
                spec,
                state_root=args.state_root,
                executor=exec_impl,
                objective=args.objective,
            )
        except UnsupportedRequest as exc:
            print(json.dumps({"ok": False, "error_code": exc.code, "error": str(exc)}))
            return 1
        print(json.dumps(out))
        return 0 if out.get("ok") else 1

    if args.cmd == "status":
        out = poll_governed_worker(
            state_root=args.state_root,
            loome_run_id=args.loome_run_id,
            dispatch_id=args.dispatch_id,
            executor=exec_impl,
        )
        print(json.dumps(out))
        return 0

    if args.cmd == "stop":
        out = stop_governed_worker(
            state_root=args.state_root,
            loome_run_id=args.loome_run_id,
            dispatch_id=args.dispatch_id,
            executor=exec_impl,
        )
        print(json.dumps(out))
        return 0

    out = release_governed_worker(
        state_root=args.state_root,
        loome_run_id=args.loome_run_id,
        dispatch_id=args.dispatch_id,
        executor=exec_impl,
    )
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
