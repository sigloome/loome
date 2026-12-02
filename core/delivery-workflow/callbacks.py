"""Declarative post-lifecycle callbacks for intake and iteration milestones.

Supports three callback kinds:
- `notify`: compiles a human-gated `core/handoff` draft (never auto-sends externally),
  expanding `origin_all_reporters` across `channel_origin` and N:1 `reports[]` while
  coalescing mentions per `(adapter, conversation_id)`.
- `loop`: runs internal loome closeout checks/hints (telemetry `fixed_in` check,
  dev->online decision promotion candidates, checks sync recommendation).
- `unblock`: inspects incoming `depends_on` edges to surface newly unblocked intakes.

Every firing is recorded idempotently in `<state-root>/callbacks/outbox.jsonl`
(dir 0700, file 0600, O_NOFOLLOW, flock).

Tool-agnostic; Python standard library only.
"""

from __future__ import annotations

from contextlib import contextmanager
import datetime as dt
import fcntl
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]
if str(LOOME_ROOT) not in sys.path:
    sys.path.insert(0, str(LOOME_ROOT))

from data import DataError, label, numbers  # noqa: E402
from core.handoff import drafts as handoff_drafts  # noqa: E402
from core.handoff import routing as handoff_routing  # noqa: E402

EVENTS = (
    "intake.created",
    "intake.needs_info",
    "intake.accepted",
    "intake.declined",
    "intake.duplicate",
    "intake.linked",
    "intake.done",
    "iteration.mr_ready",
    "iteration.test_deployed",
    "iteration.accepted",
    "iteration.merged",
    "iteration.released",
    "iteration.completed",
)
CALLBACK_KINDS = ("notify", "loop", "unblock")
LOOP_ACTIONS = ("record_fixed_in", "promote_decisions_preview", "checks_sync_hint")
CALLBACKS_DIRNAME = "callbacks"
OUTBOX_FILE = "outbox.jsonl"
LOCK_FILE = ".lock"


class CallbackError(ValueError):
    def __init__(self, message: str, code: str = "invalid"):
        super().__init__(message)
        self.code = code


def callbacks_dir(state_root: Path) -> Path:
    return Path(state_root) / CALLBACKS_DIRNAME


def outbox_path(state_root: Path) -> Path:
    return callbacks_dir(state_root) / OUTBOX_FILE


def _reject_symlink(path: Path) -> None:
    if path.is_symlink():
        raise CallbackError(f"{path}: refusing to traverse or modify symlink", "security")


def _ensure_private_dir(path: Path) -> None:
    _reject_symlink(path)
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


@contextmanager
def _callbacks_lock(state_root: Path):
    cdir = callbacks_dir(state_root)
    _ensure_private_dir(cdir)
    lock_file = cdir / LOCK_FILE
    _reject_symlink(lock_file)
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(lock_file), flags, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield cdir
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _append_outbox_unlocked(state_root: Path, entry: dict[str, Any]) -> None:
    path = outbox_path(state_root)
    _reject_symlink(path.parent)
    _reject_symlink(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        os.fchmod(fh.fileno(), 0o600)
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _read_outbox_unlocked(state_root: Path) -> list[dict[str, Any]]:
    path = outbox_path(state_root)
    _reject_symlink(callbacks_dir(state_root))
    _reject_symlink(path)
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    out.append(obj)
    except OSError:
        return []
    return out


def _iso_now(now_dt: dt.datetime | None = None) -> str:
    cur = (now_dt or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    return cur.strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_callback(spec: Any) -> dict[str, Any]:
    """Validate and normalize a declarative callback specification."""
    if not isinstance(spec, dict):
        raise CallbackError("callback must be a JSON object", "usage")
    kind = spec.get("kind")
    if kind not in CALLBACK_KINDS:
        raise CallbackError(f"callback kind must be one of: {', '.join(CALLBACK_KINDS)}", "usage")
    raw_on = spec.get("on")
    if isinstance(raw_on, str):
        on_list = [raw_on.strip()]
    elif isinstance(raw_on, list) and raw_on and all(isinstance(e, str) and e.strip() for e in raw_on):
        on_list = [e.strip() for e in raw_on]
    else:
        raise CallbackError("callback 'on' must be a non-empty event name or list of event names", "usage")
    bad_events = [e for e in on_list if e not in EVENTS]
    if bad_events:
        raise CallbackError(f"unknown callback event(s): {', '.join(bad_events)}", "usage")

    out: dict[str, Any] = {
        "kind": kind,
        "on": list(dict.fromkeys(on_list)),
    }
    if kind == "notify":
        target = spec.get("target") or "origin"
        if not isinstance(target, str) or not target.strip():
            raise CallbackError("notify callback target must be a non-empty string", "usage")
        out["target"] = target.strip()
        out["mention"] = bool(spec.get("mention", True))
        tz = spec.get("trust_zone") or "internal_im"
        if tz not in handoff_routing.TRUST_ZONES:
            raise CallbackError(f"unknown trust_zone {tz!r}", "usage")
        out["trust_zone"] = tz
        if isinstance(spec.get("gate"), str) and spec["gate"].strip():
            out["gate"] = spec["gate"].strip()
        if isinstance(spec.get("template"), str) and spec["template"].strip():
            out["template"] = spec["template"].strip()
    elif kind == "loop":
        actions = spec.get("actions")
        if not isinstance(actions, list) or not actions:
            raise CallbackError("loop callback needs a non-empty 'actions' list", "usage")
        bad_act = [a for a in actions if a not in LOOP_ACTIONS]
        if bad_act:
            raise CallbackError(f"unknown loop action(s): {', '.join(bad_act)}", "usage")
        out["actions"] = list(dict.fromkeys(actions))

    raw_id = spec.get("id")
    if isinstance(raw_id, str) and raw_id.strip():
        out["id"] = raw_id.strip()
    else:
        digest = hashlib.sha256(json.dumps(out, sort_keys=True).encode("utf-8")).hexdigest()[:8]
        out["id"] = f"cb-{digest}"
    return out


def _has_any_channel_origin(item: dict[str, Any]) -> bool:
    if isinstance(item.get("channel_origin"), dict) and item["channel_origin"].get("adapter"):
        return True
    for rep in item.get("reports") or []:
        if isinstance(rep, dict) and isinstance(rep.get("channel_origin"), dict) and rep["channel_origin"].get("adapter"):
            return True
    return False


def _default_matches(rule: dict[str, Any], item: dict[str, Any]) -> bool:
    when = rule.get("when")
    if not isinstance(when, dict):
        return True
    if "source" in when:
        wanted = when["source"] if isinstance(when["source"], list) else [when["source"]]
        if item.get("source") not in wanted:
            return False
    if "bucket" in when:
        wanted = when["bucket"] if isinstance(when["bucket"], list) else [when["bucket"]]
        if item.get("bucket") not in wanted:
            return False
    if when.get("has_channel_origin") is True and not _has_any_channel_origin(item):
        return False
    return True


def default_callbacks_for(item: dict[str, Any], delivery_cfg: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Build default callbacks for an intake item from project config + core defaults."""
    cfg = delivery_cfg if isinstance(delivery_cfg, dict) else {}
    cb_cfg = cfg.get("callbacks") if isinstance(cfg.get("callbacks"), dict) else {}
    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for raw in cb_cfg.get("defaults") or []:
        if not isinstance(raw, dict):
            continue
        if not _default_matches(raw, item):
            continue
        try:
            norm = validate_callback(raw)
        except CallbackError:
            continue
        if norm["id"] not in seen_ids:
            seen_ids.add(norm["id"])
            out.append(norm)

    # Built-in defaults when not overridden by config.
    builtins: list[dict[str, Any]] = [
        {
            "id": "cb-builtin-unblock",
            "on": ["intake.done", "iteration.released", "iteration.completed"],
            "kind": "unblock",
        },
        {
            "id": "cb-builtin-loop",
            "on": ["iteration.merged", "iteration.released", "iteration.completed"],
            "kind": "loop",
            "actions": ["record_fixed_in", "promote_decisions_preview", "checks_sync_hint"],
        },
    ]
    if _has_any_channel_origin(item):
        builtins.append({
            "id": "cb-builtin-origin-notify",
            "on": ["intake.done", "iteration.test_deployed", "iteration.released"],
            "kind": "notify",
            "target": "origin_all_reporters",
            "mention": True,
            "trust_zone": "internal_im",
            "gate": "reporter_notified",
        })
    for b in builtins:
        if b["id"] not in seen_ids:
            seen_ids.add(b["id"])
            out.append(b)
    return out


def _collect_origin_targets(
    item: dict[str, Any],
    mode: str,
    delivery_cfg: dict[str, Any],
    state_root: Path,
    now_dt: dt.datetime | None,
) -> list[dict[str, Any]]:
    """Expand notify target into coalesced external destinations (1 draft per adapter+conversation)."""
    if mode.startswith("hitl:") or mode == "owner_dm":
        hitl_type = mode.split(":", 1)[1] if mode.startswith("hitl:") else "triage_decision"
        if hitl_type not in handoff_routing.HITL_TYPES:
            hitl_type = "triage_decision"
        route = handoff_routing.resolve_hitl_route(
            delivery_cfg, hitl_type, intake=item, state_root=state_root, now_dt=now_dt,
        )
        addr = route.get("target_address") or {}
        if addr.get("adapter") and addr.get("target"):
            return [{
                "adapter": addr["adapter"],
                "target_kind": "group" if addr.get("kind") == "group" else "dm",
                "target": addr["target"],
                "mentions": [m for m in [addr.get("display_name") or addr.get("actor_slug")] if m],
                "channel_origin": route.get("channel_origin"),
                "hitl_type": hitl_type,
                "hitl_route": route,
            }]
        return []

    raw_origins: list[dict[str, Any]] = []
    if isinstance(item.get("channel_origin"), dict) and item["channel_origin"].get("adapter"):
        raw_origins.append(item["channel_origin"])
    if mode == "origin_all_reporters":
        for rep in item.get("reports") or []:
            if isinstance(rep, dict) and isinstance(rep.get("channel_origin"), dict) and rep["channel_origin"].get("adapter"):
                raw_origins.append(rep["channel_origin"])

    # Coalesce by (adapter, target_kind, target) so multiple reporters in the same group get one grouped draft.
    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
    for orig in raw_origins:
        adapter = orig.get("adapter")
        is_group = orig.get("conversation_type") == "group"
        target_kind = "group" if is_group else "dm"
        target = orig.get("conversation_id") if is_group else (orig.get("actor_id") or orig.get("conversation_id"))
        if not adapter or not target:
            continue
        key = (adapter, target_kind, target)
        if key not in grouped:
            grouped[key] = {
                "adapter": adapter,
                "target_kind": target_kind,
                "target": target,
                "mentions": [],
                "channel_origin": orig,
            }
        actor_label = orig.get("display_name") or orig.get("actor_slug") or orig.get("actor_id")
        if actor_label and actor_label not in grouped[key]["mentions"]:
            grouped[key]["mentions"].append(actor_label)
    return list(grouped.values())


def _render_notify_body(
    event_name: str,
    item: dict[str, Any],
    iteration_rec: dict[str, Any] | None,
    context: dict[str, Any] | None,
    template: str | None = None,
) -> tuple[str, str]:
    item_label = label({**item.get("_numbers", {}), "id": item.get("_id") or item.get("id"), "alias": item.get("_alias") or item.get("alias")})
    title = f"[{event_name}] {item_label}: {item.get('title') or ''}".strip()
    if template:
        return title, template
    lines = [f"Update for {item_label} ({item.get('title') or ''}): event `{event_name}`."]
    if iteration_rec:
        it_label = label(iteration_rec)
        it_phase = (iteration_rec.get("data") or {}).get("phase")
        lines.append(f"Iteration: {it_label} (phase: {it_phase}).")
    if item.get("result"):
        lines.append(f"Result: {item['result']}")
    if isinstance(context, dict):
        if context.get("mr_url"):
            lines.append(f"MR: {context['mr_url']}")
        if context.get("note"):
            lines.append(f"Note: {context['note']}")
    return title, "\n".join(lines)


def _run_unblock(db, subject_ids: list[str]) -> list[dict[str, Any]]:
    """Find accepted intake items depending on `subject_ids` that now have no unresolved blockers."""
    candidate_ids: list[str] = []
    for sid in subject_ids:
        try:
            rec = db.get(sid)
        except DataError:
            continue
        for edge in (rec.get("links") or {}).get("in", []):
            if edge.get("rel") == "depends_on" and edge.get("src") not in candidate_ids:
                candidate_ids.append(edge["src"])
    if not candidate_ids:
        return []
    import intake as intake_mod
    q = intake_mod.Intake(db, None, None)
    loaded: list[dict[str, Any]] = []
    for cid in candidate_ids:
        try:
            item, _ = q.load(cid)
        except (DataError, intake_mod.IntakeError):
            continue
        if item.get("status") == "accepted":
            loaded.append(item)
    if not loaded:
        return []
    _, blockers = q._enrich_links(loaded)
    unblocked = []
    for item in loaded:
        if intake_mod.is_ready(item, blockers.get(item["_id"], [])):
            unblocked.append({**item.get("_numbers", {}), "id": item["_id"], "alias": item["_alias"], "title": item.get("title")})
    return unblocked


def _run_loop_actions(
    db,
    actions: list[str],
    item: dict[str, Any] | None,
    iteration_rec: dict[str, Any] | None,
    event_name: str,
) -> dict[str, Any]:
    res: dict[str, Any] = {}
    if "record_fixed_in" in actions and item is not None:
        if item.get("source") == "telemetry" and not item.get("fixed_in"):
            res["needs_fixed_in"] = {
                **item.get("_numbers", {}),
                "id": item.get("_id") or item.get("id"),
                "alias": item.get("_alias") or item.get("alias"),
                "ref": item.get("ref"),
            }
    if "promote_decisions_preview" in actions and iteration_rec is not None:
        candidates = []
        try:
            decs = db.q(kind="decision", linked=iteration_rec["id"])
        except DataError:
            decs = []
        for dec in decs:
            d = dec.get("data") or {}
            if d.get("stage") == "dev" and d.get("status") == "decided" and not dec.get("promoted_by"):
                candidates.append({
                    **numbers(dec),
                    "id": dec["id"],
                    "alias": dec["alias"],
                    "title": d.get("title"),
                })
        if candidates:
            res["promote_decision_candidates"] = candidates
    if "checks_sync_hint" in actions and event_name in ("iteration.merged", "iteration.released", "iteration.completed"):
        res["checks_sync_recommended"] = True
    return res


def _linked_intakes_for_iteration(db, iteration_rec: dict[str, Any]) -> list[dict[str, Any]]:
    import intake as intake_mod
    q = intake_mod.Intake(db, None, None)
    ids: list[str] = []
    for edge in (iteration_rec.get("links") or {}).get("in", []):
        if edge.get("rel") == "led_to" and edge.get("src") not in ids:
            ids.append(edge["src"])
    for src_id in (iteration_rec.get("data") or {}).get("sources") or []:
        if isinstance(src_id, str) and src_id not in ids:
            ids.append(src_id)
    items: list[dict[str, Any]] = []
    for iid in ids:
        try:
            item, _ = q.load(iid)
        except (DataError, intake_mod.IntakeError):
            continue
        items.append(item)
    return items


def emit_event(
    conf,
    db,
    state_root: Path | None,
    event_name: str,
    *,
    intake_item: dict[str, Any] | None = None,
    iteration_rec: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
    now_dt: dt.datetime | None = None,
) -> dict[str, Any]:
    """Evaluate and execute matching callbacks for `event_name` idempotently."""
    if event_name not in EVENTS:
        raise CallbackError(f"unknown callback event {event_name!r}", "usage")
    if state_root is None:
        return {"event": event_name, "fired": [], "skipped": "no_state_root"}

    sr = Path(state_root)
    delivery_cfg = getattr(conf, "delivery", None) if conf is not None else {}
    if not isinstance(delivery_cfg, dict):
        delivery_cfg = {}
    handoff_cfg = delivery_cfg.get("handoff") if isinstance(delivery_cfg.get("handoff"), dict) else {}

    target_items: list[dict[str, Any]] = []
    if intake_item is not None:
        target_items = [intake_item]
    elif iteration_rec is not None:
        target_items = _linked_intakes_for_iteration(db, iteration_rec)

    ts = _iso_now(now_dt)
    fired: list[dict[str, Any]] = []

    with _callbacks_lock(sr):
        existing_keys = {
            e.get("idempotency_key")
            for e in _read_outbox_unlocked(sr)
            if e.get("status") in ("executed", "drafted", "suppressed", "already_sent")
        }

        # When an iteration fires a lifecycle event without linked intakes, still run iteration-level loop/unblock.
        work_pairs: list[tuple[dict[str, Any] | None, list[dict[str, Any]]]] = []
        if target_items:
            for item in target_items:
                explicit = [validate_callback(c) for c in (item.get("callbacks") or []) if isinstance(c, dict)]
                explicit_ids = {c["id"] for c in explicit}
                defaults = [c for c in default_callbacks_for(item, delivery_cfg) if c["id"] not in explicit_ids]
                work_pairs.append((item, explicit + defaults))
        elif iteration_rec is not None:
            work_pairs.append((None, [
                {"id": "cb-builtin-unblock", "on": ["iteration.released", "iteration.completed"], "kind": "unblock"},
                {
                    "id": "cb-builtin-loop",
                    "on": ["iteration.merged", "iteration.released", "iteration.completed"],
                    "kind": "loop",
                    "actions": ["promote_decisions_preview", "checks_sync_hint"],
                },
            ]))

        for item, cbs in work_pairs:
            subject_id = (
                (item.get("_id") or item.get("id")) if item is not None
                else (iteration_rec["id"] if iteration_rec else "unknown")
            )
            # Include iteration_rec["id"] so a second iteration for the same intake fires its own callbacks.
            scope_id = (
                f"{iteration_rec['id']}:{subject_id}"
                if (iteration_rec is not None and item is not None)
                else subject_id
            )
            subject_ids = [s for s in [
                (item.get("_id") or item.get("id")) if item else None,
                iteration_rec["id"] if iteration_rec else None,
            ] if s]

            for cb in cbs:
                if event_name not in cb.get("on", []):
                    continue
                cb_id = cb["id"]
                kind = cb["kind"]

                if kind == "unblock":
                    idem = f"{event_name}:{scope_id}:{cb_id}"
                    if idem in existing_keys:
                        continue
                    unblocked = _run_unblock(db, subject_ids)
                    entry = {
                        "at": ts,
                        "idempotency_key": idem,
                        "event": event_name,
                        "callback_id": cb_id,
                        "kind": "unblock",
                        "intake_id": (item.get("_id") or item.get("id")) if item else None,
                        "iteration_id": iteration_rec["id"] if iteration_rec else None,
                        "status": "executed",
                        "unblocked": unblocked,
                    }
                    _append_outbox_unlocked(sr, entry)
                    existing_keys.add(idem)
                    fired.append(entry)

                elif kind == "loop":
                    idem = f"{event_name}:{scope_id}:{cb_id}"
                    if idem in existing_keys:
                        continue
                    loop_res = _run_loop_actions(db, cb.get("actions") or [], item, iteration_rec, event_name)
                    entry = {
                        "at": ts,
                        "idempotency_key": idem,
                        "event": event_name,
                        "callback_id": cb_id,
                        "kind": "loop",
                        "intake_id": (item.get("_id") or item.get("id")) if item else None,
                        "iteration_id": iteration_rec["id"] if iteration_rec else None,
                        "status": "executed",
                        "result": loop_res,
                    }
                    _append_outbox_unlocked(sr, entry)
                    existing_keys.add(idem)
                    fired.append(entry)

                elif kind == "notify" and item is not None:
                    destinations = _collect_origin_targets(
                        item, cb.get("target") or "origin", delivery_cfg, sr, now_dt,
                    )
                    title, body = _render_notify_body(
                        event_name, item, iteration_rec, context, template=cb.get("template"),
                    )
                    for dest in destinations:
                        idem = f"{event_name}:{scope_id}:{cb_id}:{dest['adapter']}:{dest['target']}"
                        if idem in existing_keys:
                            continue
                        draft_res = handoff_drafts.create_draft(
                            sr,
                            adapter=dest["adapter"],
                            target_kind=dest["target_kind"],
                            target=dest["target"],
                            body=body,
                            title=title,
                            trust_zone=cb.get("trust_zone") or "internal_im",
                            mention=dest["mentions"] if cb.get("mention", True) else [],
                            intake_id=item.get("_id") or item.get("id"),
                            callback_id=cb_id,
                            event_name=event_name,
                            hitl_type=dest.get("hitl_type"),
                            channel_origin=dest.get("channel_origin"),
                            idempotency_key=idem,
                            handoff_cfg=handoff_cfg,
                            repos=item.get("repos") or [],
                            by="callback",
                            now_dt=now_dt,
                        )
                        if draft_res.get("suppressed"):
                            st = "suppressed"
                        elif draft_res.get("already_sent"):
                            st = "already_sent"
                        else:
                            st = "drafted"
                        entry = {
                            "at": ts,
                            "idempotency_key": idem,
                            "event": event_name,
                            "callback_id": cb_id,
                            "kind": "notify",
                            "intake_id": item.get("_id") or item.get("id"),
                            "iteration_id": iteration_rec["id"] if iteration_rec else None,
                            "status": st,
                            "adapter": dest["adapter"],
                            "target": dest["target"],
                            "draft_id": draft_res.get("id"),
                            "payload_sha256": draft_res.get("payload_sha256"),
                        }
                        if cb.get("gate"):
                            entry["gate"] = cb["gate"]
                        _append_outbox_unlocked(sr, entry)
                        existing_keys.add(idem)
                        fired.append(entry)

    return {"event": event_name, "fired": fired}


def list_outbox(
    state_root: Path,
    *,
    intake_id: str | None = None,
    status: str | None = None,
    event_name: str | None = None,
) -> list[dict[str, Any]]:
    entries = _read_outbox_unlocked(Path(state_root))
    out: list[dict[str, Any]] = []
    for e in entries:
        if intake_id and e.get("intake_id") != intake_id:
            continue
        if status and e.get("status") != status:
            continue
        if event_name and e.get("event") != event_name:
            continue
        out.append(e)
    return out
