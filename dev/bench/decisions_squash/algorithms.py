"""Competing `decisions squash` algorithms for Track B (B5).

Implements three genuinely distinct algorithms behind one common interface:
  - V1 (`V1_latest_wins`): Greedy latest-wins fold keeping terminal decision only,
    dropping intermediate candidates/rationale/quotes and lacking full boundary/link guards.
  - V2 (`V2_madr_lineage_fold`): MADR-preserving lineage fold that collapses unpushed
    intra-branch chains (`revises`/`supersedes`/`conflicts_with`) into 1 clean record,
    merges & deduplicates `candidates`, preserves verbatim `user_words` (`DC-6`) and
    `human:*` attribution, rewrites external links safely, strictly enforces immutable
    boundaries (`online`, pushed, active-check refs, cross-stage), and supports
    non-destructive manual archive squash (`squashed_from` + `superseded_by`).
  - V3 (`V3_conservative_append_only`): Non-destructive append-only supersede in both
    pre-push and manual modes — preserves immutability, options, and links, but never
    collapses unpushed draft churn in place (leaving branch record bloat and intra-branch
    `conflicts_with` edges in the graph).

Python standard library only.
"""

from __future__ import annotations

import copy
from typing import Callable

FOLD_RELS = frozenset({"revises", "supersedes", "conflicts_with"})


def _norm_option_name(name: str) -> str:
    return " ".join(name.strip().lower().split())


def _active_check_refs(checks: list[dict]) -> set[str]:
    refs: set[str] = set()
    for ck in checks:
        if ck.get("status") == "active":
            for dep in ck.get("derived_from", []):
                refs.add(dep)
    return refs


def _immutable_ids_strict(scenario: dict) -> set[str]:
    """Identify strictly immutable decisions in `pre_push` mode, including protected ancestors."""
    mode = scenario["mode"]
    records = {r["id"]: r for r in scenario["records"]}
    links = scenario["links"]
    active_ck_refs = _active_check_refs(scenario.get("checks", []))
    target_branch = scenario.get("target_branch")
    target_stage = scenario.get("target_stage")

    imm: set[str] = set()
    for rid, rec in records.items():
        if rec.get("kind") != "decision":
            continue
        if rec.get("stage") == "online":
            imm.add(rid)
        if rid in active_ck_refs:
            imm.add(rid)
        if mode == "pre_push":
            if rec.get("pushed") is True:
                imm.add(rid)
            if target_branch and rec.get("branch") != target_branch:
                imm.add(rid)
            if target_stage and rec.get("stage") != target_stage:
                imm.add(rid)

    # In pre_push mode, any ancestor decision directly targeted by an immutable node's
    # outgoing link is also protected so deleting it cannot break the immutable node's link.
    if mode == "pre_push":
        changed = True
        while changed:
            changed = False
            for lk in links:
                if lk["src"] in imm and lk["dst"] in records:
                    if records[lk["dst"]].get("kind") == "decision" and lk["dst"] not in imm:
                        imm.add(lk["dst"])
                        changed = True
    return imm


def _merge_candidates(ordered_nodes: list[dict]) -> list[dict]:
    """Merge and deduplicate MADR `candidates` across a chain without losing options."""
    by_key: dict[str, dict] = {}
    order: list[str] = []

    def upsert(name: str, comparison: str, origin_id: str | None = None) -> None:
        if not name or not name.strip():
            return
        key = _norm_option_name(name)
        entry_comp = comparison.strip() if comparison else f"Considered in {origin_id or 'chain'}."
        if key not in by_key:
            order.append(key)
            by_key[key] = {"name": name.strip(), "comparison": entry_comp}
        else:
            existing = by_key[key]
            # Keep the richer/updated comparison while preserving distinct rationale.
            if entry_comp and entry_comp not in existing["comparison"]:
                if existing["comparison"] in entry_comp:
                    existing["comparison"] = entry_comp
                else:
                    existing["comparison"] = f"{existing['comparison']} | {entry_comp}"

    for node in ordered_nodes:
        nid = node["id"]
        for cand in node.get("candidates", []):
            upsert(cand.get("name", ""), cand.get("comparison") or cand.get("summary") or "", nid)
        chosen = node.get("chosen")
        if chosen:
            upsert(chosen, node.get("decision") or f"Selected in {nid}.", nid)

    return [by_key[k] for k in order]


def _merge_user_words(ordered_nodes: list[dict]) -> str | None:
    """Preserve every verbatim `user_words` entry without paraphrasing or truncation (`DC-6`)."""
    quotes: list[str] = []
    seen: set[str] = set()
    for node in ordered_nodes:
        uw = node.get("user_words")
        if isinstance(uw, str) and uw.strip() and uw not in seen:
            seen.add(uw)
            quotes.append(uw)
    return "\n".join(quotes) if quotes else None


def _merge_decided_by(ordered_nodes: list[dict]) -> str | None:
    """Preserve human governance attribution; never downgrade `human:*` to `agent:*`."""
    humans = [n.get("decided_by") for n in ordered_nodes if isinstance(n.get("decided_by"), str) and n["decided_by"].startswith("human:")]
    if humans:
        return humans[-1]
    for node in reversed(ordered_nodes):
        if node.get("decided_by"):
            return node["decided_by"]
    return None


def _merge_constraints(ordered_nodes: list[dict], internal_links: list[dict]) -> list[str]:
    """Collect active constraints from non-superseded nodes in the folded set."""
    superseded_within = {lk["dst"] for lk in internal_links if lk["rel"] == "supersedes"}
    out: list[str] = []
    seen: set[str] = set()
    for node in ordered_nodes:
        if node["id"] in superseded_within:
            continue
        for c in node.get("constraints", []):
            if c not in seen:
                seen.add(c)
                out.append(c)
    return out


def _union_list(ordered_nodes: list[dict], field: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for node in ordered_nodes:
        for item in node.get(field, []):
            if item not in seen:
                seen.add(item)
                out.append(item)
    return out


def _find_fold_components(mutable_ids: list[str], links: list[dict]) -> list[list[str]]:
    """Find connected components of mutable decisions connected by FOLD_RELS."""
    mset = set(mutable_ids)
    adj: dict[str, set[str]] = {rid: set() for rid in mutable_ids}
    for lk in links:
        if lk["rel"] in FOLD_RELS and lk["src"] in mset and lk["dst"] in mset:
            adj[lk["src"]].add(lk["dst"])
            adj[lk["dst"]].add(lk["src"])

    order_index = {rid: i for i, rid in enumerate(mutable_ids)}
    visited: set[str] = set()
    components: list[list[str]] = []
    for rid in mutable_ids:
        if rid in visited:
            continue
        comp: list[str] = []
        stack = [rid]
        visited.add(rid)
        while stack:
            cur = stack.pop()
            comp.append(cur)
            for nxt in sorted(adj[cur]):
                if nxt not in visited:
                    visited.add(nxt)
                    stack.append(nxt)
        comp.sort(key=lambda x: order_index[x])
        components.append(comp)
    return components


def _pick_terminal(comp: list[str], links: list[dict]) -> str:
    """Pick the terminal (latest non-replaced) decision in a component."""
    cset = set(comp)
    replaced = {
        lk["dst"]
        for lk in links
        if lk["rel"] in ("revises", "supersedes") and lk["src"] in cset and lk["dst"] in cset
    }
    terminals = [rid for rid in comp if rid not in replaced]
    return terminals[-1] if terminals else comp[-1]


# ---------------------------------------------------------------------------
# V1: Latest-Wins Fold (Naive baseline)
# ---------------------------------------------------------------------------

def squash_v1_latest_wins(scenario: dict) -> dict:
    """V1: Naive latest-wins fold.

    - Only guards `stage == "online"` (ignores `pushed`, active checks, cross-stage `prototype`).
    - Drops intermediate nodes and their `candidates` / `user_words` / `constraints`.
    - Does not rewrite incoming external links from tasks or checks.
    - In manual archive mode, deletes all non-terminal decisions in place.
    """
    records = copy.deepcopy(scenario["records"])
    links = copy.deepcopy(scenario["links"])
    checks = copy.deepcopy(scenario.get("checks", []))
    by_id = {r["id"]: r for r in records}

    # Naive immutability check: only checks stage == "online".
    mutable_ids = [r["id"] for r in records if r.get("kind") == "decision" and r.get("stage") != "online"]

    dropped: set[str] = set()
    if scenario["mode"] == "manual_archive":
        # Naive archive: keep only the last decision, drop all earlier ones.
        if len(mutable_ids) > 1:
            keeper = mutable_ids[-1]
            for rid in mutable_ids[:-1]:
                dropped.add(rid)
                by_id.pop(rid, None)
            # Only remove links whose src was dropped; leaves incoming links dangling!
            links = [lk for lk in links if lk["src"] not in dropped]
    else:
        # Collapse any connected component of non-online decisions (including pushed/check-locked/proto!).
        mset = set(mutable_ids)
        adj: dict[str, set[str]] = {rid: set() for rid in mutable_ids}
        for lk in links:
            if lk["rel"] in (FOLD_RELS | {"promotes"}) and lk["src"] in mset and lk["dst"] in mset:
                adj[lk["src"]].add(lk["dst"])
                adj[lk["dst"]].add(lk["src"])
        visited: set[str] = set()
        order_idx = {rid: i for i, rid in enumerate(mutable_ids)}
        for rid in mutable_ids:
            if rid in visited:
                continue
            comp: list[str] = []
            stack = [rid]
            visited.add(rid)
            while stack:
                cur = stack.pop()
                comp.append(cur)
                for nxt in adj[cur]:
                    if nxt not in visited:
                        visited.add(nxt)
                        stack.append(nxt)
            comp.sort(key=lambda x: order_idx[x])
            if len(comp) <= 1:
                continue
            terminal = _pick_terminal(comp, links)
            for member in comp:
                if member != terminal:
                    dropped.add(member)
                    by_id.pop(member, None)
        # Naive link cleanup: only drops links where BOTH ends were dropped or internal fold edges
        # from dropped nodes — leaves external incoming links (tasks/checks) dangling!
        links = [
            lk for lk in links
            if not (lk["src"] in dropped and (lk["dst"] in dropped or lk["rel"] in FOLD_RELS))
        ]

    return {
        "records": list(by_id.values()),
        "links": links,
        "checks": checks,
    }


# ---------------------------------------------------------------------------
# V2: MADR-Preserving Lineage Fold
# ---------------------------------------------------------------------------

def squash_v2_madr_lineage_fold(scenario: dict) -> dict:
    """V2: MADR-preserving lineage fold with strict immutability and link rewiring."""
    records = copy.deepcopy(scenario["records"])
    links = copy.deepcopy(scenario["links"])
    checks = copy.deepcopy(scenario.get("checks", []))
    by_id = {r["id"]: r for r in records}
    immutable = _immutable_ids_strict(scenario)

    mutable_ids = [
        r["id"] for r in records
        if r.get("kind") == "decision" and r["id"] not in immutable
    ]

    if scenario["mode"] == "manual_archive":
        if len(mutable_ids) <= 1:
            return {"records": list(by_id.values()), "links": links, "checks": checks}

        ordered_nodes = [by_id[rid] for rid in mutable_ids]
        internal_links = [lk for lk in links if lk["src"] in mutable_ids and lk["dst"] in mutable_ids]
        archive_id = f"dec-archive-{scenario['id']}"
        iteration_id = scenario.get("iteration_id")

        # Synthesize 1 non-destructive archive decision; never mutate or delete originals.
        non_sup = [
            n for n in ordered_nodes
            if n["id"] not in {lk["dst"] for lk in internal_links if lk["rel"] == "supersedes"}
        ]
        summary_lines = [f"- {n['title']}: {n.get('decision', '')}" for n in non_sup]
        archive_rec = {
            "id": archive_id,
            "kind": "decision",
            "stage": ordered_nodes[-1].get("stage", "dev"),
            "status": "decided",
            "pushed": False,
            "branch": ordered_nodes[-1].get("branch", ""),
            "repos": _union_list(ordered_nodes, "repos"),
            "scopes": _union_list(ordered_nodes, "scopes"),
            "decided_by": _merge_decided_by(ordered_nodes),
            "title": f"Archived iteration decisions ({iteration_id or scenario['id']})",
            "chosen": "; ".join(n["chosen"] for n in non_sup if n.get("chosen")),
            "decision": "\n".join(summary_lines),
            "constraints": _merge_constraints(ordered_nodes, internal_links),
            "candidates": _merge_candidates(ordered_nodes),
            "squashed_from": list(mutable_ids),
        }
        merged_uw = _merge_user_words(ordered_nodes)
        if merged_uw:
            archive_rec["user_words"] = merged_uw

        by_id[archive_id] = archive_rec
        for rid in mutable_ids:
            links.append({"src": archive_id, "rel": "supersedes", "dst": rid})
        if iteration_id and iteration_id in by_id:
            links.append({"src": archive_id, "rel": "in_iteration", "dst": iteration_id})

        return {"records": list(by_id.values()), "links": links, "checks": checks}

    # Pre-push mode: fold connected intra-branch mutable components cleanly.
    components = _find_fold_components(mutable_ids, links)
    remap: dict[str, str] = {}
    dropped: set[str] = set()

    for comp in components:
        if len(comp) <= 1:
            continue
        cset = set(comp)
        terminal_id = _pick_terminal(comp, links)
        ordered_nodes = [by_id[rid] for rid in comp]
        internal_links = [lk for lk in links if lk["src"] in cset and lk["dst"] in cset]

        term = copy.deepcopy(by_id[terminal_id])
        term["repos"] = _union_list(ordered_nodes, "repos")
        term["scopes"] = _union_list(ordered_nodes, "scopes")
        term["candidates"] = _merge_candidates(ordered_nodes)
        term["constraints"] = _merge_constraints(ordered_nodes, internal_links)
        decided_by = _merge_decided_by(ordered_nodes)
        if decided_by:
            term["decided_by"] = decided_by
        merged_uw = _merge_user_words(ordered_nodes)
        if merged_uw:
            term["user_words"] = merged_uw
        term["squashed_from"] = [rid for rid in comp if rid != terminal_id]

        by_id[terminal_id] = term
        for rid in comp:
            if rid != terminal_id:
                remap[rid] = terminal_id
                dropped.add(rid)
                by_id.pop(rid, None)

    # Rewrite links cleanly: redirect folded endpoints to terminal, deduplicate, remove self-loops
    # and resolved intra-branch conflicts_with edges.
    new_links: list[dict] = []
    seen_links: set[tuple[str, str, str]] = set()
    for lk in links:
        src = remap.get(lk["src"], lk["src"])
        dst = remap.get(lk["dst"], lk["dst"])
        rel = lk["rel"]
        if src == dst:
            continue
        if src not in by_id or dst not in by_id:
            continue
        sig = (src, rel, dst)
        if sig in seen_links:
            continue
        seen_links.add(sig)
        new_links.append({"src": src, "rel": rel, "dst": dst})

    return {"records": list(by_id.values()), "links": new_links, "checks": checks}


# ---------------------------------------------------------------------------
# V3: Conservative Append-Only Supersede (No In-Place Pre-Push Collapse)
# ---------------------------------------------------------------------------

def squash_v3_conservative_append_only(scenario: dict) -> dict:
    """V3: Never deletes or rewrites any node in place — always appends a summary node.

    Respects all immutability boundaries, preserves MADR candidates and verbatim quotes,
    and produces 0 broken links, but in `pre_push` mode leaves all unpushed draft records
    and intra-branch `conflicts_with` edges in the branch graph (increasing total branch records).
    """
    records = copy.deepcopy(scenario["records"])
    links = copy.deepcopy(scenario["links"])
    checks = copy.deepcopy(scenario.get("checks", []))
    by_id = {r["id"]: r for r in records}
    immutable = _immutable_ids_strict(scenario)

    mutable_ids = [
        r["id"] for r in records
        if r.get("kind") == "decision" and r["id"] not in immutable
    ]

    if scenario["mode"] == "manual_archive":
        return squash_v2_madr_lineage_fold(scenario)

    components = _find_fold_components(mutable_ids, links)
    for idx, comp in enumerate(components, start=1):
        if len(comp) <= 1:
            continue
        cset = set(comp)
        terminal_id = _pick_terminal(comp, links)
        ordered_nodes = [by_id[rid] for rid in comp]
        internal_links = [lk for lk in links if lk["src"] in cset and lk["dst"] in cset]
        term = by_id[terminal_id]

        summary_id = f"dec-summary-{scenario['id']}-{idx}"
        summary_rec = {
            "id": summary_id,
            "kind": "decision",
            "stage": term.get("stage", "dev"),
            "status": "decided",
            "pushed": False,
            "branch": term.get("branch", ""),
            "repos": _union_list(ordered_nodes, "repos"),
            "scopes": _union_list(ordered_nodes, "scopes"),
            "decided_by": _merge_decided_by(ordered_nodes),
            "title": term["title"],
            "chosen": term.get("chosen"),
            "decision": term.get("decision"),
            "constraints": _merge_constraints(ordered_nodes, internal_links),
            "candidates": _merge_candidates(ordered_nodes),
            "squashed_from": list(comp),
        }
        merged_uw = _merge_user_words(ordered_nodes)
        if merged_uw:
            summary_rec["user_words"] = merged_uw

        by_id[summary_id] = summary_rec
        for rid in comp:
            links.append({"src": summary_id, "rel": "supersedes", "dst": rid})

    return {"records": list(by_id.values()), "links": links, "checks": checks}


ALGORITHMS: dict[str, Callable[[dict], dict]] = {
    "V1_latest_wins": squash_v1_latest_wins,
    "V2_madr_lineage_fold": squash_v2_madr_lineage_fold,
    "V3_conservative_append_only": squash_v3_conservative_append_only,
}
