"""decision-manager scheduled_task plugin (standard library only).

Deterministic fast scan inspects decision records supplied via `ctx.extra["decisions"]`
for missing required labels (`type`, `scope`), missing verbatim `user_words`, and
duplicate normalized questions across active `decided` records.
"""

from __future__ import annotations

import hashlib
import json
import os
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

PLUGIN_ID = "decision-manager"
DEFAULT_INTERVAL_S = 86400
DEFAULT_STAGGER_S = 600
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


def _norm(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


class DecisionManagerPlugin:
    plugin_id = PLUGIN_ID

    def schedule_spec(self, ctx: Any) -> ScheduleSpec:
        pcfg = _plugin_cfg(ctx)
        return ScheduleSpec(
            task_id=f"{PLUGIN_ID}.daily",
            interval_s=int(pcfg.get("interval_s") or DEFAULT_INTERVAL_S),
            stagger_offset_s=DEFAULT_STAGGER_S,
            requires_runner=True,
            description="Audit decision records for duplicate questions, missing labels or missing user_words",
        )

    def _load_decisions(self, ctx: Any, extra: dict[str, Any]) -> list[dict[str, Any]]:
        if "decisions" in extra:
            return list(extra.get("decisions") or ())
        proj = extra.get("project_root") or getattr(ctx, "project_root", None)
        if not proj:
            return []
        rec_path = Path(proj) / ".loome" / "records.loome.jsonl"
        if rec_path.parent.is_symlink() or rec_path.is_symlink() or not rec_path.is_file():
            return []
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(rec_path, flags)
            with os.fdopen(fd, "r", encoding="utf-8") as fh:
                raw_lines = fh.read().splitlines()
        except OSError:
            return []
        versions: dict[str, dict[str, Any]] = {}
        heads: dict[str, dict[str, Any]] = {}
        flat: list[dict[str, Any]] = []
        superseded_adds: set[tuple[str, str, str]] = set()
        superseded_rems: set[str] = set()
        for line in raw_lines:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            rtype = rec.get("type")
            if rtype == "link_event" and rec.get("rel") == "supersedes":
                op = rec.get("op")
                event_id = str(rec.get("event_id") or "")
                dst = str(rec.get("dst") or "")
                src = str(rec.get("src") or "")
                if op == "add" and dst:
                    superseded_adds.add((src, dst, event_id))
                elif op == "remove":
                    for rid in (rec.get("removes") or ()):
                        superseded_rems.add(str(rid))
                continue
            if rec.get("kind") != "decision":
                continue
            if rtype == "version" and isinstance(rec.get("hash"), str):
                versions[rec["hash"]] = rec
            elif rtype == "head" and isinstance(rec.get("id"), str):
                heads[rec["id"]] = rec
            elif rtype is None and isinstance(rec.get("data"), dict):
                flat.append(rec)
        superseded_ids = {dst for _src, dst, tag in superseded_adds if tag not in superseded_rems}
        if heads or versions:
            rows: list[dict[str, Any]] = []
            for hrec in heads.values():
                if hrec["id"] in superseded_ids:
                    continue
                ver = versions.get(str(hrec.get("head") or ""))
                if ver is None or not isinstance(ver.get("data"), dict):
                    continue
                rows.append({
                    "id": hrec["id"],
                    "alias": hrec.get("alias") or ver.get("alias") or hrec["id"],
                    "kind": "decision",
                    "data": ver["data"],
                })
            return rows
        return [r for r in flat if r.get("id") not in superseded_ids]

    def scan(self, ctx: Any) -> list[ScanFinding]:
        extra = _extra(ctx)
        pcfg = _plugin_cfg(ctx)
        decisions = self._load_decisions(ctx, extra)
        max_findings = int(extra.get("max_findings") or pcfg.get("max_findings") or DEFAULT_MAX_FINDINGS)
        findings: list[ScanFinding] = []
        by_question: dict[str, list[str]] = {}

        for rec in decisions:
            if not isinstance(rec, dict):
                continue
            data = rec.get("data") if isinstance(rec.get("data"), dict) else rec
            ref = str(rec.get("alias") or rec.get("id") or data.get("title") or "unknown")
            status = str(data.get("status") or "decided")
            if status != "decided" or data.get("superseded_by") or rec.get("superseded_by"):
                continue

            missing = [k for k in ("type", "scope") if not data.get(k)]
            if missing:
                findings.append(ScanFinding(
                    fingerprint=_fp(f"labels:{ref}"),
                    plugin_id=PLUGIN_ID,
                    title=f"Decision {ref} missing labels: {', '.join(missing)}",
                    summary=f"Decision record {ref} is missing required label(s): {', '.join(missing)}.",
                    severity="low",
                    kind="missing_labels",
                    evidence={"ref": ref, "missing": missing},
                    needs_agent=False,
                ))
                if len(findings) >= max_findings:
                    return findings
            if not str(data.get("user_words") or "").strip():
                findings.append(ScanFinding(
                    fingerprint=_fp(f"user_words:{ref}"),
                    plugin_id=PLUGIN_ID,
                    title=f"Decision {ref} missing verbatim user_words",
                    summary=f"Decision record {ref} has no verbatim user_words quote.",
                    severity="medium",
                    kind="missing_user_words",
                    evidence={"ref": ref},
                    needs_agent=True,
                ))
                if len(findings) >= max_findings:
                    return findings
            q = _norm(data.get("question"))
            if q:
                by_question.setdefault(q, []).append(ref)

        for q, refs in by_question.items():
            if len(refs) > 1:
                key = f"dup_q:{','.join(sorted(refs))}"
                findings.append(ScanFinding(
                    fingerprint=_fp(key),
                    plugin_id=PLUGIN_ID,
                    title=f"Potential duplicate/overlapping decisions: {', '.join(refs[:4])}",
                    summary=f"{len(refs)} active decisions share normalized question text.",
                    severity="high",
                    kind="duplicate_question",
                    evidence={"refs": refs, "question": q[:160]},
                    needs_agent=True,
                ))
                if len(findings) >= max_findings:
                    break
        return findings

    def build_deferred_task(self, ctx: Any, findings: list[ScanFinding]) -> DeferredTask | None:
        relevant = [f for f in findings if f.needs_agent]
        if not relevant:
            return None
        extra = _extra(ctx)
        cwd = extra.get("project_root") or getattr(ctx, "project_root", None) or "."
        lines = [f"- [{f.kind}] {f.title}: {f.summary}" for f in relevant[:10]]
        prompt = (
            "Review these decision hygiene findings (read-only) and recommend squash/label updates:\n"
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
            impact = 3.0 if f.severity == "high" else (2.0 if f.severity == "medium" else 1.0)
            out.append(Proposal(
                fingerprint=f.fingerprint,
                plugin_id=PLUGIN_ID,
                title=f.title,
                summary=f.summary,
                risk_tier="tier2_review",
                impact=impact,
                confidence=0.85,
                review_effort=1.0,
                evidence_refs=tuple(str(r) for r in (f.evidence.get("refs") or [f.evidence.get("ref") or ""]) if r),
                payload={"kind": f.kind, "evidence": dict(f.evidence)},
            ))
        return out

    def apply(self, ctx: Any, proposal: Proposal) -> ApplyResult:
        return ApplyResult(
            ok=False,
            skipped=[proposal.id or proposal.fingerprint],
            detail={"reason": "decision record mutations require explicit owner confirmation"},
        )


PROVIDER = DecisionManagerPlugin()
