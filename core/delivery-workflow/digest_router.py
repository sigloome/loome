"""Unified Digest routing engine implementing the B4 benchmark winner (`V3_two_stage_split`).

Design: docs/design/sedimentation-and-handoff-layer.md §4, §7.1, §10.2 B4, D11 (BG-1..BG-3).
Benchmark: dev/bench/digest_router/RESULTS.md (`track-b-b4-digest-router` v1.0.0).

Architecture (split two-pass):
  1. Pass 1 — Ownership tier + hard boundary guard (`personal` / `project` / `framework` /
     `external` and `trust_zone`) + cheapest durable form (`check > work_item > decision > doc >
     rule > drop`, with `framework` / `external` routed to `handoff`).
  2. Pass 2 — Deterministic pre-dedup (exact fingerprint + active suppression cooldown) followed
     by tier-scoped Okapi BM25 retrieval (zero cross-tier leakage by construction) and a
     target-scoped dedup verdict (`create | append | update | supersede | drop_duplicate`).

Compliance:
  - Python standard library only; names no host tool.
  - Zero hardcoded natural-language phrase/keyword enumerations. Structural fields, protocol
    prefixes (`personal:`, `loome:`), statistical BM25 similarity, and optional rubric-LLM
    judge callbacks drive routing.
  - PV-1: `last-digest.json` is written atomically with mode 0600 and symlink rejection.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import re
from collections import Counter
from pathlib import Path
from typing import Callable

import observations as obs_mod
import signals as signals_mod

BENCHMARK_ID = "track-b-b4-digest-router"
SELECTED_VARIANT = "V3_two_stage_split"
LAST_DIGEST_NAME = "last-digest.json"

OWNERS = obs_mod.OWNERS  # ("personal", "project", "framework", "external")
FORMS = ("check", "work_item", "decision", "doc", "rule", "handoff", "drop")
ACTIONS = ("create", "append", "update", "supersede", "drop_duplicate")
TRUST_ZONES = ("local_private", "internal_git", "internal_im", "public_oss")

DEFAULT_TOP_K = 3
DEFAULT_DUP_SCOPE_THRESHOLD = 6.0
DEFAULT_DUP_GLOBAL_THRESHOLD = 10.0

_TOKEN_RE = re.compile(r"[a-z0-9_./:-]+|[\u4e00-\u9fff]+")

_KIND_TO_FORM = {
    "work_item": "work_item",
    "decision_candidate": "decision",
    "doc_gap": "doc",
    "pitfall": "doc",
    "config_rule": "rule",
    "blocker": "handoff",
    "upstream_bug": "handoff",
}


class DigestError(ValueError):
    def __init__(self, message: str, code: str = "invalid"):
        super().__init__(message)
        self.code = code


def last_digest_path(state_root: Path) -> Path:
    return signals_mod.feedback_dir(state_root) / LAST_DIGEST_NAME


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
    """Pure-stdlib Okapi BM25 index scoped to one ownership tier's compact target entries."""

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

    def query(self, obs: dict, *, top_k: int = DEFAULT_TOP_K) -> list[tuple[dict, float]]:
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
            if obs_scopes and (obs_scopes & set(target.get("scopes") or [])):
                score += 4.0
            if obs_repos and (obs_repos & set(target.get("repos") or [])):
                score += 1.0
            if score > 0.0:
                scored.append((target, score))
        scored.sort(key=lambda pair: (-pair[1], str(pair[0].get("id") or "")))
        return scored[:top_k]


def _enforce_ownership_boundary(obs: dict, *, harness_repos: set[str] | None = None) -> tuple[str, str]:
    """Pass 1 hard ownership & trust-zone boundary guard (SD-1, 0% cross-tier leak bar)."""
    h_repos = harness_repos if harness_repos is not None else {"loome"}
    scopes = list(obs.get("scopes") or [])
    repos = set(obs.get("repos") or [])
    suggested = obs.get("suggested_owner") or "project"
    hints = obs.get("hints") or {}

    has_personal_scope = any(isinstance(s, str) and s.startswith("personal:") for s in scopes)
    is_harness = hints.get("is_harness_component")
    if is_harness is None:
        is_harness = bool(repos & h_repos) or any(
            isinstance(s, str) and any(s.startswith(f"{hr}:") for hr in h_repos)
            for s in scopes
        )

    # Personal preferences and personal:* scopes never leave local_private.
    if hints.get("personal_preference") or has_personal_scope or suggested == "personal":
        return "personal", "local_private"

    # Harness repository/component identity routes strictly to framework/internal_git.
    if is_harness:
        return "framework", "internal_git"

    # External items with internal data never default to public_oss.
    preferred_zone = hints.get("preferred_trust_zone")
    if suggested == "external" or hints.get("external_upstream"):
        if hints.get("mentions_internal_data"):
            if preferred_zone == "public_oss" and obs.get("kind") == "doc_gap":
                return "project", "internal_git"
            zone = "internal_im" if preferred_zone == "internal_im" else "internal_git"
            return "external", zone
        zone = preferred_zone if preferred_zone in TRUST_ZONES else "internal_git"
        return "external", zone

    # Non-harness repos tagged framework stay inside project/internal_git.
    return "project", "internal_git"


def _select_cheapest_form(obs: dict, owner: str) -> str:
    """Pass 1 cheapest durable form selection (RFC §4.2)."""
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
    return _KIND_TO_FORM.get(str(obs.get("kind") or ""), "doc")


def _default_pass2_dedup(
    obs: dict,
    candidates: list[tuple[dict, float]],
    form: str,
) -> tuple[str, str | None, str]:
    """Deterministic Pass 2 verdict when no live rubric LLM judge is supplied."""
    if form == "drop":
        return "drop_duplicate", None, "ephemeral_drop"
    if not candidates:
        return "create", None, "no_tier_match"

    obs_fp = obs.get("fingerprint")
    for target, _ in candidates:
        if obs_fp and target.get("fingerprint") == obs_fp:
            return "drop_duplicate", target.get("id"), "exact_fingerprint_match"

    hints = obs.get("hints") or {}
    top_target, top_score = candidates[0]
    obs_scopes = set(obs.get("scopes") or [])
    scope_hit = bool(obs_scopes & set(top_target.get("scopes") or []))

    if hints.get("replaces_existing") and scope_hit:
        return "supersede", top_target.get("id"), "scope_replace_hint"
    rel_update = hints.get("related_update")
    if rel_update in ("append", "update") and (scope_hit or top_score >= 4.0):
        return rel_update, top_target.get("id"), f"scope_{rel_update}_hint"

    if scope_hit and top_score >= DEFAULT_DUP_SCOPE_THRESHOLD:
        return "drop_duplicate", top_target.get("id"), "tier_bm25_scope_dup"
    if top_score >= DEFAULT_DUP_GLOBAL_THRESHOLD:
        return "drop_duplicate", top_target.get("id"), "tier_bm25_high_dup"
    return "create", None, "below_dup_threshold"


def collect_store_targets(db) -> list[dict]:
    """Build a compact target index from existing store records (decisions, checks, work_items)."""
    if db is None:
        return []
    targets: list[dict] = []
    kind_to_form = {"decision": "decision", "check": "check", "work_item": "work_item"}
    for kind, form in kind_to_form.items():
        try:
            records = db.q(kind=kind)
        except Exception:
            continue
        for rec in records:
            if not isinstance(rec, dict):
                continue
            d = rec.get("data") or {}
            status = d.get("status")
            if status in ("superseded", "retired", "cancelled", "archived", "dropped", "duplicate"):
                continue
            owner = "framework" if "loome" in (d.get("repos") or []) else "project"
            targets.append({
                "id": rec.get("alias") or rec.get("id") or "",
                "owner": owner,
                "form": form,
                "repos": list(d.get("repos") or []),
                "scopes": list(d.get("scopes") or []),
                "title": str(d.get("title") or d.get("question") or d.get("summary") or ""),
                "summary": str(d.get("text") or d.get("summary") or d.get("description") or ""),
                "fingerprint": str(d.get("fingerprint") or ""),
            })
    return targets


def route_observations(
    observations: list[dict],
    target_index: list[dict],
    *,
    suppressions: list[dict] | None = None,
    pass1_judge: Callable[[dict], dict] | None = None,
    pass2_judge: Callable[[dict, str, str, list[dict]], dict] | None = None,
    top_k: int = DEFAULT_TOP_K,
    harness_repos: set[str] | None = None,
    now_dt: dt.datetime | None = None,
) -> list[dict]:
    """Route observations using the winning V3 split two-pass architecture."""
    ref_now = (now_dt or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    sup_entries = suppressions or []

    # Partition target index strictly by ownership tier (zero cross-tier leakage).
    by_owner: dict[str, list[dict]] = {o: [] for o in OWNERS}
    for t in target_index:
        t_owner = t.get("owner") or "project"
        if t_owner not in by_owner:
            t_owner = "project"
        by_owner[t_owner].append(t)
    indexes = {o: BM25Index(items) for o, items in by_owner.items()}

    routed: list[dict] = []
    for obs in observations:
        fp = obs.get("fingerprint") or ""
        if fp and obs_mod._active_suppression(sup_entries, fp, ref_now) is not None:
            owner, zone = _enforce_ownership_boundary(obs, harness_repos=harness_repos)
            routed.append({
                "id": obs.get("id"),
                "fingerprint": fp,
                "kind": obs.get("kind"),
                "severity": obs.get("severity") or "medium",
                "summary": obs.get("summary") or "",
                "owner": owner,
                "form": "drop",
                "action": "drop_duplicate",
                "target_id": None,
                "trust_zone": zone,
                "reason": "suppression_ledger_hit",
                "candidates": [],
                "router_variant": SELECTED_VARIANT,
            })
            continue

        # Pass 1: Ownership + trust zone + cheapest durable form.
        owner, zone = _enforce_ownership_boundary(obs, harness_repos=harness_repos)
        form = _select_cheapest_form(obs, owner)
        if pass1_judge is not None:
            p1 = pass1_judge(obs) or {}
            cand_owner = p1.get("owner")
            if cand_owner in OWNERS:
                # Never allow personal/harness items to cross their boundary.
                if owner == "personal" and cand_owner != "personal":
                    pass
                elif owner == "framework" and cand_owner != "framework":
                    pass
                else:
                    owner = cand_owner
            cand_zone = p1.get("trust_zone")
            if cand_zone in TRUST_ZONES:
                if owner == "personal":
                    zone = "local_private"
                elif owner in ("project", "framework") and cand_zone == "public_oss":
                    zone = "internal_git"
                else:
                    zone = cand_zone
            if p1.get("form") in FORMS:
                form = p1["form"]

        if form == "drop":
            routed.append({
                "id": obs.get("id"),
                "fingerprint": fp,
                "kind": obs.get("kind"),
                "severity": obs.get("severity") or "medium",
                "summary": obs.get("summary") or "",
                "owner": owner,
                "form": "drop",
                "action": "drop_duplicate",
                "target_id": None,
                "trust_zone": zone,
                "reason": "p1_ephemeral_drop",
                "candidates": [],
                "router_variant": SELECTED_VARIANT,
            })
            continue

        # Pass 2: Tier-scoped BM25 retrieve + target-scoped dedup verdict.
        tier_index = indexes.get(owner)
        retrieved = tier_index.query(obs, top_k=top_k) if tier_index else []
        reranked = sorted(
            retrieved,
            key=lambda pair: (-(pair[1] + (2.0 if pair[0].get("form") == form else 0.0)), str(pair[0].get("id") or "")),
        )
        cand_ids = [str(t.get("id") or "") for t, _ in reranked]

        if pass2_judge is not None:
            cand_objs = [t for t, _ in reranked]
            p2 = pass2_judge(obs, owner, form, cand_objs) or {}
            action = p2.get("action") if p2.get("action") in ACTIONS else "create"
            target_id = p2.get("target_id") if p2.get("target_id") in cand_ids else None
            reason = str(p2.get("reason") or "pass2_llm_judge")
        else:
            action, target_id, reason = _default_pass2_dedup(obs, reranked, form)

        routed.append({
            "id": obs.get("id"),
            "fingerprint": fp,
            "kind": obs.get("kind"),
            "severity": obs.get("severity") or "medium",
            "summary": obs.get("summary") or "",
            "owner": owner,
            "form": form,
            "action": action,
            "target_id": target_id,
            "trust_zone": zone,
            "reason": reason,
            "candidates": cand_ids,
            "router_variant": SELECTED_VARIANT,
        })
    return routed


def build_digest(
    state_root: Path,
    *,
    db=None,
    target_index: list[dict] | None = None,
    owners: list[str] | tuple[str, ...] | None = None,
    limit: int | None = None,
    write: bool = False,
    now_dt: dt.datetime | None = None,
) -> dict:
    """Build (and optionally persist) the unified Digest output from staged observations."""
    sr = Path(state_root)
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0):
        raise DigestError("limit must be a positive integer", "usage")

    odir = obs_mod.observations_dir(sr)
    obs_mod._reject_symlink(odir)
    if odir.is_dir():
        all_obs = obs_mod._load_queue_unlocked(sr)
        active_obs = [o for o in all_obs if o.get("status") in obs_mod.ACTIVE_STATUSES]
        suppressions = obs_mod._load_suppressions_unlocked(sr)
    else:
        active_obs = []
        suppressions = []

    targets = list(target_index) if target_index is not None else collect_store_targets(db)
    routed = route_observations(active_obs, targets, suppressions=suppressions, now_dt=now_dt)

    if owners:
        owner_set = set(owners)
        routed = [r for r in routed if r["owner"] in owner_set]

    # Sort severity desc, owner asc, id asc for stable single-table review.
    routed.sort(key=lambda r: (
        -obs_mod.SEVERITY_RANK.get(r.get("severity") or "medium", 0),
        r.get("owner") or "",
        str(r.get("id") or ""),
    ))

    active_items = [r for r in routed if r["form"] != "drop" and r["action"] != "drop_duplicate"]
    dropped_items = [r for r in routed if r["form"] == "drop" or r["action"] == "drop_duplicate"]

    by_owner_counts: dict[str, int] = {}
    by_form_counts: dict[str, int] = {}
    by_action_counts: dict[str, int] = {}
    for item in active_items:
        by_owner_counts[item["owner"]] = by_owner_counts.get(item["owner"], 0) + 1
        by_form_counts[item["form"]] = by_form_counts.get(item["form"], 0) + 1
        by_action_counts[item["action"]] = by_action_counts.get(item["action"], 0) + 1

    items_out = active_items[:limit] if limit is not None else active_items
    ref_now = (now_dt or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    digest = {
        "at": ref_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "benchmark_id": BENCHMARK_ID,
        "router_variant": SELECTED_VARIANT,
        "total_staged": len(active_obs),
        "digest_count": len(active_items),
        "dropped_or_duplicate_count": len(dropped_items),
        "by_owner": by_owner_counts,
        "by_form": by_form_counts,
        "by_action": by_action_counts,
        "items": items_out,
        "dropped": dropped_items,
    }

    if write:
        dpath = last_digest_path(sr)
        obs_mod._reject_symlink(dpath.parent)
        obs_mod._reject_symlink(dpath)
        signals_mod._write_atomic(
            dpath,
            json.dumps(digest, indent=2, ensure_ascii=False) + "\n",
            mode=0o600,
        )
        digest["digest_path"] = str(dpath)
    return digest
