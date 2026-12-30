"""Scheduled maintenance task port and cross-plugin scheduler (standard library only).

Plugins register under the `scheduled_task` collect port in `core/workflow/registry.py`
(`PLUGIN_API = 1`) and implement the five-method `ScheduledTaskPlugin` protocol:

  - schedule_spec(ctx) -> ScheduleSpec
  - scan(ctx) -> list[ScanFinding]
  - build_deferred_task(ctx, findings) -> DeferredTask | None
  - collect_proposals(ctx, findings, runner_result=None) -> list[Proposal]
  - apply(ctx, proposal) -> ApplyResult

The scheduler runs these plugins at the lowest priority (`maintenance`), staggered by a
deterministic offset, reusing host admission and quota pool checks. Deferred read-only
analysis is expressed as `core/runner/port.py:RunnerRequest` with `write_access=False`
and `restricted=True`. Proposals across all plugins are deduplicated, ranked and
aggregated into a single capped review digest (`<state-root>/maintenance/digest.json`).
Rejected proposals enter a 30-day fingerprint suppression list (`suppressed.json`).

Core names no specific aspect plugin; concrete plugins live in adapters/ and register
via `plugin.json` manifests.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol, Sequence, runtime_checkable

from core.runner.port import RunnerRequest

MAINTENANCE_DIR = "maintenance"
STATE_FILE = "state.json"
PROPOSALS_FILE = "proposals.json"
DIGEST_FILE = "digest.json"
SUPPRESSED_FILE = "suppressed.json"
LOCK_FILE = ".lock"

MAINTENANCE_PRIORITY = "maintenance"
DEFAULT_INTERVAL_S = 86400
DEFAULT_MAX_STAGGER_S = 3600
DEFAULT_DIGEST_CAP = 5
DEFAULT_SUPPRESS_DAYS = 30
DEFAULT_MAX_PER_TICK = 1

REQUIRED_METHODS = (
    "schedule_spec",
    "scan",
    "build_deferred_task",
    "collect_proposals",
    "apply",
)
SEVERITIES = ("low", "medium", "high")
RISK_TIERS = ("tier1_auto", "tier2_review", "tier3_safety")
PROPOSAL_STATUSES = ("pending", "approved", "applied", "rejected", "failed")


class ScheduledTaskError(RuntimeError):
    """Structured error raised by the maintenance scheduler."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# --- Protocol and data types ----------------------------------------------------


@dataclass(frozen=True)
class ScheduleSpec:
    """Scheduling contract declared by a `scheduled_task` plugin."""

    task_id: str
    interval_s: int = DEFAULT_INTERVAL_S
    priority: str = MAINTENANCE_PRIORITY
    stagger_offset_s: int = 0
    requires_runner: bool = False
    max_runtime_s: int = 600
    enabled_by_default: bool = True
    description: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.task_id, str) or not self.task_id.strip():
            raise ValueError("ScheduleSpec.task_id must be a non-empty string")
        if isinstance(self.interval_s, bool) or not isinstance(self.interval_s, int) or self.interval_s < 1:
            raise ValueError("ScheduleSpec.interval_s must be a positive integer")
        if isinstance(self.stagger_offset_s, bool) or not isinstance(self.stagger_offset_s, int) or self.stagger_offset_s < 0:
            raise ValueError("ScheduleSpec.stagger_offset_s must be a non-negative integer")
        if self.priority != MAINTENANCE_PRIORITY:
            raise ValueError(f"ScheduleSpec.priority must be {MAINTENANCE_PRIORITY!r}")


@dataclass(frozen=True)
class ScanFinding:
    """Result of a deterministic, zero-quota fast scan."""

    fingerprint: str
    plugin_id: str
    title: str
    summary: str = ""
    severity: str = "medium"
    kind: str = MAINTENANCE_PRIORITY
    evidence: dict[str, Any] = field(default_factory=dict)
    needs_agent: bool = False
    auto_fixable: bool = False


@dataclass(frozen=True)
class DeferredTask:
    """Read-only analysis task to dispatch through `core/runner` when quota and load allow."""

    task_id: str
    plugin_id: str
    prompt: str
    cwd: Path | str = "."
    tools: tuple[str, ...] = ()
    timeout: int = 480
    findings: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_runner_request(self, *, model: str = "", read_only_tools: tuple[str, ...] = ()) -> RunnerRequest:
        """Build a host-neutral read-only, restricted `RunnerRequest`."""
        return RunnerRequest(
            prompt=self.prompt,
            cwd=Path(self.cwd),
            model=model,
            tools=tuple(read_only_tools) if read_only_tools else (),
            allowed_tools=(),
            restricted=True,
            write_access=False,
            persist_session=False,
            disable_slash_commands=True,
            strict_mcp_config=True,
            timeout=max(1, int(self.timeout)),
        )


@dataclass(frozen=True)
class Proposal:
    """Actionable review proposal emitted by a `scheduled_task` plugin."""

    fingerprint: str
    plugin_id: str
    title: str
    summary: str = ""
    risk_tier: str = "tier2_review"
    impact: float = 1.0
    confidence: float = 1.0
    review_effort: float = 1.0
    evidence_refs: tuple[str, ...] = ()
    payload: dict[str, Any] = field(default_factory=dict)
    id: str = ""

    def resolved_id(self) -> str:
        if self.id:
            return self.id
        digest = hashlib.sha256(f"{self.plugin_id}:{self.fingerprint}".encode("utf-8")).hexdigest()[:10]
        return f"MT-{digest}"


@dataclass(frozen=True)
class ApplyResult:
    """Outcome of applying an approved proposal via its owning plugin."""

    ok: bool
    applied: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    detail: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class ScheduledTaskPlugin(Protocol):
    """Unified 5-method protocol for `scheduled_task` collect-port providers."""

    def schedule_spec(self, ctx: Any) -> ScheduleSpec: ...

    def scan(self, ctx: Any) -> list[ScanFinding]: ...

    def build_deferred_task(self, ctx: Any, findings: list[ScanFinding]) -> DeferredTask | None: ...

    def collect_proposals(
        self, ctx: Any, findings: list[ScanFinding], runner_result: Any = None
    ) -> list[Proposal]: ...

    def apply(self, ctx: Any, proposal: Proposal) -> ApplyResult: ...


def validate_provider(obj: Any) -> list[str]:
    """Return missing or non-callable protocol method names for a provider object."""
    return [name for name in REQUIRED_METHODS if not callable(getattr(obj, name, None))]


# --- Time and private storage helpers -------------------------------------------


def _now_utc(now: dt.datetime | None = None) -> dt.datetime:
    cur = now or dt.datetime.now(dt.timezone.utc)
    return cur.astimezone(dt.timezone.utc) if cur.tzinfo else cur.replace(tzinfo=dt.timezone.utc)


def _iso(now: dt.datetime | None = None) -> str:
    return _now_utc(now).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: Any) -> dt.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def maintenance_dir(state_root: str | Path) -> Path:
    return Path(state_root) / MAINTENANCE_DIR


def _reject_symlink(path: Path) -> None:
    if path.is_symlink():
        raise ScheduledTaskError("security", f"{path}: refusing to traverse or modify symlink")


def _ensure_private_dir(path: Path) -> None:
    _reject_symlink(path)
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


@contextmanager
def _lock(state_root: Path):
    mdir = maintenance_dir(state_root)
    _ensure_private_dir(mdir)
    lock_path = mdir / LOCK_FILE
    _reject_symlink(lock_path)
    fd = os.open(str(lock_path), os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _read_json(path: Path, default: Any) -> Any:
    _reject_symlink(path.parent)
    _reject_symlink(path)
    if not path.is_file():
        return default
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            return json.loads(fh.read())
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as exc:
        raise ScheduledTaskError("corrupt_state", f"failed to read {path.name}: {exc}") from exc


def _write_json(path: Path, data: Any) -> None:
    _ensure_private_dir(path.parent)
    _reject_symlink(path)
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            os.fchmod(fh.fileno(), 0o600)
            fh.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _load_state(sr: Path) -> dict[str, dict[str, Any]]:
    data = _read_json(maintenance_dir(sr) / STATE_FILE, {})
    return data if isinstance(data, dict) else {}


def _load_proposals(sr: Path) -> dict[str, dict[str, Any]]:
    data = _read_json(maintenance_dir(sr) / PROPOSALS_FILE, {})
    return data if isinstance(data, dict) else {}


def _load_suppressed(sr: Path) -> dict[str, dict[str, Any]]:
    data = _read_json(maintenance_dir(sr) / SUPPRESSED_FILE, {})
    return data if isinstance(data, dict) else {}


# --- Suppression (30-day default) -----------------------------------------------


def is_suppressed(suppressed: dict[str, dict[str, Any]], fingerprint: str, now: dt.datetime) -> bool:
    entry = suppressed.get(fingerprint)
    if not isinstance(entry, dict):
        return False
    until = _parse_iso(entry.get("suppressed_until"))
    return until is not None and until > now


def prune_suppressed(state_root: str | Path, *, now: dt.datetime | None = None) -> int:
    """Remove expired suppression records and return the number removed."""
    sr = Path(state_root)
    cur_now = _now_utc(now)
    with _lock(sr):
        suppressed = _load_suppressed(sr)
        kept = {fp: entry for fp, entry in suppressed.items() if is_suppressed(suppressed, fp, cur_now)}
        removed = len(suppressed) - len(kept)
        if removed:
            _write_json(maintenance_dir(sr) / SUPPRESSED_FILE, kept)
        return removed


# --- Staggering and due calculation ---------------------------------------------


def stagger_offset(plugin_id: str, interval_s: int, explicit_offset: int = 0) -> int:
    """Deterministic offset in seconds so maintenance plugins do not stampede together."""
    if interval_s <= 1:
        return 0
    if explicit_offset > 0:
        return explicit_offset % interval_s
    window = min(interval_s, DEFAULT_MAX_STAGGER_S)
    digest = hashlib.sha256(plugin_id.encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") % window


def is_due(plugin_id: str, spec: ScheduleSpec, state: dict[str, dict[str, Any]], now: dt.datetime) -> bool:
    """Return True when `plugin_id` is due to run at `now`."""
    entry = state.get(plugin_id)
    if not isinstance(entry, dict):
        return True
    next_due = _parse_iso(entry.get("next_due_at"))
    if next_due is not None:
        return now >= next_due
    last_run = _parse_iso(entry.get("last_run_at"))
    if last_run is None:
        return True
    offset = stagger_offset(plugin_id, spec.interval_s, spec.stagger_offset_s)
    return now >= last_run + dt.timedelta(seconds=spec.interval_s + offset)


# --- Ranking and single capped review digest ------------------------------------


def _rank_key(prop: dict[str, Any]) -> tuple[int, float, str, str]:
    tier_weight = {"tier3_safety": 0, "tier2_review": 1, "tier1_auto": 2}.get(
        str(prop.get("risk_tier") or "tier2_review"), 3
    )
    impact = float(prop.get("impact", 1.0) or 1.0)
    confidence = float(prop.get("confidence", 1.0) or 1.0)
    effort = max(0.1, float(prop.get("review_effort", 1.0) or 1.0))
    score = (impact * confidence) / effort
    return (tier_weight, -score, str(prop.get("plugin_id") or ""), str(prop.get("fingerprint") or ""))


def _proposal_to_dict(prop: Proposal, ts: str) -> dict[str, Any]:
    pid = prop.resolved_id()
    return {
        "id": pid,
        "plugin_id": prop.plugin_id,
        "fingerprint": prop.fingerprint,
        "title": prop.title,
        "summary": prop.summary,
        "risk_tier": prop.risk_tier if prop.risk_tier in RISK_TIERS else "tier2_review",
        "impact": float(prop.impact),
        "confidence": float(prop.confidence),
        "review_effort": float(prop.review_effort),
        "evidence_refs": list(prop.evidence_refs),
        "payload": dict(prop.payload),
        "status": "pending",
        "created_at": ts,
        "updated_at": ts,
        "decided_by": None,
        "decided_at": None,
        "reason": None,
    }


def _build_digest_unlocked(
    sr: Path,
    proposals: dict[str, dict[str, Any]],
    suppressed: dict[str, dict[str, Any]],
    *,
    cap: int = DEFAULT_DIGEST_CAP,
    now: dt.datetime,
) -> dict[str, Any]:
    cap = max(1, int(cap))
    pending = [
        p for p in proposals.values()
        if isinstance(p, dict)
        and p.get("status") == "pending"
        and not is_suppressed(suppressed, str(p.get("fingerprint") or ""), now)
    ]
    # Deduplicate by fingerprint, keeping the highest-ranked proposal.
    pending.sort(key=_rank_key)
    deduped: list[dict[str, Any]] = []
    seen_fps: set[str] = set()
    for item in pending:
        fp = str(item.get("fingerprint") or "")
        if fp and fp in seen_fps:
            continue
        if fp:
            seen_fps.add(fp)
        deduped.append(item)

    shown = deduped[:cap]
    by_plugin: dict[str, int] = {}
    for item in shown:
        plug = str(item.get("plugin_id") or "")
        by_plugin[plug] = by_plugin.get(plug, 0) + 1

    digest = {
        "generated_at": _iso(now),
        "cap": cap,
        "total_pending": len(deduped),
        "overflow_count": max(0, len(deduped) - len(shown)),
        "suppressed_count": sum(1 for fp in suppressed if is_suppressed(suppressed, fp, now)),
        "by_plugin": by_plugin,
        "items": [
            {
                "id": item["id"],
                "plugin_id": item["plugin_id"],
                "fingerprint": item["fingerprint"],
                "title": item["title"],
                "summary": item.get("summary", ""),
                "risk_tier": item["risk_tier"],
                "evidence_refs": item.get("evidence_refs", []),
            }
            for item in shown
        ],
    }
    _write_json(maintenance_dir(sr) / DIGEST_FILE, digest)
    return digest


def load_digest(state_root: str | Path) -> dict[str, Any]:
    """Read the current cross-plugin capped maintenance review digest."""
    return _read_json(maintenance_dir(Path(state_root)) / DIGEST_FILE, {})


# --- Proposal lifecycle (approve / apply / reject with 30-day suppression) ------


def reject_proposal(
    state_root: str | Path,
    proposal_id: str,
    *,
    by: str,
    suppress_days: int = DEFAULT_SUPPRESS_DAYS,
    reason: str = "",
    digest_cap: int = DEFAULT_DIGEST_CAP,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Reject a proposal, suppress its fingerprint for `suppress_days` days, and rebuild digest."""
    if not isinstance(by, str) or not by.strip():
        raise ScheduledTaskError("usage", "by must be a non-empty actor name")
    if isinstance(suppress_days, bool) or not isinstance(suppress_days, int) or suppress_days < 0:
        raise ScheduledTaskError("usage", "suppress_days must be a non-negative integer")
    sr = Path(state_root)
    cur_now = _now_utc(now)
    ts = _iso(cur_now)
    with _lock(sr):
        proposals = _load_proposals(sr)
        prop = proposals.get(proposal_id)
        if prop is None:
            raise ScheduledTaskError("not_found", f"unknown proposal {proposal_id!r}")
        if prop.get("status") not in ("pending", "rejected"):
            raise ScheduledTaskError(
                "invalid_state",
                f"cannot reject proposal {proposal_id!r} in status {prop.get('status')!r}",
            )
        prop["status"] = "rejected"
        prop["decided_by"] = by.strip()
        prop["decided_at"] = ts
        prop["updated_at"] = ts
        prop["reason"] = reason
        suppressed = _load_suppressed(sr)
        fp = str(prop.get("fingerprint") or "")
        if fp and suppress_days > 0:
            until = cur_now + dt.timedelta(days=suppress_days)
            suppressed[fp] = {
                "fingerprint": fp,
                "plugin_id": prop.get("plugin_id", ""),
                "title": prop.get("title", ""),
                "rejected_at": ts,
                "suppressed_until": _iso(until),
                "suppress_days": suppress_days,
                "by": by.strip(),
                "reason": reason,
            }
            _write_json(maintenance_dir(sr) / SUPPRESSED_FILE, suppressed)
        _write_json(maintenance_dir(sr) / PROPOSALS_FILE, proposals)
        digest = _build_digest_unlocked(sr, proposals, suppressed, cap=digest_cap, now=cur_now)
        return {"proposal": prop, "digest": digest}


def approve_proposal(
    state_root: str | Path,
    proposal_id: str,
    *,
    by: str,
    providers: Sequence[tuple[str, Any]] = (),
    ctx: Any = None,
    digest_cap: int = DEFAULT_DIGEST_CAP,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Approve a proposal, optionally invoke its plugin's `apply()`, and rebuild digest."""
    if not isinstance(by, str) or not by.strip():
        raise ScheduledTaskError("usage", "by must be a non-empty actor name")
    sr = Path(state_root)
    cur_now = _now_utc(now)
    ts = _iso(cur_now)
    provider_map = dict(providers)
    with _lock(sr):
        proposals = _load_proposals(sr)
        prop = proposals.get(proposal_id)
        if prop is None:
            raise ScheduledTaskError("not_found", f"unknown proposal {proposal_id!r}")
        if prop.get("status") not in ("pending", "approved"):
            raise ScheduledTaskError(
                "invalid_state",
                f"cannot approve proposal {proposal_id!r} in status {prop.get('status')!r}",
            )
        prop["status"] = "approved"
        prop["decided_by"] = by.strip()
        prop["decided_at"] = ts
        prop["updated_at"] = ts
        apply_result: dict[str, Any] | None = None
        plugin_obj = provider_map.get(str(prop.get("plugin_id") or ""))
        if plugin_obj is not None and not validate_provider(plugin_obj):
            p_obj = Proposal(
                id=prop["id"],
                fingerprint=prop["fingerprint"],
                plugin_id=prop["plugin_id"],
                title=prop["title"],
                summary=prop.get("summary", ""),
                risk_tier=prop.get("risk_tier", "tier2_review"),
                impact=float(prop.get("impact", 1.0)),
                confidence=float(prop.get("confidence", 1.0)),
                review_effort=float(prop.get("review_effort", 1.0)),
                evidence_refs=tuple(prop.get("evidence_refs") or ()),
                payload=dict(prop.get("payload") or {}),
            )
            res = plugin_obj.apply(ctx, p_obj)
            apply_result = asdict(res) if isinstance(res, ApplyResult) else {"ok": bool(res)}
            prop["status"] = "applied" if apply_result.get("ok") else "failed"
            prop["apply_result"] = apply_result
            prop["updated_at"] = ts
        _write_json(maintenance_dir(sr) / PROPOSALS_FILE, proposals)
        suppressed = _load_suppressed(sr)
        digest = _build_digest_unlocked(sr, proposals, suppressed, cap=digest_cap, now=cur_now)
        return {"proposal": prop, "apply_result": apply_result, "digest": digest}


# --- Scheduler cycle ------------------------------------------------------------


def _resolve_spec(plugin_id: str, provider: Any, ctx: Any) -> ScheduleSpec:
    spec = provider.schedule_spec(ctx)
    if not isinstance(spec, ScheduleSpec):
        raise ScheduledTaskError("invalid_spec", f"{plugin_id}.schedule_spec() must return ScheduleSpec")
    return spec


def run_maintenance_cycle(
    state_root: str | Path,
    providers: Sequence[tuple[str, Any]],
    *,
    ctx: Any = None,
    now: dt.datetime | None = None,
    admitted: bool = True,
    admission_reasons: Sequence[str] = (),
    quota_cap: int | None = None,
    background_running: int = 0,
    yield_when_busy: bool = True,
    runner: Callable[[RunnerRequest], Any] | None = None,
    digest_cap: int = DEFAULT_DIGEST_CAP,
    max_per_tick: int = DEFAULT_MAX_PER_TICK,
    force: bool = False,
    auto_apply_tier1: bool = False,
) -> dict[str, Any]:
    """Run due `scheduled_task` plugins at low priority and build the single capped review digest.

    - Deterministic `scan()` runs without consuming model quota.
    - Deferred read-only analysis (`build_deferred_task()` -> `RunnerRequest`) runs only when
      `admitted` is True, `quota_cap` is not 0, high-priority work is not blocking (`yield_when_busy`),
      and `runner` is supplied.
    - All plugins' proposals are filtered through 30-day suppression, deduplicated, ranked and
      emitted into `<state-root>/maintenance/digest.json`.
    """
    sr = Path(state_root)
    cur_now = _now_utc(now)
    ts = _iso(cur_now)
    can_run_deferred = (
        bool(admitted)
        and (quota_cap is None or quota_cap > 0)
        and (not yield_when_busy or background_running == 0)
    )

    summary: dict[str, Any] = {
        "at": ts,
        "priority": MAINTENANCE_PRIORITY,
        "admitted": bool(admitted),
        "admission_reasons": list(admission_reasons),
        "quota_cap": quota_cap,
        "background_running": int(background_running),
        "can_run_deferred": can_run_deferred,
        "ran": [],
        "skipped": [],
        "deferred": [],
        "auto_applied": [],
        "errors": [],
        "findings_count": 0,
        "suppressed_filtered": 0,
    }

    with _lock(sr):
        state = _load_state(sr)
        proposals = _load_proposals(sr)
        suppressed = _load_suppressed(sr)
        ran_count = 0

        for plugin_id, provider in providers:
            bad = validate_provider(provider)
            if bad:
                summary["errors"].append({
                    "plugin_id": plugin_id,
                    "phase": "validate",
                    "error": f"missing or non-callable methods: {', '.join(bad)}",
                })
                continue

            if not force and max_per_tick >= 0 and ran_count >= max_per_tick:
                summary["skipped"].append({"plugin_id": plugin_id, "reason": "max_per_tick"})
                continue

            try:
                spec = _resolve_spec(plugin_id, provider, ctx)
            except Exception as exc:  # noqa: BLE001 - isolate broken plugin
                summary["errors"].append({
                    "plugin_id": plugin_id,
                    "phase": "schedule_spec",
                    "error": f"{type(exc).__name__}: {exc}",
                })
                continue

            if not force and not is_due(plugin_id, spec, state, cur_now):
                summary["skipped"].append({"plugin_id": plugin_id, "reason": "not_due"})
                continue

            try:
                raw_findings = list(provider.scan(ctx) or ())
            except Exception as exc:  # noqa: BLE001 - isolate broken plugin
                summary["errors"].append({
                    "plugin_id": plugin_id,
                    "phase": "scan",
                    "error": f"{type(exc).__name__}: {exc}",
                })
                state[plugin_id] = {
                    **state.get(plugin_id, {}),
                    "last_scan_at": ts,
                    "last_status": "error",
                    "last_error": f"{type(exc).__name__}: {exc}",
                }
                continue

            active_findings: list[ScanFinding] = []
            for f in raw_findings:
                if not isinstance(f, ScanFinding):
                    summary["errors"].append({
                        "plugin_id": plugin_id,
                        "phase": "scan",
                        "error": f"TypeError: expected ScanFinding, got {type(f).__name__}",
                    })
                    continue
                if is_suppressed(suppressed, f.fingerprint, cur_now):
                    summary["suppressed_filtered"] += 1
                    continue
                active_findings.append(f)
            summary["findings_count"] += len(active_findings)

            runner_result = None
            status = "scanned"
            try:
                task = provider.build_deferred_task(ctx, active_findings)
                if task is not None and not isinstance(task, DeferredTask):
                    raise TypeError(f"expected DeferredTask, got {type(task).__name__}")
            except Exception as exc:  # noqa: BLE001 - isolate broken plugin
                task = None
                summary["errors"].append({
                    "plugin_id": plugin_id,
                    "phase": "build_deferred_task",
                    "error": f"{type(exc).__name__}: {exc}",
                })

            if task is not None:
                if not can_run_deferred:
                    reason = (
                        "admission_closed" if not admitted
                        else "quota_exhausted" if quota_cap is not None and quota_cap <= 0
                        else "busy_high_priority"
                    )
                    summary["deferred"].append({
                        "plugin_id": plugin_id,
                        "task_id": task.task_id,
                        "reason": reason,
                    })
                    status = "deferred"
                elif runner is None:
                    summary["deferred"].append({
                        "plugin_id": plugin_id,
                        "task_id": task.task_id,
                        "reason": "no_runner",
                    })
                    status = "deferred"
                else:
                    try:
                        req = task.to_runner_request()
                        runner_result = runner(req)
                        status = "ran_with_runner"
                    except Exception as exc:  # noqa: BLE001 - isolate runner failure
                        summary["errors"].append({
                            "plugin_id": plugin_id,
                            "phase": "runner",
                            "error": f"{type(exc).__name__}: {exc}",
                        })
                        status = "runner_error"

            try:
                emitted = list(provider.collect_proposals(ctx, active_findings, runner_result=runner_result) or ())
            except Exception as exc:  # noqa: BLE001 - isolate broken plugin
                emitted = []
                summary["errors"].append({
                    "plugin_id": plugin_id,
                    "phase": "collect_proposals",
                    "error": f"{type(exc).__name__}: {exc}",
                })

            added = 0
            for prop in emitted:
                if not isinstance(prop, Proposal):
                    summary["errors"].append({
                        "plugin_id": plugin_id,
                        "phase": "collect_proposals",
                        "error": f"TypeError: expected Proposal, got {type(prop).__name__}",
                    })
                    continue
                if is_suppressed(suppressed, prop.fingerprint, cur_now):
                    summary["suppressed_filtered"] += 1
                    continue
                rec = _proposal_to_dict(prop, ts)
                existing = proposals.get(rec["id"])
                if auto_apply_tier1 and rec["risk_tier"] == "tier1_auto":
                    if existing and existing.get("status") == "approved":
                        continue
                    if (
                        existing
                        and existing.get("status") == "applied"
                        and (
                            existing.get("decided_by") != "auto"
                            or existing.get("decided_at") == ts
                        )
                    ):
                        continue
                    if existing:
                        rec["created_at"] = existing.get("created_at", ts)
                    try:
                        res = provider.apply(ctx, prop)
                        apply_result = asdict(res) if isinstance(res, ApplyResult) else {"ok": bool(res)}
                    except Exception as exc:  # noqa: BLE001 - isolate broken plugin
                        apply_result = {
                            "ok": False,
                            "applied": [],
                            "skipped": [],
                            "errors": [f"{type(exc).__name__}: {exc}"],
                            "detail": {},
                        }
                        summary["errors"].append({
                            "plugin_id": plugin_id,
                            "phase": "apply",
                            "error": f"{type(exc).__name__}: {exc}",
                        })
                    rec["status"] = "applied" if apply_result.get("ok") else "failed"
                    rec["decided_by"] = "auto"
                    rec["decided_at"] = ts
                    rec["updated_at"] = ts
                    rec["apply_result"] = apply_result
                    proposals[rec["id"]] = rec
                    summary["auto_applied"].append({
                        "plugin_id": plugin_id,
                        "proposal_id": rec["id"],
                        "fingerprint": rec["fingerprint"],
                        "title": rec["title"],
                        "ok": bool(apply_result.get("ok")),
                    })
                    added += 1
                    continue
                if existing and existing.get("status") in ("approved", "applied", "failed"):
                    continue
                if existing and existing.get("status") == "pending":
                    rec["created_at"] = existing.get("created_at", ts)
                    proposals[rec["id"]] = rec
                    continue
                proposals[rec["id"]] = rec
                added += 1

            offset = stagger_offset(plugin_id, spec.interval_s, spec.stagger_offset_s)
            next_due = cur_now + dt.timedelta(seconds=spec.interval_s + offset)
            state[plugin_id] = {
                "task_id": spec.task_id,
                "last_scan_at": ts,
                "last_run_at": ts,
                "next_due_at": _iso(next_due),
                "interval_s": spec.interval_s,
                "stagger_offset_s": offset,
                "last_status": status,
                "last_error": None,
                "findings": len(active_findings),
                "proposals_added": added,
            }
            summary["ran"].append({
                "plugin_id": plugin_id,
                "task_id": spec.task_id,
                "status": status,
                "findings": len(active_findings),
                "proposals_added": added,
            })
            ran_count += 1

        _write_json(maintenance_dir(sr) / STATE_FILE, state)
        _write_json(maintenance_dir(sr) / PROPOSALS_FILE, proposals)
        digest = _build_digest_unlocked(sr, proposals, suppressed, cap=digest_cap, now=cur_now)
        summary["digest"] = digest

    return summary
