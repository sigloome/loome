"""Self-evolution engine for loome (`delivery.py evolve ...`).

Implements the Meta-Harness read-only evidence bundle, deterministic candidate
extraction across bounded lenses, Karpathy-loop `results.tsv` ledger, GEPA
Pareto improvement check, capped Morning Review Brief (`brief.json`), 30-day
fingerprint suppression (`suppressed.json`), and HITL-linked approve / reject /
rollback lifecycle.

Standard library only; no host tool names or natural-language phrase lists.
"""

from __future__ import annotations

import csv
import datetime as dt
import fcntl
import hashlib
import json
import os
import secrets
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable

import checks as checks_mod
import self_apply
import signals as signals_mod
from core.handoff import hitl as hitl_mod
from core.workflow.run_store import RunStore, default_db_path

EVOLVE_DIR = "evolve"
RESULTS_FILE = "results.tsv"
PROPOSALS_FILE = "proposals.json"
BRIEF_FILE = "brief.json"
SUPPRESSED_FILE = "suppressed.json"
EVIDENCE_DIR = "evidence"
LOCK_FILE = ".lock"

BRIEF_CAP = 5
DEFAULT_SUPPRESS_DAYS = 30
DEFAULT_INTERVAL_S = 86400  # 24 hours (daily idle-only low-priority cycle)

# Normal run outcomes and explicit user cancellations that are not harness faults.
NON_FAULT_CODES = frozenset({
    "needs_decision",
    "nothing_to_do",
    "blocked",
    "done",
    "stopped",
    "abandoned",
})

RISK_TIERS = ("tier0_discard", "tier1_auto", "tier2_review", "tier3_safety")
LENSES = ("failure_miner", "friction_miner", "dreaming_simplifier", "capability_scout")
PROPOSAL_STATUSES = ("pending", "approved", "rejected", "auto_applied", "rolled_back", "discarded")

RESULTS_COLUMNS = (
    "id",
    "timestamp",
    "lens",
    "risk_tier",
    "status",
    "fingerprint",
    "pareto",
    "check_pass",
    "bench_screen_delta",
    "bench_heldout_delta",
    "interruptions_delta",
    "context_budget_delta",
    "review_clean",
    "safety_paths",
    "rollback_ref",
    "hitl_id",
    "title",
)


class EvolveError(Exception):
    """Structured error raised by `evolve` CLI and helpers."""

    def __init__(self, code: str, message: str, **extra: Any):
        super().__init__(message)
        self.code = code
        self.extra = extra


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


def evolve_dir(state_root: str | Path) -> Path:
    return Path(state_root) / EVOLVE_DIR


def _reject_symlink(path: Path) -> None:
    if path.is_symlink():
        raise EvolveError("security", f"{path}: refusing to traverse or modify symlink")


def _ensure_private_dir(path: Path) -> None:
    _reject_symlink(path)
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


@contextmanager
def _lock(sr: Path):
    edir = evolve_dir(sr)
    _ensure_private_dir(edir)
    lock_file = edir / LOCK_FILE
    _reject_symlink(lock_file)
    fd = os.open(str(lock_file), os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _write_private_text(path: Path, text: str, *, mode: int = 0o600) -> None:
    _ensure_private_dir(path.parent)
    _reject_symlink(path)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            os.fchmod(fh.fileno(), mode)
            fh.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _read_json(path: Path, default: Any) -> Any:
    _reject_symlink(path)
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise EvolveError("corrupt_state", f"failed to read {path.name}: {exc}") from exc


def _sanitize_text(text: str) -> str:
    """Redact sensitive data while preserving readable structure."""
    if not text:
        return ""
    finding = signals_mod.find_sensitive_data(text)
    if finding is None:
        return text
    cleaned = signals_mod.redact(text, signals_mod.MAX_DETAIL)
    if signals_mod.find_sensitive_data(cleaned) is not None:
        return f"<redacted:{finding}>"
    return cleaned


def _sanitize_tsv(tsv_text: str) -> str:
    """Sanitize a TSV string cell-by-cell without truncating the file."""
    import io

    out = io.StringIO()
    writer = csv.writer(out, delimiter="\t", lineterminator="\n")
    for row in csv.reader(io.StringIO(tsv_text), delimiter="\t"):
        writer.writerow([_sanitize_text(cell) for cell in row])
    return out.getvalue()


def _sanitize_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return _sanitize_text(obj)
    if isinstance(obj, list):
        return [_sanitize_obj(v) for v in obj]
    if isinstance(obj, dict):
        return {str(k): _sanitize_obj(v) for k, v in obj.items()}
    return obj


def _fingerprint(lens: str, key: str) -> str:
    digest = hashlib.sha256(f"{lens}:{key}".encode("utf-8")).hexdigest()[:12]
    return f"ev-{digest}"


def _new_proposal_id(existing: dict[str, Any]) -> str:
    candidate = f"EV-{secrets.token_hex(4)}"
    while candidate in existing:
        candidate = f"EV-{secrets.token_hex(4)}"
    return candidate


# -- Pareto & scorecard ------------------------------------------------------


def normalize_scorecard(raw: dict[str, Any] | None) -> dict[str, Any]:
    src = raw if isinstance(raw, dict) else {}
    review_raw = src.get("review_clean")
    return {
        "check_pass": bool(src.get("check_pass", False)),
        "bench_screen_delta": float(src.get("bench_screen_delta", 0.0) or 0.0),
        "bench_heldout_delta": float(src.get("bench_heldout_delta", 0.0) or 0.0),
        "interruptions_delta": float(src.get("interruptions_delta", 0.0) or 0.0),
        "context_budget_delta": int(src.get("context_budget_delta", 0) or 0),
        "review_clean": None if review_raw is None else bool(review_raw),
    }


def is_pareto_improvement(scorecard: dict[str, Any] | None) -> bool:
    """Return True iff `scorecard` passes checks, has no regressions, and strictly improves >=1 objective."""
    sc = normalize_scorecard(scorecard)
    if not sc["check_pass"] or sc["review_clean"] is False:
        return False
    non_regressing = (
        sc["bench_screen_delta"] >= 0.0
        and sc["bench_heldout_delta"] >= 0.0
        and sc["interruptions_delta"] <= 0.0
        and sc["context_budget_delta"] <= 0
    )
    strictly_better = (
        sc["bench_screen_delta"] > 0.0
        or sc["bench_heldout_delta"] > 0.0
        or sc["interruptions_delta"] < 0.0
        or sc["context_budget_delta"] < 0
    )
    return bool(non_regressing and strictly_better)


# -- Evidence collection & candidate extraction ------------------------------


def _collect_runs(sr: Path, limit: int) -> list[dict[str, Any]]:
    db_path = default_db_path(sr)
    if not db_path.is_file():
        return []
    rows = RunStore(db_path, read_only=True).list_runs(limit=max(limit * 4, 50))
    interesting = []
    for row in rows:
        status = row.get("status")
        error_code = str(row.get("error_code") or "").strip()
        effective_code = error_code or str(status or "").strip()
        if status != "failed" and effective_code in NON_FAULT_CODES:
            continue
        if status in ("manual", "failed", "stopped") or error_code:
            interesting.append({
                "run_id": row.get("run_id"),
                "kind": row.get("kind"),
                "status": status,
                "task_type": row.get("task_type"),
                "error_code": row.get("error_code"),
                "error_detail": _sanitize_text(str(row.get("error_detail") or "")),
                "wait_reason": row.get("wait_reason"),
                "attempts": row.get("attempts"),
                "updated_at": row.get("updated_at"),
            })
            if len(interesting) >= limit:
                break
    return interesting


def _collect_denials(sr: Path, limit: int) -> list[dict[str, Any]]:
    path = sr / "autopilot" / "denial-summary.json"
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return []
    if not isinstance(data, list):
        return []
    grouped: dict[tuple[str, str, str, str], int] = {}
    for entry in data:
        if not isinstance(entry, dict):
            continue
        key = (
            str(entry.get("tool") or ""),
            str(entry.get("command_prefix") or ""),
            str(entry.get("path_class") or ""),
            str(entry.get("kind") or ""),
        )
        grouped[key] = grouped.get(key, 0) + 1
    out = [
        {"tool": k[0], "command_prefix": _sanitize_text(k[1]), "path_class": k[2], "kind": k[3], "count": count}
        for k, count in sorted(grouped.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    return out[:limit]


def _collect_checks_health(db: Any) -> dict[str, Any]:
    if db is None:
        return {"checks": [], "probation_proposals": []}
    try:
        view = checks_mod.sync(db)
        return _sanitize_obj({
            "probation_proposals": view.get("probation_proposals") or [],
            "orphans": view.get("orphans") or [],
            "suspect": view.get("suspect") or [],
        })
    except Exception as exc:  # noqa: BLE001 - evidence collection stays resilient
        return {"checks": [], "probation_proposals": [], "warning": _sanitize_text(str(exc))}


def _collect_bench(sr: Path, limit: int) -> dict[str, Any]:
    runs_dir = sr / "bench" / "runs"
    if not runs_dir.is_dir():
        return {"total_runs": 0, "runs": []}
    summaries = []
    for run_json in sorted(runs_dir.glob("*/run.json"))[: max(limit * 2, 40)]:
        try:
            data = json.loads(run_json.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            continue
        if not isinstance(data, dict):
            continue
        counts = data.get("counts") if isinstance(data.get("counts"), dict) else {}
        summaries.append({
            "run_id": run_json.parent.name,
            "arm": data.get("arm"),
            "task": data.get("task"),
            "interruptions": counts.get("interruptions"),
            "permission_prompts": counts.get("permission_prompts"),
            "user_interrupts": counts.get("user_interrupts"),
            "cost_usd": counts.get("cost_usd"),
        })
    return {"total_runs": len(summaries), "runs": _sanitize_obj(summaries[:limit])}


def _extract_candidates(
    runs: list[dict[str, Any]],
    denials: list[dict[str, Any]],
    checks_health: dict[str, Any],
    bench: dict[str, Any],
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []

    err_counts: dict[str, int] = {}
    for row in runs:
        status = str(row.get("status") or "").strip()
        code = str(row.get("error_code") or status).strip()
        if not code or (status != "failed" and code in NON_FAULT_CODES):
            continue
        err_counts[code] = err_counts.get(code, 0) + 1
    for code, count in sorted(err_counts.items(), key=lambda kv: (-kv[1], kv[0])):
        candidates.append({
            "fingerprint": _fingerprint("failure_miner", code),
            "lens": "failure_miner",
            "title": f"Investigate recurring run error_code={code} ({count}x)",
            "evidence_summary": f"{count} recent runs ended with error_code/status={code}",
            "impact": min(5.0, float(count)),
            "confidence": 0.8 if count >= 2 else 0.5,
            "review_effort": 1.0,
        })

    for d in denials:
        if d["count"] < 2:
            continue
        key = f"{d['tool']}:{d['command_prefix']}:{d['kind']}"
        candidates.append({
            "fingerprint": _fingerprint("friction_miner", key),
            "lens": "friction_miner",
            "title": f"Reduce repeated denial ({d['tool'] or 'unknown'} x{d['count']})",
            "evidence_summary": f"denial-summary recorded {d['count']} denials for {key}",
            "impact": min(4.0, float(d["count"]) * 0.5),
            "confidence": 0.75,
            "review_effort": 1.0,
        })

    for prop in checks_health.get("probation_proposals") or []:
        alias = str(prop.get("alias") or prop.get("id") or "")
        if not alias:
            continue
        candidates.append({
            "fingerprint": _fingerprint("dreaming_simplifier", f"probation:{alias}"),
            "lens": "dreaming_simplifier",
            "title": f"Review probation/retirement for check {alias}",
            "evidence_summary": f"check {alias} triggered probation threshold",
            "impact": 2.0,
            "confidence": 0.85,
            "review_effort": 0.8,
        })

    for run in bench.get("runs") or []:
        intr = run.get("interruptions")
        if isinstance(intr, (int, float)) and intr >= 3:
            task = str(run.get("task") or run.get("run_id") or "")
            candidates.append({
                "fingerprint": _fingerprint("friction_miner", f"bench:{task}"),
                "lens": "friction_miner",
                "title": f"Reduce interruptions on bench task {task} ({intr})",
                "evidence_summary": f"loome-bench run {run.get('run_id')} recorded {intr} interruptions",
                "impact": min(4.0, float(intr) * 0.6),
                "confidence": 0.7,
                "review_effort": 1.2,
            })

    return candidates


def collect(
    state_root: str | Path,
    *,
    out_dir: str | Path | None = None,
    limit: int = 20,
    db: Any = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Build a read-only evidence bundle directory (0444 files) for an offline proposer."""
    sr = Path(state_root)
    cur_now = _now_utc(now)
    ts_slug = cur_now.strftime("%Y%m%dT%H%M%SZ")
    bundle_dir = Path(out_dir) if out_dir else (evolve_dir(sr) / EVIDENCE_DIR / ts_slug)
    _ensure_private_dir(bundle_dir)

    runs = _collect_runs(sr, limit)
    denials = _collect_denials(sr, limit)
    checks_health = _collect_checks_health(db)
    bench = _collect_bench(sr, limit)
    candidates = _extract_candidates(runs, denials, checks_health, bench)

    results_path = evolve_dir(sr) / RESULTS_FILE
    if results_path.is_file():
        results_tsv = results_path.read_text(encoding="utf-8")
    else:
        results_tsv = "\t".join(RESULTS_COLUMNS) + "\n"

    files_to_write = {
        "runs_summary.json": json.dumps(_sanitize_obj(runs), ensure_ascii=False, indent=2) + "\n",
        "denials_summary.json": json.dumps(_sanitize_obj(denials), ensure_ascii=False, indent=2) + "\n",
        "checks_health.json": json.dumps(_sanitize_obj(checks_health), ensure_ascii=False, indent=2) + "\n",
        "bench_summary.json": json.dumps(_sanitize_obj(bench), ensure_ascii=False, indent=2) + "\n",
        "results_history.tsv": _sanitize_tsv(results_tsv),
        "candidates.json": json.dumps(_sanitize_obj(candidates), ensure_ascii=False, indent=2) + "\n",
    }
    written: list[str] = []
    for name, content in files_to_write.items():
        if signals_mod.find_sensitive_data(content) is not None:
            content = "\n".join(_sanitize_text(line) for line in content.splitlines()) + "\n"
        target = bundle_dir / name
        _write_private_text(target, content, mode=0o400)
        written.append(name)

    return {
        "bundle_dir": str(bundle_dir),
        "collected_at": _iso(cur_now),
        "files": written,
        "counts": {
            "runs": len(runs),
            "denials": len(denials),
            "bench_runs": bench.get("total_runs", 0),
            "candidates": len(candidates),
        },
        "candidates": candidates,
    }


def _load_suppressed(sr: Path) -> dict[str, dict[str, Any]]:
    data = _read_json(evolve_dir(sr) / SUPPRESSED_FILE, {})
    return data if isinstance(data, dict) else {}


def _is_suppressed(suppressed: dict[str, dict[str, Any]], fingerprint: str, now: dt.datetime) -> bool:
    entry = suppressed.get(fingerprint)
    if not isinstance(entry, dict):
        return False
    until = _parse_iso(entry.get("suppressed_until"))
    return until is not None and until > now


def propose(
    state_root: str | Path,
    *,
    out_dir: str | Path | None = None,
    limit: int = 20,
    db: Any = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Collect read-only evidence and build a proposer brief filtering out suppressed fingerprints."""
    sr = Path(state_root)
    cur_now = _now_utc(now)
    collected = collect(sr, out_dir=out_dir, limit=limit, db=db, now=cur_now)
    suppressed = _load_suppressed(sr)
    active = []
    filtered = 0
    for cand in collected["candidates"]:
        if _is_suppressed(suppressed, cand["fingerprint"], cur_now):
            filtered += 1
            continue
        active.append(cand)
    active.sort(
        key=lambda c: (-(float(c.get("impact", 1.0)) * float(c.get("confidence", 1.0)) / max(0.1, float(c.get("review_effort", 1.0)))),
                       c["fingerprint"])
    )
    brief = {
        "generated_at": _iso(cur_now),
        "bundle_dir": collected["bundle_dir"],
        "suppressed_filtered": filtered,
        "candidates": active[:BRIEF_CAP],
    }
    _write_private_text(
        Path(collected["bundle_dir"]) / "proposer_brief.json",
        json.dumps(brief, ensure_ascii=False, indent=2) + "\n",
        mode=0o400,
    )
    return brief


# -- Ledger (results.tsv), proposals & brief ---------------------------------


def _load_proposals(sr: Path) -> dict[str, dict[str, Any]]:
    data = _read_json(evolve_dir(sr) / PROPOSALS_FILE, {})
    return data if isinstance(data, dict) else {}


def _save_proposals(sr: Path, proposals: dict[str, dict[str, Any]]) -> None:
    _write_private_text(
        evolve_dir(sr) / PROPOSALS_FILE,
        json.dumps(proposals, ensure_ascii=False, indent=2) + "\n",
        mode=0o600,
    )


def _append_tsv_row(sr: Path, prop: dict[str, Any], ts: str) -> None:
    path = evolve_dir(sr) / RESULTS_FILE
    _ensure_private_dir(path.parent)
    _reject_symlink(path)
    needs_header = not path.is_file() or path.stat().st_size == 0
    sc = prop.get("scorecard") or {}
    row = [
        prop["id"],
        ts,
        prop["lens"],
        prop["risk_tier"],
        prop["status"],
        prop["fingerprint"],
        "1" if prop.get("pareto") else "0",
        "1" if sc.get("check_pass") else "0",
        str(sc.get("bench_screen_delta", 0.0)),
        str(sc.get("bench_heldout_delta", 0.0)),
        str(sc.get("interruptions_delta", 0.0)),
        str(sc.get("context_budget_delta", 0)),
        "" if sc.get("review_clean") is None else ("1" if sc.get("review_clean") else "0"),
        ",".join(prop.get("safety_paths") or []),
        str(prop.get("rollback_ref") or ""),
        str(prop.get("hitl_id") or ""),
        str(prop.get("title") or "").replace("\t", " ").replace("\n", " "),
    ]
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "a", encoding="utf-8", newline="") as fh:
        os.fchmod(fh.fileno(), 0o600)
        writer = csv.writer(fh, delimiter="\t", lineterminator="\n")
        if needs_header:
            writer.writerow(list(RESULTS_COLUMNS))
        writer.writerow(row)


def _rank_key(prop: dict[str, Any]) -> tuple[float, int, str]:
    tier_weight = {"tier3_safety": 0, "tier2_review": 1, "tier1_auto": 2, "tier0_discard": 3}.get(
        prop.get("risk_tier", ""), 4
    )
    impact = float(prop.get("impact", 1.0) or 1.0)
    confidence = float(prop.get("confidence", 1.0) or 1.0)
    effort = max(0.1, float(prop.get("review_effort", 1.0) or 1.0))
    score = (impact * confidence) / effort
    return (-score, tier_weight, str(prop.get("created_at") or ""))


def _actions_for(prop: dict[str, Any]) -> list[str]:
    if prop.get("status") == "auto_applied":
        return ["keep", "rollback"] if prop.get("rollback_ref") else ["keep"]
    if prop.get("status") == "pending":
        return ["approve", "reject", "defer"]
    return []


def _build_brief_unlocked(sr: Path, *, limit: int = BRIEF_CAP, now: dt.datetime | None = None) -> dict[str, Any]:
    cur_now = _now_utc(now)
    proposals = _load_proposals(sr)
    suppressed = _load_suppressed(sr)

    candidates: list[dict[str, Any]] = []
    suppressed_filtered = 0
    for prop in proposals.values():
        if prop.get("status") not in ("pending", "auto_applied"):
            continue
        fp = str(prop.get("fingerprint") or "")
        if fp and _is_suppressed(suppressed, fp, cur_now):
            suppressed_filtered += 1
            continue
        candidates.append(prop)

    candidates.sort(key=_rank_key)
    shown = candidates[: max(0, limit)]
    brief = {
        "generated_at": _iso(cur_now),
        "cap": limit,
        "total_candidates": len(candidates),
        "suppressed_filtered": suppressed_filtered,
        "items": [
            {
                "id": p["id"],
                "title": p["title"],
                "lens": p["lens"],
                "risk_tier": p["risk_tier"],
                "status": p["status"],
                "fingerprint": p["fingerprint"],
                "created_at": p.get("created_at"),
                "evidence_summary": p.get("evidence_summary", ""),
                "changed_files": list(p.get("changed_files") or []),
                "safety_paths": list(p.get("safety_paths") or []),
                "scorecard": dict(p.get("scorecard") or {}),
                "pareto": bool(p.get("pareto")),
                "branch": p.get("branch"),
                "rollback_ref": p.get("rollback_ref"),
                "hitl_id": p.get("hitl_id"),
                "actions": _actions_for(p),
            }
            for p in shown
        ],
    }
    _write_private_text(
        evolve_dir(sr) / BRIEF_FILE,
        json.dumps(brief, ensure_ascii=False, indent=2) + "\n",
        mode=0o600,
    )
    return brief


def build_brief(state_root: str | Path, *, limit: int = BRIEF_CAP, now: dt.datetime | None = None) -> dict[str, Any]:
    """Build and persist the capped (max 5 ranked) Morning Review Brief JSON."""
    sr = Path(state_root)
    with _lock(sr):
        return _build_brief_unlocked(sr, limit=limit, now=now)


def record_proposal(
    state_root: str | Path,
    *,
    title: str,
    lens: str = "failure_miner",
    risk_tier: str = "tier2_review",
    evidence_summary: str = "",
    changed_files: list[str] | None = None,
    safety_paths: list[str] | None = None,
    scorecard: dict[str, Any] | None = None,
    fingerprint: str | None = None,
    branch: str | None = None,
    rollback_ref: str | None = None,
    status: str | None = None,
    impact: float = 1.0,
    confidence: float = 1.0,
    review_effort: float = 1.0,
    open_hitl: bool = True,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Record a proposal/trial into `proposals.json`, `results.tsv`, and `brief.json`."""
    sr = Path(state_root)
    cur_now = _now_utc(now)
    ts = _iso(cur_now)
    if not isinstance(title, str) or not title.strip():
        raise EvolveError("usage", "title must be a non-empty string")
    if lens not in LENSES:
        raise EvolveError("usage", f"unknown lens {lens!r}; expected one of: {', '.join(LENSES)}")
    if risk_tier not in RISK_TIERS:
        raise EvolveError("usage", f"unknown risk_tier {risk_tier!r}; expected one of: {', '.join(RISK_TIERS)}")

    files = [str(f) for f in (changed_files or []) if str(f).strip()]
    detected = set(self_apply.self_proposed_blocked_paths(files))
    detected.update(str(s) for s in (safety_paths or []) if str(s).strip())
    merged_safety = sorted(detected)
    effective_tier = "tier3_safety" if merged_safety else risk_tier

    sc = normalize_scorecard(scorecard)
    pareto = is_pareto_improvement(sc)
    eff_status = status
    if eff_status is None:
        if effective_tier == "tier0_discard":
            eff_status = "discarded"
        elif effective_tier == "tier1_auto" and rollback_ref:
            eff_status = "auto_applied"
        else:
            eff_status = "pending"
    if eff_status not in PROPOSAL_STATUSES:
        raise EvolveError("usage", f"unknown status {eff_status!r}")
    if effective_tier == "tier3_safety" and eff_status == "auto_applied":
        raise EvolveError("safety_path_requires_human", "tier3_safety proposals cannot have status 'auto_applied'")

    fp = fingerprint.strip() if isinstance(fingerprint, str) and fingerprint.strip() else _fingerprint(lens, title.strip())
    with _lock(sr):
        proposals = _load_proposals(sr)
        prop_id = _new_proposal_id(proposals)

        hitl_id: str | None = None
        if open_hitl and eff_status == "pending" and effective_tier in ("tier2_review", "tier3_safety"):
            is_hard = effective_tier == "tier3_safety"
            evolve_origin = {"kind": "evolve", "ref": prop_id, "tier": effective_tier, "fingerprint": fp}
            evolve_payload = {
                "kind": "evolve_proposal",
                "proposal_id": prop_id,
                "risk_tier": effective_tier,
                "title": _sanitize_text(title.strip()),
                "evidence_summary": _sanitize_text(evidence_summary or ""),
                "changed_files": files[:30],
                "safety_paths": merged_safety[:30],
                "pareto": bool(pareto),
                "branch": branch or "",
                "choice_effects": {
                    "approve": {"label": "批准", "effect": "记录批准，后续按流程应用该演进提案。", "reversible": True, "next": "进入应用流程"},
                    "reject": {"label": "拒绝", "effect": "拒绝并关闭该演进提案。", "reversible": False, "next": "不再应用"},
                    "defer": {"label": "推迟", "effect": "暂不处理，保留后续再议。", "reversible": True, "next": "保持挂起"},
                },
            }
            if is_hard:
                hitl_item = hitl_mod.request_hard_gate(
                    sr,
                    work_item_id=prop_id,
                    gate="evolve_safety",
                    hitl_type="permission_admin",
                    title=f"[{effective_tier}] {title.strip()}",
                    body=_sanitize_text(evidence_summary or title.strip()),
                    choices=["approve", "reject", "defer"],
                    recommended=None,
                    urgency="normal",
                    origin=evolve_origin,
                    payload=evolve_payload,
                    now=cur_now,
                )
            else:
                hitl_item = hitl_mod.request_acceptance(
                    sr,
                    work_item_id=prop_id,
                    run_id=prop_id,
                    gate="evolve_review",
                    hitl_type="acceptance_release",
                    title=f"[{effective_tier}] {title.strip()}",
                    body=_sanitize_text(evidence_summary or title.strip()),
                    choices=["approve", "reject", "defer"],
                    recommended="approve" if pareto else None,
                    urgency="normal",
                    origin=evolve_origin,
                    payload=evolve_payload,
                    now=cur_now,
                )
            hitl_id = hitl_item["id"]

        prop = {
            "id": prop_id,
            "created_at": ts,
            "updated_at": ts,
            "lens": lens,
            "risk_tier": effective_tier,
            "status": eff_status,
            "title": _sanitize_text(title.strip()),
            "fingerprint": fp,
            "evidence_summary": _sanitize_text(evidence_summary),
            "changed_files": files,
            "safety_paths": merged_safety,
            "scorecard": sc,
            "pareto": pareto,
            "branch": branch,
            "rollback_ref": rollback_ref,
            "hitl_id": hitl_id,
            "impact": float(impact),
            "confidence": float(confidence),
            "review_effort": float(review_effort),
            "decided_by": None,
            "decided_at": None,
            "reason": None,
        }
        proposals[prop_id] = prop
        _save_proposals(sr, proposals)
        _append_tsv_row(sr, prop, ts)
        _build_brief_unlocked(sr, now=cur_now)
        return prop


def _close_linked_hitl(sr: Path, prop: dict[str, Any], answer: str, by: str, now: dt.datetime) -> None:
    hitl_id = prop.get("hitl_id")
    if not hitl_id:
        return
    try:
        item = hitl_mod.get(sr, hitl_id)
    except hitl_mod.HitlError:
        return
    if item.get("status") == "open":
        hitl_mod.close_item(sr, hitl_id, reason="answered", answer=answer, by=by, now=now)


def approve(state_root: str | Path, proposal_id: str, *, by: str, now: dt.datetime | None = None) -> dict[str, Any]:
    """Approve a pending self-upgrade proposal and close its linked HITL item."""
    if not isinstance(by, str) or not by.strip():
        raise EvolveError("usage", "--by must be a non-empty actor name")
    sr = Path(state_root)
    cur_now = _now_utc(now)
    ts = _iso(cur_now)
    with _lock(sr):
        proposals = _load_proposals(sr)
        prop = proposals.get(proposal_id)
        if prop is None:
            raise EvolveError("not_found", f"unknown proposal {proposal_id!r}")
        if prop["status"] not in ("pending", "approved"):
            raise EvolveError("invalid_state", f"proposal {proposal_id} is {prop['status']!r}, cannot approve")
        prop["status"] = "approved"
        prop["decided_by"] = by.strip()
        prop["decided_at"] = ts
        prop["updated_at"] = ts
        _close_linked_hitl(sr, prop, "approve", by.strip(), cur_now)
        _save_proposals(sr, proposals)
        _append_tsv_row(sr, prop, ts)
        _build_brief_unlocked(sr, now=cur_now)
        return prop


def reject(
    state_root: str | Path,
    proposal_id: str,
    *,
    by: str,
    suppress_days: int = DEFAULT_SUPPRESS_DAYS,
    reason: str = "",
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Reject a proposal, suppress its fingerprint for `suppress_days` days, and close its HITL item."""
    if not isinstance(by, str) or not by.strip():
        raise EvolveError("usage", "--by must be a non-empty actor name")
    if suppress_days < 0:
        raise EvolveError("usage", "--suppress-days must be >= 0")
    sr = Path(state_root)
    cur_now = _now_utc(now)
    ts = _iso(cur_now)
    with _lock(sr):
        proposals = _load_proposals(sr)
        prop = proposals.get(proposal_id)
        if prop is None:
            raise EvolveError("not_found", f"unknown proposal {proposal_id!r}")
        if prop["status"] not in ("pending", "rejected"):
            raise EvolveError("invalid_state", f"proposal {proposal_id} is {prop['status']!r}, cannot reject")
        prop["status"] = "rejected"
        prop["decided_by"] = by.strip()
        prop["decided_at"] = ts
        prop["updated_at"] = ts
        prop["reason"] = _sanitize_text(reason)

        suppressed = _load_suppressed(sr)
        if suppress_days > 0:
            until = _iso(cur_now + dt.timedelta(days=suppress_days))
            suppressed[prop["fingerprint"]] = {
                "fingerprint": prop["fingerprint"],
                "proposal_id": proposal_id,
                "rejected_by": by.strip(),
                "rejected_at": ts,
                "suppressed_until": until,
                "reason": prop["reason"],
            }
            _write_private_text(
                evolve_dir(sr) / SUPPRESSED_FILE,
                json.dumps(suppressed, ensure_ascii=False, indent=2) + "\n",
                mode=0o600,
            )

        _close_linked_hitl(sr, prop, "reject", by.strip(), cur_now)
        _save_proposals(sr, proposals)
        _append_tsv_row(sr, prop, ts)
        _build_brief_unlocked(sr, now=cur_now)
        return prop


def rollback_proposal(
    state_root: str | Path,
    ref_or_id: str,
    *,
    by: str,
    repo: str | Path | None = None,
    run: Callable[..., Any] = self_apply._run,
    home: Path | None = None,
    push: bool = False,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Roll back a `refs/loome/rollback/...` ref (or proposal ID) and update proposal state."""
    if not isinstance(by, str) or not by.strip():
        raise EvolveError("usage", "--by must be a non-empty actor name")
    sr = Path(state_root)
    cur_now = _now_utc(now)
    ts = _iso(cur_now)
    with _lock(sr):
        proposals = _load_proposals(sr)

        matched_prop: dict[str, Any] | None = proposals.get(ref_or_id)
        if matched_prop is not None:
            rollback_ref = matched_prop.get("rollback_ref")
            if not rollback_ref:
                raise EvolveError("no_rollback_ref", f"proposal {ref_or_id} has no rollback_ref")
        else:
            rollback_ref = ref_or_id
            for p in proposals.values():
                if p.get("rollback_ref") == rollback_ref:
                    matched_prop = p
                    break

        if repo is None:
            raise EvolveError("no_checkout", "no loome source checkout available for rollback")

        res = self_apply.rollback(repo, str(rollback_ref), run=run, home=home, push=push)
        if not res.get("ok"):
            raise EvolveError(str(res.get("code") or "rollback_failed"), str(res.get("detail") or "rollback failed"),
                              rollback_ref=rollback_ref)

        if matched_prop is not None:
            matched_prop["status"] = "rolled_back"
            matched_prop["decided_by"] = by.strip()
            matched_prop["decided_at"] = ts
            matched_prop["updated_at"] = ts
            _save_proposals(sr, proposals)
            _append_tsv_row(sr, matched_prop, ts)
            _build_brief_unlocked(sr, now=cur_now)

        return {**res, "proposal_id": matched_prop["id"] if matched_prop else None, "rolled_back_by": by.strip()}


def status(state_root: str | Path, *, now: dt.datetime | None = None) -> dict[str, Any]:
    """Compact summary ready for the unified dashboard (`open_by_tier`, `acceptance_rate`, `last_run`, `suppressed_count`)."""
    sr = Path(state_root)
    cur_now = _now_utc(now)
    proposals = _load_proposals(sr)
    suppressed = _load_suppressed(sr)

    open_by_tier = {"tier1_auto": 0, "tier2_review": 0, "tier3_safety": 0}
    counts = {"proposed": len(proposals), "approved": 0, "rejected": 0,
              "auto_applied": 0, "rolled_back": 0, "discarded": 0}
    last_run: str | None = None

    for prop in proposals.values():
        st = prop.get("status")
        tier = prop.get("risk_tier")
        if st == "pending" and tier in open_by_tier:
            open_by_tier[tier] += 1
        if st in counts:
            counts[st] += 1
        updated = prop.get("updated_at") or prop.get("created_at")
        if isinstance(updated, str) and (last_run is None or updated > last_run):
            last_run = updated

    ev_dir = evolve_dir(sr) / EVIDENCE_DIR
    if ev_dir.is_dir():
        for child in sorted(ev_dir.iterdir(), reverse=True):
            if child.is_dir():
                brief_path = child / "proposer_brief.json"
                if brief_path.is_file():
                    try:
                        gen = json.loads(brief_path.read_text(encoding="utf-8")).get("generated_at")
                        if isinstance(gen, str) and (last_run is None or gen > last_run):
                            last_run = gen
                    except (OSError, ValueError):
                        pass
                break

    decided = counts["approved"] + counts["rejected"]
    acceptance_rate = round(counts["approved"] / decided, 4) if decided > 0 else None
    active_suppressed = sum(1 for fp in suppressed if _is_suppressed(suppressed, fp, cur_now))

    return {
        "open_by_tier": open_by_tier,
        "open_total": sum(open_by_tier.values()),
        "acceptance_rate": acceptance_rate,
        "counts": counts,
        "last_run": last_run,
        "suppressed_count": active_suppressed,
    }
