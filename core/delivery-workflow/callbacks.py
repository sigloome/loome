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
import importlib.util
import json
import os
import re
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
CALLBACK_MODES = ("draft",)
LOOP_ACTIONS = ("record_fixed_in", "promote_decisions_preview", "checks_sync_hint")
CALLBACKS_DIRNAME = "callbacks"
OUTBOX_FILE = "outbox.jsonl"
LOCK_FILE = ".lock"
_SAFE_ADAPTER_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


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
        if isinstance(spec.get("adapter"), str) and spec["adapter"].strip():
            adapter_name = spec["adapter"].strip()
            if not _SAFE_ADAPTER_RE.fullmatch(adapter_name):
                raise CallbackError(f"invalid callback adapter {adapter_name!r}", "usage")
            out["adapter"] = adapter_name
        if spec.get("target_kind") is not None:
            tk = spec.get("target_kind")
            if not isinstance(tk, str) or tk not in handoff_drafts.TARGET_KINDS:
                raise CallbackError(
                    f"callback target_kind must be one of: {', '.join(handoff_drafts.TARGET_KINDS)}",
                    "usage",
                )
            out["target_kind"] = tk
        if spec.get("target_meta") is not None:
            if not isinstance(spec["target_meta"], dict):
                raise CallbackError("callback target_meta must be a JSON object", "usage")
            out["target_meta"] = dict(spec["target_meta"])
        if spec.get("mode") is not None:
            mode = spec.get("mode")
            if not isinstance(mode, str) or mode not in CALLBACK_MODES:
                raise CallbackError(
                    f"callback mode must be one of: {', '.join(CALLBACK_MODES)}",
                    "usage",
                )
            out["mode"] = mode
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


def _load_adapter_module(rel_parts: tuple[str, ...], module_name: str, loome_root: Path | None = None):
    """Safely load a Python module under `adapters/` without naming any specific adapter in core."""
    base = Path(loome_root or LOOME_ROOT)
    adapters_dir = base / "adapters"
    if adapters_dir.is_symlink() or not adapters_dir.is_dir():
        return None
    cur = base
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            return None
    if not cur.is_file():
        return None
    try:
        resolved_root = adapters_dir.resolve(strict=True)
        resolved_path = cur.resolve(strict=True)
        if not resolved_path.is_relative_to(resolved_root):
            return None
    except OSError:
        return None
    spec = importlib.util.spec_from_file_location(module_name, resolved_path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_callback_handler(adapter: str, loome_root: Path | None = None):
    """Dynamically load `adapters/<adapter>/callback/handler.py` when present."""
    if not isinstance(adapter, str) or not _SAFE_ADAPTER_RE.fullmatch(adapter.strip()):
        return None
    name = adapter.strip()
    return _load_adapter_module(
        ("adapters", name, "callback", "handler.py"),
        f"loome_adapter_callback_{name}",
        loome_root=loome_root,
    )


def load_intake_hooks(source: str, loome_root: Path | None = None):
    """Dynamically load `adapters/<source>/intake/hooks.py`, else `adapters/<source>/callback/handler.py`."""
    if not isinstance(source, str) or not _SAFE_ADAPTER_RE.fullmatch(source.strip()):
        return None
    name = source.strip()
    mod = _load_adapter_module(
        ("adapters", name, "intake", "hooks.py"),
        f"loome_adapter_intake_hooks_{name}",
        loome_root=loome_root,
    )
    if mod is not None:
        return mod
    return load_callback_handler(name, loome_root=loome_root)


def adapter_default_callbacks(
    item: dict[str, Any],
    *,
    loome_root: Path | None = None,
) -> list[dict[str, Any]]:
    """Ask the item's source adapter for default completion callbacks (for auto-attach and retro-resolution)."""
    source = item.get("source")
    hooks = load_intake_hooks(source, loome_root=loome_root) if isinstance(source, str) else None
    if hooks is None:
        return []
    fn = getattr(hooks, "default_callbacks", None)
    if not callable(fn):
        return []
    raw_list = fn(item) or []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in raw_list:
        if not isinstance(raw, dict):
            continue
        try:
            norm = validate_callback(raw)
        except CallbackError:
            continue
        if norm["id"] not in seen:
            seen.add(norm["id"])
            out.append(norm)
    return out


def build_completion_payload(
    event_name: str,
    item: dict[str, Any],
    iteration_rec: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a platform-agnostic structured completion payload for adapter callback handlers."""
    ctx = dict(context) if isinstance(context, dict) else {}
    item_id = item.get("_id") or item.get("id")
    item_alias = item.get("_alias") or item.get("alias")
    item_label = label({**item.get("_numbers", {}), "id": item_id, "alias": item_alias})

    it_info: dict[str, Any] | None = None
    if isinstance(iteration_rec, dict):
        it_data = iteration_rec.get("data") or {}
        it_info = {
            "id": iteration_rec.get("id"),
            "alias": iteration_rec.get("alias"),
            "label": label(iteration_rec),
            "title": it_data.get("title"),
            "phase": it_data.get("phase"),
            "status": it_data.get("status"),
            "work_type": it_data.get("work_type"),
            "repos": list(it_data.get("repos") or []),
            "external_refs": list(it_data.get("external_refs") or []),
        }

    summary = (
        ctx.get("summary")
        or item.get("result")
        or ctx.get("note")
        or (f"Completed {item_label}: {item.get('title') or ''}".strip())
    )

    verification: list[str] = []
    raw_ver = ctx.get("verification")
    if isinstance(raw_ver, str) and raw_ver.strip():
        verification.append(raw_ver.strip())
    elif isinstance(raw_ver, list):
        verification.extend(str(v).strip() for v in raw_ver if str(v).strip())
    for key in ("tests", "test_summary", "evidence", "review"):
        val = ctx.get(key)
        if isinstance(val, str) and val.strip() and val.strip() not in verification:
            verification.append(val.strip())
    repro = item.get("repro")
    if isinstance(repro, dict) and isinstance(repro.get("evidence"), str) and repro["evidence"].strip():
        entry = f"Repro verified: {repro['evidence'].strip()}"
        if entry not in verification:
            verification.append(entry)

    mr_urls: list[str] = []
    if isinstance(ctx.get("mr_url"), str) and ctx["mr_url"].strip():
        mr_urls.append(ctx["mr_url"].strip())
    if isinstance(ctx.get("mr_urls"), list):
        for u in ctx["mr_urls"]:
            if isinstance(u, str) and u.strip() and u.strip() not in mr_urls:
                mr_urls.append(u.strip())

    links_info = {
        "mr_urls": mr_urls,
        "branch": ctx.get("branch"),
        "base": ctx.get("base"),
        "commit": ctx.get("sha") or ctx.get("commit"),
        "repo": ctx.get("repo"),
        "item_links": list(item.get("links") or []),
    }

    return {
        "event": event_name,
        "item": {
            "id": item_id,
            "alias": item_alias,
            "label": item_label,
            "title": item.get("title") or "",
            "kind": item.get("kind"),
            "source": item.get("source"),
            "ref": item.get("ref"),
            "status": item.get("status"),
            "priority": item.get("priority"),
            "requester": item.get("requester"),
            "assignee": item.get("assignee"),
            "repos": list(item.get("repos") or []),
            "links": list(item.get("links") or []),
            "result": item.get("result"),
            "done_at": item.get("done_at"),
            "fixed_in": item.get("fixed_in"),
        },
        "iteration": it_info,
        "summary": str(summary).strip(),
        "verification": verification,
        "links": {k: v for k, v in links_info.items() if v not in (None, [], "")},
        "context": ctx,
        "status_check": {
            "current_status": ctx.get("current_status"),
            "suggested_status": None,
            "suggested_assignee": None,
            "status_reason": None,
            "proposed_updates": {},
        },
    }


def default_callbacks_for(
    item: dict[str, Any],
    delivery_cfg: dict[str, Any] | None = None,
    *,
    loome_root: Path | None = None,
) -> list[dict[str, Any]]:
    """Build default callbacks for an intake item from project config, source adapter, and core defaults."""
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

    # Source adapter defaults (auto-resolves already-imported items that lack stored callbacks).
    for acb in adapter_default_callbacks(item, loome_root=loome_root):
        if acb["id"] not in seen_ids:
            seen_ids.add(acb["id"])
            out.append(acb)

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


def _safe_validate_callbacks(raw_list: Any) -> list[dict[str, Any]]:
    """Validate stored callback specs while skipping corrupt legacy entries."""
    out: list[dict[str, Any]] = []
    for raw in raw_list or []:
        if not isinstance(raw, dict):
            continue
        try:
            out.append(validate_callback(raw))
        except CallbackError:
            continue
    return out


def _verified_issue_origin(
    item: dict[str, Any],
    adapter_name: str,
    target_kind: str,
    target_val: str,
    *,
    loome_root: Path | None = None,
) -> dict[str, Any] | None:
    """Derive a trusted issue channel_origin strictly from the stored intake record's source + ref.

    Never trusts mutable caller context (`workspace_id`), callback `target_meta`, or `links`:
    returns a channel_origin only when `target_val` equals the canonical target derived purely
    from `(item['source'], item['ref'])`. Otherwise returns None so G2 requires explicit allowlisting.
    """
    if target_kind != "issue":
        return None
    source = item.get("source")
    ref = item.get("ref")
    if source != adapter_name or not isinstance(ref, str) or not ref.strip():
        return None
    canonical_cbs = adapter_default_callbacks({"source": source, "ref": ref.strip()}, loome_root=loome_root)
    for ccb in canonical_cbs:
        if (
            ccb.get("adapter") == adapter_name
            and (ccb.get("target_kind") or "issue") == "issue"
            and ccb.get("target") == target_val
        ):
            return {
                "adapter": adapter_name,
                "conversation_type": "issue",
                "conversation_id": target_val,
            }
    return None


def emit_event(
    conf,
    db,
    state_root: Path | None,
    event_name: str,
    *,
    intake_item: dict[str, Any] | None = None,
    iteration_rec: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
    loome_root: Path | None = None,
    now_dt: dt.datetime | None = None,
    only_callback_ids: set[str] | None = None,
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
                explicit = _safe_validate_callbacks(item.get("callbacks"))
                explicit_ids = {c["id"] for c in explicit}
                defaults = [
                    c for c in default_callbacks_for(item, delivery_cfg, loome_root=loome_root)
                    if c["id"] not in explicit_ids
                ]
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
                if only_callback_ids is not None and cb_id not in only_callback_ids:
                    continue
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
                    if cb.get("adapter"):
                        adapter_name = cb["adapter"]
                        handler = load_callback_handler(adapter_name, loome_root=loome_root)
                        prepare_fn = getattr(handler, "prepare_completion", None) if handler is not None else None
                        if not callable(prepare_fn):
                            continue
                        payload = build_completion_payload(event_name, item, iteration_rec, context)
                        prepared = prepare_fn(
                            payload,
                            callback=cb,
                            item=item,
                            iteration_rec=iteration_rec,
                            context=context,
                        )
                        if not isinstance(prepared, dict) or prepared.get("skip"):
                            continue
                        target_kind = prepared.get("target_kind") or cb.get("target_kind") or "issue"
                        target_val = str(prepared.get("target") or cb.get("target") or "").strip()
                        if not target_val:
                            continue
                        idem = f"{event_name}:{scope_id}:{cb_id}:{adapter_name}:{target_val}"
                        if idem in existing_keys:
                            continue
                        status_check = prepared.get("status_check") if isinstance(prepared.get("status_check"), dict) else {}
                        draft_meta: dict[str, Any] = {
                            "mode": cb.get("mode") or "draft",
                            "target_meta": prepared.get("target_meta") or cb.get("target_meta") or {},
                            "status_check": status_check,
                            "completion_payload": {
                                "event": payload["event"],
                                "summary": payload["summary"],
                                "verification": payload["verification"],
                                "links": payload["links"],
                            },
                        }
                        verified_origin = _verified_issue_origin(
                            item, adapter_name, target_kind, target_val, loome_root=loome_root,
                        )
                        draft_res = handoff_drafts.create_draft(
                            sr,
                            adapter=adapter_name,
                            target_kind=target_kind,
                            target=target_val,
                            body=prepared["body"],
                            title=prepared.get("title") or "",
                            trust_zone=prepared.get("trust_zone") or cb.get("trust_zone") or "internal_git",
                            mention=prepared.get("mention") if cb.get("mention", True) else [],
                            metadata=draft_meta,
                            intake_id=item.get("_id") or item.get("id"),
                            callback_id=cb_id,
                            event_name=event_name,
                            channel_origin=verified_origin,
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
                            "mode": cb.get("mode") or "draft",
                            "intake_id": item.get("_id") or item.get("id"),
                            "iteration_id": iteration_rec["id"] if iteration_rec else None,
                            "status": st,
                            "adapter": adapter_name,
                            "target_kind": target_kind,
                            "target": target_val,
                            "draft_id": draft_res.get("id"),
                            "payload_sha256": draft_res.get("payload_sha256"),
                            "status_check": status_check,
                        }
                        if cb.get("gate"):
                            entry["gate"] = cb["gate"]
                        _append_outbox_unlocked(sr, entry)
                        existing_keys.add(idem)
                        fired.append(entry)
                        continue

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


_COMPLETED_ITERATION_STATUSES = ("released", "done")
_COMPLETED_ITERATION_PHASES = ("released", "completed", "merged")
_COMPLETION_EVENTS = frozenset(("intake.done", "iteration.merged", "iteration.released", "iteration.completed"))


def _completion_state_for_item(db, item: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    """Return `(event_name, iteration_rec)` when an intake item is completed/released, else `(None, None)`."""
    status = item.get("status")
    if status == "done":
        return "intake.done", None
    if status != "linked":
        return None, None

    it_ids: list[str] = list(item.get("work_items") or [])
    try:
        rec = db.get(item["_id"])
        for edge in (rec.get("links") or {}).get("out", []):
            if edge.get("rel") == "led_to" and edge.get("dst") not in it_ids:
                it_ids.append(edge["dst"])
    except DataError:
        pass

    resolved: list[tuple[str, dict[str, Any]]] = []
    for iid in it_ids:
        try:
            it_rec = db.get(iid)
        except DataError:
            continue
        it_data = it_rec.get("data") or {}
        phase = it_data.get("phase")
        it_status = it_data.get("status")
        if phase == "released" or it_status == "released":
            resolved.append(("iteration.released", it_rec))
        elif phase == "completed" or it_status == "done":
            resolved.append(("iteration.completed", it_rec))
        elif phase == "merged":
            resolved.append(("iteration.merged", it_rec))

    if not resolved:
        return None, None
    return resolved[-1]


def _already_covered_completions(
    state_root: Path,
    intake_id: str,
    *,
    completion_events: frozenset[str] = _COMPLETION_EVENTS,
) -> tuple[set[tuple[str, str]], set[str]]:
    """Return completion-event coverage for `intake_id` as `((adapter, callback_id) pairs, adapter-only set)`.

    Only entries for events in `completion_events` count as covering a completion callback so
    earlier non-completion drafts (such as `iteration.mr_ready` or `iteration.test_deployed`)
    never suppress a missing completion callback.
    """
    covered_pairs: set[tuple[str, str]] = set()
    covered_adapters: set[str] = set()
    for e in _read_outbox_unlocked(state_root):
        if (
            e.get("intake_id") == intake_id
            and e.get("kind") == "notify"
            and e.get("adapter")
            and e.get("event") in completion_events
            and e.get("status") in ("drafted", "executed", "suppressed", "already_sent")
        ):
            ad = str(e["adapter"])
            cb_id = e.get("callback_id")
            if isinstance(cb_id, str) and cb_id:
                covered_pairs.add((ad, cb_id))
            else:
                covered_adapters.add(ad)
    for d in handoff_drafts.list_drafts(state_root, intake_id=intake_id):
        if (
            d.get("adapter")
            and d.get("event_name") in completion_events
            and d.get("status") in ("pending", "deferred", "sent", "rejected")
        ):
            ad = str(d["adapter"])
            cb_id = d.get("callback_id")
            if isinstance(cb_id, str) and cb_id:
                covered_pairs.add((ad, cb_id))
            else:
                covered_adapters.add(ad)
    for r in handoff_drafts.list_sent_receipts(state_root, intake_id=intake_id):
        if r.get("adapter") and r.get("event_name") in completion_events:
            ad = str(r["adapter"])
            cb_id = r.get("callback_id")
            if isinstance(cb_id, str) and cb_id:
                covered_pairs.add((ad, cb_id))
            else:
                covered_adapters.add(ad)
    return covered_pairs, covered_adapters


def backfill_completed(
    conf,
    db,
    state_root: Path | None,
    *,
    sources: list[str] | None = None,
    limit: int | None = None,
    create_drafts: bool = False,
    loome_root: Path | None = None,
    now_dt: dt.datetime | None = None,
) -> dict[str, Any]:
    """Inventory (and optionally draft) completion callbacks for previously completed external items.

    Platform-agnostic: discovers source adapters via `adapter_default_callbacks()` and
    `load_callback_handler()`. Never executes external writes; `--draft`/`--apply` only creates
    reviewable `core/handoff` drafts.
    """
    if state_root is None:
        raise CallbackError("no state root found (set LOOME_STATE_ROOT or install loome)", "usage")
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0):
        raise CallbackError("--limit must be a positive integer", "usage")

    sr = Path(state_root)
    delivery_cfg = getattr(conf, "delivery", None) if conf is not None else {}
    if not isinstance(delivery_cfg, dict):
        delivery_cfg = {}
    project = getattr(conf, "project", None) if conf is not None else None

    import intake as intake_mod
    q = intake_mod.Intake(db, project, None)
    all_items = q.all()
    src_filter = set(sources) if sources else None

    missing: list[dict[str, Any]] = []
    drafted: list[dict[str, Any]] = []
    already_covered: list[dict[str, Any]] = []

    for item in all_items:
        if src_filter is not None and item.get("source") not in src_filter:
            continue
        event_name, it_rec = _completion_state_for_item(db, item)
        if event_name is None:
            continue

        explicit = _safe_validate_callbacks(item.get("callbacks"))
        explicit_ids = {c["id"] for c in explicit}
        defaults = [
            c for c in default_callbacks_for(item, delivery_cfg, loome_root=loome_root)
            if c["id"] not in explicit_ids
        ]
        adapter_cbs = [
            c for c in (explicit + defaults)
            if c.get("kind") == "notify" and c.get("adapter") and event_name in (c.get("on") or [])
        ]
        if not adapter_cbs:
            continue

        item_id = item.get("_id") or item.get("id")
        covered_pairs, covered_adapters = _already_covered_completions(sr, item_id)
        pending_cbs = [
            c for c in adapter_cbs
            if (c["adapter"], c["id"]) not in covered_pairs and c["adapter"] not in covered_adapters
        ]
        if not pending_cbs:
            already_covered.append({
                **item.get("_numbers", {}),
                "id": item_id,
                "alias": item.get("_alias") or item.get("alias"),
                "source": item.get("source"),
                "ref": item.get("ref"),
                "title": item.get("title"),
                "event": event_name,
                "adapters": sorted({c["adapter"] for c in adapter_cbs}),
            })
            continue

        backfill_ctx: dict[str, Any] = {"backfill": True}
        if it_rec is not None:
            it_data = it_rec.get("data") or {}
            phase_hist = it_data.get("phase_history") or []
            evidences = [h["evidence"] for h in phase_hist if isinstance(h, dict) and h.get("evidence")]
            if evidences:
                backfill_ctx["verification"] = evidences

        payload = build_completion_payload(event_name, item, it_rec, backfill_ctx)
        selected_cb_ids: set[str] = set()

        for cb in pending_cbs:
            if limit is not None and len(missing) >= limit:
                break
            adapter_name = cb["adapter"]
            handler = load_callback_handler(adapter_name, loome_root=loome_root)
            prepare_fn = getattr(handler, "prepare_completion", None) if handler is not None else None
            if not callable(prepare_fn):
                continue
            prepared = prepare_fn(
                payload, callback=cb, item=item, iteration_rec=it_rec, context=backfill_ctx,
            )
            if not isinstance(prepared, dict) or prepared.get("skip"):
                continue

            entry: dict[str, Any] = {
                **item.get("_numbers", {}),
                "id": item_id,
                "alias": item.get("_alias") or item.get("alias"),
                "source": item.get("source"),
                "ref": item.get("ref"),
                "title": item.get("title"),
                "status": item.get("status"),
                "event": event_name,
                "iteration_id": it_rec["id"] if it_rec else None,
                "adapter": adapter_name,
                "target_kind": prepared.get("target_kind") or cb.get("target_kind") or "issue",
                "target": prepared.get("target") or cb.get("target"),
                "result": item.get("result"),
                "summary": payload["summary"],
                "verification": payload["verification"],
                "proposed_comment": {
                    "title": prepared.get("title") or "",
                    "body": prepared.get("body") or "",
                },
                "status_check": prepared.get("status_check") or {},
            }
            missing.append(entry)
            selected_cb_ids.add(cb["id"])
            if limit is not None and len(missing) >= limit:
                break

        if create_drafts and selected_cb_ids and (limit is None or len(drafted) < limit):
            res = emit_event(
                conf, db, sr, event_name,
                intake_item=item,
                iteration_rec=it_rec,
                context=backfill_ctx,
                loome_root=loome_root,
                now_dt=now_dt,
                only_callback_ids=selected_cb_ids,
            )
            for fired_entry in res.get("fired") or []:
                if fired_entry.get("kind") == "notify" and fired_entry.get("adapter"):
                    drafted.append({
                        **item.get("_numbers", {}),
                        "id": item_id,
                        "alias": item.get("_alias") or item.get("alias"),
                        "source": item.get("source"),
                        "ref": item.get("ref"),
                        "event": event_name,
                        "adapter": fired_entry["adapter"],
                        "target": fired_entry.get("target"),
                        "status": fired_entry.get("status"),
                        "draft_id": fired_entry.get("draft_id"),
                        "payload_sha256": fired_entry.get("payload_sha256"),
                        "status_check": fired_entry.get("status_check"),
                    })

        if limit is not None and len(missing) >= limit:
            break

    return {
        "dry_run": not create_drafts,
        "missing_count": len(missing),
        "drafted_count": len(drafted),
        "already_covered_count": len(already_covered),
        "missing": missing,
        "drafted": drafted,
        "already_covered": already_covered,
    }
