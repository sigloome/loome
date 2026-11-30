"""Decision recheck for review (docs/stages.md, review dimension DV-11).

Pulls the decisions that bind a change: those linked to its iteration and those whose
scopes cover a changed path. It then flags what can be found mechanically:

- a linked decision that has been superseded (the iteration follows a replaced rule);
- a revised decision (read the reviser before applying the old text);
- a decision that is not `decided` (proposed or rejected);
- two decisions in force that answer the same question differently, or that a
  `conflicts_with` link names.

Whether the code obeys each decision, and conflicts in meaning that share no question
text, are the reviewer's judgement. Python standard library only.
"""

from __future__ import annotations

import re

from data import label, numbers
import testing


class DecisionCheckError(ValueError):
    def __init__(self, message: str, code: str = "invalid"):
        super().__init__(message)
        self.code = code


def _norm(text) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def _short(rec: dict) -> dict:
    data = rec.get("data", {})
    out = {**numbers(rec), "alias": rec["alias"], "title": data.get("title"),
           "status": data.get("status")}
    for key in ("type", "scope", "stage", "repos", "legacy", "decision", "scopes"):
        if data.get(key):
            out[key] = data[key]
    return out


def check(db, iteration: str, paths: list[str] | None = None) -> dict:
    it = db.get(iteration)
    if it["kind"] != "iteration":
        raise DecisionCheckError(f"{iteration} is a {it['kind']}, not an iteration", "usage")
    found: dict[str, dict] = {}
    via: dict[str, list[str]] = {}

    def take(recs, how):
        for rec in recs:
            found.setdefault(rec["id"], rec)
            if how not in via.setdefault(rec["id"], []):
                via[rec["id"]].append(how)

    # Superseded ones too: an iteration still linked to a replaced decision is a finding.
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
                             "action": "the iteration follows a replaced decision: apply the replacement "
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
    seen = set()
    for rec in in_force:
        for link in db.get(rec["id"])["links"]["out"]:
            pair = frozenset((rec["id"], link["dst"]))
            if link["rel"] == "conflicts_with" and link["dst"] in ids and pair not in seen:
                seen.add(pair)
                conflicts.append({"kind": "linked", "decisions": [label(rec), names[link["dst"]]]})

    return {
        "iteration": {**numbers(it), "alias": it["alias"], "title": it["data"].get("title")},
        "decisions": [{**_short(r), "via": via[r["id"]]} for r in found.values()],
        "findings": findings,
        "conflicts": conflicts,
        "clean": not findings and not conflicts,
    }
