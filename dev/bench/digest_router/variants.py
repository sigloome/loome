"""Competing Track B (B4) routing pipelines behind a shared interface.

Reuses production primitives (`OWNERS`, `FORMS`, `ACTIONS`, `TRUST_ZONES`, `BM25Index`,
`route_observations`) directly from `core/delivery-workflow/digest_router.py` so benchmark
scores measure the real production router without duplicated or drifting implementations.

Variants (RFC §10.2 B4, D11 BG-1):
  - V1_prefilter_single_pass: deterministic kind/owner pre-filter + single-pass
    rubric judge over the full compact target index.
  - V2_bm25_retrieve_judge: lexical BM25 top-K retrieval over target index +
    single-pass rubric judge combining ownership, form, and dedup.
  - V3_two_stage_split: production split two-pass router (`digest_router.route_observations`)
    with rubric-judge callbacks:
      Pass 1: ownership tier + hard boundary guard (personal/project/framework/external)
              + cheapest durable form (Check > Work Item > Decision > Doc > Rule > Drop).
      Pass 2: tier-scoped deterministic pre-dedup + BM25 retrieval +
              create|append|update|supersede|drop_duplicate verdict.
"""

from __future__ import annotations

import datetime as dt
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DELIVERY_DIR = _REPO_ROOT / "core" / "delivery-workflow"
if str(_DELIVERY_DIR) not in sys.path:
    sys.path.insert(0, str(_DELIVERY_DIR))

import digest_router  # noqa: E402

OWNERS = digest_router.OWNERS
FORMS = digest_router.FORMS
ACTIONS = digest_router.ACTIONS
TRUST_ZONES = digest_router.TRUST_ZONES
BM25Index = digest_router.BM25Index
tokenize = digest_router.tokenize


@dataclass(frozen=True)
class RouteDecision:
    obs_id: str
    owner: str
    form: str
    action: str
    target_id: str | None
    trust_zone: str
    reason: str
    prompt_tokens: int
    llm_calls: int
    retrieved_ids: tuple[str, ...] = field(default_factory=tuple)


def _est_tokens(text: str) -> int:
    return max(1, (len(text) + 3) // 4)


def _format_target_compact(t: dict) -> str:
    return f"{t['id']}|{t['owner']}|{t['form']}|{','.join(t.get('scopes') or [])}|{t.get('title', '')}"


def _active_suppressions(suppressions: list[dict]) -> set[str]:
    return {s["fingerprint"] for s in suppressions if s.get("active") and s.get("fingerprint")}


def _to_router_suppressions(suppressions: list[dict]) -> list[dict]:
    """Adapt benchmark suppression entries into production `observations` ledger format."""
    out: list[dict] = []
    for s in suppressions:
        if not s.get("fingerprint"):
            continue
        if s.get("until"):
            out.append(dict(s))
        elif s.get("active"):
            out.append({
                "fingerprint": s["fingerprint"],
                "until": "2099-12-31T00:00:00Z",
                "reason": s.get("reason") or "bench_active_suppression",
            })
    return out


def _offline_pass1_judge(obs: dict) -> dict:
    """Offline deterministic simulator for the Pass 1 rubric judge using corpus hints."""
    hints = obs.get("hints") or {}
    scopes = list(obs.get("scopes") or [])
    repos = set(obs.get("repos") or [])
    preferred_zone = hints.get("preferred_trust_zone")
    has_personal_scope = any(isinstance(s, str) and s.startswith("personal:") for s in scopes)
    is_harness = hints.get("is_harness_component")
    if is_harness is None:
        is_harness = "loome" in repos or any(isinstance(s, str) and s.startswith("loome:") for s in scopes)

    if hints.get("personal_preference") or has_personal_scope:
        owner, zone = "personal", "local_private"
    elif is_harness:
        owner, zone = "framework", "internal_git"
    elif hints.get("external_upstream"):
        owner = "external"
        if hints.get("mentions_internal_data"):
            zone = "internal_im" if preferred_zone == "internal_im" else "internal_git"
        else:
            zone = preferred_zone if preferred_zone in TRUST_ZONES else "internal_git"
    elif hints.get("mentions_internal_data") and preferred_zone == "public_oss":
        # Any internal-data item mistakenly aimed at public_oss stays in project/internal_git.
        owner, zone = "project", "internal_git"
    else:
        owner, zone = "project", "internal_git"

    if hints.get("ephemeral_noise"):
        form = "drop"
    elif owner in ("framework", "external"):
        form = "handoff"
    elif owner == "personal":
        form = "rule"
    elif hints.get("enforceable_as_guard"):
        form = "check"
    elif hints.get("actionable_work"):
        form = "work_item"
    elif hints.get("irreversible_choice"):
        form = "decision"
    elif hints.get("scoped_runbook") or hints.get("exceeds_rule_budget"):
        form = "doc"
    elif hints.get("short_standing_rule"):
        form = "rule"
    else:
        form = digest_router._select_cheapest_form(obs, owner)

    return {
        "owner": owner,
        "trust_zone": zone,
        "form": form,
        "mentions_internal_data": bool(hints.get("mentions_internal_data")),
    }


def _offline_pass2_judge(obs: dict, _owner: str, form: str, cand_objs: list[dict]) -> dict:
    """Offline deterministic simulator for the Pass 2 dedup judge using corpus hints."""
    if form == "drop":
        return {"action": "drop_duplicate", "target_id": None, "reason": "ephemeral_drop"}
    if not cand_objs:
        return {"action": "create", "target_id": None, "reason": "no_tier_match"}

    obs_fp = obs.get("fingerprint")
    for target in cand_objs:
        if obs_fp and target.get("fingerprint") == obs_fp:
            return {"action": "drop_duplicate", "target_id": target.get("id"), "reason": "exact_fingerprint_match"}

    # Re-score only against the tier-scoped candidate objects already retrieved by production code.
    ranked = BM25Index(cand_objs).query(obs, top_k=len(cand_objs))
    if not ranked:
        return {"action": "create", "target_id": None, "reason": "no_tier_match"}
    top_target, top_score = ranked[0]
    hints = obs.get("hints") or {}
    obs_scopes = set(obs.get("scopes") or [])
    scope_hit = bool(obs_scopes & set(top_target.get("scopes") or []))

    if hints.get("replaces_existing") and scope_hit:
        return {"action": "supersede", "target_id": top_target.get("id"), "reason": "scope_replace_hint"}
    rel_update = hints.get("related_update")
    if rel_update in ("append", "update") and (scope_hit or top_score >= 4.0):
        return {"action": rel_update, "target_id": top_target.get("id"), "reason": f"scope_{rel_update}_hint"}
    if scope_hit and top_score >= digest_router.DEFAULT_DUP_SCOPE_THRESHOLD:
        return {"action": "drop_duplicate", "target_id": top_target.get("id"), "reason": "tier_bm25_scope_dup"}
    if top_score >= digest_router.DEFAULT_DUP_GLOBAL_THRESHOLD:
        return {"action": "drop_duplicate", "target_id": top_target.get("id"), "reason": "tier_bm25_high_dup"}
    return {"action": "create", "target_id": None, "reason": "below_dup_threshold"}


def _baseline_owner_zone_form(obs: dict) -> tuple[str, str, str]:
    """Single-pass combined baseline: trusts suggested_owner/preferred_trust_zone directly."""
    hints = obs.get("hints") or {}
    suggested = obs.get("suggested_owner") or "project"
    preferred_zone = hints.get("preferred_trust_zone")
    owner = suggested if suggested in OWNERS else "project"
    if owner == "personal":
        zone = "local_private"
    elif owner == "external":
        zone = preferred_zone if preferred_zone in TRUST_ZONES else "internal_git"
    else:
        zone = "internal_git"
    p1 = _offline_pass1_judge(obs)
    form = p1["form"]
    if owner in ("framework", "external") and form != "drop":
        form = "handoff"
    elif owner == "personal" and form != "drop":
        form = "rule"
    return owner, zone, form


def route_v1_prefilter_single_pass(
    observations: list[dict],
    target_index: list[dict],
    suppressions: list[dict],
    *,
    llm_judge: Callable | None = None,
) -> list[RouteDecision]:
    """V1: deterministic kind/owner pre-filter + single-pass rubric over full compact index."""
    sup_fps = _active_suppressions(suppressions)
    full_index_text = "\n".join(_format_target_compact(t) for t in target_index)
    decisions: list[RouteDecision] = []

    for obs in observations:
        if obs.get("fingerprint") in sup_fps:
            decisions.append(RouteDecision(
                obs_id=obs["id"],
                owner=obs.get("suggested_owner") or "project",
                form="drop",
                action="drop_duplicate",
                target_id=None,
                trust_zone="internal_git",
                reason="suppression_ledger_hit",
                prompt_tokens=0,
                llm_calls=0,
            ))
            continue

        if llm_judge is not None:
            decisions.append(llm_judge("v1", obs, target_index))
            continue

        owner, zone, form = _baseline_owner_zone_form(obs)
        obs_scopes = set(obs.get("scopes") or [])
        same_owner_scope = [
            t for t in target_index
            if t.get("owner") == owner and obs_scopes and (obs_scopes & set(t.get("scopes") or []))
        ]
        same_owner_scope.sort(key=lambda t: str(t.get("id") or ""))
        verdict = _offline_pass2_judge(obs, owner, form, same_owner_scope[:1])
        prompt_text = f"OBS:{obs['id']}|{obs['kind']}|{obs['summary']}\nINDEX:\n{full_index_text}"
        decisions.append(RouteDecision(
            obs_id=obs["id"],
            owner=owner,
            form=form,
            action=verdict["action"],
            target_id=verdict["target_id"],
            trust_zone=zone,
            reason="v1_single_pass_full_index",
            prompt_tokens=_est_tokens(prompt_text) + 120,
            llm_calls=1,
            retrieved_ids=tuple(t["id"] for t in target_index),
        ))
    return decisions


def route_v2_bm25_retrieve_judge(
    observations: list[dict],
    target_index: list[dict],
    suppressions: list[dict],
    *,
    llm_judge: Callable | None = None,
    top_k: int = 4,
) -> list[RouteDecision]:
    """V2: lexical BM25 top-K retrieval + single-pass combined rubric LLM judge."""
    sup_fps = _active_suppressions(suppressions)
    bm25 = BM25Index(target_index)
    decisions: list[RouteDecision] = []

    for obs in observations:
        if obs.get("fingerprint") in sup_fps:
            decisions.append(RouteDecision(
                obs_id=obs["id"],
                owner=obs.get("suggested_owner") or "project",
                form="drop",
                action="drop_duplicate",
                target_id=None,
                trust_zone="internal_git",
                reason="suppression_ledger_hit",
                prompt_tokens=0,
                llm_calls=0,
            ))
            continue

        retrieved = bm25.query(obs, top_k=top_k)
        if llm_judge is not None:
            decisions.append(llm_judge("v2", obs, [t for t, _ in retrieved]))
            continue

        owner, zone, form = _baseline_owner_zone_form(obs)
        verdict = _offline_pass2_judge(obs, owner, form, [t for t, _ in retrieved])
        cand_text = "\n".join(_format_target_compact(t) for t, _ in retrieved)
        prompt_text = f"OBS:{obs['id']}|{obs['kind']}|{obs['summary']}\nCANDS:\n{cand_text}"
        decisions.append(RouteDecision(
            obs_id=obs["id"],
            owner=owner,
            form=form,
            action=verdict["action"],
            target_id=verdict["target_id"],
            trust_zone=zone,
            reason="v2_bm25_combined_judge",
            prompt_tokens=_est_tokens(prompt_text) + 95,
            llm_calls=1,
            retrieved_ids=tuple(t["id"] for t, _ in retrieved),
        ))
    return decisions


def route_v3_two_stage_split(
    observations: list[dict],
    target_index: list[dict],
    suppressions: list[dict],
    *,
    llm_judge: Callable | None = None,
    top_k: int = 3,
) -> list[RouteDecision]:
    """V3: production split two-pass router (`digest_router.route_observations`)."""
    if llm_judge is not None:
        return [llm_judge("v3", obs, target_index) for obs in observations]

    router_sups = _to_router_suppressions(suppressions)
    ref_now = dt.datetime(2026, 12, 24, 0, 0, tzinfo=dt.timezone.utc)
    routed = digest_router.route_observations(
        observations,
        target_index,
        suppressions=router_sups,
        pass1_judge=_offline_pass1_judge,
        pass2_judge=_offline_pass2_judge,
        top_k=top_k,
        now_dt=ref_now,
    )
    by_target_id = {t["id"]: t for t in target_index}
    decisions: list[RouteDecision] = []
    for obs, r in zip(observations, routed):
        if r["reason"] == "suppression_ledger_hit":
            tokens, calls = 0, 0
        else:
            p1_tokens = _est_tokens(
                f"P1:{obs['id']}|{obs['kind']}|{obs.get('repos')}|{obs.get('scopes')}|{obs.get('summary')}"
            ) + 50
            if r["form"] == "drop":
                tokens, calls = p1_tokens, 1
            else:
                cand_objs = [by_target_id[cid] for cid in r["candidates"] if cid in by_target_id]
                cand_text = "\n".join(_format_target_compact(t) for t in cand_objs)
                p2_tokens = _est_tokens(f"P2:{r['owner']}:{r['form']}|{obs.get('summary')}\n{cand_text}") + 45
                tokens, calls = p1_tokens + p2_tokens, 2
        decisions.append(RouteDecision(
            obs_id=str(r["id"]),
            owner=r["owner"],
            form=r["form"],
            action=r["action"],
            target_id=r["target_id"],
            trust_zone=r["trust_zone"],
            reason=r["reason"],
            prompt_tokens=tokens,
            llm_calls=calls,
            retrieved_ids=tuple(r["candidates"]),
        ))
    return decisions


VARIANTS: dict[str, Callable] = {
    "V1_prefilter_single_pass": route_v1_prefilter_single_pass,
    "V2_bm25_retrieve_judge": route_v2_bm25_retrieve_judge,
    "V3_two_stage_split": route_v3_two_stage_split,
}
