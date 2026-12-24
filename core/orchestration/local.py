"""Pure standard-library local orchestration executor (`D-1f62f793`).

Implements the host-neutral `OrchestrationExecutor` protocol on top of loome's local
primitives (`RunStore`, `liveness`, `wake`, `worktree_state`, intra-run task DAGs, and
stop/abandon/release custody separation) without any external host daemon dependency.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Sequence

from core.runner.registry import discover_runners
from core.workflow import liveness, wake, worktree_state
from core.workflow.run_store import RunStore, request_digest, validate_request_id

from .port import (
    ExecutorPreflight,
    MailboxEvent,
    OrchestrationError,
    UnsupportedRequest,
    WorkerHandle,
    WorkerSpec,
    WorkerStatus,
)

_CUSTODY_TERMINAL = frozenset({"stopped", "abandoned", "releasing", "released"})
_REPO_ROOT = Path(__file__).resolve().parents[2]


def orchestration_db_path(state_root: Path | str) -> Path:
    """Isolated orchestration SQLite path: `<state-root>/orchestration/runs.db`."""
    return Path(state_root) / "orchestration" / "runs.db"


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _handle_to_dict(handle: WorkerHandle) -> dict[str, Any]:
    return {
        "dispatch_id": handle.dispatch_id,
        "run_id": handle.run_id,
        "task_id": handle.task_id,
        "worktree": handle.worktree,
        "terminal": handle.terminal,
        "agent": handle.agent,
        "environment": handle.environment,
        "placement": handle.placement,
        "state": handle.state,
        "receipt_mode": handle.receipt_mode,
        "next": handle.next,
        "raw": handle.raw,
    }


def _handle_from_dict(data: dict[str, Any], request_id: str) -> WorkerHandle:
    raw = dict(data.get("raw") or {})
    raw["replayed"] = True
    raw["request_id"] = request_id
    return WorkerHandle(
        dispatch_id=str(data.get("dispatch_id") or ""),
        run_id=data.get("run_id"),
        task_id=data.get("task_id"),
        worktree=data.get("worktree"),
        terminal=data.get("terminal"),
        agent=str(data.get("agent") or ""),
        environment=str(data.get("environment") or "local"),
        placement=data.get("placement"),
        state=str(data.get("state") or ""),
        receipt_mode=str(data.get("receipt_mode") or ""),
        next=str(data.get("next") or ""),
        raw=raw,
    )


def _status_to_dict(status: WorkerStatus) -> dict[str, Any]:
    return {
        "dispatch_id": status.dispatch_id,
        "liveness": status.liveness,
        "os_pid": status.os_pid,
        "state": status.state,
        "stage": status.stage,
        "error_code": status.error_code,
        "run_id": status.run_id,
        "task_id": status.task_id,
        "worktree": status.worktree,
        "terminal": status.terminal,
        "terminal_state": status.terminal_state,
        "stop_reason": status.stop_reason,
        "next": status.next,
        "agent_wait": status.agent_wait,
        "raw": status.raw,
    }


def _status_from_dict(data: dict[str, Any], request_id: str) -> WorkerStatus:
    raw = dict(data.get("raw") or {})
    raw["replayed"] = True
    raw["request_id"] = request_id
    return WorkerStatus(
        dispatch_id=str(data.get("dispatch_id") or ""),
        liveness=str(data.get("liveness") or "unverifiable"),
        os_pid=data.get("os_pid"),
        state=str(data.get("state") or ""),
        stage=str(data.get("stage") or ""),
        error_code=str(data.get("error_code") or ""),
        run_id=data.get("run_id"),
        task_id=data.get("task_id"),
        worktree=data.get("worktree"),
        terminal=data.get("terminal"),
        terminal_state=str(data.get("terminal_state") or ""),
        stop_reason=str(data.get("stop_reason") or ""),
        next=str(data.get("next") or ""),
        agent_wait=data.get("agent_wait"),
        raw=raw,
    )


def _spec_payload(spec: WorkerSpec) -> dict[str, Any]:
    return {
        "prompt": spec.prompt,
        "task_id": spec.task_id,
        "run_id": spec.run_id,
        "title": spec.title,
        "deps": list(spec.deps),
        "parent_task_id": spec.parent_task_id,
        "agent": spec.agent,
        "model": spec.model,
        "effort": spec.effort,
        "worktree": str(spec.worktree) if spec.worktree is not None else None,
        "repo": spec.repo,
        "base_branch": spec.base_branch,
        "name": spec.name,
        "display_name": spec.display_name,
        "comment": spec.comment,
        "environment": spec.environment,
        "placement": spec.placement,
        "keep_open": bool(spec.keep_open),
        "write_access": bool(spec.write_access),
        "setup": spec.setup,
        "terminal": spec.terminal,
        "from_handle": spec.from_handle,
        "retry_of": spec.retry_of,
        "timeout_ms": spec.timeout_ms,
    }


def _safe_file_stem(name: str) -> str:
    safe = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in str(name))
    return safe.lstrip(".") or "_"


def _check_symlinks(base: Path, target: Path) -> None:
    try:
        wake.check_no_symlinks_under(base, target)
    except OSError as exc:
        raise OrchestrationError(str(exc), code="security") from exc


def _safe_mkdir(path: Path, *, root: Path | None = None) -> Path:
    if root is not None:
        _check_symlinks(root, path)
    elif path.is_symlink():
        raise OrchestrationError(f"refusing symlinked orchestration directory: {path}", code="security")
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _write_json_atomic(path: Path, payload: dict[str, Any], *, root: Path | None = None) -> None:
    _write_text_atomic(path, json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n", root=root)


def _write_text_atomic(path: Path, text: str, *, root: Path | None = None) -> None:
    if root is not None:
        _check_symlinks(root, path)
    elif path.is_symlink():
        raise OrchestrationError(f"refusing symlinked orchestration file: {path}", code="security")
    _safe_mkdir(path.parent, root=root)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(
        str(tmp),
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class LocalOrchestrationExecutor:
    """Local `OrchestrationExecutor` backed by `RunStore`, `liveness`, `wake`, and custody fencing."""

    host = "local"

    def __init__(
        self,
        state_root: Path | str | None = None,
        *,
        environment: str = "local",
        adapters_root: Path | str | None = None,
        reader: Any = None,
        launcher: Callable[[WorkerSpec, str], int | dict[str, Any] | None] | None = None,
        supports_read_only: bool = False,
        stop_grace: float = 2.0,
        db_path: Path | str | None = None,
    ) -> None:
        raw_sr = state_root if state_root is not None else os.environ.get("LOOME_STATE_ROOT")
        if raw_sr is None or not str(raw_sr).strip():
            raise OrchestrationError(
                "state_root is required for LocalOrchestrationExecutor",
                code="state_root_missing",
            )
        self.state_root = Path(raw_sr)
        self.environment = (environment or "local").strip() or "local"
        self.adapters_root = Path(adapters_root) if adapters_root is not None else None
        self.reader = reader
        self.launcher = launcher
        self.supports_read_only = bool(supports_read_only)
        self.stop_grace = max(0.0, float(stop_grace))
        self.db_path = Path(db_path) if db_path is not None else None

    def _orch_dir(self) -> Path:
        return self.state_root / "orchestration"

    def _runs_dir(self) -> Path:
        return self._orch_dir() / "runs"

    def _mailbox_dir(self) -> Path:
        return self._orch_dir() / "mailbox"

    def _run_path(self, run_id: str) -> Path:
        return self._runs_dir() / f"{_safe_file_stem(run_id)}.json"

    def _resolved_adapters_root(self) -> Path:
        if self.adapters_root is not None:
            return self.adapters_root
        env = os.environ.get("LOOME_ADAPTERS_ROOT", "").strip()
        if env:
            return Path(env)
        return _REPO_ROOT / "adapters"

    def _db_path(self) -> Path:
        path = self.db_path if self.db_path is not None else orchestration_db_path(self.state_root)
        if path == orchestration_db_path(self.state_root):
            _check_symlinks(self.state_root, path)
        elif path.is_symlink():
            raise OrchestrationError(f"refusing symlinked orchestration database: {path}", code="security")
        return path

    def _store(self, *, read_only: bool = False) -> RunStore:
        path = self._db_path()
        if not read_only and path == orchestration_db_path(self.state_root):
            _safe_mkdir(path.parent, root=self.state_root)
        return RunStore(path, read_only=read_only)

    def _run_idempotent(
        self,
        request_id: str | None,
        op: str,
        payload: dict[str, Any],
        fn: Callable[[], Any],
        *,
        encode: Callable[[Any], dict[str, Any]] | None = None,
        decode: Callable[[dict[str, Any], str], Any] | None = None,
    ) -> Any:
        if request_id is None:
            return fn()
        req_id = validate_request_id(request_id)
        digest = request_digest(op, payload)
        store = self._store()
        status, rec = store.claim_mutation_request(req_id, op, digest)
        if status == "conflict":
            raise OrchestrationError(
                f"request_id {req_id!r} was already used with different op or payload",
                code="request_conflict",
                retryable=False,
                detail={
                    "request_id": req_id,
                    "existing_op": rec.get("op"),
                    "requested_op": op,
                },
            )
        if status == "pending":
            raise OrchestrationError(
                f"request_id {req_id!r} is already in progress",
                code="request_in_progress",
                retryable=True,
                detail={"request_id": req_id, "op": op},
            )
        if status == "completed":
            saved = rec.get("result") or {}
            if decode is not None:
                return decode(saved, req_id)
            return {**saved, "replayed": True, "request_id": req_id}
        if status == "failed":
            err = rec.get("error") or {}
            raise OrchestrationError(
                err.get("message") or f"request {req_id!r} previously failed",
                code=err.get("code") or "request_failed",
                retryable=False,
                detail={"request_id": req_id, "replayed": True},
            )
        try:
            out = fn()
        except OrchestrationError as exc:
            store.fail_mutation_request(req_id, exc.code, str(exc))
            raise
        except Exception as exc:
            store.fail_mutation_request(req_id, type(exc).__name__, str(exc))
            raise
        stored = encode(out) if encode is not None else out
        store.complete_mutation_request(req_id, stored)
        return out

    def show_request(self, request_id: str) -> dict[str, Any] | None:
        """Read-only lookup of an idempotent mutation request record by id."""
        req_id = validate_request_id(request_id)
        db = self._db_path()
        if not db.is_file():
            return None
        return self._store(read_only=True).get_mutation_request(req_id)

    def _require_worker(self, dispatch_id: str, *, read_only: bool = False) -> tuple[RunStore, dict[str, Any]]:
        db = self._db_path()
        if read_only and not db.is_file():
            raise OrchestrationError(
                f"unknown worker dispatch {dispatch_id!r}",
                code="worker_not_found",
                dispatch_id=dispatch_id,
            )
        store = self._store(read_only=read_only)
        row = store.get_run(dispatch_id)
        if row is None:
            raise OrchestrationError(
                f"unknown worker dispatch {dispatch_id!r}",
                code="worker_not_found",
                dispatch_id=dispatch_id,
            )
        return store, row

    def _load_run(self, run_id: str) -> dict[str, Any]:
        path = self._run_path(run_id)
        _check_symlinks(self.state_root, path)
        if not path.is_file():
            raise OrchestrationError(f"unknown orchestration run {run_id!r}", code="run_not_found")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise OrchestrationError(f"cannot read run {run_id!r}: {exc}", code="invalid_run") from exc
        if not isinstance(data, dict) or data.get("run_id") != run_id:
            raise OrchestrationError(f"corrupt run record for {run_id!r}", code="invalid_run")
        return data

    def _row_liveness(self, row: dict[str, Any]) -> str:
        sa = row.get("start_args") if isinstance(row.get("start_args"), dict) else {}
        ap = sa.get("autopilot") if isinstance(sa.get("autopilot"), dict) else {}
        if ap.get("custody") == "abandoned":
            return "unverifiable"
        state = liveness.row_liveness(row, reader=self.reader, check_boot=True)
        launcher = ap.get("launcher") if isinstance(ap.get("launcher"), dict) else {}
        if (
            state == "exited"
            and not row.get("pid")
            and not launcher.get("pid")
            and row.get("status") == "running"
        ):
            return "unverifiable"
        return state

    def _row_to_status(self, row: dict[str, Any], *, override_liveness: str | None = None) -> WorkerStatus:
        sa = row.get("start_args") if isinstance(row.get("start_args"), dict) else {}
        ap = sa.get("autopilot") if isinstance(sa.get("autopilot"), dict) else {}
        orch = sa.get("orchestration") if isinstance(sa.get("orchestration"), dict) else {}
        custody = str(ap.get("custody") or "")
        live_state = override_liveness or self._row_liveness(row)
        state = custody if (custody in _CUSTODY_TERMINAL or custody == "stop_unknown") else str(row.get("status") or "")
        terminal_state = custody if custody in _CUSTODY_TERMINAL else ""
        error_code = str(row.get("error_code") or ("stop_unknown" if custody == "stop_unknown" else ""))
        stop_reason = str(
            row.get("error_detail")
            or row.get("error_code")
            or ap.get("abandon_reason")
            or ("stop_unknown" if custody == "stop_unknown" else "")
        )
        return WorkerStatus(
            dispatch_id=row["run_id"],
            liveness=live_state,
            os_pid=int(row["pid"]) if row.get("pid") else None,
            state=state,
            stage=str(row.get("current_step") or ""),
            error_code=error_code,
            run_id=sa.get("parent_run_id") or orch.get("run_id"),
            task_id=orch.get("task_id"),
            worktree=row.get("worktree"),
            terminal=orch.get("terminal"),
            terminal_state=terminal_state,
            stop_reason=stop_reason,
            next="",
            raw=row,
        )

    @contextmanager
    def _mailbox_lock(self):
        d = _safe_mkdir(self._mailbox_dir(), root=self.state_root)
        lock_file = d / ".lock"
        if lock_file.is_symlink():
            raise OrchestrationError(f"refusing symlinked mailbox lock: {lock_file}", code="security")
        fd = os.open(
            str(lock_file),
            os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield d
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def post_mailbox_event(
        self,
        *,
        event_type: str,
        run_id: str | None = None,
        task_id: str | None = None,
        dispatch_id: str | None = None,
        subject: str = "",
        body: str = "",
        outcome: str = "",
        sender: str = "",
        payload: dict[str, Any] | None = None,
    ) -> MailboxEvent:
        """Append a structured event to the local orchestration mailbox (atomic, 0600)."""
        event_id = f"evt-{uuid.uuid4().hex[:12]}"
        created_at = _now_iso()
        record = {
            "event_id": event_id,
            "event_type": event_type,
            "run_id": run_id,
            "task_id": task_id,
            "dispatch_id": dispatch_id,
            "subject": subject,
            "body": body,
            "outcome": outcome,
            "sender": sender,
            "created_at": created_at,
            "payload": dict(payload) if payload is not None else {},
        }
        with self._mailbox_lock() as d:
            fname = f"{time.time_ns():020d}-{event_id}.json"
            _write_json_atomic(d / fname, record, root=self.state_root)
        return MailboxEvent(**record, raw=record)

    def preflight(self, agent: str | None = None, environment: str | None = None) -> ExecutorPreflight:
        env = self.environment if environment is None else (environment or self.environment)
        for p in (self._orch_dir(), self._runs_dir(), self._mailbox_dir()):
            try:
                _check_symlinks(self.state_root, p)
            except OrchestrationError:
                return ExecutorPreflight(
                    ok=False,
                    kind="config",
                    cause="symlinked_state_dir",
                    agent=agent,
                    environment=env,
                    runtime_state="error",
                    detail={"path": str(p)},
                )
        installed: tuple[str, ...] = ()
        ar = self._resolved_adapters_root()
        if ar.is_dir():
            installed = tuple(sorted(discover_runners(ar).keys()))
        if agent is not None and agent.strip():
            req = agent.strip()
            ok = req in installed
            return ExecutorPreflight(
                ok=ok,
                kind="config",
                cause="" if ok else "agent_not_installed",
                agent=req,
                agent_installed=ok,
                installed_agents=installed,
                environment=env,
                runtime_state="ready",
                detail={"state_root": str(self.state_root)},
            )
        return ExecutorPreflight(
            ok=True,
            kind="config",
            cause="",
            agent=None,
            agent_installed=None,
            installed_agents=installed,
            environment=env,
            runtime_state="ready",
            detail={"state_root": str(self.state_root)},
        )

    def create_run(
        self,
        objective: str,
        environment: str | None = None,
        *,
        from_handle: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(objective, str) or not objective.strip():
            raise ValueError("objective must be a non-empty string")
        env = self.environment if environment is None else (environment or self.environment)
        payload_in = {"objective": objective, "environment": env, "from_handle": from_handle}

        def _do() -> dict[str, Any]:
            run_id = f"run-{uuid.uuid4().hex[:12]}"
            payload = {
                "run_id": run_id,
                "objective": objective,
                "environment": env,
                "from_handle": from_handle,
                "created_at": _now_iso(),
            }
            _write_json_atomic(self._run_path(run_id), payload, root=self.state_root)
            return {
                "run_id": run_id,
                "objective": objective,
                "environment": env,
                "run": payload,
                "raw": payload,
            }

        return self._run_idempotent(request_id, "create_run", payload_in, _do)

    def create_task(
        self,
        run_id: str,
        spec: str,
        deps: Sequence[str] = (),
        title: str | None = None,
        *,
        from_handle: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(spec, str):
            raise ValueError("task spec must be a string")
        payload_in = {
            "run_id": run_id,
            "spec": spec,
            "deps": list(deps),
            "title": title,
            "from_handle": from_handle,
        }

        def _do() -> dict[str, Any]:
            self._load_run(run_id)
            task_id = f"task-{uuid.uuid4().hex[:12]}"
            store = self._store()
            try:
                cleaned_deps = store.validate_deps(task_id, list(deps))
            except ValueError as exc:
                raise OrchestrationError(str(exc), code="invalid_deps") from exc
            start_args = {
                "parent_run_id": run_id,
                "deps": cleaned_deps,
                "prompt": spec,
                "orchestration": {
                    "run_id": run_id,
                    "task_id": task_id,
                    "title": title or "",
                    "spec": spec,
                    "from_handle": from_handle,
                },
                "autopilot": {},
            }
            store.create_run(task_id, kind="background", status="queued", host="local", start_args=start_args)
            row = store.get_run(task_id) or {}
            return {
                "task_id": task_id,
                "run_id": run_id,
                "title": title or "",
                "deps": cleaned_deps,
                "task": row,
                "raw": row,
            }

        return self._run_idempotent(request_id, "create_task", payload_in, _do)

    def _check_deps_ready(self, dep_st: dict[str, Any], target_id: str) -> None:
        if dep_st["blocked"]:
            raise OrchestrationError(
                f"{target_id!r} blocked by failed or abandoned upstream dependency",
                code="dep_blocked",
                retryable=False,
                detail=dep_st,
            )
        if not dep_st["satisfied"]:
            raise OrchestrationError(
                f"{target_id!r} has pending upstream dependencies",
                code="deps_pending",
                retryable=True,
                detail=dep_st,
            )

    def start_worker(self, spec: WorkerSpec, *, request_id: str | None = None) -> WorkerHandle:
        if spec.placement:
            raise UnsupportedRequest(
                "LocalOrchestrationExecutor does not support remote worker placement"
            )
        if spec.write_access is False and not self.supports_read_only:
            raise UnsupportedRequest(
                "LocalOrchestrationExecutor launcher does not declare read-only support; "
                "route read-only tasks through core/runner"
            )
        if self.launcher is None:
            raise OrchestrationError(
                "LocalOrchestrationExecutor requires a launcher to start workers",
                code="no_launcher",
            )
        if not spec.task_id and not (spec.prompt or "").strip():
            raise ValueError("WorkerSpec requires either task_id or a non-empty prompt")
        return self._run_idempotent(
            request_id,
            "start_worker",
            _spec_payload(spec),
            lambda: self._start_worker_impl(spec),
            encode=_handle_to_dict,
            decode=_handle_from_dict,
        )

    def _start_worker_impl(self, spec: WorkerSpec) -> WorkerHandle:

        env = spec.environment or self.environment
        wt_str = str(spec.worktree).strip() if spec.worktree is not None and str(spec.worktree).strip() else None
        store = self._store()
        nonce = uuid.uuid4().hex[:12]

        if spec.task_id:
            row = store.get_run(spec.task_id)
            if row is None:
                raise OrchestrationError(
                    f"unknown task {spec.task_id!r}",
                    code="task_not_found",
                    detail={"task_id": spec.task_id},
                )
            if row["status"] != "queued":
                raise OrchestrationError(
                    f"task {spec.task_id!r} is {row['status']}, not queued",
                    code="invalid_state",
                    dispatch_id=spec.task_id,
                )
            sa = dict(row.get("start_args") or {})
            orch = dict(sa.get("orchestration") or {})
            existing_run_id = sa.get("parent_run_id") or orch.get("run_id")
            if spec.run_id and existing_run_id and spec.run_id != existing_run_id:
                raise OrchestrationError(
                    f"task {spec.task_id!r} belongs to run {existing_run_id!r}, not {spec.run_id!r}",
                    code="run_mismatch",
                    dispatch_id=spec.task_id,
                )
            self._check_deps_ready(store.dep_status(spec.task_id), spec.task_id)
            dispatch_id = spec.task_id
            run_id = spec.run_id or existing_run_id
            if spec.prompt:
                sa["prompt"] = spec.prompt
            sa["write_access"] = bool(spec.write_access)
            orch.update({
                "run_id": run_id,
                "task_id": spec.task_id,
                "agent": spec.agent,
                "model": spec.model,
                "effort": spec.effort,
                "title": spec.title or orch.get("title") or "",
                "repo": spec.repo,
                "name": spec.name,
                "display_name": spec.display_name,
                "terminal": spec.terminal,
                "from_handle": spec.from_handle or orch.get("from_handle"),
                "retry_of": spec.retry_of,
                "timeout_ms": spec.timeout_ms,
                "keep_open": bool(spec.keep_open),
            })
            sa["orchestration"] = orch
            ap = dict(sa.get("autopilot") or {})
            ap.pop("launcher", None)
            ap.pop("resume", None)
            ap.pop("processed", None)
            ap["nonce"] = nonce
            ap["custody"] = "active"
            sa["autopilot"] = ap
            if not store.transition(
                dispatch_id,
                ["queued"],
                "running",
                host="local",
                model=spec.model or row.get("model"),
                worktree=wt_str or row.get("worktree"),
                branch=spec.base_branch or row.get("branch"),
                pid=None,
                pid_started_at=None,
                boot_time=None,
                error_code=None,
                error_detail=None,
                start_args=sa,
            ):
                raise OrchestrationError(
                    f"task {dispatch_id!r} changed state before worker start",
                    code="invalid_state",
                    dispatch_id=dispatch_id,
                )
        else:
            if spec.run_id:
                self._load_run(spec.run_id)
            dispatch_id = f"disp-{uuid.uuid4().hex[:12]}"
            run_id = spec.run_id
            try:
                cleaned_deps = store.validate_deps(dispatch_id, list(spec.deps))
            except ValueError as exc:
                raise OrchestrationError(str(exc), code="invalid_deps") from exc
            self._check_deps_ready(store.dep_status_for(cleaned_deps), dispatch_id)
            sa = {
                "parent_run_id": run_id,
                "deps": cleaned_deps,
                "prompt": spec.prompt,
                "write_access": bool(spec.write_access),
                "orchestration": {
                    "run_id": run_id,
                    "task_id": None,
                    "parent_task_id": spec.parent_task_id,
                    "agent": spec.agent,
                    "model": spec.model,
                    "effort": spec.effort,
                    "title": spec.title or "",
                    "repo": spec.repo,
                    "name": spec.name,
                    "display_name": spec.display_name,
                    "terminal": spec.terminal,
                    "from_handle": spec.from_handle,
                    "retry_of": spec.retry_of,
                    "timeout_ms": spec.timeout_ms,
                    "keep_open": bool(spec.keep_open),
                },
                "autopilot": {"nonce": nonce, "custody": "active"},
            }
            store.create_run(
                dispatch_id,
                kind="background",
                status="running",
                host="local",
                model=spec.model or None,
                worktree=wt_str,
                branch=spec.base_branch,
                start_args=sa,
            )

        try:
            launched = self.launcher(spec, dispatch_id)
        except Exception as exc:  # noqa: BLE001 - wrap launch failure cleanly
            store.transition(
                dispatch_id,
                ["running"],
                "failed",
                nonce=nonce,
                error_code="launch_failed",
                error_detail=str(exc),
            )
            raise OrchestrationError(
                f"worker launch failed for {dispatch_id!r}: {exc}",
                code="launch_failed",
                dispatch_id=dispatch_id,
            ) from exc

        pid: int | None = None
        launcher_pid: int | None = None
        extra_fields: dict[str, Any] = {}
        if isinstance(launched, int) and not isinstance(launched, bool) and launched > 0:
            pid = launched
        elif isinstance(launched, dict):
            raw_pid = launched.get("pid")
            if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0:
                pid = raw_pid
            raw_lpid = launched.get("launcher_pid")
            if isinstance(raw_lpid, int) and not isinstance(raw_lpid, bool) and raw_lpid > 0:
                launcher_pid = raw_lpid
            if isinstance(launched.get("session_id"), str) and launched["session_id"]:
                extra_fields["session_id"] = launched["session_id"]
        boot_now = liveness.boot_time(self.reader) if (pid is not None or launcher_pid is not None) else None
        if pid is not None:
            extra_fields["pid"] = pid
            extra_fields["pid_started_at"] = liveness.process_started_at(pid)
            extra_fields["boot_time"] = boot_now
        l_started = liveness.process_started_at(launcher_pid) if launcher_pid is not None else None
        if launcher_pid is not None and pid is None:
            extra_fields["boot_time"] = boot_now
        wrote = True
        if extra_fields:
            wrote = store.set_guarded(dispatch_id, nonce, **extra_fields)
        if wrote and launcher_pid is not None:
            wrote = store.merge_autopilot(
                dispatch_id, nonce, launcher={"pid": launcher_pid, "started_at": l_started}
            )

        final_row = store.get_run(dispatch_id) or {}
        final_ap = ((final_row.get("start_args") or {}).get("autopilot") or {})
        if not wrote or final_row.get("status") != "running" or final_ap.get("nonce") != nonce:
            spawned_states: dict[tuple[int, Any], str] = {}
            if pid is not None:
                spawned_states[(pid, extra_fields.get("pid_started_at"))] = liveness.process_identity(
                    pid, extra_fields.get("pid_started_at")
                )
            if launcher_pid is not None and launcher_pid != os.getpid():
                spawned_states[(launcher_pid, l_started)] = liveness.process_identity(launcher_pid, l_started)
            all_exited = True
            if spawned_states:
                _sig, _kill, _lsig, _lkill, all_exited = liveness.stop_verified_processes(
                    store, dispatch_id, spawned_states, self.stop_grace
                )
            if not all_exited or any(st == "unknown" for st in spawned_states.values()):
                cur = store.get_run(dispatch_id) or final_row
                cur_sa = dict(cur.get("start_args") or {})
                cur_ap = dict(cur_sa.get("autopilot") or {})
                if cur.get("status") == "manual" and cur_ap.get("custody") not in ("abandoned", "releasing", "released"):
                    cur_ap["custody"] = "stop_unknown"
                    if launcher_pid is not None:
                        cur_ap["launcher"] = {"pid": launcher_pid, "started_at": l_started}
                    cur_sa["autopilot"] = cur_ap
                    live_fields: dict[str, Any] = {}
                    if pid is not None and not cur.get("pid"):
                        live_fields["pid"] = pid
                        live_fields["pid_started_at"] = extra_fields.get("pid_started_at")
                        live_fields["boot_time"] = boot_now
                    elif launcher_pid is not None and not cur.get("boot_time"):
                        live_fields["boot_time"] = boot_now
                    store.set_fields_if_custody_not(
                        dispatch_id,
                        "manual",
                        ("abandoned", "releasing", "released"),
                        error_code="stop_unknown",
                        error_detail="spawned process remained live or unverifiable after concurrent state change",
                        start_args=cur_sa,
                        **live_fields,
                    )
            raise OrchestrationError(
                f"{dispatch_id} changed state before launch finished",
                code="invalid_state",
                dispatch_id=dispatch_id,
            )
        return WorkerHandle(
            dispatch_id=dispatch_id,
            run_id=run_id,
            task_id=spec.task_id,
            worktree=final_row.get("worktree") or wt_str,
            terminal=spec.terminal,
            agent=spec.agent,
            environment=env,
            placement=None,
            state="running",
            receipt_mode="started_fresh",
            next="",
            raw=final_row,
        )

    def show_worker(self, dispatch_id: str) -> WorkerStatus:
        _store, row = self._require_worker(dispatch_id, read_only=True)
        return self._row_to_status(row)

    def read_worker(self, dispatch_id: str, limit: int | None = None) -> dict[str, Any]:
        _store, row = self._require_worker(dispatch_id, read_only=True)
        status = self._row_to_status(row)
        entries: list[Any] = []
        sa = row.get("start_args") if isinstance(row.get("start_args"), dict) else {}
        tpath = row.get("transcript_path") or sa.get("log_path")
        if isinstance(tpath, str) and tpath.strip():
            p = Path(tpath)
            if p.is_file() and not p.is_symlink():
                try:
                    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                        if not line.strip():
                            continue
                        try:
                            entries.append(json.loads(line))
                        except ValueError:
                            entries.append({"text": line})
                except OSError:
                    pass
        try:
            inbox_msgs = wake.queued_inbox_messages(self.state_root, dispatch_id)
        except OSError as exc:
            raise OrchestrationError(str(exc), code="security", dispatch_id=dispatch_id) from exc
        for msg_path, msg_text in inbox_msgs:
            entries.append({"source": "inbox", "file": msg_path.name, "text": msg_text})
        if not entries and isinstance(row.get("steps"), list):
            entries.extend(row["steps"])
        if limit is not None:
            entries = entries[-limit:] if limit > 0 else []
        text_parts = []
        for item in entries:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                text_parts.append(item["text"])
            elif isinstance(item, dict) and isinstance(item.get("detail"), str):
                text_parts.append(item["detail"])
            elif isinstance(item, str):
                text_parts.append(item)
        return {
            "dispatch_id": dispatch_id,
            "source": "local",
            "entries": entries,
            "text": "\n".join(text_parts),
            "next_cursor": None,
            "status": {
                "state": status.state,
                "liveness": status.liveness,
                "terminal_state": status.terminal_state,
            },
            "raw": row,
        }

    def list_workers(self, run_id: str | None = None) -> list[WorkerStatus]:
        db = self._db_path()
        if not db.is_file():
            return []
        store = self._store(read_only=True)
        rows = store.list_runs(limit=10000)
        out: list[WorkerStatus] = []
        for row in rows:
            sa = row.get("start_args") if isinstance(row.get("start_args"), dict) else {}
            orch = sa.get("orchestration") if isinstance(sa.get("orchestration"), dict) else {}
            row_run_id = sa.get("parent_run_id") or orch.get("run_id")
            if run_id is not None and row_run_id != run_id:
                continue
            out.append(self._row_to_status(row))
        return out

    def send_message(
        self,
        dispatch_id: str,
        subject: str,
        body: str,
        interrupt: bool = False,
        *,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        if interrupt:
            raise UnsupportedRequest(
                "LocalOrchestrationExecutor does not support interrupting a live worker"
            )
        if not isinstance(body, str) or not body.strip():
            raise ValueError("message body must be non-empty")
        payload_in = {
            "dispatch_id": dispatch_id,
            "subject": subject,
            "body": body,
            "interrupt": bool(interrupt),
        }
        return self._run_idempotent(
            request_id,
            "send_message",
            payload_in,
            lambda: self._send_message_impl(dispatch_id, subject, body),
        )

    def _send_message_impl(
        self,
        dispatch_id: str,
        subject: str,
        body: str,
    ) -> dict[str, Any]:
        store, row = self._require_worker(dispatch_id)
        sa = dict(row.get("start_args") or {})
        ap = dict(sa.get("autopilot") or {})
        custody = ap.get("custody")
        if custody in ("stopped", "stop_unknown", "abandoned", "releasing", "released"):
            raise OrchestrationError(
                f"{dispatch_id} is {custody}; cannot send message",
                code="invalid_custody",
                dispatch_id=dispatch_id,
            )
        status_now = row["status"]
        if status_now == "failed":
            raise OrchestrationError(
                f"{dispatch_id} is failed; cannot send message",
                code="worker_failed",
                dispatch_id=dispatch_id,
            )
        if status_now == "waiting" and row.get("wait_reason") == "human":
            raise OrchestrationError(
                f"{dispatch_id} is waiting on a human; answer its HITL item instead",
                code="waiting_on_human",
                dispatch_id=dispatch_id,
            )
        if status_now in ("done", "ready"):
            if self._row_liveness(row) != "exited":
                raise OrchestrationError(
                    f"{dispatch_id} process is live or unverifiable; cannot send follow-up",
                    code="live_or_unverifiable",
                    dispatch_id=dispatch_id,
                )
            if status_now == "done" and (not (row.get("session_id") or sa.get("session_id")) or not row.get("worktree")):
                raise OrchestrationError(
                    f"{dispatch_id} is done without a resumable session/worktree",
                    code="not_resumable",
                    dispatch_id=dispatch_id,
                )

        text = f"[{subject.strip()}]\n{body}" if isinstance(subject, str) and subject.strip() else body
        adopted = {str(p) for p in (ap.get("delivering") or [])} if row.get("pid") else set()
        ts_ns = time.time_ns()
        try:
            msg_path, key, duplicate = wake.write_inbox_message(
                self.state_root,
                dispatch_id,
                text,
                deduplicate=True,
                adopted=adopted,
                timestamp_ns=ts_ns,
            )
        except OSError as exc:
            raise OrchestrationError(str(exc), code="security", dispatch_id=dispatch_id) from exc

        def _rollback_msg() -> None:
            if not duplicate:
                try:
                    msg_path.unlink()
                except OSError:
                    pass

        receipt_mode = "queued"
        if status_now == "done":
            prompt_file = self._orch_dir() / "prompts" / f"{_safe_file_stem(dispatch_id)}-followup-{ts_ns}.md"
            try:
                msgs = wake.queued_inbox_messages(self.state_root, dispatch_id)
                _write_text_atomic(prompt_file, "\n\n".join(t for _p, t in msgs), root=self.state_root)
                ap["follow_up"] = True
                ap["follow_up_count"] = int(ap.get("follow_up_count") or 0) + 1
                ap.pop("processed", None)
                ap.pop("hold_messages", None)
                ap.pop("save", None)
                ap.pop("cleaned", None)
                ap["resume"] = {
                    "prompt_file": str(prompt_file),
                    "reason": "follow_up",
                    "messages": [str(p) for p, _t in msgs],
                }
                sa["autopilot"] = ap
                if not store.transition(
                    dispatch_id,
                    ["done"],
                    "queued",
                    wait_reason=None,
                    resume_after=None,
                    error_code=None,
                    error_detail=None,
                    retryable=False,
                    start_args=sa,
                    exclude_custody=("stopped", "stop_unknown", "abandoned", "releasing", "released"),
                ):
                    raise OrchestrationError(
                        f"{dispatch_id} changed state while queuing follow-up",
                        code="invalid_state",
                        dispatch_id=dispatch_id,
                    )
            except BaseException:
                _rollback_msg()
                try:
                    prompt_file.unlink()
                except OSError:
                    pass
                raise
            receipt_mode = "follow_up"
        elif status_now == "ready":
            if not store.mark_ready_follow_up(dispatch_id):
                _rollback_msg()
                raise OrchestrationError(
                    f"{dispatch_id} changed state while queuing follow-up",
                    code="invalid_state",
                    dispatch_id=dispatch_id,
                )
            receipt_mode = "follow_up"

        row_run_id = sa.get("parent_run_id") or (sa.get("orchestration") or {}).get("run_id")
        return {
            "message_id": f"msg-{key}-{ts_ns}",
            "dispatch_id": dispatch_id,
            "run_id": row_run_id,
            "receipt_mode": receipt_mode,
            "next": "",
            "raw": {
                "path": str(msg_path),
                "key": key,
                "subject": subject,
                "duplicate": duplicate,
            },
        }

    def check_mailbox(
        self,
        run_id: str | None = None,
        wait: bool = False,
        peek: bool = False,
        *,
        timeout_ms: int = 500,
    ) -> list[MailboxEvent]:
        mailbox_dir = self._mailbox_dir()
        _check_symlinks(self.state_root, mailbox_dir)
        if not wait and not mailbox_dir.is_dir():
            return []
        deadline = time.monotonic() + (max(0, int(timeout_ms)) / 1000.0 if wait else 0.0)
        while True:
            events: list[MailboxEvent] = []
            with self._mailbox_lock() as d:
                files = sorted(p for p in d.glob("*.json") if not p.name.startswith("."))
                consumed: list[Path] = []
                for p in files:
                    if p.is_symlink() or not p.is_file():
                        continue
                    try:
                        data = json.loads(p.read_text(encoding="utf-8"))
                        if not isinstance(data, dict):
                            continue
                        raw_payload = data.get("payload")
                        if raw_payload is not None and not isinstance(raw_payload, dict):
                            continue
                        payload = dict(raw_payload) if raw_payload is not None else {}
                        if run_id is not None and data.get("run_id") != run_id:
                            continue
                        event = MailboxEvent(
                            event_id=str(data.get("event_id") or ""),
                            event_type=str(data.get("event_type") or ""),
                            run_id=data.get("run_id"),
                            task_id=data.get("task_id"),
                            dispatch_id=data.get("dispatch_id"),
                            subject=str(data.get("subject") or ""),
                            body=str(data.get("body") or ""),
                            outcome=str(data.get("outcome") or ""),
                            sender=str(data.get("sender") or ""),
                            created_at=str(data.get("created_at") or ""),
                            payload=payload,
                            raw=data,
                        )
                    except (OSError, ValueError, TypeError):
                        continue
                    events.append(event)
                    if not peek:
                        consumed.append(p)
                for p in consumed:
                    try:
                        p.unlink()
                    except OSError:
                        pass
            if events or not wait or time.monotonic() >= deadline:
                return events
            time.sleep(0.02)

    def stop_worker(self, dispatch_id: str, *, request_id: str | None = None) -> WorkerStatus:
        return self._run_idempotent(
            request_id,
            "stop_worker",
            {"dispatch_id": dispatch_id},
            lambda: self._stop_worker_impl(dispatch_id),
            encode=_status_to_dict,
            decode=_status_from_dict,
        )

    def _stop_worker_impl(self, dispatch_id: str) -> WorkerStatus:
        store, row = self._require_worker(dispatch_id)
        sa = dict(row.get("start_args") or {})
        ap = dict(sa.get("autopilot") or {})
        custody = ap.get("custody")
        retrying_stop_unknown = row["status"] == "manual" and custody == "stop_unknown"
        if row["status"] != "running" and not retrying_stop_unknown:
            return self._row_to_status(row)

        states = {(p, t): liveness.process_identity(p, t) for p, t in liveness.recorded_agent_pids(row)}
        launcher = ap.get("launcher") if isinstance(ap.get("launcher"), dict) else {}
        l_pid = launcher.get("pid")
        l_started = launcher.get("started_at")
        l_has_other_pid = bool(l_pid and int(l_pid) != os.getpid())
        l_state = liveness.process_identity(int(l_pid), l_started) if l_has_other_pid else None
        if (retrying_stop_unknown and not states and not l_has_other_pid) or any(
            st == "unknown" for st in states.values()
        ) or l_state == "unknown":
            store.merge_autopilot(dispatch_id, ap.get("nonce"), custody="stop_unknown")
            fresh = store.get_run(dispatch_id) or row
            return self._row_to_status(fresh)

        if not retrying_stop_unknown:
            ap["processed"] = "manual"
            ap["custody"] = "stopped"
            ap["stopped_at"] = _now_iso()
            sa["autopilot"] = ap
            if not store.transition(
                dispatch_id,
                ["running"],
                "manual",
                error_code="stopped",
                error_detail="stopped by stop_worker",
                wait_reason=None,
                resume_after=None,
                start_args=sa,
            ):
                fresh = store.get_run(dispatch_id) or row
                return self._row_to_status(fresh)

        _sig, _kill, _lsig, _lkill, all_exited = liveness.stop_verified_processes(
            store, dispatch_id, states, self.stop_grace
        )
        if not all_exited:
            fresh = store.get_run(dispatch_id) or row
            fresh_sa = dict(fresh.get("start_args") or {})
            fresh_ap = dict(fresh_sa.get("autopilot") or {})
            if fresh.get("status") == "manual" and fresh_ap.get("custody") not in ("abandoned", "releasing", "released"):
                fresh_ap["custody"] = "stop_unknown"
                fresh_sa["autopilot"] = fresh_ap
                store.set_fields_if_custody_not(
                    dispatch_id,
                    "manual",
                    ("abandoned", "releasing", "released"),
                    error_code="stop_unknown",
                    error_detail="process remained live after stop signal",
                    start_args=fresh_sa,
                )
            return self._row_to_status(store.get_run(dispatch_id) or fresh)

        if retrying_stop_unknown:
            fresh = store.get_run(dispatch_id) or row
            fresh_sa = dict(fresh.get("start_args") or {})
            fresh_ap = dict(fresh_sa.get("autopilot") or {})
            if fresh.get("status") == "manual" and fresh_ap.get("custody") not in ("abandoned", "releasing", "released"):
                fresh_ap["processed"] = "manual"
                fresh_ap["custody"] = "stopped"
                fresh_ap["stopped_at"] = fresh_ap.get("stopped_at") or _now_iso()
                fresh_sa["autopilot"] = fresh_ap
                store.set_fields_if_custody_not(
                    dispatch_id,
                    "manual",
                    ("abandoned", "releasing", "released"),
                    error_code="stopped",
                    error_detail="stopped by stop_worker",
                    start_args=fresh_sa,
                )
            return self._row_to_status(store.get_run(dispatch_id) or fresh)

        fresh = store.get_run(dispatch_id) or row
        return self._row_to_status(fresh)

    def abandon_worker(self, dispatch_id: str, *, request_id: str | None = None) -> WorkerStatus:
        return self._run_idempotent(
            request_id,
            "abandon_worker",
            {"dispatch_id": dispatch_id},
            lambda: self._abandon_worker_impl(dispatch_id),
            encode=_status_to_dict,
            decode=_status_from_dict,
        )

    def _abandon_worker_impl(self, dispatch_id: str) -> WorkerStatus:
        store, row = self._require_worker(dispatch_id)
        sa = dict(row.get("start_args") or {})
        ap = dict(sa.get("autopilot") or {})
        custody = ap.get("custody")
        if custody in ("releasing", "released") or row["status"] in ("done", "ready", "failed"):
            raise OrchestrationError(
                f"{dispatch_id} is {custody or row['status']}; cannot abandon a finished or released worker",
                code="invalid_state",
                dispatch_id=dispatch_id,
            )
        if custody == "abandoned" and row["status"] == "manual":
            return self._row_to_status(row, override_liveness="unverifiable")

        prev = row["status"]
        ap["custody"] = "abandoned"
        ap["abandoned_at"] = _now_iso()
        ap["processed"] = "manual"
        sa["autopilot"] = ap
        if prev == "waiting":
            ok = store.mark_manual(
                dispatch_id,
                "waiting",
                wait_reason=None,
                resume_after=None,
                error_code="abandoned",
                error_detail="abandoned",
                start_args=sa,
                exclude_custody=("releasing", "released"),
            )
        else:
            ok = store.transition(
                dispatch_id,
                [prev],
                "manual",
                wait_reason=None,
                resume_after=None,
                error_code="abandoned",
                error_detail="abandoned",
                start_args=sa,
                exclude_custody=("releasing", "released"),
            )
        if not ok:
            raise OrchestrationError(
                f"{dispatch_id} changed state while abandoning",
                code="invalid_state",
                dispatch_id=dispatch_id,
            )
        fresh = store.get_run(dispatch_id) or row
        return self._row_to_status(fresh, override_liveness="unverifiable")

    def release_worker(self, dispatch_id: str, *, request_id: str | None = None) -> WorkerStatus:
        return self._run_idempotent(
            request_id,
            "release_worker",
            {"dispatch_id": dispatch_id},
            lambda: self._release_worker_impl(dispatch_id),
            encode=_status_to_dict,
            decode=_status_from_dict,
        )

    def _release_worker_impl(self, dispatch_id: str) -> WorkerStatus:
        store, row = self._require_worker(dispatch_id)
        sa = dict(row.get("start_args") or {})
        ap = dict(sa.get("autopilot") or {})
        prev_custody = ap.get("custody")
        if prev_custody == "released":
            return self._row_to_status(row)
        if prev_custody == "releasing":
            raise OrchestrationError(
                f"{dispatch_id} is already releasing",
                code="releasing",
                dispatch_id=dispatch_id,
            )

        if liveness.row_liveness(row, reader=self.reader, check_boot=True) != "exited":
            raise OrchestrationError(
                f"{dispatch_id} cannot be released: live_or_unverifiable",
                code="live_or_unverifiable",
                dispatch_id=dispatch_id,
            )

        expected_status = row["status"]
        if expected_status in ("queued", "running", "waiting", "interrupted"):
            raise OrchestrationError(
                f"{dispatch_id} is {expected_status}; only finished, settled, or abandoned workers can be released",
                code="not_settled",
                dispatch_id=dispatch_id,
            )
        if ap.get("item") and expected_status == "ready" and ap.get("processed") != "ready":
            raise OrchestrationError(
                f"{dispatch_id} has an unprocessed ready item; settle or process before release",
                code="ready_unprocessed",
                dispatch_id=dispatch_id,
            )

        if not store.claim_release(dispatch_id, expected_status):
            fresh = store.get_run(dispatch_id) or {}
            fresh_custody = ((fresh.get("start_args") or {}).get("autopilot") or {}).get("custody")
            if fresh_custody == "released":
                return self._row_to_status(fresh)
            raise OrchestrationError(
                f"{dispatch_id} changed state while claiming release",
                code="invalid_state",
                dispatch_id=dispatch_id,
            )

        try:
            err_code = worktree_state.verify_worktrees_clean(row, ap)
            if err_code is not None:
                raise OrchestrationError(
                    f"{dispatch_id}: worktree verification failed ({err_code})",
                    code=err_code,
                    dispatch_id=dispatch_id,
                )
            ap["custody"] = "released"
            ap["released_at"] = _now_iso()
            ap["phase"] = "settled"
            if not ap.get("item"):
                ap["processed"] = expected_status
            sa["autopilot"] = ap
            if not store.finish_release(dispatch_id, expected_status, sa):
                raise OrchestrationError(
                    f"{dispatch_id} changed state while finalizing release",
                    code="invalid_state",
                    dispatch_id=dispatch_id,
                )
        except Exception:
            store.revert_release(dispatch_id, expected_status, prev_custody)
            raise

        fresh = store.get_run(dispatch_id) or row
        return self._row_to_status(fresh)
