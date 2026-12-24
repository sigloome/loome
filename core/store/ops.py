"""Store operations over any backend that implements the port (core/store/README.md).

Tool-agnostic; Python standard library only. Every function expects the
caller to hold an open transaction on `db` (backend.tx()).
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import re
import uuid

from model import (KINDS, PRIVATE_KINDS, PRIVATE_ONLY_WORK_ITEM_FIELDS, PROMOTED_WORK_ITEM_STATES,
                   STAGE_ORDER, UNSTAGED, UNTYPED, ModelError, alias_of, canonical, deterministic_id,
                   is_private, kind_of, make_version, new_id, now, user_number, uuid7, validate,
                   validate_id, validate_rel)

EXPORT_SCHEMA = 1


# -- lookups ---------------------------------------------------------------

def resolve(db, ref: str) -> str:
    """Full ID, alias (D-1a2b3c4d), legacy alias, or unique ID prefix -> full ID."""
    if db.get_record(ref):
        return ref
    candidates = set(db.find_alias(ref))
    if not candidates:
        for rec in db.records():
            legacy = head_data(db, rec).get("legacy", [])
            if ref in legacy:
                candidates.add(rec["id"])
    if not candidates and len(ref) >= 6:
        candidates = set(db.find_prefix(ref))
    if not candidates:
        raise ModelError("not_found", f"no record matches {ref!r}")
    if len(candidates) > 1:
        raise ModelError("ambiguous", f"{ref!r} matches {len(candidates)} records",
                         candidates=sorted(candidates))
    return candidates.pop()


def head_version(db, rec: dict) -> dict:
    return db.get_version(rec["head"])


def head_data(db, rec: dict) -> dict:
    return head_version(db, rec)["data"]


def view(db, rec: dict) -> dict:
    v = head_version(db, rec)
    return {**user_number(v["data"].get("legacy")),
            "id": rec["id"], "kind": rec["kind"], "alias": rec["alias"], "rev": v["rev"],
            "head": v["hash"], "updated_at": v["at"], "data": v["data"],
            "conflicts": [c["theirs"] for c in db.conflicts(rec["id"])]}


# -- writes ----------------------------------------------------------------

def _idempotent(db, op_id, payload, fn):
    if not op_id:
        return fn()
    digest = hashlib.sha256(canonical(payload).encode("utf-8")).hexdigest()
    prior = db.get_op(op_id)
    if prior:
        if prior[0] != digest:
            raise ModelError("conflict", f"op-id {op_id} was already used with different content")
        return dict(prior[1], replayed=True)
    result = fn()
    db.put_op(op_id, digest, result)
    return result


def add(db, kind: str, data: dict, op_id: str | None = None, ident: str | None = None,
        key: str | None = None) -> dict:
    def run():
        clean = validate(kind, data)
        nonlocal ident
        if key is not None and ident is not None:
            raise ModelError("invalid", "pass at most one of ident or key")
        if key is not None:
            ident = deterministic_id(kind, key)
        if ident is None:
            ident = new_id(kind)
        else:
            validate_id(kind, ident)
            if db.get_record(ident):
                raise ModelError("conflict", f"{ident} already exists")
        _check_parent(db, clean, ident=ident)
        v = make_version(ident, kind, [], [], clean, db.device_id(), context=True)
        db.put_version(v)
        db.set_head(ident, kind, alias_of(ident), v["hash"])
        return {"created": True, "record": view(db, db.get_record(ident))}
    payload = {"op": "add", "kind": kind, "data": data}
    if key is not None:
        payload["key"] = key
    if ident is not None:
        payload["ident"] = ident
    return _idempotent(db, op_id, payload, run)


def update(db, ref: str, changes: dict, expect_rev: int | None, replace: bool = False,
           op_id: str | None = None) -> dict:
    def run():
        ident = resolve(db, ref)
        rec = db.get_record(ident)
        cur = head_version(db, rec)
        if db.conflicts(ident):
            raise ModelError("conflict", f"{ident} has unresolved merge conflicts; run `resolve` first")
        if expect_rev is not None and cur["rev"] != expect_rev:
            raise ModelError("conflict", f"{ident} is at rev {cur['rev']}, not {expect_rev}",
                             current_rev=cur["rev"], current=view(db, rec))
        merged = dict(changes) if replace else {**cur["data"], **changes}
        merged = {k: v for k, v in merged.items() if v is not None}
        prior_actor = None if (replace or "decided_by" in changes) else cur["data"].get("decided_by")
        clean = validate(rec["kind"], merged, allow_legacy_decided_by=prior_actor)
        old_stage = cur["data"].get("stage")
        new_stage = clean.get("stage")
        if rec["kind"] == "decision" and old_stage is not None and new_stage != old_stage:
            raise ModelError(
                "invalid",
                f"cannot change decision stage from {old_stage!r} to {new_stage!r} in place; "
                "create a new decision in the target stage and link it with promotes, supersedes, or revises",
            )
        _check_shared_history(db, rec["kind"], ident, clean)
        _check_parent(db, clean, ident=ident)
        if clean == cur["data"]:
            return {"changed": False, "record": view(db, rec)}
        v = make_version(ident, rec["kind"], [cur["hash"]], [cur["rev"]], clean, db.device_id(),
                         context=True)
        db.put_version(v)
        db.set_head(ident, rec["kind"], rec["alias"], v["hash"])
        return {"changed": True, "record": view(db, db.get_record(ident))}
    return _idempotent(db, op_id, {"op": "update", "ref": ref, "changes": changes,
                                   "expect_rev": expect_rev, "replace": replace}, run)


def _check_shared_history(db, kind: str, ident: str, clean: dict) -> None:
    """Prevent promoting a work_item to shared in place if any prior version carries private-only fields.

    Exports emit the full version DAG (hashes bind historical data), so a prior version carrying
    channel/raw provenance would leak into shared project exports.
    """
    if kind != "work_item" or clean.get("visibility") != "shared":
        return
    leaked: set[str] = set()
    for ver in db.versions(ident):
        vd = ver.get("data") or {}
        for pkey in PRIVATE_ONLY_WORK_ITEM_FIELDS:
            if vd.get(pkey) is not None:
                leaked.add(pkey)
    if leaked:
        raise ModelError(
            "invalid",
            f"cannot set work_item {ident} visibility to 'shared' because an earlier version "
            f"contains private-only field(s): {', '.join(sorted(leaked))}; "
            "keep private fields on a linked feedback record and create a clean shared work_item",
        )


def _check_parent(db, data: dict, ident: str | None = None) -> None:
    parent = data.get("parent")
    if not parent:
        return
    if ident is not None and parent == ident:
        raise ModelError("invalid", f"work_item {ident} cannot be its own parent")
    rec = db.get_record(parent)
    if not rec:
        raise ModelError("invalid", f"parent work_item {parent} does not exist")
    if rec["kind"] != "work_item":
        raise ModelError("invalid", f"parent {parent} must be a work_item, not {rec['kind']}")
    seen = {ident} if ident is not None else set()
    cur = parent
    while cur:
        if cur in seen:
            raise ModelError("invalid", f"parent cycle detected involving {ident or cur}")
        seen.add(cur)
        cur_rec = db.get_record(cur)
        if not cur_rec:
            break
        cur = head_data(db, cur_rec).get("parent")


# -- links -----------------------------------------------------------------

def present_links(db) -> list[dict]:
    """Observed-remove set: an add counts unless a remove event names it."""
    events = db.link_events()
    removed = {eid for e in events if e["op"] == "remove" for eid in e["removes"]}
    return [e for e in events if e["op"] == "add" and e["event_id"] not in removed]


def link(db, src_ref: str, rel: str, dst_ref: str, remove: bool = False, external: bool = False,
         id_seed: str | None = None) -> dict:
    """external=True keeps dst as given (a URL or path), without resolving it to a record.

    id_seed makes the event ID deterministic (imports), so the same import on two machines
    writes the same link events and a later removal covers both.
    """
    validate_rel(rel)
    src = resolve(db, src_ref)
    if external or (_looks_external(dst_ref) and not kind_of(dst_ref)):
        dst = dst_ref
    else:
        dst = resolve(db, dst_ref)
    adds = [e for e in present_links(db) if (e["src"], e["rel"], e["dst"]) == (src, rel, dst)]
    if id_seed:
        # An import only ever cancels its own add events; a link someone added by hand stays.
        own = [e for e in adds if e["event_id"].startswith(IMPORT_LINK_PREFIX)]
        if remove:
            adds = own
        elif own:
            return {"changed": False, "link": {"src": src, "rel": rel, "dst": dst}}
        else:
            adds = []
    if remove:
        if not adds:
            return {"changed": False, "link": {"src": src, "rel": rel, "dst": dst}}
        removes = sorted(e["event_id"] for e in adds)
        eid = (f"lnk-{uuid.uuid5(IMPORT_NAMESPACE, id_seed + chr(0) + 'remove' + chr(0) + ','.join(removes))}"
               if id_seed else f"lnk-{uuid7()}")
        event = {"event_id": eid, "src": src, "rel": rel, "dst": dst, "op": "remove",
                 "removes": removes, "device": db.device_id(), "at": now()}
    else:
        if adds:
            return {"changed": False, "link": {"src": src, "rel": rel, "dst": dst}}
        if rel == "supersedes" and src == dst:
            raise ModelError("invalid", "a record cannot supersede itself")
        if rel == "promotes":
            if src == dst:
                raise ModelError("invalid", "a record cannot promote itself")
            dst_rec = db.get_record(dst)
            if dst_rec is None:
                raise ModelError("invalid", "promotes links must target another record in the store")
            src_stage = head_data(db, db.get_record(src)).get("stage")
            dst_stage = head_data(db, dst_rec).get("stage")
            if src_stage is None or dst_stage is None:
                raise ModelError(
                    "invalid",
                    "promotes links require both records to have a stage (prototype, dev, online)",
                )
            if STAGE_ORDER[src_stage] <= STAGE_ORDER[dst_stage]:
                raise ModelError(
                    "invalid",
                    f"promotes requires a later stage than target ({src_stage} cannot promote {dst_stage})",
                )
        if id_seed:
            # A link removed and later re-added needs a fresh add event; count past removals.
            generation = sum(1 for e in db.link_events()
                             if e["op"] == "remove" and (e["src"], e["rel"], e["dst"]) == (src, rel, dst))
            eid = f"{IMPORT_LINK_PREFIX}{uuid.uuid5(IMPORT_NAMESPACE, f'{id_seed}{chr(0)}add{chr(0)}{generation}')}"
        else:
            eid = f"lnk-{uuid7()}"
        event = {"event_id": eid, "src": src, "rel": rel, "dst": dst, "op": "add",
                 "removes": [], "device": db.device_id(), "at": now()}
    db.put_link_event(event)
    return {"changed": True, "link": {"src": src, "rel": rel, "dst": dst}}


def _looks_external(ref: str) -> bool:
    return "://" in ref or ref.startswith("repo:")


def links_of(db, ident: str) -> dict:
    out, inc = [], []
    for e in present_links(db):
        # A link backed by several add events (e.g. by hand and by an import) is listed once.
        if e["src"] == ident and {"rel": e["rel"], "dst": e["dst"]} not in out:
            out.append({"rel": e["rel"], "dst": e["dst"]})
        if e["dst"] == ident and {"rel": e["rel"], "src": e["src"]} not in inc:
            inc.append({"rel": e["rel"], "src": e["src"]})
    return {"out": out, "in": inc}


def superseded_ids(db) -> set[str]:
    return {e["dst"] for e in present_links(db) if e["rel"] == "supersedes"}


# -- queries ---------------------------------------------------------------

# Fields `q --text` searches: the title and body, an intake item's summary, plus the
# fields a decision record keeps its content in (core/delivery-workflow/docs/iteration-record.md).
TEXT_FIELDS = ("title", "body", "summary", "question", "recommendation", "decision", "user_words", "statement",
               "legacy_heading")


def query(db, kind=None, project=None, status=None, linked=None, rel=None, path=None,
          text=None, include_superseded=False, repo=None, decision_type=None,
          decision_scope=None, decision_origin=None, type_=None, stage=None, branch=None,
          visibility=None, parent=None) -> list[dict]:
    # type_ (alias decision_type): a decision label (model.DECISION_TYPES), a work_item type
    # (model.WORK_ITEM_TYPES), or model.UNTYPED (`"none"`) for records without one.
    # stage: a lifecycle stage (model.STAGES), or model.UNSTAGED for records without one.
    # visibility: a work_item visibility (`"private"` or `"shared"`).
    # parent: a work_item ref (matches children), or `"none"` for top-level work_items.
    if type_ is None and decision_type is not None:
        type_ = decision_type
    # text: one word or a list of them; a record matches when it contains any.
    words = [w.lower() for w in ([text] if isinstance(text, str) else text or []) if w]
    links = present_links(db)
    superseded = set() if include_superseded else superseded_ids(db)
    # A revised or promoted record still matches, but carries who narrowed or promoted it, so a
    # reader checks the successor before treating the old text as the current rule.
    replaced_by = _replaced_by(links)
    linked_ids = None
    if linked:
        target = resolve(db, linked)
        linked_ids = set()
        for e in links:
            if rel and e["rel"] != rel:
                continue
            if e["src"] == target:
                linked_ids.add(e["dst"])
            if e["dst"] == target:
                linked_ids.add(e["src"])
    parent_id = None
    if parent is not None and parent != UNTYPED:
        parent_id = resolve(db, parent)
    out = []
    for rec in db.records(kind):
        if rec["id"] in superseded:
            continue
        if linked_ids is not None and rec["id"] not in linked_ids:
            continue
        v = head_version(db, rec)
        data = v["data"]
        if project and project != data.get("project") and project not in data.get("projects", []):
            continue
        if status and data.get("status") != status:
            continue
        if type_:
            if type_ == UNTYPED:
                if rec["kind"] not in ("decision", "work_item") or data.get("type") is not None:
                    continue
            elif rec["kind"] not in ("decision", "work_item") or data.get("type") != type_:
                continue
        if decision_scope and (rec["kind"] != "decision"
                               or data.get("scope") != (None if decision_scope == UNTYPED else decision_scope)):
            continue
        if decision_origin and (rec["kind"] != "decision"
                                or data.get("decision_origin") != (None if decision_origin == UNTYPED else decision_origin)):
            continue
        if visibility and (rec["kind"] != "work_item" or data.get("visibility") != visibility):
            continue
        if parent is not None:
            if rec["kind"] != "work_item":
                continue
            if parent == UNTYPED:
                if data.get("parent") is not None:
                    continue
            elif data.get("parent") != parent_id:
                continue
        if stage and data.get("stage") != (None if stage == UNSTAGED else stage):
            continue
        if path and not _matches_path(data.get("scopes", []), path):
            continue
        if repo and not _in_repo(data, repo):
            continue
        if words:
            hay = "\n".join(str(data[k]) for k in TEXT_FIELDS if data.get(k) is not None).lower()
            if not any(w in hay for w in words):
                continue
        if branch:
            # Versions written on that branch, with their times (versions made before the branch
            # was recorded never match).
            on = [{"rev": x["rev"], "at": x["at"], "device": x["device"], "repo": x.get("repo")}
                  for x in db.versions(rec["id"]) if x.get("branch") == branch]
            if not on:
                continue
        item = view(db, rec)
        if branch:
            item["branch_versions"] = [{k: v for k, v in x.items() if v is not None} for x in on]
        _mark_replaced(db, item, replaced_by)
        out.append(item)
    return out


def _replaced_by(links: list[dict]) -> dict[tuple[str, str], list[str]]:
    out: dict[tuple[str, str], list[str]] = {}
    for e in links:
        if e["rel"] in ("revises", "supersedes", "promotes"):
            by = out.setdefault((e["dst"], e["rel"]), [])
            if e["src"] not in by:
                by.append(e["src"])
    return out


def _mark_replaced(db, item: dict, replaced_by: dict) -> None:
    for rel_name, key in (("revises", "revised_by"), ("supersedes", "superseded_by"),
                          ("promotes", "promoted_by")):
        by = replaced_by.get((item["id"], rel_name))
        if by:
            item[key] = [_ref(db, s) for s in by]


# The field shown as a record's text in the brief form: the first one it has.
BRIEF_TEXT_FIELDS = ("decision", "statement", "status_text", "summary", "question", "body", "next_step")


def brief(item: dict, clip: int) -> dict:
    """A record cut down to what a lookup reads, so the output needs no post-processing.

    It is named by the user's number; the alias appears only for a record without one,
    so a reader cannot report the alias in the number's place. `clip` limits `title` and `text` to that many characters (0 keeps them whole);
    empty keys are left out.
    """
    data = item.get("data", {})

    def cut(value) -> str:
        text = value if isinstance(value, str) else canonical(value)
        if not clip:
            return text
        text = " ".join(text.split())
        return text if len(text) <= clip else text[:clip] + "…"

    out = {**_brief_name(item), "rev": item["rev"], "status": data.get("status"),
           "type": data.get("type") if item.get("kind") in ("decision", "work_item") else None,
           "visibility": data.get("visibility") if item.get("kind") == "work_item" else None,
           "scope": data.get("scope") if item.get("kind") == "decision" else None,
           "decision_origin": data.get("decision_origin") if item.get("kind") == "decision" else None,
           "stage": data.get("stage"),
           "repos": data.get("repos"),
           "date": data.get("date") or data.get("decided_at"),
           "title": cut(data.get("title") or ""),
           "text": next((cut(data[k]) for k in BRIEF_TEXT_FIELDS if data.get(k)), ""),
           "revised_by": [_brief_name(r) for r in item.get("revised_by", [])],
           "superseded_by": [_brief_name(r) for r in item.get("superseded_by", [])],
           "promoted_by": [_brief_name(r) for r in item.get("promoted_by", [])],
           "conflicts": item.get("conflicts"),
           "branch_versions": item.get("branch_versions")}
    return {k: v for k, v in out.items() if v not in (None, "", [])}


def _brief_name(item: dict) -> dict:
    """The user's number (with `full_number`), else the alias, else the full ID."""
    named = {k: item[k] for k in ("number", "full_number") if k in item}
    return named or ({"alias": item["alias"]} if "alias" in item else {"id": item["id"]})


def _item_origin(item: dict) -> str | None:
    data = item.get("data")
    if isinstance(data, dict) and "decision_origin" in data:
        return data.get("decision_origin")
    return item.get("decision_origin")


def rank_decisions_by_origin(items: list[dict]) -> list[dict]:
    """Order decisions so `user_override` and `user_authored` come before unlabeled and `ai_recommended`."""
    from model import decision_origin_weight  # noqa: PLC0415
    return sorted(
        items,
        key=lambda item: (
            -decision_origin_weight(_item_origin(item)),
            str(item.get("alias") or item.get("number") or item.get("id") or ""),
        ),
    )


def select_decisions_for_context(items: list[dict], *, limit: int | None = None) -> dict:
    """Partition decisions under a context budget, prioritizing user-authored/override entries.

    `ai_recommended` records are kept at the tail and exposed in `folded` when truncated
    so their audit trail remains visible without displacing higher-signal decisions.
    """
    ordered = rank_decisions_by_origin(items)
    if limit is None or limit <= 0 or len(ordered) <= limit:
        kept = ordered
        dropped: list[dict] = []
    else:
        kept = ordered[:limit]
        dropped = ordered[limit:]
    folded = [item for item in dropped if _item_origin(item) == "ai_recommended"]
    truncated = [item for item in dropped if _item_origin(item) != "ai_recommended"]
    return {"kept": kept, "folded": folded, "truncated": truncated}


def view_marked(db, ident: str) -> dict:
    """`view` plus who revised, superseded or promoted the record."""
    item = view(db, db.get_record(ident))
    _mark_replaced(db, item, _replaced_by(present_links(db)))
    return item


def _ref(db, ident: str) -> dict:
    """Short reference to another record: its alias and any legacy numbers (e.g. 1.1.2/D-417)."""
    rec = db.get_record(ident)
    if not rec:
        return {"id": ident}
    legacy = head_data(db, rec).get("legacy", [])
    return {**user_number(legacy), "alias": rec["alias"], "legacy": legacy}


def _in_repo(data: dict, repo: str) -> bool:
    """A record belongs to a repo when it lists it in `repos` (with optional :branch) or has a scope in it."""
    return any(r.partition(":")[0] == repo for r in data.get("repos", [])) or any(
        scope.partition(":")[0].partition("@")[0] == repo for scope in data.get("scopes", []))


def _glob_re(pattern: str) -> re.Pattern:
    """Path glob: `**/` zero or more dirs, `**` any chars, `*` and `?` within one segment."""
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def _matches_path(scopes: list[str], path: str) -> bool:
    repo, sep, rel = path.partition(":")
    if not sep or not repo or not rel:
        return False
    for scope in scopes or ():
        if not isinstance(scope, str):
            continue
        s_repo_branch, s_sep, glob = scope.partition(":")
        s_repo = s_repo_branch.partition("@")[0]
        if s_sep and s_repo == repo and (glob in ("", "**") or _glob_re(glob).match(rel)):
            return True
    return False


def history(db, ident: str) -> list[dict]:
    return db.versions(ident)


# -- merge -----------------------------------------------------------------

def _ancestors(db, head: str) -> set[str]:
    seen, stack = set(), [head]
    while stack:
        h = stack.pop()
        if h in seen:
            continue
        seen.add(h)
        v = db.get_version(h)
        if v:
            stack.extend(v["parents"])
    return seen


def _is_private_ref(db, ident: str, *, other_db=None, unknown_wi_private: bool = True) -> bool:
    """Return True if record ID `ident` is private.

    Always-private kinds (`feedback`, `note`) are private regardless of store contents.
    For `work_item`, look up `visibility` in `db` (or `other_db`); if absent (e.g. a cross-project
    link target in a single-project export), `unknown_wi_private` decides fail-closed vs preserve.
    """
    kind = kind_of(ident)
    if kind in PRIVATE_KINDS:
        return True
    if kind != "work_item":
        return False
    for store in (db, other_db):
        if store is None:
            continue
        rec = store.get_record(ident)
        if rec is not None:
            return is_private("work_item", head_data(store, rec))
    return unknown_wi_private


def merge(dst, src, include_private: bool = False) -> dict:
    """Merge every record, version, conflict and link event of `src` into `dst`.

    Records: fast-forward when one side is behind; both changed -> keep ours and
    record a conflict. Links: union of events, so links never conflict.
    """
    report = {"added": [], "fast_forwarded": [], "auto_merged": [], "unchanged": 0, "conflicts": [],
              "skipped_private": 0, "versions": 0, "link_events": 0}
    at = now()
    for rec in src.records():
        if not include_private and is_private(rec["kind"], head_data(src, rec)):
            report["skipped_private"] += 1
            continue
        if (rec["kind"] not in KINDS or kind_of(rec["id"]) != rec["kind"]
                or alias_of(rec["id"]) != rec["alias"]):
            raise ModelError("invalid", f"source record {rec['id']} is malformed")
        for v in src.versions(rec["id"]):
            _check_version(v)
            if v["id"] != rec["id"] or v["kind"] != rec["kind"]:
                raise ModelError("invalid", f"version {v['hash'][:12]} does not belong to {rec['id']}")
            report["versions"] += int(dst.put_version(v))
        theirs_heads = [rec["head"]] + [c["theirs"] for c in src.conflicts(rec["id"])]
        for h in theirs_heads:
            v = dst.get_version(h)
            # A head or conflict must name a real version of this same record.
            if v is None or v["id"] != rec["id"] or v["kind"] != rec["kind"]:
                raise ModelError("invalid", f"source head {h[:12]} of {rec['id']} is not one of its versions")
        mine = dst.get_record(rec["id"])
        if mine is None:
            dst.set_head(rec["id"], rec["kind"], rec["alias"], rec["head"])
            report["added"].append(rec["id"])
            mine = dst.get_record(rec["id"])
            theirs_heads = theirs_heads[1:]
        for theirs in theirs_heads:
            outcome = _merge_head(dst, mine, theirs, at)
            if outcome == "fast_forward":
                report["fast_forwarded"].append(rec["id"])
                mine = dst.get_record(rec["id"])
            elif outcome == "auto_merged":
                report["fast_forwarded"].append(rec["id"])
                report["auto_merged"].append(rec["id"])
                mine = dst.get_record(rec["id"])
            elif outcome == "conflict":
                report["conflicts"].append(rec["id"])
            else:
                report["unchanged"] += 1
    for e in src.link_events():
        if not include_private and (
            _is_private_ref(src, e["src"], other_db=dst, unknown_wi_private=True)
            or _is_private_ref(src, e["dst"], other_db=dst, unknown_wi_private=False)
        ):
            continue
        report["link_events"] += int(dst.put_link_event(e))
    report["fast_forwarded"] = sorted(set(report["fast_forwarded"]))
    report["auto_merged"] = sorted(set(report["auto_merged"]))
    report["conflicts"] = sorted(set(report["conflicts"]))
    report["open_conflicts"] = len({c["id"] for c in dst.conflicts()})
    return report


_WORK_ITEM_ADDITIVE_KEYS = frozenset(("seen", "seen_versions", "updated_at"))


def _ts_sort_key(ts: str) -> tuple[int, float, str]:
    """Chronological sort key for ISO-8601 timestamps across mixed offsets."""
    try:
        parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return (1, parsed.timestamp(), ts)
    except ValueError:
        return (0, 0.0, ts)


def _try_auto_merge_work_item(dst, mine: dict, theirs: str) -> str | None:
    """Auto-merge divergent work_item/feedback heads when they differ only in additive seen metadata.

    Sorting the union of `seen` and `seen_versions` and picking the chronologically latest
    `updated_at` makes the merged data commutative and deterministic across machines.
    """
    if mine["kind"] not in ("work_item", "feedback") or dst.conflicts(mine["id"]):
        return None
    ours_v = dst.get_version(mine["head"])
    theirs_v = dst.get_version(theirs)
    if not ours_v or not theirs_v:
        return None
    ours_d, theirs_d = ours_v["data"], theirs_v["data"]
    ours_base = {k: v for k, v in ours_d.items() if k not in _WORK_ITEM_ADDITIVE_KEYS}
    theirs_base = {k: v for k, v in theirs_d.items() if k not in _WORK_ITEM_ADDITIVE_KEYS}
    if ours_base != theirs_base:
        return None
    for side in (ours_d, theirs_d):
        for field in ("seen", "seen_versions"):
            val = side.get(field)
            if val is not None and not isinstance(val, list):
                return None
    merged = dict(ours_base)
    seen_map: dict[str, dict] = {}
    for entry in (ours_d.get("seen") or []) + (theirs_d.get("seen") or []):
        if isinstance(entry, dict):
            seen_map[canonical(entry)] = entry
    if seen_map:
        merged["seen"] = [
            seen_map[k]
            for k in sorted(seen_map, key=lambda key: (_ts_sort_key(str(seen_map[key].get("at") or "")), key))
        ]
    seen_versions = sorted({
        v for v in (ours_d.get("seen_versions") or []) + (theirs_d.get("seen_versions") or [])
        if isinstance(v, str) and v
    })
    if seen_versions:
        merged["seen_versions"] = seen_versions
    timestamps = [t for t in (ours_d.get("updated_at"), theirs_d.get("updated_at")) if isinstance(t, str) and t]
    if timestamps:
        merged["updated_at"] = max(timestamps, key=_ts_sort_key)
    v = make_version(
        mine["id"], mine["kind"],
        [ours_v["hash"], theirs_v["hash"]],
        [ours_v["rev"], theirs_v["rev"]],
        merged, dst.device_id(),
    )
    dst.put_version(v)
    dst.set_head(mine["id"], mine["kind"], mine["alias"], v["hash"])
    return "auto_merged"


def _merge_head(dst, mine: dict, theirs: str, at: str) -> str:
    ours = mine["head"]
    if theirs == ours or theirs in _ancestors(dst, ours):
        return "unchanged"
    if ours in _ancestors(dst, theirs):
        dst.set_head(mine["id"], mine["kind"], mine["alias"], theirs)
        # Conflicts the new head already includes are settled.
        covered = _ancestors(dst, theirs)
        if any(c["theirs"] in covered for c in dst.conflicts(mine["id"])):
            remaining = [c for c in dst.conflicts(mine["id"]) if c["theirs"] not in covered]
            dst.clear_conflicts(mine["id"])
            for c in remaining:
                dst.add_conflict(mine["id"], c["theirs"], c["detected_at"])
        return "fast_forward"
    auto = _try_auto_merge_work_item(dst, mine, theirs)
    if auto is not None:
        return auto
    open_ = dst.conflicts(mine["id"])
    theirs_line = _ancestors(dst, theirs)
    if any(theirs in _ancestors(dst, c["theirs"]) for c in open_):
        return "conflict"  # an open conflict already includes this head
    stale = [c for c in open_ if c["theirs"] in theirs_line]
    if stale:
        # The new head supersedes older conflicting heads from the same side.
        dst.clear_conflicts(mine["id"])
        for c in open_:
            if c not in stale:
                dst.add_conflict(mine["id"], c["theirs"], c["detected_at"])
    dst.add_conflict(mine["id"], theirs, at)
    return "conflict"


def _check_version(v: dict) -> None:
    from model import version_hash
    if (not isinstance(v.get("rev"), int) or v["rev"] < 1
            or version_hash(v["id"], v["kind"], v["parents"], v["data"], v["rev"]) != v["hash"]):
        raise ModelError("invalid", f"version {v['hash'][:12]} of {v['id']} fails its hash check")


def resolve_conflict(db, ref: str, take: str | None = None, data: dict | None = None) -> dict:
    """Write a version whose parents are our head and every conflicting head."""
    ident = resolve(db, ref)
    rec = db.get_record(ident)
    open_ = db.conflicts(ident)
    if not open_:
        raise ModelError("invalid", f"{ident} has no merge conflicts")
    heads = [rec["head"]] + [c["theirs"] for c in open_]
    versions = [db.get_version(h) for h in heads]
    if data is not None:
        chosen = data
    elif take == "ours":
        chosen = versions[0]["data"]
    elif take == "theirs":
        if len(open_) > 1:
            raise ModelError("invalid", "several conflicting versions; pass --data with the result")
        chosen = versions[1]["data"]
    else:
        raise ModelError("invalid", "pass --take ours|theirs or --data")
    prior_actors = {
        v["data"].get("decided_by") for v in versions if isinstance(v["data"].get("decided_by"), str)
    }
    chosen_actor = chosen.get("decided_by") if isinstance(chosen, dict) else None
    allow_legacy = chosen_actor if chosen_actor in prior_actors else None
    clean = validate(rec["kind"], chosen, allow_legacy_decided_by=allow_legacy)
    if rec["kind"] == "decision":
        existing_stages = {v["data"].get("stage") for v in versions if v["data"].get("stage") is not None}
        if len(existing_stages) == 1:
            agreed = next(iter(existing_stages))
            if clean.get("stage") != agreed:
                raise ModelError(
                    "invalid",
                    f"cannot change decision stage from {agreed!r} to {clean.get('stage')!r} during conflict resolution",
                )
    _check_shared_history(db, rec["kind"], ident, clean)
    _check_parent(db, clean, ident=ident)
    v = make_version(ident, rec["kind"], heads, [x["rev"] for x in versions], clean, db.device_id())
    db.put_version(v)
    db.set_head(ident, rec["kind"], rec["alias"], v["hash"])
    db.clear_conflicts(ident)
    return {"resolved": True, "record": view(db, db.get_record(ident))}


def conflict_details(db) -> list[dict]:
    out = []
    for c in db.conflicts():
        rec = db.get_record(c["id"])
        out.append({**user_number(head_data(db, rec).get("legacy")),
                    "id": c["id"], "alias": rec["alias"], "ours": head_version(db, rec),
                    "theirs": db.get_version(c["theirs"]), "detected_at": c["detected_at"]})
    return out


# -- export / import ---------------------------------------------------------

def projects_of(data: dict) -> set[str]:
    """The projects a record names: its `project` and its `projects`."""
    return {p for p in [data.get("project"), *(data.get("projects") or [])] if isinstance(p, str) and p}


def part_of(db, rec: dict) -> str:
    """Which synced part a record belongs to: "user" for private records (always-private kinds
    and private work_items) and records that name no project (they go to the user's env repo),
    else "project" (they go to each project repo they name in `project` or `projects`)."""
    data = head_data(db, rec)
    if is_private(rec["kind"], data) or not projects_of(data):
        return "user"
    return "project"


def project_slugs(db) -> list[str]:
    """The sorted slugs the project part names (what `export --project` can write)."""
    slugs: set[str] = set()
    for rec in db.records():
        if part_of(db, rec) == "project":
            slugs |= projects_of(head_data(db, rec))
    return sorted(slugs)


def is_local_only_telemetry(db, rec: dict) -> bool:
    """Raw high-frequency telemetry work_items stay local unless promoted, shared, or regressed."""
    if rec["kind"] != "work_item":
        return False
    d = head_data(db, rec)
    if d.get("bucket") != "telemetry" and d.get("source") != "telemetry":
        return False
    if d.get("visibility") == "shared":
        return False
    for v in db.versions(rec["id"]):
        vd = v.get("data") or {}
        st = vd.get("status") or "intake"
        if st in PROMOTED_WORK_ITEM_STATES or vd.get("visibility") == "shared" or vd.get("regressed_from"):
            return False
    return True


def selector(db, part: str | None, project: str | None = None, include_telemetry: bool = False):
    """A record filter for export: None (everything), "user", or "project" with its slug."""
    if part is None:
        return None
    if part == "user":
        return lambda rec: part_of(db, rec) == "user" and (
            include_telemetry or not is_local_only_telemetry(db, rec)
        )
    return lambda rec: part_of(db, rec) == "project" and project in projects_of(head_data(db, rec))


def export_lines(db, include_private: bool = False, select=None, stable: bool = False):
    """The JSONL export. `select(record)` keeps a subset (link events go with their source
    record); `stable` leaves the device and time out of the meta line, so the same records give
    the same bytes (a file synced through git)."""
    counts = {"version": 0, "head": 0, "conflict": 0, "link_event": 0}
    meta = {"type": "meta", "schema": EXPORT_SCHEMA}
    if not stable:
        meta.update(device=db.device_id(), at=now())
    yield meta
    kept = set()
    for rec in db.records():
        if not include_private and is_private(rec["kind"], head_data(db, rec)):
            continue
        if select is not None and not select(rec):
            continue
        kept.add(rec["id"])
        for v in db.versions(rec["id"]):
            counts["version"] += 1
            yield {"type": "version", **v}
        counts["head"] += 1
        yield {"type": "head", "id": rec["id"], "kind": rec["kind"], "alias": rec["alias"],
               "head": rec["head"]}
        for c in db.conflicts(rec["id"]):
            counts["conflict"] += 1
            yield {"type": "conflict", **c}
    for e in db.link_events():
        if not include_private and (
            _is_private_ref(db, e["src"], unknown_wi_private=True)
            or _is_private_ref(db, e["dst"], unknown_wi_private=False)
        ):
            continue
        if select is not None and e["src"] not in kept:
            continue
        counts["link_event"] += 1
        yield {"type": "link_event", **e}
    # The end line lets a reader tell a complete export from a truncated one.
    yield {"type": "end", "counts": counts}


def load_lines(mem, lines) -> None:
    """Load an export into an empty in-memory backend, to be used as a merge source."""
    heads = []
    first = True
    counts = {"version": 0, "head": 0, "conflict": 0, "link_event": 0}
    ended = False
    for n, line in enumerate(lines, 1):
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError as exc:
            raise ModelError("invalid", f"export line {n} is not JSON") from exc
        t = item.pop("type", None)
        if ended:
            raise ModelError("invalid", f"export line {n} comes after the end line")
        if t in counts:
            counts[t] += 1
        if first:
            if t != "meta" or item.get("schema") != EXPORT_SCHEMA:
                raise ModelError("schema", "not a loome data export (schema 1)")
            first = False
            continue
        if t == "version":
            _check_version(item)
            mem.put_version(item)
        elif t == "head":
            heads.append(item)
        elif t == "conflict":
            mem.add_conflict(item["id"], item["theirs"], item["detected_at"])
        elif t == "link_event":
            mem.put_link_event(item)
        elif t == "end":
            if item.get("counts") != counts:
                raise ModelError("invalid", "export counts do not match its end line; it may be truncated")
            ended = True
        else:
            raise ModelError("invalid", f"export line {n} has unknown type {t!r}")
    if first:
        raise ModelError("schema", "empty export")
    if not ended:
        raise ModelError("invalid", "export has no end line; it may be truncated")
    for h in heads:
        if not mem.get_version(h["head"]):
            raise ModelError("invalid", f"export head of {h['id']} has no version")
        mem.set_head(h["id"], h["kind"], h["alias"], h["head"])


# -- import from another format ----------------------------------------------

IMPORT_NAMESPACE = uuid.UUID("5b1d3c2e-8f47-4a6e-9c1d-6f0e2a7b9d41")
IMPORT_LINK_PREFIX = "lnki-"
REVERSED = {"superseded_by": "supersedes", "revised_by": "revises"}


def import_id(kind: str, project: str, key: str) -> str:
    """Imported records get IDs derived from (project, import key), so imports on two machines converge."""
    return f"{KINDS[kind][0]}-{uuid.uuid5(IMPORT_NAMESPACE, project + chr(0) + key)}"


def import_items(db, parsed: dict, project: str) -> dict:
    """Upsert items read by an importer adapter. Idempotent: keyed by each item's import key.

    - A record gets a new version only when its imported fields changed since the last import.
    - Imported fields that disappeared from the source are cleared; fields edited in loome that the
      importer doesn't own are kept; create_only fields (e.g. status) are set once and never reset.
    - Links the import created are tracked per record and pruned when the source drops them.
    """
    report = {"created": 0, "updated": 0, "unchanged": 0, "links_added": 0, "links_removed": 0,
              "issues": list(parsed.get("issues", []))}
    by_key = {}
    for rec in db.records():
        key = head_data(db, rec).get("import_key")
        if key:
            by_key[key] = rec["id"]
    # Two items with one key would overwrite each other on every run: keep the first, report the rest
    # (links of a skipped item are dropped with it).
    items, run_keys = [], set()
    for item in parsed["items"]:
        if not item.get("merge_only"):
            if item["key"] in run_keys:
                report["issues"].append({"key": item["key"], "reason":
                                         "duplicate import key in the source; later item skipped"})
                continue
            run_keys.add(item["key"])
        items.append(item)
    for item in items:
        key, kind = item["key"], item["kind"]
        fields = dict(item["data"])
        if item.get("merge_only"):
            ident = by_key.get(key)
            if ident:
                cur = head_data(db, db.get_record(ident))
                if any(cur.get(k) != v for k, v in fields.items()):
                    update(db, ident, fields, None)
                    report["updated"] += 1
            continue
        parent_key = fields.pop("parent_key", None)
        if parent_key:
            if parent_key not in by_key:
                report["issues"].append({"key": key, "reason": f"parent {parent_key} not imported; skipped"})
                continue
            fields["parent"] = by_key[parent_key]
        digest = hashlib.sha256(canonical(fields).encode("utf-8")).hexdigest()
        owned = sorted(fields)
        fields.update(import_key=key, import_hash=digest, import_fields=owned)
        ident = by_key.get(key)
        try:
            if ident is None:
                ident = import_id(kind, project, key)
                add(db, kind, {**item.get("create_only", {}), **fields}, ident=ident)
                by_key[key] = ident
                report["created"] += 1
                if item.get("create_note"):
                    report["issues"].append({"key": key, "reason": item["create_note"]})
                continue
            cur = head_data(db, db.get_record(ident))
            if cur.get("import_hash") == digest:
                report["unchanged"] += 1
                continue
            gone = {k: None for k in cur.get("import_fields", []) if k not in fields}
            update(db, ident, {**gone, **fields}, None)
            report["updated"] += 1
        except ModelError as exc:
            report["issues"].append({"key": key, "reason": f"{exc.code}: {exc}"})
    # Collect every link the whole run asks for first, so a link one item claims is not
    # pruned because another item stopped naming it.
    wanted: dict[tuple, bool] = {}
    owners: dict[str, set] = {}
    for item in items:
        src = by_key.get(item["key"])
        if src is None or item.get("merge_only"):
            continue
        owners.setdefault(src, set())
        for lk in item.get("links", []):
            rel = lk["rel"]
            if "dst_key" in lk:
                dst = by_key.get(lk["dst_key"])
                if dst is None:
                    report["issues"].append({"key": item["key"], "reason":
                        f"{'optional ' if lk.get('optional') else ''}{rel} target {lk['dst_key']} not found; "
                        "link skipped"})
                    continue
            else:
                dst = lk["dst"]
            a, r, b = (dst, REVERSED[rel], src) if rel in REVERSED else (src, rel, dst)
            if a != b:
                wanted[(a, r, b)] = "dst_key" not in lk and rel not in REVERSED
                owners[src].add((a, r, b))
    for (a, r, b), external in sorted(wanted.items()):
        if link(db, a, r, b, external=external, id_seed=f"{project}{chr(0)}{a}{chr(0)}{r}{chr(0)}{b}")["changed"]:
            report["links_added"] += 1
    for src, mine in sorted(owners.items()):
        before = {tuple(x) for x in head_data(db, db.get_record(src)).get("import_links", [])}
        for a, r, b in sorted(before - set(wanted)):
            if link(db, a, r, b, remove=True, external=True,
                    id_seed=f"{project}{chr(0)}{a}{chr(0)}{r}{chr(0)}{b}")["changed"]:
                report["links_removed"] += 1
        # Own only what an import add event currently backs (not links someone made by hand).
        present = {(e["src"], e["rel"], e["dst"]) for e in present_links(db)
                   if e["event_id"].startswith(IMPORT_LINK_PREFIX)}
        mine = {t for t in mine if t in present}
        if before != mine:
            try:
                update(db, src, {"import_links": sorted([list(x) for x in mine])}, None)
            except ModelError as exc:
                report["issues"].append({"key": src, "reason": f"{exc.code}: link bookkeeping not saved, so "
                                         f"links added now won't be pruned later: {exc}"})
    return report
