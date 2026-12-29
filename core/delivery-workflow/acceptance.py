"""Who accepts a finished work item, and loome's own acceptance of a ready autopilot branch.

`delivery.policies.review_gate` (gates.review_gate) says per work item whether a person accepts
(`required`) or loome does (`auto`). Whatever cannot be resolved keeps the person.

Accepting only records a verdict: merging, pushing and deploying keep their own authorization.
Standard library only.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import apply_review
import config as cfg
import data as data_mod
import gates
from core.handoff import hitl as hitl_mod
from core.handoff import structured_hitl as structured_mod


def resolver(explicit: str | None = None, db: str | None = None):
    """The `resolve` callback of `gates.check`: a requirement id -> `required` or `auto`."""
    def resolve(requirement_id: str | None) -> str:
        try:
            policies = cfg.load(explicit).delivery.get("policies") or {}
        except cfg.ConfigError as exc:
            raise gates.GateError("invalid", str(exc)) from exc
        store = data_mod.Data(db, no_sync=True)
        try:
            rec = store.get(requirement_id) if requirement_id else None
        except data_mod.DataError:
            rec = None  # unknown here: nothing says it is small, so a person accepts
        return of_work_item(policies, store, rec) if rec and rec.get("kind") == "work_item" else "required"
    return resolve


def of_work_item(policies: dict, db, rec: dict) -> str:
    """The gate of a work_item record. Sibling work items sharing the same parent, source, or
    `derived_from` parent count together: a small item of a large work item keeps the person unless
    the item sets its own `review_gate` field (with <=1 source) or matches a `when.type` `auto` rule
    (which exempts it from rule-based `required` matches on parent/linked records, though not from
    explicit `review_gate: "required"` fields on those records)."""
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
    return _judge(policies, [rec], others) if len(sources) <= 1 else gates.review_gate(policies, [rec, *others])


of_iteration = of_work_item


def _judge(policies: dict, own: list[dict], others: list[dict]) -> str:
    """A `review_gate` field on the item's own work_item decides alone (one shared by several items
    is not `own`). When the item's own record explicitly matches a `when.type` rule with `gate: "auto"`,
    parent/linked rule matches do not override it back to `required`; explicit `review_gate: "required"`
    fields on parent/linked records still guard it. Non-`when.type` (`when.work_item`/`when.iteration`)
    `auto` rules never override a linked/parent `required` rule."""
    policy = gates.validate_review_gate_policy(policies)
    own_matches = [gates.match_review_gate_detail(policy, r) for r in own]
    if any(src == "own" for _mode, src, _rule in own_matches):
        return "auto" if all(mode == "auto" for mode, _src, _rule in own_matches) else "required"
    if (all(mode == "auto" for mode, _src, _rule in own_matches)
            and any(src == "rule" and mode == "auto" and "type" in ((rule or {}).get("when") or {})
                    for mode, src, rule in own_matches)):
        other_matches = [gates.match_review_gate_detail(policy, r) for r in others]
        if any(mode == "required" and src == "own" for mode, src, _rule in other_matches):
            return "required"
        return "auto"
    return gates.review_gate(policies, [*own, *others])


def for_tick(conf, db, item_id: str, repo: str, branch: str, base: str,
             *, name: str | None = None) -> dict | None:
    """The tick's hook for a ready branch: None when `auto_accept` is explicitly disabled, else the
    independent review's result.

    Respects per-repo `delivery.repositories.<repo>.auto_accept` when explicitly configured
    (`enabled: false` disables review and opens H4 directly; `enabled: true` enables AI acceptance
    unless `review_gate` resolves to `required`). When `review_gate` resolves to `required` (and
    `auto_accept` is not explicitly `false`), still runs read-only pre-review and tags the result
    with `pre_review: True, review_gate: "required"` so autopilot can auto-continue `must_fix` and
    attach the real verdict before opening H4 (never auto-accepting or skipping H4).
    """
    rec = db.get(item_id)
    if rec.get("kind") != "work_item":
        return None
    children = db.q(kind="work_item", parent=item_id)
    linked = db.q(kind="work_item", linked=item_id)
    others = [r for r in (*children, *linked) if r["id"] != item_id]
    parent_id = (rec.get("data") or {}).get("parent")
    if parent_id and parent_id != item_id and all(r["id"] != parent_id for r in others):
        try:
            parent_rec = db.get(parent_id)
            if parent_rec and parent_rec.get("kind") == "work_item" and parent_rec.get("id") != item_id:
                others.append(parent_rec)
        except data_mod.DataError:
            pass
    own = [rec]
    policies = dict(conf.delivery.get("policies") or {})
    configured, aa_policy = cfg.resolve_repo_auto_accept_explicit(repo, conf=conf, name=name)
    if configured:
        if not aa_policy.get("enabled"):
            return None
        rg_policy = policies.get("review_gate")
        if rg_policy is None:
            eff_policies = {**policies, "review_gate": {"default": "auto"}}
        elif isinstance(rg_policy, dict) and rg_policy.get("default") in gates.REVIEW_GATES:
            eff_policies = {**policies, "review_gate": {**rg_policy, "default": "auto"}}
        else:
            eff_policies = policies
        requires_human = _judge(eff_policies, own, others) == "required"
    else:
        requires_human = _judge(policies, own, others) == "required"
    item = rec["data"]
    lines = [f"Item: {data_mod.label(rec)}", f"Title: {item.get('title') or '-'}", "", item.get("summary") or ""]
    criteria = list(item.get("acceptance") or [])
    if criteria:
        lines += ["", "Acceptance criteria:", *(f"- {c.get('text') or c if isinstance(c, dict) else c}" for c in criteria)]
    res = review_branch(repo, branch, base, "\n".join(lines) + "\n")
    if requires_human and isinstance(res, dict):
        return {**res, "pre_review": True, "review_gate": "required"}
    return res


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
    if not isinstance(item, dict) or item.get("hard_gate"):
        return False
    choices = list(item.get("choices") or [])
    if not ("accept" in choices and "rework" in choices):
        return False
    return item.get("gate") == "H4" or (not item.get("gate") and item.get("hitl_type") == "acceptance_release")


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
            except data_mod.DataError:
                return None
        return None

    cur = _lookup(str(ref_or_id))
    if not cur:
        return str(ref_or_id), None

    seen: set[str] = set()
    for _ in range(MAX_PARENT_DEPTH):
        cid = str(cur.get("id") or cur.get("alias") or cur.get("number") or "")
        if cid and cid in seen:
            break
        if cid:
            seen.add(cid)
        parent_ref = cur.get("parent")
        if not parent_ref:
            break
        parent_wi = _lookup(str(parent_ref))
        if not parent_wi:
            break
        cur = parent_wi

    root_key = str(cur.get("id") or cur.get("alias") or cur.get("number") or ref_or_id)
    return root_key, cur


def _wi_refs(wi: dict | None, *extra: str | None) -> list[str]:
    """Return deduplicated non-empty identifiers for a work item."""
    out: list[str] = []
    seen: set[str] = set()
    candidates = [
        *((wi.get(k) for k in ("id", "alias", "number", "full_number")) if wi else ()),
        *extra,
    ]
    for raw in candidates:
        if raw:
            s = str(raw).strip()
            if s and s not in seen:
                seen.add(s)
                out.append(s)
    return out


def _index_testruns_by_target(db) -> dict[str, dict]:
    """Query `testrun` records from `db` and return the latest non-expected-fail run per target ref."""
    if db is None:
        return {}
    try:
        rows = db.q(kind="testrun") or []
    except data_mod.DataError:
        return {}
    by_target: dict[str, dict] = {}
    for rec in sorted(rows, key=lambda r: (str((r.get("data") or {}).get("at") or r.get("updated_at") or ""), str(r.get("id") or ""))):
        d = rec.get("data") or {}
        if d.get("expect") == "fail":
            continue
        for target in d.get("verifies") or ():
            if target:
                by_target[str(target).upper()] = d
    return by_target


def _extract_test_status(wi: dict | None, wi_ref: str | None, testruns_by_target: dict[str, dict]) -> str:
    """Return structural test status from real `testrun` records verifying this work item."""
    if not testruns_by_target:
        return "unknown"
    for ref in _wi_refs(wi, wi_ref):
        tr = testruns_by_target.get(ref.upper())
        if tr:
            outcome = str(tr.get("outcome") or "").strip().lower()
            if outcome == "passed":
                return "pass"
            if outcome in ("failed", "error"):
                return "fail"
    return "unknown"


def _is_review_path_safe(state_root: Path | str | None, rel_path: str | None) -> bool:
    """True when `rel_path` is a non-absolute, symlink-free path strictly inside `state_root`."""
    if state_root is None or not isinstance(rel_path, str) or not rel_path.strip():
        return False
    rel = Path(rel_path)
    if rel.is_absolute():
        return False
    try:
        base = Path(state_root).resolve()
        cur = base
        for part in rel.parts:
            cur = cur / part
            if cur.is_symlink():
                return False
        target = (base / rel).resolve()
        return base in target.parents
    except OSError:
        return False


def _read_review_verdict(state_root: Path | str | None, rel_path: str | None) -> dict | None:
    """Safely read a persisted review verdict JSON object under `state_root`."""
    if not _is_review_path_safe(state_root, rel_path):
        return None
    try:
        base = Path(state_root).resolve()
        target = (base / Path(str(rel_path))).resolve()
        fd = os.open(str(target), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                os.close(fd)
                return None
            fh = os.fdopen(fd, "rb")
        except Exception:
            os.close(fd)
            raise
        with fh:
            raw = fh.read(512 * 1024 + 1)
        if len(raw) > 512 * 1024:
            return None
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _read_review_verdict_code(state_root: Path | str | None, rel_path: str | None) -> str | None:
    """Safely read the `code` field from a persisted review verdict JSON under `state_root`."""
    data = _read_review_verdict(state_root, rel_path)
    if not data:
        return None
    code = data.get("code")
    return str(code).strip().lower() if isinstance(code, str) and code.strip() else None


def _autopilot_of_run(run: dict | None) -> dict:
    if not isinstance(run, dict):
        return {}
    sa = run.get("start_args")
    if isinstance(sa, str):
        try:
            sa = json.loads(sa)
        except ValueError:
            sa = None
    ap = sa.get("autopilot") if isinstance(sa, dict) else None
    return ap if isinstance(ap, dict) else {}


def _must_fix_summary(verdict: dict) -> tuple[int, list[str]]:
    """Extract total count and top 3 concise G1-redacted must-fix items from apply_review's persisted JSON."""
    nested = verdict.get("verdict") if isinstance(verdict.get("verdict"), dict) else {}
    raw = (
        nested.get("must_fix")
        or verdict.get("must_fix")
        or verdict.get("issues")
        or verdict.get("findings")
        or []
    )
    if not isinstance(raw, list):
        return 0, []
    items: list[str] = []
    for entry in raw:
        if isinstance(entry, str) and entry.strip():
            items.append(hitl_mod.redact(" ".join(entry.split()), 240))
        elif isinstance(entry, dict):
            msg = (
                entry.get("issue")
                or entry.get("summary")
                or entry.get("message")
                or entry.get("detail")
                or entry.get("title")
                or ""
            )
            loc = entry.get("location") or entry.get("path") or entry.get("file") or ""
            text = f"{loc}: {msg}".strip(": ") if loc else str(msg).strip()
            if text:
                items.append(hitl_mod.redact(" ".join(text.split()), 240))
    return len(items), items[:3]


def _extract_review_detail(run: dict | None, state_root: Path | str | None = None) -> dict:
    """Return G1-redacted structured review verdict separating `ops_error` from code `fail`."""
    empty_res = {
        "status": "unknown",
        "code": None,
        "reason": "",
        "must_fix_count": 0,
        "must_fix_summary": [],
    }
    ap = _autopilot_of_run(run)
    if not ap:
        return empty_res
    rev_path = ap.get("review")
    if isinstance(rev_path, str) and rev_path.strip() and state_root is not None and not _is_review_path_safe(state_root, rev_path):
        return empty_res
    verdict = _read_review_verdict(state_root, rev_path)
    code = None
    detail = ""
    must_fix_count = 0
    must_fix_summary: list[str] = []
    if verdict:
        raw_code = verdict.get("code")
        if isinstance(raw_code, str) and raw_code.strip():
            code = raw_code.strip().lower()
        raw_detail = verdict.get("detail")
        if isinstance(raw_detail, str) and raw_detail.strip():
            detail = hitl_mod.redact(" ".join(raw_detail.split()), 300)
        must_fix_count, must_fix_summary = _must_fix_summary(verdict)
    classified = structured_mod.classify_review_code(code)
    if classified == "pass":
        return {"status": "pass", "code": code, "reason": "评审通过", "must_fix_count": 0, "must_fix_summary": [], **({"detail": detail} if detail else {})}
    if classified == "ops_error":
        reason = structured_mod.ops_error_reason(code) or detail or f"评审器异常（{code}）"
        return {"status": "ops_error", "code": code, "reason": reason, "must_fix_count": 0, "must_fix_summary": [], **({"detail": detail} if detail else {})}
    if code in ("must_fix", "review_must_fix"):
        reason = f"评审发现 {must_fix_count} 条必改项" if must_fix_count else "评审发现必改项"
        return {"status": "fail", "code": code, "reason": reason, "must_fix_count": must_fix_count, "must_fix_summary": must_fix_summary, **({"detail": detail} if detail else {})}
    if classified == "fail":
        return {"status": "fail", "code": code, "reason": detail or f"评审未通过（{code}）", "must_fix_count": must_fix_count, "must_fix_summary": must_fix_summary, **({"detail": detail} if detail else {})}
    if ap.get("accepted") == "agent":
        return {"status": "pass", "code": "accepted_agent", "reason": "已通过自动验收", "must_fix_count": 0, "must_fix_summary": []}
    if ap.get("auto_continue_stopped"):
        return {"status": "fail", "code": "auto_continue_stopped", "reason": "自动续跑已停止", "must_fix_count": 0, "must_fix_summary": []}
    return empty_res


def _is_relative_safe(rel_path: str | None) -> bool:
    if not isinstance(rel_path, str) or not rel_path.strip():
        return False
    rel = Path(rel_path.strip())
    return not rel.is_absolute() and ".." not in rel.parts


def _extract_review_details(
    run: dict | None,
    item: dict | None = None,
    state_root: Path | str | None = None,
) -> dict:
    """Extract normalized review metadata, keeping persisted review verdict authoritative
    over item['review'] and preserving legacy review_status='fail' for ops_error."""
    ap = _autopilot_of_run(run)
    rev_path = ap.get("review")
    empty_review = {"status": "unknown", "code": None, "reason": "", "must_fix_count": 0, "must_fix_summary": []}
    if isinstance(rev_path, str) and rev_path.strip():
        if not _is_relative_safe(rev_path) or (state_root is not None and not _is_review_path_safe(state_root, rev_path)):
            return {"review_status": "unknown", "review": empty_review}

    pre = ap.get("pre_review") if isinstance(ap.get("pre_review"), dict) else {}
    outcome = (item or {}).get("outcome") if isinstance((item or {}).get("outcome"), dict) else {}
    binding = (item or {}).get("binding") if isinstance((item or {}).get("binding"), dict) else {}
    details: dict = {}

    # Persisted apply_review verdict file is authoritative when present; fall back to item['review'].
    file_review = _extract_review_detail(run, state_root=state_root)
    if file_review.get("status") != "unknown":
        review_obj = file_review
    else:
        norm_item_review = structured_mod.normalize_review((item or {}).get("review"), hitl_mod.redact)
        review_obj = norm_item_review if (norm_item_review and norm_item_review.get("status") != "unknown") else file_review
    details["review"] = review_obj

    r_status = review_obj.get("status") or "unknown"
    if r_status != "unknown":
        # Preserve legacy review_status='fail' for ops_error so existing UI badges never collapse to 'unknown'.
        details["review_status"] = "fail" if r_status == "ops_error" else r_status
        code = review_obj.get("code")
        if r_status == "pass":
            details["review_verdict"] = "clean"
        elif r_status == "ops_error":
            details["review_verdict"] = "ops_error"
        elif code in ("must_fix", "review_must_fix"):
            details["review_verdict"] = "must_fix"
        else:
            details["review_verdict"] = "failed"
        if isinstance(rev_path, str) and rev_path.strip():
            details["review_path"] = rev_path.strip()
    if "review_status" not in details:
        raw_status = (
            pre.get("review_status")
            or outcome.get("review_status")
            or binding.get("review_status")
        )
        classified = structured_mod.classify_review_code(str(raw_status or ""))
        if classified == "pass":
            details["review_status"] = "pass"
            details["review_verdict"] = "clean"
            details["review"] = {**review_obj, "status": "pass", "code": str(raw_status).strip().lower()}
        elif classified == "ops_error":
            details["review_status"] = "fail"
            details["review_verdict"] = "ops_error"
            code_str = str(raw_status).strip().lower()
            details["review"] = {
                **review_obj,
                "status": "ops_error",
                "code": code_str,
                "reason": review_obj.get("reason") or structured_mod.ops_error_reason(code_str),
            }
        elif classified == "fail":
            details["review_status"] = "fail"
            norm_code = str(raw_status).strip().lower()
            details["review_verdict"] = "must_fix" if norm_code in ("must_fix", "review_must_fix") else "failed"
            details["review"] = {**review_obj, "status": "fail", "code": norm_code}
    if "review_path" not in details:
        cand_path = pre.get("review_path") or outcome.get("review_path") or binding.get("review_path")
        if isinstance(cand_path, str) and cand_path.strip():
            cand = cand_path.strip()
            rel = Path(cand)
            if not rel.is_absolute() and ".." not in rel.parts and (
                state_root is None or _is_review_path_safe(state_root, cand)
            ):
                details["review_path"] = cand
    summary = pre.get("review_summary") or outcome.get("review_summary")
    if isinstance(summary, str) and summary.strip():
        details["review_summary"] = hitl_mod.redact(summary.strip(), 300)
    details.setdefault("review_status", "unknown")
    return details


def _extract_review_status(
    run: dict | None,
    state_root: Path | str | None = None,
    item: dict | None = None,
) -> str:
    """Return structural review/acceptance verdict from persisted review verdict, `start_args.autopilot`, or H4 item."""
    return _extract_review_details(run, item=item, state_root=state_root)["review_status"]


def _aggregate_status(values: list[str]) -> str:
    if not values:
        return "unknown"
    norm = [str(v).strip().lower() if v else "unknown" for v in values]
    fail_set = {"fail", "failed", "error", "blocked", "changes_requested"}
    ops_set = set(structured_mod.OPS_ERROR_CODES) | {"ops_error"}
    pending_set = {"pending", "running", "in_progress", "queued", "waiting"}
    pass_set = {"pass", "passed", "ok", "clean", "approved", "accepted"}
    if any(v in fail_set for v in norm):
        return "fail"
    if any(v in ops_set for v in norm):
        return "ops_error"
    if any(v in pending_set for v in norm):
        return "pending"
    if all(v in pass_set for v in norm):
        return "pass"
    if any(v in pass_set for v in norm):
        return "partial"
    return "unknown"


def _item_sort_key(item: dict) -> tuple[str, str, str]:
    return (
        str(item.get("created_at") or ""),
        str(item.get("updated_at") or item.get("created_at") or ""),
        str(item.get("id") or ""),
    )


def _child_entry(
    item: dict,
    run: dict | None,
    wi: dict | None,
    superseded_ids: list[str],
    testruns_by_target: dict[str, dict],
    *,
    state_root: Path | str | None = None,
) -> dict:
    origin = item.get("origin") or {}
    outcome = item.get("outcome") if isinstance(item.get("outcome"), dict) else None
    wi_ref = _wi_ref_of(wi, (run or {}).get("work_item_ref") or origin.get("ref"))
    wi_refs = _wi_refs(wi, wi_ref)
    repos = list((wi or {}).get("repos") or [])
    branch = (run or {}).get("branch")
    rev_details = _extract_review_details(run, item=item, state_root=state_root)
    return {
        "item_id": item["id"],
        "title": item.get("title"),
        "status": item.get("status") or "open",
        "urgency": item.get("urgency") or "normal",
        "choices": list(item.get("choices") or []),
        "run_id": origin.get("run_id"),
        "work_item_id": (wi or {}).get("id"),
        "work_item_alias": (wi or {}).get("alias"),
        "work_item_number": (wi or {}).get("number"),
        "work_item_full_number": (wi or {}).get("full_number"),
        "work_item_ref": wi_ref,
        "work_item_refs": wi_refs,
        "work_item_title": (wi or {}).get("title") or item.get("title"),
        "branch": branch,
        "repos": repos,
        "test_status": _extract_test_status(wi, wi_ref, testruns_by_target),
        "review_status": rev_details["review_status"],
        "review": rev_details["review"],
        **({"review_verdict": rev_details["review_verdict"]} if rev_details.get("review_verdict") else {}),
        **({"review_path": rev_details["review_path"]} if rev_details.get("review_path") else {}),
        **({"review_summary": rev_details["review_summary"]} if rev_details.get("review_summary") else {}),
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
    state_root: Path | str | None = None,
) -> list[dict]:
    """Deduplicate open H4 items per work item and aggregate them by root (parent) work item.

    For each work item with multiple open H4 items, only the newest H4 item stays active and
    older ones are recorded in `superseded_ids`. Active H4 items sharing the same root work item
    are returned as one group with child items, branch summary, and test/review rollup.
    """
    open_h4 = [
        item for item in (hitl_items or ())
        if isinstance(item, dict)
        and item.get("id")
        and item.get("status", "open") == "open"
        and is_h4_item(item)
    ]
    if not open_h4:
        return []
    runs = runs_by_id or {}
    wi_index = build_work_item_index(work_items_list)
    testruns_by_target = _index_testruns_by_target(db)

    by_work_item: dict[str, list[tuple[dict, dict | None, dict | None, str, dict | None]]] = {}
    for item in open_h4:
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
            except data_mod.DataError:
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
        child = _child_entry(latest_item, latest_run, latest_wi, superseded_ids, testruns_by_target, state_root=state_root)

        grp = grouped.get(group_key)
        if grp is None:
            root_ref = _wi_ref_of(root_wi, child.get("work_item_ref") or group_key)
            root_refs = _wi_refs(root_wi, root_ref, group_key)
            root_title = (root_wi or {}).get("title") or child.get("work_item_title") or latest_item.get("title")
            grp = {
                "group_key": group_key,
                "root_work_item": {
                    "id": (root_wi or {}).get("id"),
                    "alias": (root_wi or {}).get("alias"),
                    "number": (root_wi or {}).get("number"),
                    "full_number": (root_wi or {}).get("full_number"),
                    "ref": root_ref,
                    "refs": root_refs,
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
            "review": _aggregate_status([(c.get("review") or {}).get("status") or c["review_status"] for c in grp["items"]]),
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
    """Find an H4 group matching a group_key, any root identifier, any child identifier, or HITL item id."""
    t = str(target or "").strip()
    if not t:
        return None
    for g in groups:
        root = g.get("root_work_item") or {}
        if t in (g.get("group_key"), root.get("id"), root.get("alias"), root.get("number"),
                 root.get("full_number"), root.get("ref")) or t in (root.get("refs") or ()):
            return g
        if t in (g.get("all_item_ids") or ()):
            return g
        for c in g.get("items") or ():
            if (t in (c.get("work_item_id"), c.get("work_item_alias"), c.get("work_item_number"),
                      c.get("work_item_full_number"), c.get("work_item_ref"), c.get("run_id"))
                    or t in (c.get("work_item_refs") or ())):
                return g
    return None
