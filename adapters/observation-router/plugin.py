"""observation-router scheduled_task plugin (standard library only).

Deterministic fast scan reads pending items from `<state-root>/observations/queue.jsonl`
(read-only, refusing symlinks) and detects duplicate fingerprints or unrouted pending
batches needing cross-target triage.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

from core.workflow.scheduled_task import (
    ApplyResult,
    DeferredTask,
    Proposal,
    ScanFinding,
    ScheduleSpec,
)

PLUGIN_ID = "observation-router"
DEFAULT_INTERVAL_S = 43200
DEFAULT_STAGGER_S = 1200
DEFAULT_MAX_FINDINGS = 20


def _fp(key: str) -> str:
    return f"{PLUGIN_ID}:{hashlib.sha256(key.encode('utf-8')).hexdigest()[:12]}"


def _extra(ctx: Any) -> dict[str, Any]:
    return dict(getattr(ctx, "extra", None) or {})


def _plugin_cfg(ctx: Any) -> dict[str, Any]:
    extra = _extra(ctx)
    all_cfgs = extra.get("plugin_configs")
    if isinstance(all_cfgs, dict) and isinstance(all_cfgs.get(PLUGIN_ID), dict):
        return dict(all_cfgs[PLUGIN_ID])
    return {}


def _read_observations(ctx: Any) -> list[dict[str, Any]]:
    extra = _extra(ctx)
    if "observations" in extra:
        return [o for o in (extra.get("observations") or ()) if isinstance(o, dict)]
    sr = extra.get("state_root") or getattr(ctx, "state_root", None)
    if not sr:
        return []
    qpath = Path(sr) / "observations" / "queue.jsonl"
    if qpath.parent.is_symlink() or qpath.is_symlink():
        raise PermissionError(f"refusing symlinked observation path: {qpath}")
    if not qpath.is_file():
        return []
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(qpath, flags)
    items: list[dict[str, Any]] = []
    with os.fdopen(fd, "r", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                items.append(row)
    return items


class ObservationRouterPlugin:
    plugin_id = PLUGIN_ID

    def schedule_spec(self, ctx: Any) -> ScheduleSpec:
        pcfg = _plugin_cfg(ctx)
        interval_s = int(pcfg.get("interval_s") or DEFAULT_INTERVAL_S)
        return ScheduleSpec(
            task_id=f"{PLUGIN_ID}.twice_daily",
            interval_s=interval_s,
            stagger_offset_s=DEFAULT_STAGGER_S,
            requires_runner=True,
            description="Deduplicate and route pending observations from staging queue",
        )

    def scan(self, ctx: Any) -> list[ScanFinding]:
        extra = _extra(ctx)
        pcfg = _plugin_cfg(ctx)
        max_findings = int(extra.get("max_findings") or pcfg.get("max_findings") or DEFAULT_MAX_FINDINGS)
        items = _read_observations(ctx)
        by_fp: dict[str, list[dict[str, Any]]] = {}
        pending: list[dict[str, Any]] = []
        for item in items:
            if item.get("status", "pending") != "pending":
                continue
            pending.append(item)
            fp_key = str(item.get("fingerprint") or "").strip()
            if fp_key:
                by_fp.setdefault(fp_key, []).append(item)

        findings: list[ScanFinding] = []
        for fp_key, group in by_fp.items():
            if len(group) > 1:
                findings.append(ScanFinding(
                    fingerprint=_fp(f"dup:{fp_key}"),
                    plugin_id=PLUGIN_ID,
                    title=f"Duplicate observation fingerprint {fp_key} ({len(group)} items)",
                    summary=f"{len(group)} pending observations share fingerprint {fp_key}.",
                    severity="medium",
                    kind="duplicate_observation",
                    evidence={"fingerprint": fp_key, "count": len(group)},
                    needs_agent=False,
                ))
                if len(findings) >= max_findings:
                    return findings

        if pending and len(findings) < max_findings:
            findings.append(ScanFinding(
                fingerprint=_fp(f"pending_batch:{len(pending)}"),
                plugin_id=PLUGIN_ID,
                title=f"{len(pending)} pending observation(s) awaiting routing",
                summary="Review pending staging observations for cross-target deduplication and promotion.",
                severity="low",
                kind="pending_routing",
                evidence={"pending_count": len(pending)},
                needs_agent=True,
            ))
        return findings

    def build_deferred_task(self, ctx: Any, findings: list[ScanFinding]) -> DeferredTask | None:
        relevant = [f for f in findings if f.needs_agent]
        if not relevant:
            return None
        extra = _extra(ctx)
        cwd = extra.get("project_root") or getattr(ctx, "project_root", None) or "."
        lines = [f"- [{f.kind}] {f.title}: {f.summary}" for f in relevant[:10]]
        prompt = (
            "Analyze these pending observation queue findings (read-only) and suggest routing targets:\n"
            + "\n".join(lines)
        )
        return DeferredTask(
            task_id=f"{PLUGIN_ID}.analyze",
            plugin_id=PLUGIN_ID,
            prompt=prompt,
            cwd=cwd,
            findings=tuple(f.fingerprint for f in relevant),
        )

    def collect_proposals(
        self, ctx: Any, findings: list[ScanFinding], runner_result: Any = None
    ) -> list[Proposal]:
        out: list[Proposal] = []
        for f in findings:
            out.append(Proposal(
                fingerprint=f.fingerprint,
                plugin_id=PLUGIN_ID,
                title=f.title,
                summary=f.summary,
                risk_tier="tier2_review",
                impact=2.0 if f.kind == "duplicate_observation" else 1.5,
                confidence=0.85,
                review_effort=1.0,
                evidence_refs=(),
                payload={"kind": f.kind, "evidence": dict(f.evidence)},
            ))
        return out

    def apply(self, ctx: Any, proposal: Proposal) -> ApplyResult:
        return ApplyResult(
            ok=False,
            skipped=[proposal.id or proposal.fingerprint],
            detail={"reason": "observation routing promotion requires explicit confirmation"},
        )


PROVIDER = ObservationRouterPlugin()
