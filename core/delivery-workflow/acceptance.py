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


# -- H4 acceptance aggregation and deduplication (D-64f9fa9e) ----------------

MAX_PARENT_DEPTH = 20


def is_h4_item(item: dict) -> bool:
    """True for H4 branch/delivery acceptance HITL items."""
    if not isinstance(item, dict):
        return False
    if item.get("gate") == "H4":
        return True
    choices = list(item.get("choices") or [])
    return item.get("hitl_type") == "acceptance_release" and choices == ["accept", "rework"]


def _normalize_wi(raw: dict) -> dict:
    """Normalize either a raw store record (`{id, alias, data}`) or a brief dict."""
    if not isinstance(raw, dict):
        return {}
    if isinstance(raw.get("data"), dict):
        d = raw["data"]
        out = dict(d)
        out.setdefault("id", raw.get("id") or raw.get("_id"))
        if raw.get("alias") or raw.get("_alias"):
            out.setdefault("alias", raw.get("alias") or raw.get("_alias"))
        if raw.get("number"):
            out.setdefault("number", raw.get("number"))
        if raw.get("full_number"):
            out.setdefault("full_number", raw.get("full_number"))
        return out
    out = dict(raw)
    if raw.get("_id") and not out.get("id"):
        out["id"] = raw["_id"]
    if raw.get("_alias") and not out.get("alias"):
        out["alias"] = raw["_alias"]
    return out


def build_work_item_index(work_items_list: list[dict] | None) -> dict[str, dict]:
    """Index normalized work items by id, alias, number, and full_number."""
    idx: dict[str, dict] = {}
    for raw in work_items_list or ():
        wi = _normalize_wi(raw)
        if not wi:
            continue
        for key in (wi.get("id"), wi.get("alias"), wi.get("number"), wi.get("full_number")):
            if key:
                idx[str(key)] = wi
    return idx


def _wi_ref_of(wi: dict | None, fallback: str | None = None) -> str | None:
    if not wi:
        return fallback
    return wi.get("number") or wi.get("alias") or wi.get("full_number") or wi.get("id") or fallback


def resolve_root_work_item(
    ref_or_id: str | None,
    wi_index: dict[str, dict],
    db=None,
) -> tuple[str | None, dict | None]:
    """Walk `parent` links (cycle-guarded) to find the root (parent) work item."""
    if not ref_or_id:
        return None, None

    def _lookup(key: str) -> dict | None:
        if key in wi_index:
            return wi_index[key]
        if db is not None:
            try:
                rec = db.get(key)
                if rec and rec.get("kind") == "work_item":
                    wi = _normalize_wi(rec)
                    for k in (wi.get("id"), wi.get("alias"), wi.get("number"), wi.get("full_number")):
                        if k:
                            wi_index[str(k)] = wi
                    return wi
            except (data_mod.DataError, Exception):  # noqa: BLE001
                return None
        return None

    cur = _lookup(str(ref_or_id))
    if not cur:
        return str(ref_or_id), None

    seen: set[str] = set()
    for _ in range(MAX_PARENT_DEPTH):
        cid = str(cur.get("id") or cur.get("alias") or "")
        if cid in seen:
            break
        seen.add(cid)
        parent_ref = cur.get("parent")
        if not parent_ref:
            break
        parent_wi = _lookup(str(parent_ref))
        if not parent_wi:
            break
        cur = parent_wi

    root_key = str(cur.get("id") or cur.get("alias") or ref_or_id)
    return root_key, cur


def _extract_test_status(run: dict | None, outcome: dict | None) -> str:
    """Return structural test status from run/outcome fields without free-text parsing."""
    for src in (outcome or {}, run or {}):
        for key in ("test_status", "tests", "checks"):
            val = src.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip().lower()
            if isinstance(val, dict):
                st = val.get("status") or val.get("result")
                if isinstance(st, str) and st.strip():
                    return st.strip().lower()
                if val.get("ok") is True:
                    return "pass"
                if val.get("ok") is False:
                    return "fail"
    return "unknown"


def _extract_review_status(run: dict | None, outcome: dict | None) -> str:
    """Return structural review/acceptance status from run/outcome fields."""
    for src in (outcome or {}, run or {}):
        for key in ("review_status", "review", "acceptance"):
            val = src.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip().lower()
            if isinstance(val, dict):
                st = val.get("status") or val.get("verdict")
                if isinstance(st, str) and st.strip():
                    return st.strip().lower()
                if val.get("ok") is True:
                    return "pass"
                if val.get("ok") is False:
                    return "fail"
    return "unknown"


def _aggregate_status(values: list[str]) -> str:
    norm = [v for v in values if v and v != "unknown"]
    if not norm:
        return "unknown"
    fail_set = {"fail", "failed", "error", "blocked", "changes_requested"}
    pending_set = {"pending", "running", "in_progress", "queued", "waiting"}
    if any(v in fail_set for v in norm):
        return "fail"
    if any(v in pending_set for v in norm):
        return "pending"
    if all(v in {"pass", "passed", "ok", "clean", "approved", "accepted"} for v in norm):
        return "pass"
    return norm[0]


def _item_sort_key(item: dict) -> tuple[str, str, str]:
    return (
        str(item.get("created_at") or ""),
        str(item.get("updated_at") or item.get("created_at") or ""),
        str(item.get("id") or ""),
    )


def _child_entry(item: dict, run: dict | None, wi: dict | None, superseded_ids: list[str]) -> dict:
    origin = item.get("origin") or {}
    outcome = item.get("outcome") if isinstance(item.get("outcome"), dict) else None
    wi_ref = _wi_ref_of(wi, (run or {}).get("work_item_ref") or origin.get("ref"))
    repos = list((wi or {}).get("repos") or [])
    branch = (run or {}).get("branch")
    return {
        "item_id": item["id"],
        "title": item.get("title"),
        "status": item.get("status") or "open",
        "urgency": item.get("urgency") or "normal",
        "choices": list(item.get("choices") or []),
        "run_id": origin.get("run_id"),
        "work_item_id": (wi or {}).get("id"),
        "work_item_ref": wi_ref,
        "work_item_title": (wi or {}).get("title") or item.get("title"),
        "branch": branch,
        "repos": repos,
        "test_status": _extract_test_status(run, outcome),
        "review_status": _extract_review_status(run, outcome),
        "created_at": item.get("created_at"),
        "updated_at": item.get("updated_at") or item.get("created_at"),
        "superseded_ids": list(superseded_ids),
        **({"outcome": outcome} if outcome is not None else {}),
    }


def group_h4_items(
    hitl_items: list[dict],
    runs_by_id: dict[str, dict] | None = None,
    work_items_list: list[dict] | None = None,
    *,
    db=None,
) -> list[dict]:
    """Deduplicate open H4 items per work item and aggregate them by root (parent) work item.

    For each work item with multiple open H4 items, only the newest H4 item stays active and
    older ones are recorded in `superseded_ids`. Active H4 items sharing the same root work item
    are returned as one group with child items, branch summary, and test/review rollup.
    """
    runs = runs_by_id or {}
    wi_index = build_work_item_index(work_items_list)

    by_work_item: dict[str, list[tuple[dict, dict | None, dict | None, str, dict | None]]] = {}
    for item in hitl_items or ():
        if not isinstance(item, dict) or not item.get("id"):
            continue
        if item.get("status", "open") != "open" or not is_h4_item(item):
            continue
        origin = item.get("origin") or {}
        run_id = origin.get("run_id")
        run = runs.get(str(run_id)) if run_id else None
        wi_ref = (run or {}).get("work_item_ref") or origin.get("ref")
        wi = wi_index.get(str(wi_ref)) if wi_ref else None
        if wi is None and wi_ref and db is not None:
            try:
                rec = db.get(str(wi_ref))
                if rec and rec.get("kind") == "work_item":
                    wi = _normalize_wi(rec)
                    for k in (wi.get("id"), wi.get("alias"), wi.get("number"), wi.get("full_number")):
                        if k:
                            wi_index[str(k)] = wi
            except (data_mod.DataError, Exception):  # noqa: BLE001
                wi = None

        if wi_ref:
            dedup_key = str((wi or {}).get("id") or (wi or {}).get("alias") or wi_ref)
            root_key, root_wi = resolve_root_work_item(wi_ref, wi_index, db=db)
            group_key = root_key or dedup_key
        else:
            dedup_key = str(run_id or item["id"])
            root_wi = None
            group_key = dedup_key

        by_work_item.setdefault(dedup_key, []).append((item, run, wi, group_key, root_wi))

    grouped: dict[str, dict] = {}
    for candidates in by_work_item.values():
        candidates.sort(key=lambda t: _item_sort_key(t[0]), reverse=True)
        latest_item, latest_run, latest_wi, group_key, root_wi = candidates[0]
        superseded_ids = [t[0]["id"] for t in candidates[1:]]
        child = _child_entry(latest_item, latest_run, latest_wi, superseded_ids)

        grp = grouped.get(group_key)
        if grp is None:
            root_ref = _wi_ref_of(root_wi, child.get("work_item_ref") or group_key)
            root_title = (root_wi or {}).get("title") or child.get("work_item_title") or latest_item.get("title")
            grp = {
                "group_key": group_key,
                "root_work_item": {
                    "id": (root_wi or {}).get("id"),
                    "ref": root_ref,
                    "title": root_title,
                    "status": (root_wi or {}).get("status"),
                    "repos": list((root_wi or {}).get("repos") or []),
                },
                "items": [],
                "item_ids": [],
                "superseded_ids": [],
                "all_item_ids": [],
                "branches": [],
                "summary": {
                    "total_active": 0,
                    "total_superseded": 0,
                    "tests": "unknown",
                    "review": "unknown",
                },
            }
            grouped[group_key] = grp

        grp["items"].append(child)
        grp["item_ids"].append(child["item_id"])
        grp["superseded_ids"].extend(superseded_ids)
        grp["all_item_ids"].append(child["item_id"])
        grp["all_item_ids"].extend(superseded_ids)
        if child.get("branch") or child.get("repos"):
            grp["branches"].append(
                {
                    "work_item_ref": child.get("work_item_ref"),
                    "repos": list(child.get("repos") or []),
                    "branch": child.get("branch"),
                    "run_id": child.get("run_id"),
                    "item_id": child["item_id"],
                }
            )

    result: list[dict] = []
    for grp in grouped.values():
        grp["items"].sort(key=lambda c: (str(c.get("created_at") or ""), c["item_id"]))
        grp["item_ids"] = [c["item_id"] for c in grp["items"]]
        grp["summary"] = {
            "total_active": len(grp["items"]),
            "total_superseded": len(grp["superseded_ids"]),
            "tests": _aggregate_status([c["test_status"] for c in grp["items"]]),
            "review": _aggregate_status([c["review_status"] for c in grp["items"]]),
        }
        result.append(grp)

    result.sort(
        key=lambda g: (
            max((str(c.get("created_at") or "") for c in g["items"]), default=""),
            g["group_key"],
        ),
        reverse=True,
    )
    return result


def find_h4_group(groups: list[dict], target: str) -> dict | None:
    """Find an H4 group matching a group_key, root ref/id, child ref/id, or HITL item id."""
    t = str(target or "").strip()
    if not t:
        return None
    for g in groups:
        root = g.get("root_work_item") or {}
        if t in (g.get("group_key"), root.get("id"), root.get("ref")):
            return g
        if t in (g.get("all_item_ids") or ()):
            return g
        for c in g.get("items") or ():
            if t in (c.get("work_item_id"), c.get("work_item_ref"), c.get("run_id")):
                return g
    return None
