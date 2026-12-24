"""Orca orchestration executor adapter implementing `core.orchestration.port` (stdlib only).

All Orca CLI details live in this adapter; `core/orchestration/port.py` remains host-neutral.
Wraps verified `orca orchestration ... --json --full`, `orca status --json`, and
`orca agent installed --json` CLI commands.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, Sequence

_REPO_ROOT = Path(__file__).resolve().parents[3]
if (_REPO_ROOT / "core").is_dir() and str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

if __package__:
    from ..cli import SELECTOR_PREFIXES, is_available, resolve_orca_bin  # noqa: E402
else:
    from adapters.orca.cli import SELECTOR_PREFIXES, is_available, resolve_orca_bin  # noqa: E402

from core.orchestration.port import (  # noqa: E402
    ExecutorPreflight,
    MailboxEvent,
    OrchestrationError,
    UnsupportedRequest,
    WorkerHandle,
    WorkerSpec,
    WorkerStatus,
)

DEFAULT_TIMEOUT = 60
_INLINE_SPEC_LIMIT = 32_000
SPECIAL_WORKTREES = ("current", "active", "new-child", "new-top-level")


def _worktree_arg(worktree: Path | str | None) -> str | None:
    if worktree is None:
        return None
    raw = str(worktree).strip()
    if not raw:
        return None
    if raw in SPECIAL_WORKTREES or raw.startswith(SELECTOR_PREFIXES):
        return raw
    return f"path:{raw}"


def _parse_json_stdout(stdout: str) -> Any:
    text = stdout.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        # `check --wait` or streamed commands may emit trailing JSON lines after keepalives.
        for line in reversed(text.splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict) and (obj.get("_keepalive") or obj.get("_heartbeat")):
                continue
            return obj
        return None


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _as_str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


_NON_LIVE_TERMINAL_STATES = (
    "exited",
    "stopped",
    "released",
    "dead",
    "done",
    "failed",
    "closed",
    "terminated",
)


def _is_terminal_live(term: dict[str, Any]) -> bool:
    """Return True unless a `terminal list` entry reports itself as exited/closed/non-live."""
    for flag in ("alive", "live", "running"):
        if term.get(flag) is False:
            return False
    for flag in ("closed", "exited"):
        if term.get(flag) is True:
            return False
    if term.get("exitCode") is not None or term.get("exit_code") is not None:
        return False
    for key in ("liveness", "status", "state", "releaseState"):
        val = _as_str(term.get(key)).lower()
        if val in _NON_LIVE_TERMINAL_STATES:
            return False
    return True


def _normalize_liveness(raw: Any, *, state_hint: str = "") -> str:
    val = _as_str(raw).lower()
    if val in ("live", "running", "active"):
        return "live"
    if val in ("exited", "stopped", "released", "dead", "done", "failed"):
        return "exited"
    if val in ("unverifiable", "unknown"):
        return "unverifiable"
    hint = state_hint.strip().lower()
    if hint in ("stopped", "released"):
        return "exited"
    if hint in ("ready", "running"):
        return "live"
    return "unverifiable"


def _extract_receipt_mode(result: dict[str, Any], *, default: str = "") -> str:
    delivery = result.get("delivery")
    if isinstance(delivery, str) and delivery.strip():
        return delivery.strip()
    if isinstance(delivery, dict):
        for key in ("mode", "receiptMode", "deliveryMode", "kind"):
            val = delivery.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    for key in ("receiptMode", "deliveryMode", "delivery_mode"):
        val = result.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    receipt = result.get("receipt")
    if isinstance(receipt, dict):
        for key in ("mode", "receiptMode", "deliveryMode"):
            val = receipt.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    mode_val = result.get("mode")
    if isinstance(mode_val, str) and mode_val.strip():
        return mode_val.strip()
    if result.get("followUp") is True or result.get("follow_up") is True:
        return "follow_up"
    if result.get("reopened") is True:
        return "reopened"
    if result.get("startedFresh") is True or result.get("started_fresh") is True:
        return "started_fresh"
    return default


def _extract_next(result: dict[str, Any]) -> str:
    if isinstance(result.get("next"), str) and result["next"].strip():
        return result["next"].strip()
    proj = result.get("projection")
    if isinstance(proj, dict):
        na = proj.get("nextAction")
        if isinstance(na, dict):
            kind = _as_str(na.get("kind"))
            if kind and kind != "none":
                return kind
        elif isinstance(na, str) and na.strip():
            return na.strip()
    return ""


def _parse_worker_status(result: dict[str, Any], *, dispatch_id: str | None = None) -> WorkerStatus:
    dispatch = result.get("dispatch") if isinstance(result.get("dispatch"), dict) else {}
    worker = result.get("worker") if isinstance(result.get("worker"), dict) else {}
    projection = result.get("projection") if isinstance(result.get("projection"), dict) else {}
    observation = result.get("observation") if isinstance(result.get("observation"), dict) else {}
    terminal_res = (
        result.get("terminalResource")
        if isinstance(result.get("terminalResource"), dict)
        else (result.get("resource") if isinstance(result.get("resource"), dict) else {})
    )
    terminal_obj = result.get("terminal") if isinstance(result.get("terminal"), dict) else {}
    proj_liveness = projection.get("liveness") if isinstance(projection.get("liveness"), dict) else {}
    proj_stage = projection.get("stage") if isinstance(projection.get("stage"), dict) else {}
    proj_resource = projection.get("resource") if isinstance(projection.get("resource"), dict) else {}

    resolved_dispatch_id = (
        _as_str(dispatch_id)
        or _as_str(result.get("dispatchId"))
        or _as_str(dispatch.get("id"))
        or _as_str(worker.get("dispatchId"))
        or _as_str(projection.get("dispatchId"))
        or _as_str(projection.get("id"))
    )
    state = (
        _as_str(result.get("state"))
        or _as_str(worker.get("state"))
        or _as_str(result.get("workerState"))
        or _as_str(proj_stage.get("worker"))
        or _as_str(dispatch.get("status"))
        or _as_str(result.get("dispatchStatus"))
    )
    raw_liveness = (
        proj_liveness.get("verdict")
        or observation.get("status")
        or (result.get("liveness") if isinstance(result.get("liveness"), str) else None)
    )
    liveness = _normalize_liveness(raw_liveness, state_hint=state)
    if state.lower() == "abandoned" and raw_liveness is None:
        liveness = "unverifiable"

    os_pid = None
    for candidate in (
        terminal_obj.get("pid"),
        terminal_obj.get("osPid"),
        worker.get("pid"),
        worker.get("osPid"),
        dispatch.get("pid"),
        proj_liveness.get("pid"),
        result.get("pid"),
        result.get("osPid"),
    ):
        os_pid = _as_int(candidate)
        if os_pid is not None:
            break

    last_err = worker.get("lastError")
    error_code = (
        _as_str(dispatch.get("lastFailure"))
        or (_as_str(last_err.get("code")) if isinstance(last_err, dict) else _as_str(last_err))
        or _as_str(result.get("errorCode"))
    )
    stop_reason = (
        _as_str(result.get("processAction"))
        or _as_str(dispatch.get("terminationReason"))
        or _as_str(dispatch.get("lastFailure"))
        or _as_str(projection.get("outcome"))
        or _as_str(worker.get("stage"))
    )
    terminal_state = (
        _as_str(result.get("terminalState"))
        or _as_str(terminal_res.get("releaseState"))
        or _as_str(proj_resource.get("terminalState"))
    )
    terminal_handle = (
        _as_str(worker.get("agentTerminalHandle"))
        or _as_str(result.get("agentTerminalHandle"))
        or _as_str(dispatch.get("assigneeHandle"))
        or _as_str(terminal_res.get("terminalHandle"))
        or None
    )
    stage = (
        _as_str(worker.get("stage"))
        or _as_str(proj_stage.get("detail"))
        or _as_str(proj_stage.get("worker"))
        or ""
    )
    worktree_raw = (
        _as_str(worker.get("worktreeId"))
        or _as_str(terminal_res.get("worktreeId"))
        or _as_str((projection.get("workspace") if isinstance(projection.get("workspace"), dict) else {}).get("id"))
    )
    worktree_path = worktree_raw.split("::", 1)[1] if "::" in worktree_raw else (worktree_raw or None)
    agent_wait = observation.get("agentWait") if isinstance(observation.get("agentWait"), dict) else None

    return WorkerStatus(
        dispatch_id=resolved_dispatch_id,
        liveness=liveness,
        os_pid=os_pid,
        state=state,
        stage=stage,
        error_code=error_code,
        run_id=(
            _as_str(dispatch.get("runId"))
            or _as_str(result.get("runId"))
            or _as_str(projection.get("runId"))
            or None
        ),
        task_id=(
            _as_str(dispatch.get("taskId"))
            or _as_str(dispatch.get("task_id"))
            or _as_str(result.get("taskId"))
            or _as_str(projection.get("taskId"))
            or None
        ),
        worktree=worktree_path,
        terminal=terminal_handle,
        terminal_state=terminal_state,
        stop_reason=stop_reason,
        next=_extract_next(result),
        agent_wait=agent_wait,
        raw=result,
    )


class OrcaOrchestrationExecutor:
    """`OrchestrationExecutor` implementation backed by `orca orchestration ... --json --full`."""

    host = "orca"

    def __init__(
        self,
        *,
        orca_bin: str | Path | None = None,
        environment: str = "local",
        timeout: int = DEFAULT_TIMEOUT,
        from_handle: str | None = None,
    ) -> None:
        self.orca_bin = orca_bin
        self.environment = environment or "local"
        self.timeout = timeout
        self.from_handle = from_handle.strip() if isinstance(from_handle, str) and from_handle.strip() else None

    def _bin(self) -> str:
        resolved = resolve_orca_bin(self.orca_bin)
        if not resolved:
            raise OrchestrationError("Orca CLI binary not found", code="orca_not_found")
        return resolved

    def _env_flag(self, environment: str | None) -> list[str]:
        env = self.environment if environment is None else environment
        if env:
            return ["--environment", env]
        return []

    def _run_json(
        self,
        args: list[str],
        *,
        environment: str | None = None,
        full: bool = True,
        stdin_text: str | None = None,
        timeout: int | None = None,
        fail_on_failed_state: bool = False,
    ) -> dict[str, Any]:
        exe = self._bin()
        cmd = [exe, *args, *self._env_flag(environment), "--json"]
        if full:
            cmd.append("--full")
        try:
            proc = subprocess.run(
                cmd,
                input=stdin_text,
                capture_output=True,
                text=True,
                timeout=timeout or self.timeout,
                stdin=None if stdin_text is not None else subprocess.DEVNULL,
            )
        except FileNotFoundError as exc:
            raise OrchestrationError("Orca CLI binary not found", code="orca_not_found") from exc
        except subprocess.TimeoutExpired as exc:
            raise OrchestrationError(
                f"Orca CLI timed out after {timeout or self.timeout}s",
                code="timeout",
                retryable=True,
                detail={"command": cmd},
            ) from exc
        except OSError as exc:
            raise OrchestrationError(str(exc), code="os_error", detail={"command": cmd}) from exc

        parsed = _parse_json_stdout(proc.stdout)
        if isinstance(parsed, dict):
            if proc.returncode == 0 and parsed.get("ok") is True:
                res = parsed.get("result")
                if not (fail_on_failed_state and isinstance(res, dict) and res.get("state") == "failed"):
                    return res if isinstance(res, dict) else {"value": res}

            err = parsed.get("error") if isinstance(parsed.get("error"), dict) else {}
            res = parsed.get("result") if isinstance(parsed.get("result"), dict) else {}
            err_data = err.get("data") if isinstance(err.get("data"), dict) else {}
            state = _as_str(res.get("state")) or _as_str(err_data.get("state")) or _as_str(parsed.get("state"))

            res_dispatch = res.get("dispatch") if isinstance(res.get("dispatch"), dict) else {}
            dispatch_id = (
                _as_str(res.get("dispatchId"))
                or _as_str(res_dispatch.get("id"))
                or _as_str(parsed.get("dispatchId"))
                or None
            ) if state == "failed" else None

            raw_residual = (
                res.get("residualResources")
                if isinstance(res.get("residualResources"), list)
                else (
                    err_data.get("residualResources")
                    if isinstance(err_data.get("residualResources"), list)
                    else (
                        parsed.get("residualResources")
                        if isinstance(parsed.get("residualResources"), list)
                        else []
                    )
                )
            ) if state == "failed" else []
            residual_resources = [dict(item) for item in raw_residual if isinstance(item, dict)]

            last_err = res.get("lastError") if isinstance(res.get("lastError"), dict) else {}
            code = (
                _as_str(err.get("code"))
                or _as_str(last_err.get("code"))
                or _as_str(res.get("failedStage"))
                or _as_str(res.get("stage"))
                or state
                or f"exit_{proc.returncode}"
            )
            msg = (
                _as_str(err.get("message"))
                or _as_str(last_err.get("message"))
                or _as_str(res.get("message"))
                or _as_str(parsed.get("message"))
                or (proc.stderr or proc.stdout).strip()
                or code
            )
            detail_payload = {**res, **err_data}
            if not detail_payload and state:
                detail_payload = dict(parsed)
            if state:
                detail_payload["state"] = state
            if dispatch_id:
                detail_payload.setdefault("dispatchId", dispatch_id)
            if residual_resources:
                detail_payload.setdefault("residualResources", residual_resources)
            raise OrchestrationError(
                msg,
                code=code,
                retryable=code in ("timeout", "runtime_unavailable", "connection_lost"),
                detail={**detail_payload, "command": cmd, "returncode": proc.returncode},
                dispatch_id=dispatch_id,
                residual_resources=residual_resources,
            )

        detail = (proc.stderr or proc.stdout or f"exit status {proc.returncode}").strip()
        raise OrchestrationError(
            detail,
            code=f"exit_{proc.returncode}" if proc.returncode else "invalid_json",
            detail={"command": cmd, "returncode": proc.returncode},
        )

    def preflight(self, agent: str | None = None, environment: str | None = None) -> ExecutorPreflight:
        env = environment or self.environment
        resolved = resolve_orca_bin(self.orca_bin)
        if not resolved:
            return ExecutorPreflight(
                ok=False,
                kind="config",
                cause="orca_not_found",
                agent=agent,
                environment=env,
            )

        serve_runtime = os.environ.get("ORCA_SERVE_RUNTIME", "").strip() or None
        ambient_env_set = {
            k: True
            for k in ("ORCA_ENVIRONMENT", "ORCA_PAIRING_CODE", "ORCA_SERVE_RUNTIME")
            if os.environ.get(k, "").strip()
        }
        try:
            status = self._run_json(["status"], environment=env, full=False)
        except OrchestrationError as exc:
            return ExecutorPreflight(
                ok=False,
                kind="transient" if exc.retryable or exc.code != "orca_not_found" else "config",
                cause=exc.code or "orca_status_failed",
                agent=agent,
                environment=env,
                detail={"message": str(exc), "serve_runtime": serve_runtime, "ambient_env_set": ambient_env_set},
            )

        runtime = status.get("runtime") if isinstance(status.get("runtime"), dict) else {}
        graph = status.get("graph") if isinstance(status.get("graph"), dict) else {}
        runtime_state = _as_str(runtime.get("state"))
        reachable = runtime.get("reachable", True)
        graph_state = _as_str(graph.get("state")) or "ready"
        if runtime_state != "ready" or reachable is False or graph_state != "ready":
            return ExecutorPreflight(
                ok=False,
                kind="transient",
                cause="runtime_not_ready",
                agent=agent,
                environment=env,
                runtime_state=runtime_state or graph_state,
                detail={
                    "runtime": runtime,
                    "graph": graph,
                    "serve_runtime": serve_runtime,
                    "ambient_env_set": ambient_env_set,
                },
            )

        try:
            installed_res = self._run_json(["agent", "installed"], environment=env, full=False)
        except OrchestrationError as exc:
            return ExecutorPreflight(
                ok=False,
                kind="transient" if exc.retryable else "config",
                cause=exc.code or "agent_probe_failed",
                agent=agent,
                environment=env,
                runtime_state=runtime_state,
                detail={"message": str(exc), "serve_runtime": serve_runtime, "ambient_env_set": ambient_env_set},
            )

        agents_raw = installed_res.get("agents") if isinstance(installed_res.get("agents"), list) else []
        installed_ids = tuple(
            str(item["id"]).strip()
            for item in agents_raw
            if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"].strip()
        )
        default_agent = next(
            (
                str(item["id"]).strip()
                for item in agents_raw
                if isinstance(item, dict) and item.get("default") is True and isinstance(item.get("id"), str)
            ),
            installed_ids[0] if installed_ids else None,
        )
        detail_base = {
            "serve_runtime": serve_runtime,
            "ambient_env_set": ambient_env_set,
            "default_agent": default_agent,
        }
        if agent is not None and agent.strip():
            req_agent = agent.strip()
            is_installed = req_agent in installed_ids
            if not is_installed:
                return ExecutorPreflight(
                    ok=False,
                    kind="config",
                    cause="agent_not_installed",
                    agent=req_agent,
                    agent_installed=False,
                    installed_agents=installed_ids,
                    environment=env,
                    runtime_state=runtime_state,
                    detail=detail_base,
                )
            return ExecutorPreflight(
                ok=True,
                kind="config",
                cause="",
                agent=req_agent,
                agent_installed=True,
                installed_agents=installed_ids,
                environment=env,
                runtime_state=runtime_state,
                detail=detail_base,
            )

        return ExecutorPreflight(
            ok=True,
            kind="config",
            cause="",
            agent=None,
            agent_installed=None,
            installed_agents=installed_ids,
            environment=env,
            runtime_state=runtime_state,
            detail=detail_base,
        )

    def ensure_coordinator_terminal(
        self,
        worktree: Path | str | None = None,
        *,
        title: str = "loome-coordinator",
        environment: str | None = None,
        keep_open: bool = True,
    ) -> str:
        """Return an existing live Orca terminal handle matching `title`, or create one.

        Allows headless CLI / launchd callers (with no active chat session) to pass `--from <handle>`
        against `orcad` instead of failing with `no_active_sender_terminal`.
        """
        env = environment or self.environment
        wt_arg = _worktree_arg(worktree)

        list_args = ["terminal", "list"]
        if wt_arg:
            list_args.extend(["--worktree", wt_arg])
        listed = self._run_json(list_args, environment=env, full=False)
        for term in listed.get("terminals") or []:
            if not isinstance(term, dict):
                continue
            handle = _as_str(term.get("handle")) or _as_str(term.get("id"))
            term_title = _as_str(term.get("title")) or _as_str(term.get("tabTitle")) or _as_str(term.get("name"))
            if handle and title and term_title == title and _is_terminal_live(term):
                return handle

        create_args = ["terminal", "create"]
        if wt_arg:
            create_args.extend(["--worktree", wt_arg])
        if title:
            create_args.extend(["--title", title])
        if keep_open:
            create_args.append("--keep-open")
        created = self._run_json(create_args, environment=env, full=False)
        term_obj = created.get("terminal") if isinstance(created.get("terminal"), dict) else created
        handle = _as_str(term_obj.get("handle")) or _as_str(term_obj.get("id")) or _as_str(created.get("handle"))
        if not handle:
            raise OrchestrationError(
                "terminal create response missing terminal handle",
                code="invalid_response",
                detail=created,
            )
        return handle

    def cleanup_residual_resources(
        self,
        dispatch_id: str | None,
        residual_resources: Sequence[dict[str, Any]] = (),
        *,
        environment: str | None = None,
    ) -> dict[str, Any]:
        """Best-effort release/removal of failed worker-start dispatch, terminal, and created worktrees."""
        env = environment or self.environment
        summary: dict[str, Any] = {
            "stopped": False,
            "released": False,
            "removed_worktrees": [],
            "closed_terminals": [],
            "errors": [],
        }
        if dispatch_id:
            try:
                self._run_json(
                    ["orchestration", "worker-stop", "--dispatch", dispatch_id],
                    environment=env,
                    full=True,
                )
                summary["stopped"] = True
            except OrchestrationError as exc:
                summary["errors"].append(f"worker-stop: {exc}")
            try:
                self._run_json(
                    ["orchestration", "worker-release", "--dispatch", dispatch_id],
                    environment=env,
                    full=True,
                )
                summary["released"] = True
            except OrchestrationError as exc:
                summary["errors"].append(f"worker-release: {exc}")

        for res in residual_resources:
            if not isinstance(res, dict):
                continue
            kind = _as_str(res.get("kind"))
            action = _as_str(res.get("action"))
            res_id = _as_str(res.get("id"))
            if kind == "worktree" and action in ("created_top_level", "created_child", "created") and res_id:
                if dispatch_id and not summary["stopped"]:
                    summary["errors"].append(
                        f"skipped worktree-rm({res_id}): worker-stop failed for {dispatch_id}"
                    )
                    continue
                if res_id.startswith(("id:", "identity:")):
                    selector = res_id
                elif "::" in res_id and not res_id.startswith(SELECTOR_PREFIXES) and res_id not in ("current", "active"):
                    selector = f"id:{res_id}"
                else:
                    summary["errors"].append(f"refused worktree-rm: unsafe selector {res_id!r}")
                    continue
                try:
                    self._run_json(
                        ["worktree", "rm", "--worktree", selector, "--force", "--delete-branch"],
                        environment=env,
                        full=False,
                    )
                    summary["removed_worktrees"].append(selector)
                except OrchestrationError as exc:
                    summary["errors"].append(f"worktree-rm({selector}): {exc}")
            elif kind == "terminal" and res_id.startswith("term_") and not dispatch_id:
                if action != "created":
                    summary["errors"].append(
                        f"refused terminal-close({res_id}): action must be 'created', got {action!r}"
                    )
                    continue
                if res.get("keepOpen") or res.get("keptOpen"):
                    summary["errors"].append(
                        f"refused terminal-close({res_id}): terminal is marked keepOpen/keptOpen"
                    )
                    continue
                try:
                    self._run_json(
                        ["terminal", "close", "--terminal", res_id],
                        environment=env,
                        full=False,
                    )
                    summary["closed_terminals"].append(res_id)
                except OrchestrationError as exc:
                    summary["errors"].append(f"terminal-close({res_id}): {exc}")
        return summary

    def create_run(
        self,
        objective: str,
        environment: str | None = None,
        *,
        from_handle: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        if request_id is not None:
            raise UnsupportedRequest("OrcaOrchestrationExecutor does not yet support request_id replay")
        env = environment or self.environment
        args = ["orchestration", "run-create", "--objective", objective]
        sender = from_handle or self.from_handle
        if sender:
            args.extend(["--from", sender])
        res = self._run_json(
            args,
            environment=env,
            full=True,
        )
        run_obj = res.get("run") if isinstance(res.get("run"), dict) else res
        run_id = _as_str(run_obj.get("id")) or _as_str(res.get("runId"))
        if not run_id:
            raise OrchestrationError("run-create response missing run id", code="invalid_response", detail=res)
        return {
            "run_id": run_id,
            "objective": _as_str(run_obj.get("objective")) or objective,
            "environment": env,
            "run": run_obj,
            "raw": res,
        }

    def create_task(
        self,
        run_id: str,
        spec: str,
        deps: Sequence[str] = (),
        title: str | None = None,
        *,
        display_name: str | None = None,
        parent_task_id: str | None = None,
        environment: str | None = None,
        from_handle: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        if request_id is not None:
            raise UnsupportedRequest("OrcaOrchestrationExecutor does not yet support request_id replay")
        args = ["orchestration", "task-create", "--run", run_id]
        stdin_text = None
        if len(spec) > _INLINE_SPEC_LIMIT or spec.startswith("-"):
            args.extend(["--spec-file", "-"])
            stdin_text = spec
        else:
            args.extend(["--spec", spec])
        if title:
            args.extend(["--task-title", title])
        if display_name:
            args.extend(["--display-name", display_name])
        if deps:
            args.extend(["--deps", json.dumps(list(deps))])
        if parent_task_id:
            args.extend(["--parent", parent_task_id])
        sender = from_handle or self.from_handle
        if sender:
            args.extend(["--from", sender])

        res = self._run_json(args, environment=environment, full=True, stdin_text=stdin_text)
        task_obj = res.get("task") if isinstance(res.get("task"), dict) else res
        task_id = _as_str(task_obj.get("id")) or _as_str(res.get("taskId"))
        if not task_id:
            raise OrchestrationError("task-create response missing task id", code="invalid_response", detail=res)
        return {
            "task_id": task_id,
            "run_id": _as_str(task_obj.get("run_id")) or run_id,
            "title": _as_str(task_obj.get("task_title")) or title or "",
            "deps": list(deps),
            "task": task_obj,
            "raw": res,
        }

    def start_worker(self, spec: WorkerSpec, *, request_id: str | None = None) -> WorkerHandle:
        if request_id is not None:
            raise UnsupportedRequest("OrcaOrchestrationExecutor does not yet support request_id replay")
        # Strict safety boundary: Orca worker-start cannot enforce read_only_tools.
        if spec.write_access is False:
            raise UnsupportedRequest(
                "Orca worker-start cannot enforce read_only_tools; route read-only reviews through core/runner"
            )
        if not spec.task_id and not spec.prompt.strip():
            raise ValueError("WorkerSpec requires either task_id or a non-empty prompt")
        if not spec.agent and not spec.terminal:
            raise UnsupportedRequest("Orca worker-start requires either agent or terminal")
        if spec.placement and str(spec.worktree or "").strip() == "current":
            raise UnsupportedRequest("Orca remote placement (--on) cannot use worktree='current'")

        args = ["orchestration", "worker-start"]
        stdin_text = None
        if spec.task_id:
            args.extend(["--task", spec.task_id])
        elif len(spec.prompt) > _INLINE_SPEC_LIMIT or spec.prompt.startswith("-"):
            args.extend(["--spec-file", "-"])
            stdin_text = spec.prompt
        else:
            args.extend(["--spec", spec.prompt])

        if spec.run_id:
            args.extend(["--run", spec.run_id])
        if not spec.task_id:
            if spec.title:
                args.extend(["--task-title", spec.title])
            if spec.deps:
                args.extend(["--deps", json.dumps(list(spec.deps))])
            if spec.parent_task_id:
                args.extend(["--parent", spec.parent_task_id])

        if spec.agent:
            args.extend(["--agent", spec.agent])
        elif spec.terminal:
            args.extend(["--terminal", spec.terminal])

        if spec.model:
            args.extend(["--model", spec.model])
        if spec.effort:
            args.extend(["--effort", spec.effort])
        if spec.placement:
            args.extend(["--on", spec.placement])

        wt_arg = _worktree_arg(spec.worktree)
        if wt_arg:
            args.extend(["--worktree", wt_arg])
        if spec.repo:
            args.extend(["--repo", spec.repo])
        if spec.base_branch:
            args.extend(["--base-branch", spec.base_branch])
        if spec.name:
            args.extend(["--name", spec.name])
        if spec.display_name:
            args.extend(["--display-name", spec.display_name])
        if spec.comment:
            args.extend(["--comment", spec.comment])
        if spec.setup:
            args.extend(["--setup", spec.setup])
        if spec.retry_of:
            args.extend(["--retry-of", spec.retry_of])
        if spec.keep_open:
            args.append("--keep-open")
        if spec.timeout_ms is not None:
            args.extend(["--timeout-ms", str(spec.timeout_ms)])
        sender = spec.from_handle or self.from_handle
        if sender:
            args.extend(["--from", sender])

        env = spec.environment or self.environment
        req_timeout = None
        if spec.timeout_ms is not None:
            req_timeout = max(self.timeout, int(spec.timeout_ms / 1000) + 15)
        res = self._run_json(
            args,
            environment=env,
            full=True,
            stdin_text=stdin_text,
            timeout=req_timeout,
            fail_on_failed_state=True,
        )

        dispatch_obj = res.get("dispatch") if isinstance(res.get("dispatch"), dict) else {}
        dispatch_id = (
            _as_str(res.get("dispatchId"))
            or _as_str(dispatch_obj.get("id"))
            or _as_str(res.get("id"))
        )
        if not dispatch_id:
            raise OrchestrationError("worker-start response missing dispatchId", code="invalid_response", detail=res)

        wt_out = None
        term_out = spec.terminal
        for eff in res.get("effects") or []:
            if not isinstance(eff, dict):
                continue
            if eff.get("kind") == "worktree" and isinstance(eff.get("id"), str):
                eff_id = eff["id"]
                wt_out = eff_id.split("::", 1)[1] if "::" in eff_id else eff_id
            elif eff.get("kind") == "terminal" and isinstance(eff.get("id"), str):
                term_out = eff["id"]

        if wt_out is None:
            if isinstance(res.get("worktree"), dict):
                wt_out = _as_str(res["worktree"].get("path")) or _as_str(res["worktree"].get("id")) or None
            elif isinstance(res.get("worktree"), str):
                wt_out = res["worktree"]
            elif spec.worktree is not None:
                wt_out = str(spec.worktree)

        run_obj = res.get("run") if isinstance(res.get("run"), dict) else {}
        return WorkerHandle(
            dispatch_id=dispatch_id,
            run_id=_as_str(res.get("runId")) or _as_str(run_obj.get("id")) or spec.run_id,
            task_id=_as_str(res.get("taskId")) or spec.task_id,
            worktree=wt_out,
            terminal=term_out,
            agent=spec.agent,
            environment=env,
            placement=spec.placement,
            state=_as_str(res.get("state")) or _as_str(res.get("stage")),
            receipt_mode=_extract_receipt_mode(res, default="started_fresh"),
            next=_extract_next(res),
            raw=res,
        )

    def show_worker(self, dispatch_id: str) -> WorkerStatus:
        res = self._run_json(["orchestration", "worker-show", "--dispatch", dispatch_id], full=True)
        return _parse_worker_status(res, dispatch_id=dispatch_id)

    def read_worker(
        self,
        dispatch_id: str,
        limit: int | None = None,
        *,
        source: str = "auto",
        cursor: str | None = None,
    ) -> dict[str, Any]:
        args = ["orchestration", "worker-read", "--dispatch", dispatch_id, "--source", source]
        if limit is not None:
            args.extend(["--limit", str(limit)])
        if cursor:
            args.extend(["--cursor", cursor])
        res = self._run_json(args, full=True)

        transcript = res.get("transcript") if isinstance(res.get("transcript"), dict) else {}
        terminal_out = res.get("terminal") if isinstance(res.get("terminal"), dict) else {}
        entries = (
            transcript.get("messages")
            if isinstance(transcript.get("messages"), list)
            else (terminal_out.get("lines") if isinstance(terminal_out.get("lines"), list) else res.get("entries") or [])
        )
        text_parts: list[str] = []
        for entry in entries:
            if isinstance(entry, dict):
                for blk in entry.get("blocks") or []:
                    if isinstance(blk, dict) and isinstance(blk.get("text"), str):
                        text_parts.append(blk["text"])
                if isinstance(entry.get("text"), str):
                    text_parts.append(entry["text"])
            elif isinstance(entry, str):
                text_parts.append(entry)
        return {
            "dispatch_id": _as_str(res.get("dispatchId")) or dispatch_id,
            "source": _as_str(res.get("source")) or source,
            "entries": entries,
            "text": "\n".join(text_parts),
            "next_cursor": res.get("cursor") or transcript.get("nextCursor"),
            "status": res.get("status") if isinstance(res.get("status"), dict) else {},
            "raw": res,
        }

    def list_workers(
        self,
        run_id: str | None = None,
        *,
        terminal_state: str | None = None,
        include_remote: bool = False,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> list[WorkerStatus]:
        args = ["orchestration", "worker-list"]
        if run_id:
            args.extend(["--run", run_id])
        if terminal_state:
            args.extend(["--terminal-state", terminal_state])
        if include_remote:
            args.append("--include-remote")
        if limit is not None:
            args.extend(["--limit", str(limit)])
        if cursor:
            args.extend(["--cursor", cursor])
        res = self._run_json(args, full=True)
        rows = res.get("workers") if isinstance(res.get("workers"), list) else []
        return [_parse_worker_status(row) for row in rows if isinstance(row, dict)]

    def send_message(
        self,
        dispatch_id: str,
        subject: str,
        body: str,
        interrupt: bool = False,
        *,
        delivery: str | None = None,
        run_id: str | None = None,
        for_message_id: str | None = None,
        from_handle: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        if request_id is not None:
            raise UnsupportedRequest("OrcaOrchestrationExecutor does not yet support request_id replay")
        args = [
            "orchestration", "send",
            "--to", f"dispatch:{dispatch_id}",
            "--subject", subject,
        ]
        stdin_text = None
        if body.startswith("-"):
            args.extend(["--body-file", "-"])
            stdin_text = body
        else:
            args.extend(["--body", body])
        if interrupt:
            args.append("--interrupt")
        if delivery:
            args.extend(["--delivery", delivery])
        if run_id:
            args.extend(["--run", run_id])
        if for_message_id:
            args.extend(["--for", for_message_id])
        sender = from_handle or self.from_handle
        if sender:
            args.extend(["--from", sender])

        res = self._run_json(args, full=True, stdin_text=stdin_text)
        msg = res.get("message") if isinstance(res.get("message"), dict) else {}
        default_mode = "interrupted" if interrupt else "queued"
        return {
            "message_id": _as_str(msg.get("id")) or _as_str(res.get("messageId")),
            "dispatch_id": dispatch_id,
            "run_id": _as_str(msg.get("run_id")) or _as_str(res.get("runId")) or run_id,
            "receipt_mode": _extract_receipt_mode(res, default=default_mode),
            "next": _extract_next(res),
            "raw": res,
        }

    def check_mailbox(
        self,
        run_id: str | None = None,
        wait: bool = False,
        peek: bool = False,
        *,
        timeout_ms: int | None = None,
        types: Sequence[str] = (),
        terminal: str | None = None,
    ) -> list[MailboxEvent]:
        args = ["orchestration", "check"]
        if run_id:
            args.extend(["--run", run_id])
        if terminal:
            args.extend(["--terminal", terminal])
        if peek:
            args.append("--peek")
        if wait:
            args.append("--wait")
        if timeout_ms is not None:
            args.extend(["--timeout-ms", str(timeout_ms)])
        if types:
            args.extend(["--types", ",".join(types)])

        req_timeout = None
        if timeout_ms is not None:
            req_timeout = max(self.timeout, int(timeout_ms / 1000) + 15)
        res = self._run_json(args, full=True, timeout=req_timeout)

        raw_msgs = res.get("messages") if isinstance(res.get("messages"), list) else []
        events: list[MailboxEvent] = []
        for item in raw_msgs:
            if not isinstance(item, dict):
                continue
            payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
            raw_from = _as_str(item.get("from_handle"))
            from_dispatch = (
                raw_from[len("dispatch:"):].strip()
                if raw_from.startswith("dispatch:")
                else ""
            )
            events.append(
                MailboxEvent(
                    event_id=_as_str(item.get("id")) or _as_str(item.get("messageId")),
                    event_type=_as_str(item.get("type")) or _as_str(item.get("eventType")),
                    run_id=_as_str(item.get("run_id")) or _as_str(item.get("runId")) or run_id,
                    task_id=_as_str(item.get("task_id")) or _as_str(payload.get("taskId")) or None,
                    dispatch_id=(
                        _as_str(item.get("dispatch_id"))
                        or _as_str(payload.get("dispatchId"))
                        or from_dispatch
                        or None
                    ),
                    subject=_as_str(item.get("subject")),
                    body=_as_str(item.get("body")),
                    outcome=_as_str(item.get("outcome")) or _as_str(payload.get("outcome")),
                    sender=raw_from or _as_str(item.get("sender")),
                    created_at=_as_str(item.get("created_at")) or _as_str(item.get("createdAt")),
                    payload=payload,
                    raw=item,
                )
            )
        return events

    def stop_worker(self, dispatch_id: str, *, request_id: str | None = None) -> WorkerStatus:
        if request_id is not None:
            raise UnsupportedRequest("OrcaOrchestrationExecutor does not yet support request_id replay")
        res = self._run_json(["orchestration", "worker-stop", "--dispatch", dispatch_id], full=True)
        return _parse_worker_status(res, dispatch_id=dispatch_id)

    def abandon_worker(self, dispatch_id: str, *, request_id: str | None = None) -> WorkerStatus:
        if request_id is not None:
            raise UnsupportedRequest("OrcaOrchestrationExecutor does not yet support request_id replay")
        res = self._run_json(["orchestration", "worker-abandon", "--dispatch", dispatch_id], full=True)
        status = _parse_worker_status(res, dispatch_id=dispatch_id)
        if status.liveness != "unverifiable":
            return replace(
                status,
                liveness="unverifiable",
                state=status.state or "abandoned",
                stop_reason=status.stop_reason or "abandoned",
            )
        return status

    def release_worker(self, dispatch_id: str, *, request_id: str | None = None) -> WorkerStatus:
        if request_id is not None:
            raise UnsupportedRequest("OrcaOrchestrationExecutor does not yet support request_id replay")
        res = self._run_json(["orchestration", "worker-release", "--dispatch", dispatch_id], full=True)
        return _parse_worker_status(res, dispatch_id=dispatch_id)

    def show_request(self, request_id: str) -> dict[str, Any] | None:
        raise UnsupportedRequest("OrcaOrchestrationExecutor does not yet support request-show")
