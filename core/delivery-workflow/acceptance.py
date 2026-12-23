"""Who accepts a finished work item, and loome's own acceptance of a ready autopilot branch.

`delivery.policies.review_gate` (gates.review_gate) says per work item whether a person accepts
(`required`) or loome does (`auto`). Whatever cannot be resolved keeps the person.

Accepting only records a verdict: merging, pushing and deploying keep their own authorization.
Standard library only.
"""

from __future__ import annotations

import subprocess

import apply_review
import config as cfg
import data as data_mod
import gates


def resolver(explicit: str | None = None, db: str | None = None):
    """The `resolve` callback of `gates.check`: a requirement id -> `required` or `auto`."""
    def resolve(requirement_id: str | None) -> str:
        try:
            policies = cfg.load(explicit).delivery.get("policies") or {}
        except cfg.ConfigError as exc:
            raise gates.GateError("invalid", str(exc)) from exc
        store = data_mod.Data(db)
        try:
            rec = store.get(requirement_id) if requirement_id else None
        except data_mod.DataError:
            rec = None  # unknown here: nothing says it is small, so a person accepts
        return of_work_item(policies, store, rec) if rec and rec.get("kind") == "work_item" else "required"
    return resolve


def of_work_item(policies: dict, db, rec: dict) -> str:
    """The gate of a work_item record. Sibling work items sharing the same parent, source, or
    `derived_from` parent count together: a small item of a large work item keeps the person."""
    parent_id = rec["data"].get("parent")
    others: list[dict] = []
    seen_ids = {rec["id"]}

    def _add_other(cand: dict | None) -> None:
        if cand and cand.get("kind") == "work_item" and cand.get("id") not in seen_ids:
            seen_ids.add(cand["id"])
            others.append(cand)

    if parent_id:
        for r in db.q(kind="work_item", parent=parent_id):
            _add_other(r)
        try:
            _add_other(db.get(parent_id))
        except data_mod.DataError:
            pass
    # Follow outgoing derived_from edges on this work_item (with links fetched if absent).
    full_rec = rec if "links" in rec else None
    if full_rec is None:
        try:
            full_rec = db.get(rec["id"])
        except data_mod.DataError:
            full_rec = rec
    for edge in (full_rec.get("links") or {}).get("out") or []:
        if edge.get("rel") == "derived_from" and edge.get("dst"):
            try:
                _add_other(db.get(edge["dst"]))
            except data_mod.DataError:
                pass
    sources = rec["data"].get("sources") or []
    for src in sources:
        for r in db.q(kind="work_item", linked=src):
            _add_other(r)
    return _judge(policies, [rec], others) if len(sources) <= 1 and not parent_id else gates.review_gate(policies, [rec, *others])


of_iteration = of_work_item


def _judge(policies: dict, own: list[dict], others: list[dict]) -> str:
    """A `review_gate` field on the item's own work_item was set for this requirement, so it decides alone
    (one shared by several items is not `own`)."""
    if any(r["data"].get("review_gate") for r in own):
        others = []
    return gates.review_gate(policies, [*own, *others])


def for_tick(conf, db, item_id: str, repo: str, branch: str, base: str) -> dict | None:
    """The tick's hook for a ready branch: None when a person accepts it, else the review's result."""
    rec = db.get(item_id)
    if rec.get("kind") != "work_item":
        return None
    children = db.q(kind="work_item", parent=item_id)
    linked = db.q(kind="work_item", linked=item_id)
    others = [r for r in (*children, *linked) if r["id"] != item_id]
    own = [rec]
    if _judge(conf.delivery.get("policies") or {}, own, others) == "required":
        return None
    item = rec["data"]
    lines = [f"Item: {data_mod.label(rec)}", f"Title: {item.get('title') or '-'}", "", item.get("summary") or ""]
    criteria = list(item.get("acceptance") or [])
    if criteria:
        lines += ["", "Acceptance criteria:", *(f"- {c.get('text') or c if isinstance(c, dict) else c}" for c in criteria)]
    return review_branch(repo, branch, base, "\n".join(lines) + "\n")


def review_branch(repo: str, branch: str, base: str, task: str) -> dict:
    """Have an independent read-only agent accept `base..branch` against `task`. Changes no ref."""
    head = subprocess.run(["git", "--no-replace-objects", "-C", str(repo), "rev-parse", "--verify", "-q",
                           f"refs/heads/{branch}^{{commit}}"], capture_output=True, text=True, timeout=60)
    if head.returncode != 0:
        return {"ok": False, "code": "branch_missing", "detail": f"{branch} is not in {repo}"}
    return apply_review.review(repo, base, head.stdout.strip(), task=task)
