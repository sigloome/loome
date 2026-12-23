"""Three-layer thin seam between loome governance and Orca orchestration (stdlib only).

Boundary:
- Orca owns: machine concurrency/resources, account/quota/preflight backoff, worktree
  creation/isolation (`new-top-level` / `new-child`), and worker runtime lifecycle.
- Loome owns: governance inputs (work items, decisions, acceptance criteria, hooks),
  observed git artifact verification, read-only independent review (via `core/runner`),
  and HITL/delivery write-back.
- Zero runtime state mirroring: nothing here imports `admission`, `slots`, `slot_sizing`,
  `run_store`, `scheduling`, `quota_runs`, or `env_health`.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Sequence

_REPO_ROOT = Path(__file__).resolve().parents[3]
if (_REPO_ROOT / "core").is_dir() and str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from core.orchestration.port import (  # noqa: E402
    OrchestrationError,
    OrchestrationExecutor,
    UnsupportedRequest,
    WorkerSpec,
)

if __package__:
    from .executor import OrcaOrchestrationExecutor  # noqa: E402
else:
    from adapters.orca.orchestration.executor import OrcaOrchestrationExecutor  # noqa: E402

DEFAULT_GUARDRAILS = (
    "Do not run `git push` or merge to `main` without explicit authorization.",
    "Rely on loome repository hooks (`commit-gate`, `rm-guard`, `secret-guard`) when committing or cleaning up.",
    "Report completion via `orca orchestration send --type worker_done --outcome succeeded` (or `failed` if blocked).",
)


@dataclass(frozen=True)
class DispatchPointer:
    """Lightweight handle returned by `dispatch_item` (no `runs.db` mirroring)."""

    item_ref: str
    run_id: str | None
    task_id: str | None
    dispatch_id: str
    worktree: str | None = None
    spec_path: Path | None = None
    agent: str = ""
    on_server: str | None = None
    from_handle: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if self.spec_path is not None:
            data["spec_path"] = str(self.spec_path)
        return data


@dataclass(frozen=True)
class HandoffOutcome:
    """Structured worker and observed-git outcome returned by `collect_outcome`."""

    dispatch_id: str
    liveness: str
    state: str = ""
    stage: str = ""
    failure_reason: str = ""
    worktree_path: str | None = None
    run_id: str | None = None
    task_id: str | None = None
    item_ref: str | None = None
    terminal_state: str = ""
    next: str = ""
    transcript_tail: str = ""
    transcript_entries: list[dict[str, Any]] = field(default_factory=list)
    observed_git: dict[str, Any] | None = None
    raw_status: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _slug(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", text.strip()).strip("-")
    return cleaned[:48] or "item"


def render_spec_markdown(
    *,
    item_ref: str,
    objective: str,
    repo: str,
    decisions: Sequence[str] = (),
    acceptance: Sequence[str] = (),
    constraints: Sequence[str] = (),
) -> str:
    """Render a self-contained Markdown dispatch spec carrying loome governance context."""
    lines = [
        f"# {item_ref}: {objective}",
        "",
        "## Governance Context",
        f"- **Item**: `{item_ref}`",
        f"- **Target Repo**: `{repo}`",
        "",
        "## Objective",
        objective.strip(),
        "",
        "## Relevant Decisions",
    ]
    if decisions:
        lines.extend(f"- {d}" for d in decisions)
    else:
        lines.append("- (none)")

    lines.extend(["", "## Acceptance Criteria"])
    if acceptance:
        lines.extend(f"- [ ] {a}" for a in acceptance)
    else:
        lines.append("- [ ] Satisfy the objective and add/run relevant tests.")

    lines.extend(["", "## Guardrails & Constraints"])
    for guard in DEFAULT_GUARDRAILS:
        lines.append(f"- {guard}")
    for extra in constraints:
        lines.append(f"- {extra}")
    lines.append("")
    return "\n".join(lines)


def _write_spec_file(item_ref: str, content: str, spec_dir: Path | str | None) -> Path:
    if spec_dir is not None:
        base = Path(spec_dir)
        base.mkdir(parents=True, exist_ok=True)
        path = base / f"{_slug(item_ref)}.md"
    else:
        tmpdir = Path(tempfile.mkdtemp(prefix="loome-orca-spec-"))
        path = tmpdir / f"{_slug(item_ref)}.md"
    path.write_text(content, encoding="utf-8")
    return path


def _resolve_agent(executor: OrchestrationExecutor, agent: str | None) -> str:
    if agent and agent.strip():
        return agent.strip()
    pre = executor.preflight()
    if not pre.ok:
        raise OrchestrationError(
            f"orchestration preflight failed: {pre.cause or 'unavailable'}",
            code=pre.cause or "preflight_failed",
            retryable=(pre.kind == "transient"),
            detail=pre.detail,
        )
    default_agent = pre.detail.get("default_agent") if isinstance(pre.detail, dict) else None
    if isinstance(default_agent, str) and default_agent.strip():
        return default_agent.strip()
    if pre.installed_agents:
        return pre.installed_agents[0]
    raise UnsupportedRequest("No installed agent available for orchestration worker-start")


def dispatch_item(
    executor: OrchestrationExecutor,
    *,
    item_ref: str,
    objective: str,
    repo: str,
    decisions: Sequence[str] = (),
    acceptance: Sequence[str] = (),
    constraints: Sequence[str] = (),
    deps: Sequence[str] = (),
    run_id: str | None = None,
    worktree_mode: str = "new-top-level",
    name: str | None = None,
    agent: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    on_server: str | None = None,
    keep_open: bool = False,
    base_branch: str | None = None,
    setup: str | None = None,
    spec_dir: Path | str | None = None,
    write_access: bool = True,
    timeout_ms: int | None = None,
    from_handle: str | None = None,
    ensure_coordinator: bool = False,
    coordinator_worktree: Path | str | None = None,
    cleanup_on_start_failure: bool = True,
) -> DispatchPointer:
    """Write a governance spec file and delegate run/task/worktree/worker creation to Orca."""
    if write_access is False:
        raise UnsupportedRequest(
            "Orca worker-start cannot enforce read_only_tools; route read-only reviews through core/runner"
        )

    effective_from = from_handle.strip() if isinstance(from_handle, str) and from_handle.strip() else None
    if not effective_from:
        effective_from = getattr(executor, "from_handle", None)
    if not effective_from and ensure_coordinator and hasattr(executor, "ensure_coordinator_terminal"):
        effective_from = executor.ensure_coordinator_terminal(coordinator_worktree)

    effective_agent = _resolve_agent(executor, agent)
    spec_text = render_spec_markdown(
        item_ref=item_ref,
        objective=objective,
        repo=repo,
        decisions=decisions,
        acceptance=acceptance,
        constraints=constraints,
    )
    spec_path = _write_spec_file(item_ref, spec_text, spec_dir)

    active_run_id = run_id
    if not active_run_id:
        run_kwargs: dict[str, Any] = {}
        if effective_from:
            run_kwargs["from_handle"] = effective_from
        active_run_id = executor.create_run(f"{item_ref}: {objective}", **run_kwargs)["run_id"]

    task_id: str | None = None
    if deps:
        task_kwargs: dict[str, Any] = {"deps": tuple(deps), "title": item_ref}
        if effective_from:
            task_kwargs["from_handle"] = effective_from
        created_task = executor.create_task(active_run_id, spec_text, **task_kwargs)
        task_id = created_task["task_id"]

    worker_spec = WorkerSpec(
        prompt="" if task_id else spec_text,
        task_id=task_id,
        run_id=active_run_id,
        title=None if task_id else item_ref,
        agent=effective_agent,
        model=model or "",
        effort=effort or "",
        worktree=worktree_mode,
        repo=repo,
        base_branch=base_branch,
        name=name,
        display_name=item_ref,
        placement=on_server,
        keep_open=keep_open,
        write_access=write_access,
        setup=setup,
        from_handle=effective_from,
        timeout_ms=timeout_ms,
    )
    try:
        handle = executor.start_worker(worker_spec)
    except OrchestrationError as exc:
        if (
            cleanup_on_start_failure
            and on_server is None
            and exc.detail.get("state") == "failed"
            and (exc.dispatch_id or exc.residual_resources)
            and hasattr(executor, "cleanup_residual_resources")
        ):
            exc.detail["cleanup"] = executor.cleanup_residual_resources(
                exc.dispatch_id,
                exc.residual_resources,
            )
        raise

    return DispatchPointer(
        item_ref=item_ref,
        run_id=handle.run_id or active_run_id,
        task_id=handle.task_id or task_id,
        dispatch_id=handle.dispatch_id,
        worktree=handle.worktree,
        spec_path=spec_path,
        agent=effective_agent,
        on_server=on_server,
        from_handle=effective_from,
    )


_SAFE_GIT_ARGS = (
    "-c", "core.fsmonitor=false",
    "-c", "core.hooksPath=/dev/null",
    "-c", "diff.external=",
    "-c", "core.pager=cat",
)


def _git_out(wt: Path, *args: str) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", *_SAFE_GIT_ARGS, "-C", str(wt), *args],
            capture_output=True,
            text=True,
            timeout=15,
            stdin=subprocess.DEVNULL,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return 1, "", str(exc)
    return proc.returncode, proc.stdout.rstrip("\r\n"), proc.stderr.strip()


def observe_git(worktree_path: Path | str, *, base_ref: str | None = None) -> dict[str, Any] | None:
    """Inspect real git repository state in `worktree_path` without trusting worker prose."""
    wt = Path(worktree_path)
    if not wt.is_dir():
        return None
    rc_top, _, _ = _git_out(wt, "rev-parse", "--is-inside-work-tree")
    if rc_top != 0:
        return None

    _, head_raw, _ = _git_out(wt, "rev-parse", "HEAD")
    _, branch_raw, _ = _git_out(wt, "rev-parse", "--abbrev-ref", "HEAD")
    _, porcelain_raw, _ = _git_out(wt, "status", "--porcelain")
    dirty_files = [line for line in porcelain_raw.splitlines() if line.strip()]

    commits_ahead: int | None = None
    base_error: str | None = None
    if base_ref is not None:
        if not isinstance(base_ref, str) or not base_ref.strip() or base_ref.lstrip().startswith("-"):
            base_error = f"invalid base_ref {base_ref!r}"
        else:
            rc_cnt, cnt_out, cnt_err = _git_out(wt, "rev-list", "--count", f"{base_ref}..HEAD")
            cnt_text = cnt_out.strip()
            if rc_cnt == 0 and cnt_text.isdigit():
                commits_ahead = int(cnt_text)
            else:
                base_error = cnt_err or f"unresolvable base_ref {base_ref!r}"

    out: dict[str, Any] = {
        "path": str(wt),
        "head": head_raw.strip(),
        "branch": branch_raw.strip(),
        "dirty": bool(dirty_files),
        "status_porcelain": dirty_files,
        "commits_ahead": commits_ahead,
        "base_ref": base_ref,
    }
    if base_error:
        out["base_ref_error"] = base_error
    return out


def collect_outcome(
    executor: OrchestrationExecutor,
    pointer_or_dispatch_id: DispatchPointer | str,
    *,
    worktree_path: Path | str | None = None,
    base_ref: str | None = None,
    read_limit: int = 80,
) -> HandoffOutcome:
    """Query Orca worker status/transcript and verify local git artifacts when present."""
    if isinstance(pointer_or_dispatch_id, DispatchPointer):
        dispatch_id = pointer_or_dispatch_id.dispatch_id
        pointer_wt = pointer_or_dispatch_id.worktree
        item_ref = pointer_or_dispatch_id.item_ref
        pointer_run_id = pointer_or_dispatch_id.run_id
        pointer_task_id = pointer_or_dispatch_id.task_id
    else:
        dispatch_id = str(pointer_or_dispatch_id)
        pointer_wt = None
        item_ref = None
        pointer_run_id = None
        pointer_task_id = None

    status = executor.show_worker(dispatch_id)
    read_res = executor.read_worker(dispatch_id, limit=read_limit)

    resolved_wt = (
        str(worktree_path)
        if worktree_path is not None
        else (status.worktree or pointer_wt)
    )
    observed = observe_git(resolved_wt, base_ref=base_ref) if resolved_wt else None

    failure_reason = status.error_code
    if not failure_reason and status.state.lower() in ("failed", "stopped") and status.stop_reason:
        failure_reason = status.stop_reason

    return HandoffOutcome(
        dispatch_id=status.dispatch_id or dispatch_id,
        liveness=status.liveness,
        state=status.state,
        stage=status.stage,
        failure_reason=failure_reason,
        worktree_path=resolved_wt,
        run_id=status.run_id or pointer_run_id,
        task_id=status.task_id or pointer_task_id,
        item_ref=item_ref,
        terminal_state=status.terminal_state,
        next=status.next,
        transcript_tail=str(read_res.get("text") or ""),
        transcript_entries=list(read_res.get("entries") or []),
        observed_git=observed,
        raw_status=status.raw,
    )


def request_rework(
    executor: OrchestrationExecutor,
    dispatch_id: DispatchPointer | str,
    *,
    feedback: str,
    subject: str = "Rework requested",
    interrupt: bool = False,
) -> dict[str, Any]:
    """Send rework feedback to a running or settled worker dispatch via Orca mail."""
    did = dispatch_id.dispatch_id if isinstance(dispatch_id, DispatchPointer) else str(dispatch_id)
    return executor.send_message(did, subject, feedback, interrupt=interrupt)


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="orca-orchestration-seam")
    p.add_argument("--orca-bin", help="Override Orca CLI binary path")
    p.add_argument("--environment", default="local", help="Orca environment selector (default: local)")
    p.add_argument("--from", dest="from_handle", default=None, help="Coordinator sender terminal/session handle")
    from_parent = argparse.ArgumentParser(add_help=False)
    from_parent.add_argument(
        "--from",
        dest="from_handle",
        default=argparse.SUPPRESS,
        help="Coordinator sender terminal/session handle",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    pf = sub.add_parser("preflight", parents=[from_parent])
    pf.add_argument("--agent")

    ec = sub.add_parser("ensure-coordinator", parents=[from_parent])
    ec.add_argument("--worktree")
    ec.add_argument("--title", default="loome-coordinator")

    dp = sub.add_parser("dispatch", parents=[from_parent])
    dp.add_argument("--item-ref", required=True)
    dp.add_argument("--objective", required=True)
    dp.add_argument("--repo", required=True)
    dp.add_argument("--decision", action="append", default=[])
    dp.add_argument("--acceptance", action="append", default=[])
    dp.add_argument("--constraint", action="append", default=[])
    dp.add_argument("--dep", action="append", default=[])
    dp.add_argument("--run-id")
    dp.add_argument("--worktree-mode", default="new-top-level")
    dp.add_argument("--name")
    dp.add_argument("--agent")
    dp.add_argument("--model")
    dp.add_argument("--effort")
    dp.add_argument("--on", dest="on_server")
    dp.add_argument("--keep-open", action="store_true")
    dp.add_argument("--base-branch")
    dp.add_argument("--setup")
    dp.add_argument("--spec-dir")
    dp.add_argument("--timeout-ms", type=int)
    dp.add_argument("--ensure-coordinator", action="store_true")
    dp.add_argument("--coordinator-worktree")
    dp.add_argument("--no-cleanup-on-start-failure", action="store_true")
    dp.add_argument("--read-only", action="store_true", help="Sets write_access=False (refused safely)")

    cl = sub.add_parser("collect", parents=[from_parent])
    cl.add_argument("--dispatch-id", required=True)
    cl.add_argument("--worktree-path")
    cl.add_argument("--base-ref", default=None)
    cl.add_argument("--read-limit", type=int, default=80)

    rw = sub.add_parser("rework", parents=[from_parent])
    rw.add_argument("--dispatch-id", required=True)
    rw.add_argument("--feedback", required=True)
    rw.add_argument("--subject", default="Rework requested")
    rw.add_argument("--interrupt", action="store_true")

    for act in ("stop", "abandon", "release"):
        sp = sub.add_parser(act, parents=[from_parent])
        sp.add_argument("--dispatch-id", required=True)

    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    exec_impl = OrcaOrchestrationExecutor(
        orca_bin=args.orca_bin,
        environment=args.environment,
        from_handle=args.from_handle,
    )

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
            "detail": pre.detail,
        }))
        return 0 if pre.ok else 1

    try:
        if args.cmd == "ensure-coordinator":
            handle = exec_impl.ensure_coordinator_terminal(args.worktree, title=args.title)
            print(json.dumps({"ok": True, "handle": handle}))
            return 0

        if args.cmd == "dispatch":
            ptr = dispatch_item(
                exec_impl,
                item_ref=args.item_ref,
                objective=args.objective,
                repo=args.repo,
                decisions=args.decision,
                acceptance=args.acceptance,
                constraints=args.constraint,
                deps=args.dep,
                run_id=args.run_id,
                worktree_mode=args.worktree_mode,
                name=args.name,
                agent=args.agent,
                model=args.model,
                effort=args.effort,
                on_server=args.on_server,
                keep_open=args.keep_open,
                base_branch=args.base_branch,
                setup=args.setup,
                spec_dir=args.spec_dir,
                write_access=not args.read_only,
                timeout_ms=args.timeout_ms,
                from_handle=args.from_handle,
                ensure_coordinator=args.ensure_coordinator,
                coordinator_worktree=args.coordinator_worktree,
                cleanup_on_start_failure=not args.no_cleanup_on_start_failure,
            )
            print(json.dumps({"ok": True, **ptr.to_dict()}))
            return 0

        if args.cmd == "collect":
            out = collect_outcome(
                exec_impl,
                args.dispatch_id,
                worktree_path=args.worktree_path,
                base_ref=args.base_ref,
                read_limit=args.read_limit,
            )
            print(json.dumps({"ok": True, **out.to_dict()}))
            return 0

        if args.cmd == "rework":
            res = request_rework(
                exec_impl,
                args.dispatch_id,
                feedback=args.feedback,
                subject=args.subject,
                interrupt=args.interrupt,
            )
            print(json.dumps({"ok": True, **res}))
            return 0

        if args.cmd == "stop":
            st = exec_impl.stop_worker(args.dispatch_id)
        elif args.cmd == "abandon":
            st = exec_impl.abandon_worker(args.dispatch_id)
        else:
            st = exec_impl.release_worker(args.dispatch_id)
        print(json.dumps({"ok": True, **asdict(st)}))
        return 0
    except (UnsupportedRequest, OrchestrationError, ValueError) as exc:
        code = getattr(exc, "code", type(exc).__name__)
        print(json.dumps({"ok": False, "error_code": code, "error": str(exc)}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
