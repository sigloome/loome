"""skill-manager scheduled_task plugin (standard library only).

Deterministic fast scan checks `SKILL.md` files against the size budget
(default <=200 lines and <=8000 characters) and emits findings for Hub-and-Spoke
slimming review. Downstream WI-c7f9d914 extends this plugin with A/B transcript
slimming and held-out trigger evaluation.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from core.workflow.scheduled_task import (
    ApplyResult,
    DeferredTask,
    Proposal,
    ScanFinding,
    ScheduleSpec,
)

PLUGIN_ID = "skill-manager"
DEFAULT_INTERVAL_S = 86400
DEFAULT_STAGGER_S = 1800
DEFAULT_MAX_LINES = 200
DEFAULT_MAX_CHARS = 8000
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


def _skills_dirs(ctx: Any) -> list[Path]:
    extra = _extra(ctx)
    raw = extra.get("skills_dirs")
    if raw:
        return [Path(p) for p in raw if Path(p).is_dir()]
    proj = extra.get("project_root") or getattr(ctx, "project_root", None)
    if proj:
        candidate = Path(proj) / "core" / "skills"
        if candidate.is_dir():
            return [candidate]
    return []


class SkillManagerPlugin:
    plugin_id = PLUGIN_ID

    def schedule_spec(self, ctx: Any) -> ScheduleSpec:
        pcfg = _plugin_cfg(ctx)
        return ScheduleSpec(
            task_id=f"{PLUGIN_ID}.daily",
            interval_s=int(pcfg.get("interval_s") or DEFAULT_INTERVAL_S),
            stagger_offset_s=DEFAULT_STAGGER_S,
            requires_runner=True,
            description="Check SKILL.md size budget (<=200 lines / <=8000 chars) and queue slimming reviews",
        )

    def scan(self, ctx: Any) -> list[ScanFinding]:
        extra = _extra(ctx)
        pcfg = _plugin_cfg(ctx)
        max_lines = int(extra.get("max_skill_lines") or pcfg.get("max_skill_lines") or DEFAULT_MAX_LINES)
        max_chars = int(extra.get("max_skill_chars") or pcfg.get("max_skill_chars") or DEFAULT_MAX_CHARS)
        max_findings = int(extra.get("max_findings") or pcfg.get("max_findings") or DEFAULT_MAX_FINDINGS)
        findings: list[ScanFinding] = []
        for sdir in _skills_dirs(ctx):
            for skill_md in sorted(sdir.rglob("SKILL.md")):
                try:
                    text = skill_md.read_text(encoding="utf-8")
                except OSError:
                    continue
                line_count = len(text.splitlines())
                char_count = len(text)
                if line_count > max_lines or char_count > max_chars:
                    skill_name = skill_md.parent.name
                    findings.append(ScanFinding(
                        fingerprint=_fp(f"size:{skill_name}"),
                        plugin_id=PLUGIN_ID,
                        title=f"SKILL.md over budget: {skill_name} ({line_count} lines, {char_count} chars)",
                        summary=(
                            f"{skill_md} exceeds budget ({max_lines} lines / {max_skill_chars_label(max_chars)} chars)."
                        ),
                        severity="medium",
                        kind="skill_size_budget",
                        evidence={
                            "skill": skill_name,
                            "path": str(skill_md),
                            "lines": line_count,
                            "chars": char_count,
                            "max_lines": max_lines,
                            "max_chars": max_chars,
                        },
                        needs_agent=True,
                    ))
                    if len(findings) >= max_findings:
                        return findings
        return findings

    def build_deferred_task(self, ctx: Any, findings: list[ScanFinding]) -> DeferredTask | None:
        relevant = [f for f in findings if f.needs_agent]
        if not relevant:
            return None
        extra = _extra(ctx)
        cwd = extra.get("project_root") or getattr(ctx, "project_root", None) or "."
        lines = [f"- [{f.kind}] {f.title}: {f.summary}" for f in relevant[:10]]
        prompt = (
            "Review these oversized SKILL.md findings (read-only) and propose Hub-and-Spoke splits:\n"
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
                impact=2.0,
                confidence=0.9,
                review_effort=1.0,
                evidence_refs=(str(f.evidence.get("path") or ""),),
                payload={"kind": f.kind, "evidence": dict(f.evidence)},
            ))
        return out

    def apply(self, ctx: Any, proposal: Proposal) -> ApplyResult:
        return ApplyResult(
            ok=False,
            skipped=[proposal.id or proposal.fingerprint],
            detail={"reason": "skill refactors require reviewed branch changes"},
        )


def max_skill_chars_label(limit: int) -> str:
    return str(limit)


PROVIDER = SkillManagerPlugin()
