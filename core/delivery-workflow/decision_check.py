"""Decision recheck for review (docs/stages.md, review dimension DV-11).

Pulls the decisions that bind a change: those linked to its work item and those whose
scopes cover a changed path. It then flags what can be found mechanically:

- a linked decision that has been superseded (the work item follows a replaced rule);
- a revised decision (read the reviser before applying the old text);
- a decision that is not `decided` (proposed or rejected);
- two decisions in force that answer the same question differently, or that a
  `conflicts_with` link names;
- Stage-1 cross-stage conflict candidates: active `prototype`/`dev` decisions in scope
  whose `repos` or `scopes` globs overlap with active non-superseded `online` or sibling
  `dev` decisions without an existing `promotes`/`supersedes`/`revises`/`conflicts_with`
  link between them (zero LLM calls, zero natural-language copy enumerations).

Whether the code obeys each decision, and conflicts in meaning that share no question
text, are the reviewer's judgement. Python standard library only.
"""

from __future__ import annotations

from collections import deque
from pathlib import Path
import re
import sys

HERE = Path(__file__).resolve().parent
STORE_DIR = HERE.parent / "store"
if str(STORE_DIR) not in sys.path:
    sys.path.append(str(STORE_DIR))

from data import label, numbers
import model as store_model
import testing

CROSS_STAGE_SOURCE_STAGES = ("prototype", "dev")
CROSS_STAGE_TARGET_STAGES = ("online", "dev")
RELATION_EXCLUSIONS = frozenset(("promotes", "supersedes", "revises", "conflicts_with"))
_MAX_GLOB_PRODUCT = 50_000


class DecisionCheckError(ValueError):
    def __init__(self, message: str, code: str = "invalid"):
        super().__init__(message)
        self.code = code


def _norm(text) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def _short(rec: dict) -> dict:
    data = rec.get("data", {})
    origin = data.get("decision_origin")
    out = {**numbers(rec), "alias": rec["alias"], "title": data.get("title"),
           "status": data.get("status"),
           "origin_weight": store_model.decision_origin_weight(origin),
           "foldable": origin == "ai_recommended"}
    for key in ("type", "scope", "stage", "decided_by", "decision_origin", "repos", "legacy", "decision", "scopes"):
        if data.get(key):
            out[key] = data[key]
    return out


# -- Stage-1 deterministic glob & scope overlap -------------------------------

def _compile_glob_nfa(pattern: str) -> tuple[list[list[int]], list[list[tuple[str, str, int]]], int]:
    """Compile a loome path glob (`**/`, `**`, `*`, `?`, literals) into an epsilon-NFA."""
    eps: list[list[int]] = [[]]
    trans: list[list[tuple[str, str, int]]] = [[]]

    def new_state() -> int:
        eps.append([])
        trans.append([])
        return len(eps) - 1

    cur = 0
    i = 0
    n = len(pattern)
    while i < n:
        if pattern.startswith("**/", i):
            star = new_state()
            nxt = new_state()
            eps[cur].append(nxt)
            eps[cur].append(star)
            trans[star].append(("ANY", "", star))
            trans[star].append(("SLASH", "/", nxt))
            cur = nxt
            i += 3
        elif pattern.startswith("**", i):
            trans[cur].append(("ANY", "", cur))
            i += 2
        elif pattern[i] == "*":
            trans[cur].append(("NON_SLASH", "", cur))
            i += 1
        elif pattern[i] == "?":
            nxt = new_state()
            trans[cur].append(("NON_SLASH", "", nxt))
            cur = nxt
            i += 1
        elif pattern[i] == "/":
            nxt = new_state()
            trans[cur].append(("SLASH", "/", nxt))
            cur = nxt
            i += 1
        else:
            nxt = new_state()
            trans[cur].append(("LIT", pattern[i], nxt))
            cur = nxt
            i += 1
    return eps, trans, cur


def _eps_closures(eps: list[list[int]]) -> list[tuple[int, ...]]:
    closures: list[tuple[int, ...]] = []
    for start in range(len(eps)):
        seen = {start}
        stack = [start]
        while stack:
            s = stack.pop()
            for nxt in eps[s]:
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
        closures.append(tuple(sorted(seen)))
    return closures


def _labels_intersect(k1: str, c1: str, k2: str, c2: str) -> bool:
    if k1 == "ANY" or k2 == "ANY":
        return True
    if k1 == "SLASH" or k2 == "SLASH":
        return k1 == "SLASH" and k2 == "SLASH"
    if k1 == "NON_SLASH" or k2 == "NON_SLASH":
        return True
    return c1 == c2


def globs_overlap(g1: str, g2: str) -> bool:
    """Return True iff there exists a path string matching both loome globs `g1` and `g2`."""
    if g1 in ("", "**") or g2 in ("", "**"):
        return True
    if g1 == g2:
        return True
    if len(g1) * len(g2) > _MAX_GLOB_PRODUCT:
        return True  # Conservative fallback: zero false drops on pathological patterns.
    eps1, trans1, acc1 = _compile_glob_nfa(g1)
    eps2, trans2, acc2 = _compile_glob_nfa(g2)
    cl1 = _eps_closures(eps1)
    cl2 = _eps_closures(eps2)
    visited: set[tuple[int, int]] = set()
    queue: deque[tuple[int, int]] = deque()
    for s1 in cl1[0]:
        for s2 in cl2[0]:
            pair = (s1, s2)
            if pair == (acc1, acc2):
                return True
            visited.add(pair)
            queue.append(pair)
    while queue:
        s1, s2 = queue.popleft()
        for k1, c1, n1 in trans1[s1]:
            for k2, c2, n2 in trans2[s2]:
                if not _labels_intersect(k1, c1, k2, c2):
                    continue
                for t1 in cl1[n1]:
                    for t2 in cl2[n2]:
                        pair = (t1, t2)
                        if pair == (acc1, acc2):
                            return True
                        if pair not in visited:
                            visited.add(pair)
                            queue.append(pair)
    return False


def _is_branch_only_scope(lhs: str, rhs: str) -> bool:
    return (
        "@" not in lhs
        and bool(rhs)
        and not any(c in store_model.GLOB_CHARS or c.isspace() for c in rhs)
        and bool(
            store_model.RELEASE_TAG_RE.match(rhs)
            or ("." not in rhs and (
                rhs.startswith(store_model.EXPLICIT_SCOPE_BRANCH_PREFIXES)
                or rhs in store_model.ONLINE_BRANCHES
                or rhs in ("dev", "develop")
            ))
        )
    )


def _extract_bindings(data: dict) -> tuple[set[str], set[str], set[str], list[tuple[str, str, str]]]:
    """Return (explicit_repos, repo_wide_repos, all_repos, parsed_scopes) for a decision.

    parsed_scopes contains (raw_scope, repo, path_glob) triples.
    """
    explicit_repos: set[str] = set()
    for entry in data.get("repos") or ():
        if isinstance(entry, str) and entry:
            repo, _ = store_model.parse_repo_ref(entry)
            if repo:
                explicit_repos.add(repo)

    parsed_scopes: list[tuple[str, str, str]] = []
    scoped_repos: set[str] = set()
    wide_from_scopes: set[str] = set()
    for raw in data.get("scopes") or ():
        if not isinstance(raw, str) or ":" not in raw:
            continue
        lhs, _, rhs = raw.partition(":")
        if not lhs:
            continue
        repo, _branch, _glob = store_model.parse_scope(raw)
        if not repo:
            continue
        scoped_repos.add(repo)
        if not rhs or rhs == "**" or _is_branch_only_scope(lhs, rhs):
            parsed_scopes.append((raw, repo, "**"))
            wide_from_scopes.add(repo)
        else:
            parsed_scopes.append((raw, repo, rhs))

    repo_wide = (explicit_repos - scoped_repos) | wide_from_scopes
    all_repos = explicit_repos | scoped_repos
    return explicit_repos, repo_wide, all_repos, parsed_scopes


def _bindings_overlap(
    src_data: dict,
    tgt_data: dict,
) -> tuple[list[str], list[list[str]]]:
    """Return (overlapping_repos, overlapping_scopes) between two decisions."""
    s_exp, s_wide, s_all, s_scopes = _extract_bindings(src_data)
    t_exp, t_wide, t_all, t_scopes = _extract_bindings(tgt_data)

    overlap_scopes: list[list[str]] = []
    seen_scope_pairs: set[tuple[str, str]] = set()
    for s_raw, s_repo, s_glob in s_scopes:
        for t_raw, t_repo, t_glob in t_scopes:
            if s_repo == t_repo and globs_overlap(s_glob, t_glob):
                key = (s_raw, t_raw)
                if key not in seen_scope_pairs:
                    seen_scope_pairs.add(key)
                    overlap_scopes.append([s_raw, t_raw])

    overlap_repos = (s_exp & t_exp) | (s_wide & t_all) | (t_wide & s_all)
    return sorted(overlap_repos), sorted(overlap_scopes)


def _linked_related_ids(full_rec: dict) -> set[str]:
    links = full_rec.get("links") or {}
    related: set[str] = set()
    for edge in links.get("out") or ():
        if edge.get("rel") in RELATION_EXCLUSIONS and edge.get("dst"):
            related.add(edge["dst"])
    for edge in links.get("in") or ():
        if edge.get("rel") in RELATION_EXCLUSIONS and edge.get("src"):
            related.add(edge["src"])
    return related


def _find_cross_stage_candidates(
    db,
    in_force: list[dict],
    full_by_id: dict[str, dict],
) -> list[dict]:
    """Stage-1 deterministic pre-filter for cross-stage / sibling-dev conflict candidates."""
    sources = [r for r in in_force if r["data"].get("stage") in CROSS_STAGE_SOURCE_STAGES]
    if not sources:
        return []

    targets_by_id: dict[str, dict] = {}
    for stage in CROSS_STAGE_TARGET_STAGES:
        for rec in db.q(kind="decision", status="decided", stage=stage):
            targets_by_id.setdefault(rec["id"], rec)
    if not targets_by_id:
        return []

    candidates: list[dict] = []
    seen_pairs: set[frozenset[str]] = set()
    for src in sources:
        src_full = full_by_id.get(src["id"]) or db.get(src["id"])
        related = _linked_related_ids(src_full)
        for tgt in targets_by_id.values():
            if tgt["id"] == src["id"]:
                continue
            pair = frozenset((src["id"], tgt["id"]))
            if pair in seen_pairs or tgt["id"] in related:
                continue
            overlap_repos, overlap_scopes = _bindings_overlap(src["data"], tgt["data"])
            if not overlap_repos and not overlap_scopes:
                continue
            seen_pairs.add(pair)
            candidates.append({
                "source": {"id": src["id"], **_short(src)},
                "target": {"id": tgt["id"], **_short(tgt)},
                "source_stage": src["data"].get("stage"),
                "target_stage": tgt["data"].get("stage"),
                "overlapping_repos": overlap_repos,
                "overlapping_scopes": overlap_scopes,
            })

    candidates.sort(key=lambda c: (c["source"]["alias"], c["target"]["alias"]))
    return candidates


def check(db, work_item: str, paths: list[str] | None = None) -> dict:
    it = db.get(work_item)
    if it["kind"] != "work_item":
        raise DecisionCheckError(f"{work_item} is a {it['kind']}, not a work_item", "usage")
    found: dict[str, dict] = {}
    via: dict[str, list[str]] = {}

    def take(recs, how):
        for rec in recs:
            found.setdefault(rec["id"], rec)
            if how not in via.setdefault(rec["id"], []):
                via[rec["id"]].append(how)

    # Superseded ones too: a work item still linked to a replaced decision is a finding.
    take(db.run("q", "--kind", "decision", "--linked", it["id"], "--include-superseded"), "linked")
    by_repo: dict[str, list[str]] = {}
    for p in paths or []:
        repo, sep, rel = p.partition(":")
        if not sep or not repo or not rel:
            raise DecisionCheckError(f"--path {p!r} must be <repo>:<path>", "usage")
        by_repo.setdefault(repo, []).append(rel)
    for repo, rels in by_repo.items():
        for rec, hits in testing.scope_aliases(db, repo, rels, kinds=("decision",),
                                               closed_statuses=()).values():
            for rel in hits:
                take([rec], f"path {repo}:{rel}")

    findings, in_force = [], []
    for ident, rec in found.items():
        status = rec["data"].get("status")
        if rec.get("superseded_by"):
            findings.append({"kind": "superseded", "decision": label(rec),
                             "by": rec["superseded_by"],
                             "action": "the work item follows a replaced decision: apply the replacement "
                                       "and relink, or say why the old one still holds"})
            continue
        if rec.get("revised_by"):
            findings.append({"kind": "revised", "decision": label(rec), "by": rec["revised_by"],
                             "action": "read each reviser; the old text holds only where they leave it"})
        if status != "decided":
            findings.append({"kind": "not_decided", "decision": label(rec), "status": status,
                             "action": "a proposed decision needs the user's answer; a rejected one "
                                       "must not be followed"})
            continue
        in_force.append(rec)

    conflicts = []
    by_question: dict[str, list[dict]] = {}
    for rec in in_force:
        q = _norm(rec["data"].get("question"))
        if q:
            by_question.setdefault(q, []).append(rec)
    for recs in by_question.values():
        # A decision with no answer text can't be compared, so it is left out here.
        recs = [r for r in recs if _norm(r["data"].get("decision"))]
        answers = {_norm(r["data"].get("decision")) for r in recs}
        if len(answers) > 1:
            conflicts.append({"kind": "same_question", "decisions": [label(r) for r in recs],
                              "question": recs[0]["data"].get("question")})
    ids = {r["id"] for r in in_force}
    names = {r["id"]: label(r) for r in in_force}
    full_by_id: dict[str, dict] = {}
    if in_force:
        for full in db.get_many([r["id"] for r in in_force]):
            if "id" in full:
                full_by_id[full["id"]] = full
    seen = set()
    for rec in in_force:
        full = full_by_id.get(rec["id"]) or db.get(rec["id"])
        for link in (full.get("links") or {}).get("out") or ():
            pair = frozenset((rec["id"], link["dst"]))
            if link["rel"] == "conflicts_with" and link["dst"] in ids and pair not in seen:
                seen.add(pair)
                conflicts.append({"kind": "linked", "decisions": [label(rec), names[link["dst"]]]})

    cross_stage = _find_cross_stage_candidates(db, in_force, full_by_id)

    ordered_found = sorted(
        found.values(),
        key=lambda r: (-store_model.decision_origin_weight(r["data"].get("decision_origin")), r["alias"]),
    )

    return {
        "work_item": {**numbers(it), "alias": it["alias"], "title": it["data"].get("title")},
        "decisions": [{**_short(r), "via": via[r["id"]]} for r in ordered_found],
        "findings": findings,
        "conflicts": conflicts,
        "cross_stage_candidates": cross_stage,
        "clean": not findings and not conflicts,
    }
