"""doc-gardening scheduled_task plugin (standard library only).

Deterministic fast scan checks Markdown docs under the target repo root for broken
relative links and oversized docs. Deferred read-only analysis summarizes drift fixes
via `core/runner`.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from core.workflow.scheduled_task import (
    ApplyResult,
    DeferredTask,
    Proposal,
    ScanFinding,
    ScheduleSpec,
)

PLUGIN_ID = "doc-gardening"
DEFAULT_INTERVAL_S = 86400
DEFAULT_STAGGER_S = 0
DEFAULT_MAX_DOC_LINES = 500
DEFAULT_MAX_FINDINGS = 20

_LINK_RE = re.compile(r"\]\(([^)#\s]+)(?:#[^)\s]*)?\)")
_SKIP_DIRS = frozenset((".git", ".loome", "node_modules", "__pycache__", ".tmp"))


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


def _doc_roots(ctx: Any) -> list[Path]:
    extra = _extra(ctx)
    raw = extra.get("doc_roots")
    if raw:
        return [Path(p) for p in raw if Path(p).exists()]
    proj = extra.get("project_root") or getattr(ctx, "project_root", None)
    if proj:
        root = Path(proj)
        candidates = [root / "docs", root / "core"]
        return [p for p in candidates if p.is_dir()]
    return []


def _iter_markdown(roots: list[Path]) -> list[Path]:
    files: list[Path] = []
    for root in roots:
        if root.is_file() and root.suffix.lower() == ".md":
            files.append(root)
            continue
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.md")):
            if any(part in _SKIP_DIRS for part in path.relative_to(root).parts):
                continue
            files.append(path)
    return files


class DocGardeningPlugin:
    plugin_id = PLUGIN_ID

    def schedule_spec(self, ctx: Any) -> ScheduleSpec:
        pcfg = _plugin_cfg(ctx)
        return ScheduleSpec(
            task_id=f"{PLUGIN_ID}.daily",
            interval_s=int(pcfg.get("interval_s") or DEFAULT_INTERVAL_S),
            stagger_offset_s=DEFAULT_STAGGER_S,
            requires_runner=True,
            description="Check Markdown docs for broken relative links and size drift",
        )

    def scan(self, ctx: Any) -> list[ScanFinding]:
        extra = _extra(ctx)
        pcfg = _plugin_cfg(ctx)
        max_lines = int(extra.get("max_doc_lines") or pcfg.get("max_doc_lines") or DEFAULT_MAX_DOC_LINES)
        max_findings = int(extra.get("max_findings") or pcfg.get("max_findings") or DEFAULT_MAX_FINDINGS)
        findings: list[ScanFinding] = []
        for md in _iter_markdown(_doc_roots(ctx)):
            try:
                text = md.read_text(encoding="utf-8")
            except OSError:
                continue
            line_count = len(text.splitlines())
            if line_count > max_lines:
                findings.append(ScanFinding(
                    fingerprint=_fp(f"size:{md}"),
                    plugin_id=PLUGIN_ID,
                    title=f"Oversized doc: {md.name} ({line_count} lines)",
                    summary=f"{md} exceeds {max_lines} lines.",
                    severity="low",
                    kind="doc_size",
                    evidence={"path": str(md), "lines": line_count, "limit": max_lines},
                    needs_agent=True,
                ))
                if len(findings) >= max_findings:
                    return findings
            for raw_target in _LINK_RE.findall(text):
                if "://" in raw_target or raw_target.startswith(("mailto:", "/")):
                    continue
                target = (md.parent / raw_target).resolve()
                if not target.exists():
                    findings.append(ScanFinding(
                        fingerprint=_fp(f"link:{md}:{raw_target}"),
                        plugin_id=PLUGIN_ID,
                        title=f"Broken relative link in {md.name}: {raw_target}",
                        summary=f"{md} links to missing target {raw_target}.",
                        severity="medium",
                        kind="broken_link",
                        evidence={"path": str(md), "target": raw_target},
                        needs_agent=True,
                    ))
                    if len(findings) >= max_findings:
                        return findings
            if len(findings) >= max_findings:
                return findings
        return findings

    def build_deferred_task(self, ctx: Any, findings: list[ScanFinding]) -> DeferredTask | None:
        relevant = [f for f in findings if f.needs_agent]
        if not relevant:
            return None
        extra = _extra(ctx)
        cwd = extra.get("project_root") or getattr(ctx, "project_root", None) or Path(".")
        lines = [f"- [{f.kind}] {f.title}: {f.summary}" for f in relevant[:10]]
        prompt = (
            "Review these document health findings (read-only) and propose minimal fixes:\n"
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
        proposals: list[Proposal] = []
        for f in findings:
            proposals.append(Proposal(
                fingerprint=f.fingerprint,
                plugin_id=PLUGIN_ID,
                title=f.title,
                summary=f.summary,
                risk_tier="tier2_review",
                impact=2.0 if f.severity == "medium" else 1.0,
                confidence=0.9 if f.kind == "broken_link" else 0.8,
                review_effort=1.0,
                evidence_refs=(str(f.evidence.get("path") or ""),),
                payload={"kind": f.kind, "evidence": dict(f.evidence)},
            ))
        return proposals

    def apply(self, ctx: Any, proposal: Proposal) -> ApplyResult:
        return ApplyResult(
            ok=False,
            skipped=[proposal.id or proposal.fingerprint],
            detail={"reason": "doc edits require explicit review or branch workflow"},
        )


PROVIDER = DocGardeningPlugin()
