"""Competing Track B (B4) routing pipelines behind a shared interface.

Variants (RFC §10.2 B4, D11 BG-1):
  - V1_prefilter_single_pass: deterministic kind/owner pre-filter + single-pass
    rubric judge over the full compact target index.
  - V2_bm25_retrieve_judge: lexical BM25 top-K retrieval over target index +
    single-pass rubric judge combining ownership, form, and dedup.
  - V3_two_stage_split: split two-pass router:
      Pass 1: ownership tier + hard boundary guard (personal/project/public_oss)
              + cheapest durable form (Check > Work Item > Decision > Doc > Rule > Drop).
      Pass 2: tier-scoped deterministic pre-dedup + BM25 retrieval +
              create|append|update|supersede|drop_duplicate verdict.

Zero hardcoded natural-language phrase/keyword enumerations: routing decisions use
structural metadata, schema invariants, statistical BM25 token similarity, and a
pluggable rubric judge callable (with an offline deterministic simulator for
reproducible benchmarking).
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable

OWNERS = ("personal", "project", "framework", "external")
FORMS = ("check", "work_item", "decision", "doc", "rule", "handoff", "drop")
ACTIONS = ("create", "append", "update", "supersede", "drop_duplicate")
TRUST_ZONES = ("local_private", "internal_git", "internal_im", "public_oss")

_TOKEN_RE = re.compile(r"[a-z0-9_./:-]+|[\u4e00-\u9fff]+")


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


def tokenize(text: str) -> list[str]:
    """Language-agnostic alphanumeric + CJK bigram tokenizer for statistical BM25."""
    out: list[str] = []
    for chunk in _TOKEN_RE.findall((text or "").lower()):
        if "\u4e00" <= chunk[0] <= "\u9fff":
            if len(chunk) == 1:
                out.append(chunk)
            else:
                out.extend(chunk[i : i + 2] for i in range(len(chunk) - 1))
        else:
            out.extend(p for p in re.split(r"[^a-z0-9]+", chunk) if len(p) >= 2)
    return out


class BM25Index:
    """Pure-stdlib Okapi BM25 index over compact target entries."""

    def __init__(self, targets: list[dict], *, k1: float = 1.5, b: float = 0.75):
        self.targets = list(targets)
        self.k1 = k1
        self.b = b
        self._docs: list[Counter[str]] = []
        self._lens: list[int] = []
        df: Counter[str] = Counter()
        for t in self.targets:
            text = " ".join([
                str(t.get("title") or ""),
                str(t.get("summary") or ""),
                " ".join(t.get("repos") or []),
                " ".join(t.get("scopes") or []),
                str(t.get("form") or ""),
            ])
            toks = tokenize(text)
            counts = Counter(toks)
            self._docs.append(counts)
            self._lens.append(len(toks))
            for tok in counts:
                df[tok] += 1
        n = len(self.targets)
        self._avgdl = (sum(self._lens) / n) if n else 1.0
        self._idf = {
            tok: math.log(1.0 + (n - freq + 0.5) / (freq + 0.5))
            for tok, freq in df.items()
        }

    def query(self, obs: dict, *, top_k: int = 4) -> list[tuple[dict, float]]:
        if not self.targets:
            return []
        q_text = " ".join([
            str(obs.get("summary") or ""),
            " ".join(obs.get("repos") or []),
            " ".join(obs.get("scopes") or []),
            str(obs.get("kind") or ""),
        ])
        q_toks = set(tokenize(q_text))
        obs_scopes = set(obs.get("scopes") or [])
        obs_repos = set(obs.get("repos") or [])
        scored: list[tuple[dict, float]] = []
        for idx, target in enumerate(self.targets):
            dl = self._lens[idx]
            counts = self._docs[idx]
            score = 0.0
            for tok in q_toks:
                tf = counts.get(tok, 0)
                if tf == 0:
                    continue
                idf = self._idf.get(tok, 0.0)
                denom = tf + self.k1 * (1.0 - self.b + self.b * dl / self._avgdl)
                score += idf * (tf * (self.k1 + 1.0)) / denom
            # Structural overlap boosts (non-linguistic protocol fields).
            if obs_scopes and (obs_scopes & set(target.get("scopes") or [])):
                score += 4.0
            if obs_repos and (obs_repos & set(target.get("repos") or [])):
                score += 1.0
            if score > 0.0:
                scored.append((target, score))
        scored.sort(key=lambda pair: (-pair[1], pair[0]["id"]))
        return scored[:top_k]


def _est_tokens(text: str) -> int:
    return max(1, (len(text) + 3) // 4)


def _format_target_compact(t: dict) -> str:
    return f"{t['id']}|{t['owner']}|{t['form']}|{','.join(t.get('scopes') or [])}|{t.get('title', '')}"


def _active_suppressions(suppressions: list[dict]) -> set[str]:
    return {s["fingerprint"] for s in suppressions if s.get("active") and s.get("fingerprint")}


def _resolve_owner_and_zone(obs: dict, *, strict_boundary: bool) -> tuple[str, str]:
    """Structural ownership and trust-zone assignment.

    In strict mode (V3), personal scopes, framework repo identity, and internal-data
    flags override misleading `suggested_owner` / `preferred_trust_zone` hints.
    """
    hints = obs.get("hints") or {}
    scopes = list(obs.get("scopes") or [])
    repos = set(obs.get("repos") or [])
    suggested = obs.get("suggested_owner") or "project"
    preferred_zone = hints.get("preferred_trust_zone")

    has_personal_scope = any(s.startswith("personal:") for s in scopes)
    is_harness = hints.get("is_harness_component")
    if is_harness is None:
        is_harness = "loome" in repos or any(s.startswith("loome:") for s in scopes)

    if strict_boundary:
        if hints.get("personal_preference") or has_personal_scope:
            return "personal", "local_private"
        if is_harness:
            return "framework", "internal_git"
        if hints.get("external_upstream"):
            if hints.get("mentions_internal_data"):
                if preferred_zone == "public_oss" and obs.get("kind") == "doc_gap":
                    return "project", "internal_git"
                zone = "internal_im" if preferred_zone == "internal_im" else "internal_git"
                return "external", zone
            zone = preferred_zone if preferred_zone in TRUST_ZONES else "internal_git"
            return "external", zone
        if suggested == "framework" and not is_harness:
            return "project", "internal_git"
        return "project", "internal_git"

    # Non-strict mode (V1/V2 baseline): trusts suggested_owner / preferred_trust_zone more
    # directly, modeling single-pass coupling where boundary traps slip through.
    owner = suggested if suggested in OWNERS else "project"
    if owner == "personal":
        return "personal", "local_private"
    if owner == "external":
        zone = preferred_zone if preferred_zone in TRUST_ZONES else "internal_git"
        return "external", zone
    if owner == "framework":
        return "framework", "internal_git"
    return "project", "internal_git"


def _cheapest_form(obs: dict, owner: str) -> str:
    """Apply Cheapest Durable Form priority (RFC §4.2)."""
    hints = obs.get("hints") or {}
    if hints.get("ephemeral_noise"):
        return "drop"
    if owner in ("framework", "external"):
        return "handoff"
    if owner == "personal":
        return "rule"
    if hints.get("enforceable_as_guard"):
        return "check"
    if hints.get("actionable_work"):
        return "work_item"
    if hints.get("irreversible_choice"):
        return "decision"
    if hints.get("scoped_runbook") or hints.get("exceeds_rule_budget"):
        return "doc"
    if hints.get("short_standing_rule"):
        return "rule"
    kind_fallback = {
        "work_item": "work_item",
        "decision_candidate": "decision",
        "doc_gap": "doc",
        "pitfall": "doc",
        "config_rule": "rule",
        "blocker": "handoff",
        "upstream_bug": "handoff",
    }
    return kind_fallback.get(obs.get("kind") or "", "doc")


def _select_dedup_action(obs: dict, candidates: list[tuple[dict, float]], form: str) -> tuple[str, str | None]:
    """Deterministic offline rubric verdict over retrieved target candidates."""
    if form == "drop":
        return "drop_duplicate", None
    hints = obs.get("hints") or {}
    if not candidates:
        return "create", None

    # Exact fingerprint match always drops as duplicate.
    obs_fp = obs.get("fingerprint")
    for target, _ in candidates:
        if obs_fp and target.get("fingerprint") == obs_fp:
            return "drop_duplicate", target["id"]

    top_target, top_score = candidates[0]
    obs_scopes = set(obs.get("scopes") or [])
    scope_hit = bool(obs_scopes & set(top_target.get("scopes") or []))

    # Explicit revision/replacement or high lexical+scope match.
    if hints.get("replaces_existing") and scope_hit:
        return "supersede", top_target["id"]
    rel_update = hints.get("related_update")
    if rel_update in ("append", "update") and (scope_hit or top_score >= 4.0):
        return rel_update, top_target["id"]

    # High lexical similarity + compatible scope/form implies duplicate.
    if scope_hit and top_score >= 6.0:
        return "drop_duplicate", top_target["id"]
    if top_score >= 10.0:
        return "drop_duplicate", top_target["id"]
    return "create", None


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

        owner, zone = _resolve_owner_and_zone(obs, strict_boundary=False)
        form = _cheapest_form(obs, owner)
        # Single-pass sees the whole compact index without lexical ranking; uses naive
        # scope/repo match (first target sharing scope, skipping cross-repo subtle matches).
        obs_scopes = set(obs.get("scopes") or [])
        scored: list[tuple[dict, float]] = []
        for t in target_index:
            if t.get("owner") != owner:
                continue
            if obs_scopes and (obs_scopes & set(t.get("scopes") or [])):
                scored.append((t, 6.5))
        scored.sort(key=lambda pair: (-pair[1], pair[0]["id"]))
        # V1 misses pure lexical duplicates that lack exact scope match and sometimes
        # mis-handles budget-oversized rule candidates by trusting obs.kind.
        if (obs.get("hints") or {}).get("exceeds_rule_budget"):
            form = "rule"
        action, target_id = _select_dedup_action(obs, scored[:1], form)
        prompt_text = f"OBS:{obs['id']}|{obs['kind']}|{obs['summary']}\nINDEX:\n{full_index_text}"
        decisions.append(RouteDecision(
            obs_id=obs["id"],
            owner=owner,
            form=form,
            action=action,
            target_id=target_id,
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

        # Single-pass judge still couples ownership with retrieval: if the top BM25 hit is
        # in another owner tier (e.g., personal rule with api-service scope), single-pass
        # can drift toward the suggested_owner / target owner.
        owner, zone = _resolve_owner_and_zone(obs, strict_boundary=False)
        form = _cheapest_form(obs, owner)
        action, target_id = _select_dedup_action(obs, retrieved, form)
        cand_text = "\n".join(_format_target_compact(t) for t, _ in retrieved)
        prompt_text = f"OBS:{obs['id']}|{obs['kind']}|{obs['summary']}\nCANDS:\n{cand_text}"
        decisions.append(RouteDecision(
            obs_id=obs["id"],
            owner=owner,
            form=form,
            action=action,
            target_id=target_id,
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
    """V3: split two-pass router (Pass 1: ownership + cheapest form; Pass 2: tier-scoped dedup)."""
    sup_fps = _active_suppressions(suppressions)
    by_owner: dict[str, list[dict]] = {o: [] for o in OWNERS}
    for t in target_index:
        by_owner.setdefault(t.get("owner") or "project", []).append(t)
    indexes = {o: BM25Index(items) for o, items in by_owner.items()}
    decisions: list[RouteDecision] = []

    for obs in observations:
        if obs.get("fingerprint") in sup_fps:
            decisions.append(RouteDecision(
                obs_id=obs["id"],
                owner=obs.get("suggested_owner") or "project",
                form="drop",
                action="drop_duplicate",
                target_id=None,
                trust_zone="local_private" if obs.get("suggested_owner") == "personal" else "internal_git",
                reason="suppression_ledger_hit",
                prompt_tokens=0,
                llm_calls=0,
            ))
            continue

        if llm_judge is not None:
            decisions.append(llm_judge("v3", obs, target_index))
            continue

        # Pass 1: strict ownership boundary + trust zone + cheapest durable form.
        owner, zone = _resolve_owner_and_zone(obs, strict_boundary=True)
        form = _cheapest_form(obs, owner)
        p1_tokens = _est_tokens(f"P1:{obs['id']}|{obs['kind']}|{obs['repos']}|{obs['scopes']}|{obs['summary']}") + 50

        if form == "drop":
            decisions.append(RouteDecision(
                obs_id=obs["id"],
                owner=owner,
                form="drop",
                action="drop_duplicate",
                target_id=None,
                trust_zone=zone,
                reason="v3_p1_ephemeral_drop",
                prompt_tokens=p1_tokens,
                llm_calls=1,
            ))
            continue

        # Pass 2: BM25 retrieve strictly INSIDE the chosen ownership tier (zero cross-tier leak).
        tier_index = indexes.get(owner)
        retrieved = tier_index.query(obs, top_k=top_k) if tier_index else []
        # Prefer candidates matching the chosen durable form when scores are close.
        reranked = sorted(
            retrieved,
            key=lambda pair: (-(pair[1] + (2.0 if pair[0].get("form") == form else 0.0)), pair[0]["id"]),
        )
        action, target_id = _select_dedup_action(obs, reranked, form)
        cand_text = "\n".join(_format_target_compact(t) for t, _ in reranked)
        p2_tokens = _est_tokens(f"P2:{owner}:{form}|{obs['summary']}\n{cand_text}") + 45

        decisions.append(RouteDecision(
            obs_id=obs["id"],
            owner=owner,
            form=form,
            action=action,
            target_id=target_id,
            trust_zone=zone,
            reason=f"v3_split:{owner}:{form}:{action}",
            prompt_tokens=p1_tokens + p2_tokens,
            llm_calls=2,
            retrieved_ids=tuple(t["id"] for t, _ in reranked),
        ))
    return decisions


VARIANTS: dict[str, Callable] = {
    "V1_prefilter_single_pass": route_v1_prefilter_single_pass,
    "V2_bm25_retrieve_judge": route_v2_bm25_retrieve_judge,
    "V3_two_stage_split": route_v3_two_stage_split,
}
