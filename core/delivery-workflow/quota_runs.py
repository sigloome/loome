"""Quota snapshot, scheduled runs and auto-continue (IN-3fbe9580, subtask S6).

Standard library only. State lives under the state root: `scheduling/quota.json` (snapshot),
`scheduling/.lock` (claims and snapshot writes) and `workflow/runs.db` (the run table).
Design: docs/design/quota-balancing.md. Functions take the state root, config and clock as
inputs; `dispatch` maps the `quota` and `run` CLI commands onto them.
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import os
import inspect
import random
import signal
import subprocess
import uuid
from pathlib import Path

import leases
import scheduling
from core.runner.port import RunnerRequest, RunnerResult
from core.runner.quota import discover_readers_with_errors
from core.runner.registry import discover_runners
from core.workflow.run_store import RunStore

LOOME_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_TIMEOUT = 3600
WRITE_TASK_TYPES = frozenset({"implement", "chore"})  # task types whose runs may edit files
RESUME_PROMPT = ("You stopped because of a usage limit. Run `git status`, then continue "
                 "from the step where you stopped.")


class QuotaRunsError(ValueError):
    """`code` is "usage" (bad input) or "invalid" (bad state)."""

    def __init__(self, message, code="invalid", **extra):
        super().__init__(message)
        self.code = code
        self.extra = extra


def _usage(message) -> QuotaRunsError:
    return QuotaRunsError(message, "usage")


def utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _clock(now: datetime.datetime | None) -> datetime.datetime:
    return scheduling.as_utc(now)


def iso(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def adapters_root() -> Path:
    return scheduling.adapters_root()


def sched_dir(state_root: Path) -> Path:
    return state_root / "scheduling"


def snapshot_path(state_root: Path) -> Path:
    return sched_dir(state_root) / "quota.json"


def db_path(state_root: Path) -> Path:
    return state_root / "workflow" / "runs.db"


def load_config(user_root: Path | None = None) -> dict:
    cfg = scheduling.load_config(user_root)
    errors = scheduling.validate_config(cfg)
    if errors:
        raise QuotaRunsError("invalid scheduling config: " + "; ".join(errors), "invalid")
    return cfg


# -- quota snapshot ----------------------------------------------------------------


def load_snapshot(state_root: Path) -> dict | None:
    try:
        data = json.loads(snapshot_path(state_root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def snapshot_is_stale(snap: dict | None, cfg: dict, now: datetime.datetime) -> bool:
    if snap is None:
        return True
    return not scheduling._is_fresh({"read_at": snap.get("refreshed_at")}, now,
                                    float(cfg.get("stale_after_min", 30)) * 60)


def _call_read(reader, env, pcfgs):
    """Call `reader.read`, passing the pool config when the reader accepts it."""
    if pcfgs is not None and "pools" in inspect.signature(reader.read).parameters:
        return reader.read(env, pools=pcfgs)
    return reader.read(env)


def refresh_quota(state_root: Path, cfg: dict, root: Path | None = None,
                  now: datetime.datetime | None = None, env=None) -> dict:
    """Read every quota reader and write the snapshot atomically under the scheduling lock.

    Pools that are unconfigured or disabled are skipped. A broken adapter or a reader failure is
    recorded per pool in `errors` and never raised; the other readers still run. Run it outside
    the macOS sandbox: the Antigravity reader runs `agy`, which fails inside it.
    """
    now = _clock(now)
    pools = cfg.get("pools") or {}
    enabled = {n for n, p in pools.items() if p.get("enabled", True)}
    buckets: list[dict] = []
    errors: dict[str, str] = {}
    try:
        readers, load_errors = discover_readers_with_errors(root or adapters_root())
    except Exception as exc:  # noqa: BLE001 - one broken adapter must not stop the snapshot
        readers, load_errors = [], {"_discovery": f"{type(exc).__name__}: {exc}"}
    for adapter, msg in load_errors.items():
        hosted = [n for n in enabled if pools[n].get("host") == adapter]
        for n in hosted or [adapter]:
            errors[n] = f"adapter failed to load: {msg}"
    for reader in readers:
        host = getattr(reader, "host", None)
        names = tuple(getattr(reader, "pools", ()) or ())
        pcfgs = None
        if host:
            pcfgs = {n: pools[n] for n in pools if n in enabled and pools[n].get("host") == host}
        elif names:
            pcfgs = {n: pools[n] for n in names if n in enabled}
        if pcfgs is not None and not pcfgs:
            continue
        try:
            got = _call_read(reader, dict(os.environ) if env is None else env, pcfgs)
        except Exception as exc:  # noqa: BLE001
            for n in (pcfgs or names or (type(reader).__name__,)):
                errors[n] = f"{type(exc).__name__}: {exc}"
            continue
        buckets += [dataclasses.asdict(b) for b in got if b.pool in enabled]
    snap = {"schema": 1, "refreshed_at": iso(now), "buckets": buckets, "errors": errors}
    d = sched_dir(state_root)
    d.mkdir(parents=True, exist_ok=True)
    with leases.Lock(d):
        tmp = d / f".quota.json.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(snap, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, snapshot_path(state_root))
    return snap


def merge_run_windows(state_root: Path, pool: str | None, windows, now: datetime.datetime) -> bool:
    """Merge quota windows a run reported into the stored snapshot's buckets for `pool`.

    Atomic under the scheduling lock; replaces the pool's buckets of the same windows and clears
    its reader error. `refreshed_at` is unchanged (other pools were not re-read). `now` is the
    merge-time clock (the `read_at` stamp); a bucket is never replaced by one with an older
    `read_at`. The exact `five_hour` / `seven_day` window wins over a model-specific one. No
    snapshot, no pool or no windows: nothing is written. Returns whether the snapshot changed.
    """
    if not pool or not windows or load_snapshot(state_root) is None:
        return False
    stamp = iso(_clock(now))
    d = sched_dir(state_root)
    with leases.Lock(d):
        snap = load_snapshot(state_root)
        if snap is None:
            return False
        fresh: dict[str, dict] = {}
        for w in windows:
            key = w.get("key")
            if w["window"] in fresh and key is not None and key not in ("five_hour", "seven_day"):
                continue  # a model-specific key never overrides the exact one
            fresh[w["window"]] = {"pool": pool, "window": w["window"],
                                  "remaining_fraction": w["remaining_fraction"], "reset_at": w.get("reset_at"),
                                  "source": "run-event", "read_at": stamp}
        for b in snap.get("buckets") or []:
            if b.get("pool") == pool and b.get("window") in fresh and str(b.get("read_at") or "") > stamp:
                del fresh[b["window"]]  # the stored reading is newer than this one
        if not fresh:
            return False
        kept = [b for b in snap.get("buckets") or []
                if not (b.get("pool") == pool and b.get("window") in fresh)]
        snap["buckets"] = kept + list(fresh.values())
        (snap.get("errors") or {}).pop(pool, None)
        tmp = d / f".quota.json.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(snap, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, snapshot_path(state_root))
    return True


def _merge_result(state_root: Path, pool: str | None, res: RunnerResult, now: datetime.datetime) -> None:
    """Merge a run's windows, stamped with the clock at merge time (`now` is the run's start)."""
    try:
        merge_run_windows(state_root, pool, getattr(res, "quota_windows", ()), utcnow())
    except Exception:  # noqa: BLE001 - a snapshot problem must never fail the run
        pass


def ensure_snapshot(state_root: Path, cfg: dict, now: datetime.datetime,
                    refresh: bool = True, root: Path | None = None) -> dict | None:
    now = _clock(now)
    snap = load_snapshot(state_root)
    if refresh and snapshot_is_stale(snap, cfg, now):
        snap = refresh_quota(state_root, cfg, root=root, now=now)
    return snap


def quota_status(state_root: Path, cfg: dict, refresh: bool = False,
                 now: datetime.datetime | None = None) -> dict:
    """Per-pool view. Read-only unless `refresh` is set."""
    now = _clock(now)
    snap = refresh_quota(state_root, cfg, now=now) if refresh else load_snapshot(state_root)
    buckets = (snap or {}).get("buckets") or []
    pools = {name: scheduling.pool_summary(name, buckets, cfg, now)
             for name in (cfg.get("pools") or {})}
    return {"refreshed": bool(refresh), "snapshot_at": (snap or {}).get("refreshed_at"),
            "snapshot_stale": snapshot_is_stale(snap, cfg, now), "pools": pools,
            "errors": (snap or {}).get("errors") or {}}


def quota_pick(state_root: Path, cfg: dict, task_type: str, impl_host: str | None = None,
               now: datetime.datetime | None = None) -> dict:
    """Selector result from the stored snapshot. Writes nothing."""
    now = _clock(now)
    snap = load_snapshot(state_root)
    out = scheduling.select_pool(task_type, (snap or {}).get("buckets") or [], cfg, impl_host, now)
    out.update({"task_type": task_type, "snapshot_at": (snap or {}).get("refreshed_at")})
    return out


# -- runs ---------------------------------------------------------------------------


def _summary(row: dict) -> dict:
    keys = ("run_id", "kind", "status", "wait_reason", "resume_after", "attempts", "task_type", "pool",
            "host", "model", "session_id", "intake_ref", "worktree", "error_detail", "updated_at")
    return {k: row.get(k) for k in keys}


def _earliest_reset(snap: dict | None, pool: str | None, window: str | None,
                    now: datetime.datetime) -> datetime.datetime | None:
    resets = []
    for b in (snap or {}).get("buckets") or []:
        if pool and b.get("pool") != pool:
            continue
        r = scheduling._parse(b.get("reset_at"))
        if r is not None and r > now:
            resets.append((b.get("window") != window, r))
    return min(resets)[1] if resets else None


def _balancing_on(cfg: dict) -> bool:
    """Without balancing the snapshot is never refreshed by a run; it only feeds the reset fallback."""
    return bool((cfg.get("balancing") or {}).get("enabled", False))


def _jitter(cfg: dict, rng: random.Random) -> datetime.timedelta:
    lo, hi = ((cfg.get("auto_continue") or {}).get("jitter_min") or [1, 5])[:2]
    return datetime.timedelta(minutes=rng.uniform(float(lo), float(hi)))


def _start_request(args: dict, prompt: str, resume_id: str | None) -> RunnerRequest:
    return RunnerRequest(
        prompt=prompt, cwd=Path(args["cwd"]), model=args.get("model") or "",
        tools=tuple(args.get("tools") or ()), timeout=int(args.get("timeout") or DEFAULT_TIMEOUT),
        write_access=args.get("write_access"),
        session_id=None if resume_id else args.get("session_id"), resume_session_id=resume_id)


class ExecFailure(Exception):
    """The agent process could not be run to an outcome; `code` is a structural error code."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)  # the run leads its own session, so this reaches its children
    except (ProcessLookupError, PermissionError):
        proc.kill()


def _execute(runner, request: RunnerRequest, on_pid) -> RunnerResult:
    argv = runner.build_argv(request)
    try:
        proc = subprocess.Popen(argv, cwd=str(request.cwd), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                env={**os.environ, **request.extra_env}, start_new_session=True)
    except OSError as exc:
        raise ExecFailure("spawn_failed") from exc
    on_pid(proc.pid)
    try:
        out, err = proc.communicate(timeout=request.timeout)
    except subprocess.TimeoutExpired as exc:
        _kill_group(proc)
        proc.communicate()
        raise ExecFailure("timeout") from exc
    return runner.parse_output(out, proc.returncode)


def _manual(store: RunStore, run_id: str, code: str) -> dict:
    """A person takes over (autopilot status `manual`); autopilot raises the HITL item (H6)."""
    store.set_fields(run_id, status="manual", wait_reason=None, resume_after=None,
                     error_code=code, error_detail=code)
    return _summary(store.get_run(run_id))


def _record_result(store: RunStore, run_id: str, res: RunnerResult, cfg: dict,
                   snap: dict | None, now: datetime.datetime, rng: random.Random) -> dict:
    """Write the outcome of one runner execution onto the row; returns the row summary.

    Statuses are the autopilot's (design section 3): a quota stop is `waiting` (reason `quota`),
    the attempt cap and runner failures are `manual`, a finished run is `ready`. `error_detail`
    holds a structural code, never agent output.
    """
    if res.session_id or res.cost_usd is not None:
        store.record_session(run_id, session_id=res.session_id, cost_usd=res.cost_usd)
    row = store.get_run(run_id)
    ac = cfg.get("auto_continue") or {}
    if res.status == "quota":
        base = (scheduling._parse(res.resume_after)
                or _earliest_reset(snap, row.get("pool"), res.quota_window, now)
                or now + datetime.timedelta(minutes=float(cfg.get("stale_after_min", 30))))
        after = iso(base + _jitter(cfg, rng))
        if not ac.get("enabled", True):
            return _manual(store, run_id, "quota_auto_continue_off")
        if row["attempts"] >= int(ac.get("max_attempts", 3)):
            return _manual(store, run_id, "quota_attempts")
        store.set_fields(run_id, status="waiting", wait_reason="quota", resume_after=after,
                         error_code="quota", error_detail=f"quota_{res.quota_window or 'unknown'}")
    elif res.status == "waiting":
        store.set_fields(run_id, status="waiting", wait_reason="human", resume_after=None,
                         error_code="runner_waiting", error_detail="runner_waiting")
    elif res.status == "failed" or res.is_error:
        store.set_fields(run_id, status="manual", wait_reason=None, resume_after=None,
                         error_code="runner", error_detail=f"exit_{res.exit_code}")
    else:
        store.set_fields(run_id, status="ready", wait_reason=None, resume_after=None,
                         error_code=None, error_detail=None)
    return _summary(store.get_run(run_id))


def _wait_without_pool(sel: dict, cfg: dict, now: datetime.datetime, rng: random.Random) -> str:
    base = scheduling._parse(sel.get("earliest_reset")) or now + datetime.timedelta(
        minutes=float(cfg.get("stale_after_min", 30)))
    return iso(base + _jitter(cfg, rng))


def _fresh_session(runner, args: dict) -> str | None:
    """Pre-assign a session id when the host lets us (so it is recorded before launch)."""
    args["session_id"] = str(uuid.uuid4()) if getattr(runner, "assigns_session_id", False) else None
    return args["session_id"]


def start_run(state_root: Path, cfg: dict, *, task_type: str | None = None, kind: str | None = None,
              cwd: str, prompt_file: str, intake: str | None = None, pool: str | None = None,
              impl_host: str | None = None, write_access: bool | None = None,
              dry_run: bool = False, timeout: int | None = None, tools: tuple[str, ...] = (),
              now: datetime.datetime | None = None, rng: random.Random | None = None,
              root: Path | None = None, out: str | None = None) -> dict:
    """Pick a pool and run one task. An admission-free building block, called by the autopilot
    tick (which owns admission and the worktree HEAD check, and runs it detached) and by an
    off-host review (reviewing-changes RH-1), which passes `out` to read the agent's text back.

    `write_access` (default: true for the task types in WRITE_TASK_TYPES) tells the host whether
    the run may edit files; it does not depend on `tools`, which may be empty.
    """
    now, rng = _clock(now), rng or random.Random()
    tt = scheduling.task_type_for(kind, task_type, cfg)
    if not tt:
        raise _usage("pass --task-type, or a --kind that kind_task_type maps")
    if tt not in (cfg.get("task_types") or {}):
        raise _usage(f"unknown task type {tt!r}")
    work = Path(cwd).expanduser()
    pfile = Path(prompt_file).expanduser()
    if not work.is_dir():
        raise _usage(f"--cwd is not a directory: {work}")
    if not pfile.is_file():
        raise _usage(f"--prompt-file not found: {pfile}")
    pools = cfg.get("pools") or {}
    if pool and (pool not in pools or not pools[pool].get("enabled", True)):
        raise _usage(f"unknown or disabled pool {pool!r}")
    snap = ensure_snapshot(state_root, cfg, now, refresh=not dry_run and _balancing_on(cfg), root=root)
    if pool:
        sel = {"pool": pool, "host": pools[pool].get("host"), "reason": "--pool override", "rejected": []}
    else:
        sel = scheduling.select_pool(tt, (snap or {}).get("buckets") or [], cfg, impl_host, now)
        if sel["pool"] is None and not sel.get("rejected"):
            raise QuotaRunsError(sel["reason"], "invalid")
    model = (pools.get(sel["pool"]) or {}).get("model", "") if sel["pool"] else ""
    plan = {"task_type": tt, "pool": sel["pool"], "host": sel["host"], "model": model,
            "reason": sel["reason"], "rejected": sel.get("rejected", []),
            "would_wait": sel["pool"] is None, "earliest_reset": sel.get("earliest_reset")}
    if dry_run:
        return {"dry_run": True, **plan}

    run_id = f"run-{now.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"
    args = {"cwd": str(work.resolve()), "prompt_file": str(pfile.resolve()), "task_type": tt,
            "pool": sel["pool"], "host": sel["host"], "model": model, "intake": intake,
            "impl_host": impl_host, "timeout": timeout or DEFAULT_TIMEOUT, "tools": list(tools),
            "write_access": tt in WRITE_TASK_TYPES if write_access is None else bool(write_access),
            "session_id": None}
    runner = None
    if sel["pool"] is not None:
        runner = discover_runners(root or adapters_root()).get(sel["host"])
        if runner is None:
            raise QuotaRunsError(f"no runner for host {sel['host']!r}", "invalid")
        _fresh_session(runner, args)
    store = RunStore(db_path(state_root))
    common = dict(task_type=tt, host=sel["host"], pool=sel["pool"], model=model or None,
                  intake_ref=intake, worktree=args["cwd"], start_args=args)
    if sel["pool"] is None:
        store.open_background(run_id, status="waiting", wait_reason="quota",
                              resume_after=_wait_without_pool(sel, cfg, now, rng), **common)
        return {"started": False, **plan, "run": _summary(store.get_run(run_id))}
    store.open_background(run_id, status="running", **common)
    if out:  # never let an old file pass for this run's output
        Path(out).expanduser().unlink(missing_ok=True)
    try:
        if args["session_id"]:  # recorded before launch, so a crash can still resume it
            store.record_session(run_id, session_id=args["session_id"])
        res = _execute(runner, _start_request(args, pfile.read_text(encoding="utf-8"), None),
                       lambda pid: store.set_fields(run_id, pid=pid))
        _merge_result(state_root, sel["pool"], res, now)
        if out and res.status == "done":  # only a finished run's text; never into the run table
            Path(out).expanduser().write_text(res.text or "", encoding="utf-8")
        return {"started": True, **plan, "run": _record_result(store, run_id, res, cfg, snap, now, rng)}
    except ExecFailure as exc:
        code = exc.code
    except Exception:  # noqa: BLE001 - never leave a claimed row `running`
        code = "start_failed"
    return {"started": False, **plan, "error": code, "run": _manual(store, run_id, code)}


def _due_rows(rows: list[dict], now: datetime.datetime, max_attempts: int) -> tuple[list[dict], list[dict]]:
    """Split the due quota-waiting rows into (resumable, over the attempt cap)."""
    due = [r for r in rows if (scheduling._parse(r.get("resume_after")) or now) <= now]
    return ([r for r in due if r["attempts"] < max_attempts],
            [r for r in due if r["attempts"] >= max_attempts])


def resume_due(state_root: Path, cfg: dict, *, dry_run: bool = False,
               now: datetime.datetime | None = None, rng: random.Random | None = None,
               root: Path | None = None) -> dict:
    """Resume at most one due quota-waiting run; rows past the attempt cap become `manual`.

    An admission-free building block: only the autopilot tick (which owns admission and the
    worktree HEAD check) calls it. `--dry-run` opens the database read-only and takes no lock.
    """
    now, rng = _clock(now), rng or random.Random()
    ac = cfg.get("auto_continue") or {}
    out = {"enabled": bool(ac.get("enabled", True)), "dry_run": dry_run, "resumed": None,
           "escalated": [], "due": []}
    if not out["enabled"] or (dry_run and not db_path(state_root).exists()):
        return out
    max_attempts = int(ac.get("max_attempts", 3))
    if dry_run:
        ready, over = _due_rows(RunStore(db_path(state_root), read_only=True).waiting_quota_runs(),
                                now, max_attempts)
        out["escalated"], out["due"] = [r["run_id"] for r in over], [r["run_id"] for r in ready]
        return out
    store = RunStore(db_path(state_root))
    d = sched_dir(state_root)
    d.mkdir(parents=True, exist_ok=True)
    with leases.Lock(d):  # claim only; the agent runs outside the lock
        ready, over = _due_rows(store.waiting_quota_runs(), now, max_attempts)
        for r in over:
            out["escalated"].append(r["run_id"])
            _manual(store, r["run_id"], "quota_attempts")
        out["due"] = [r["run_id"] for r in ready]
        if not ready:
            return out
        row = ready[0]
        if not store.claim_resume(row["run_id"]):
            return out
    run_id = row["run_id"]
    try:
        out["resumed"] = _resume_claimed(store, state_root, cfg, row, now, rng, root)
    except ExecFailure as exc:
        out["resumed"] = {"started": False, "error": exc.code, "run": _manual(store, run_id, exc.code)}
    except Exception:  # noqa: BLE001 - never leave a claimed row `running`
        out["resumed"] = {"started": False, "error": "resume_failed",
                          "run": _manual(store, run_id, "resume_failed")}
    return out


def _resume_claimed(store: RunStore, state_root: Path, cfg: dict, row: dict, now: datetime.datetime,
                    rng: random.Random, root: Path | None) -> dict:
    run_id = row["run_id"]
    args = dict(row.get("start_args") or {})
    snap = ensure_snapshot(state_root, cfg, now, refresh=_balancing_on(cfg), root=root)
    prompt_text = Path(args["prompt_file"]).read_text(encoding="utf-8") if args.get("prompt_file") else ""
    host = row.get("host")
    started = host is not None
    if not started:  # never started: select now, then start fresh
        sel = scheduling.select_pool(row.get("task_type") or "", (snap or {}).get("buckets") or [], cfg,
                                     args.get("impl_host"), now)
        if sel["pool"] is None:
            store.set_fields(run_id, status="waiting", wait_reason="quota", attempts=row["attempts"],
                             resume_after=_wait_without_pool(sel, cfg, now, rng))
            return {"started": False, "run": _summary(store.get_run(run_id))}
        pcfg = cfg["pools"][sel["pool"]]
        host = sel["host"]
        args.update(pool=sel["pool"], host=host, model=pcfg.get("model", ""))
        store.set_fields(run_id, pool=sel["pool"], host=host, model=pcfg.get("model") or None, start_args=args)
    runner = discover_runners(root or adapters_root()).get(host)
    if runner is None:
        return {"started": False, "error": "no_runner", "run": _manual(store, run_id, "no_runner")}
    args["model"] = row.get("model") or args.get("model") or ""
    session = None
    if started:  # the recorded session, else the id we pre-assigned at start
        session = row.get("session_id") or args.get("session_id")
        if not session:
            return {"started": False, "error": "no_session", "run": _manual(store, run_id, "no_session")}
        request = _start_request(args, RESUME_PROMPT, session)
    else:
        if _fresh_session(runner, args):
            store.record_session(run_id, session_id=args["session_id"])
        store.set_fields(run_id, start_args=args)
        request = _start_request(args, prompt_text, None)
    res = _execute(runner, request, lambda pid: store.set_fields(run_id, pid=pid))
    _merge_result(state_root, row.get("pool") or args.get("pool"), res, now)
    return {"started": True, "resume_session_id": session,
            "run": _record_result(store, run_id, res, cfg, snap, now, rng)}


def list_runs(state_root: Path, status: str | None = None, limit: int = 50) -> dict:
    """Read-only: opens an existing database without migrating it."""
    if not db_path(state_root).exists():
        return {"runs": []}
    rows = RunStore(db_path(state_root), read_only=True).list_runs(status=status, limit=limit)
    return {"runs": [_summary(r) for r in rows]}


# -- CLI mapping ----------------------------------------------------------------------


def dispatch(a, state_root: Path | None) -> tuple[dict, list[str]]:
    """Run the `quota` or `run` command parsed in delivery.py; returns (data, warnings)."""
    if state_root is None:
        raise _usage("no state root found (set LOOME_STATE_ROOT or install loome)")
    cfg = load_config()
    warnings: list[str] = []
    if a.cmd == "quota":
        if a.qcmd == "refresh":
            snap = refresh_quota(state_root, cfg)
            return {"snapshot_at": snap["refreshed_at"], "buckets": len(snap["buckets"]),
                    "errors": snap["errors"]}, warnings
        if a.qcmd == "status":
            return quota_status(state_root, cfg, refresh=a.refresh), warnings
        tt = scheduling.task_type_for(a.kind, a.task_type, cfg)
        if not tt:
            raise _usage("pass --task-type, or a --kind that kind_task_type maps")
        if load_snapshot(state_root) is None:
            warnings.append("no quota snapshot yet; all pools score neutral (run `quota refresh`)")
        return quota_pick(state_root, cfg, tt, a.impl_host), warnings
    if a.rcmd == "start":
        tools = tuple(t for t in (a.tools or "").split(",") if t)
        return start_run(state_root, cfg, task_type=a.task_type, kind=a.kind, cwd=a.cwd,
                         prompt_file=a.prompt_file, intake=a.intake, pool=a.pool,
                         impl_host=a.impl_host, write_access=a.write, dry_run=a.dry_run,
                         timeout=a.timeout, tools=tools, out=a.out), warnings
    if a.rcmd == "resume-due":
        return resume_due(state_root, cfg, dry_run=a.dry_run), warnings
    return list_runs(state_root, a.status, a.limit), warnings
