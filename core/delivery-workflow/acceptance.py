"""Who accepts a finished requirement, and loome's own acceptance of a ready autopilot branch.

`delivery.policies.review_gate` (gates.review_gate) says per iteration whether a person accepts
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
        return of_iteration(policies, store, rec) if rec and rec.get("kind") == "iteration" else "required"
    return resolve


def of_iteration(policies: dict, db, rec: dict) -> str:
    """The gate of an iteration record. The intake items it was started from count with every iteration
    they are linked to: an item of a large iteration keeps the person although it has its own one."""
    sources = rec["data"].get("sources") or []
    linked = {r["id"]: r for src in sources for r in db.q(kind="iteration", linked=src)}
    others = [r for i, r in linked.items() if i != rec["id"]]
    return _judge(policies, [rec], others) if len(sources) <= 1 else gates.review_gate(policies, [rec, *others])


def _judge(policies: dict, own: list[dict], others: list[dict]) -> str:
    """A `review_gate` field on the item's own iteration was set for this requirement, so it decides alone
    (one shared by several items is not `own`)."""
    if any(r["data"].get("review_gate") for r in own):
        others = []
    return gates.review_gate(policies, [*own, *others])


def for_tick(conf, db, item_id: str, repo: str, branch: str, base: str) -> dict | None:
    """The tick's hook for a ready branch: None when a person accepts it, else the review's result.

    Every iteration the intake item is linked to counts, not only the one autopilot started for it.
    """
    iterations = db.q(kind="iteration", linked=item_id)
    own = [r for r in iterations if r["data"].get("sources") == [item_id]]
    if _judge(conf.delivery.get("policies") or {}, own, [r for r in iterations if r not in own]) == "required":
        return None
    rec = db.get(item_id)
    item = rec["data"]
    lines = [f"Item: {data_mod.label(rec)}", f"Title: {item.get('title') or '-'}", "", item.get("summary") or ""]
    # Only from the iteration that is this item alone; a related or shared one lists other work too.
    criteria = [c for r in own for c in r["data"].get("acceptance") or []]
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
