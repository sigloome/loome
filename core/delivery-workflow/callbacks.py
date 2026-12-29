"""Declarative post-lifecycle callbacks for unified work_item milestones.

Supports four callback kinds:
- `notify`: compiles a G1/G2-checked `core/handoff` draft or dispatches an auto-delivery
  when `mode: "auto"` is active. Adapter callbacks auto-deliver via
  `core/handoff/drafts.py:send_draft` (recording a G4 idempotent receipt) ONLY when G1
  secret scan passes, G2 allowlist/verified-origin passes, `trust_zone != "public_oss"`,
  and a live transport/client is configured (otherwise failing closed, deferring to a
  pending draft, or routing to the cross-environment relay queue when opted in). Origin
  callbacks (`cb-builtin-origin-notify`) in `auto` mode enforce G1/G2/G4 and deliver via
  a configured local sender or the cross-environment relay queue. Expands
  `origin_all_reporters` across `channel_origin` and N:1 `reports[]` (from the merged
  `work_item` view or linked private `feedback` sidecar) while coalescing mentions per
  `(adapter, conversation_id)`.
- `loop`: runs internal loome closeout checks/hints (telemetry `fixed_in` check,
  dev->online decision promotion candidates, checks sync recommendation).
- `unblock`: inspects incoming `depends_on` edges to surface newly unblocked work items.
- `archive`: records a structured completion entry in `<state-root>/callbacks/archive.jsonl`.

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
import inspect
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
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from data import DataError, label, numbers  # noqa: E402
from core.handoff import drafts as handoff_drafts  # noqa: E402
from core.handoff import relay as callback_relay  # noqa: E402
from core.handoff import routing as handoff_routing  # noqa: E402

EVENTS = (
    "work_item.created",
    "work_item.needs_info",
    "work_item.ready",
    "work_item.in_progress",
    "work_item.verifying",
    "work_item.declined",
    "work_item.duplicate",
    "work_item.cancelled",
    "work_item.done",
    "work_item.mr_ready",
    "work_item.test_deployed",
    "work_item.accepted",
    "work_item.merged",
    "work_item.released",
    "work_item.completed",
)
CALLBACK_KINDS = ("notify", "loop", "unblock", "archive")
CALLBACK_MODES = ("draft", "auto")
CALLBACK_DELIVERIES = ("local", "relay")
LOOP_ACTIONS = ("record_fixed_in", "promote_decisions_preview", "checks_sync_hint")
ORIGIN_NOTIFY_DEFAULT_EVENTS = ["work_item.done", "work_item.released", "work_item.completed"]
ARCHIVE_DEFAULT_EVENTS = ["work_item.done", "work_item.released", "work_item.completed"]
CALLBACKS_DIRNAME = "callbacks"
OUTBOX_FILE = "outbox.jsonl"
ARCHIVE_FILE = "archive.jsonl"
LOCK_FILE = ".lock"
ARCHIVE_LOCK_FILE = ".archive.lock"
_SAFE_ADAPTER_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


class CallbackError(ValueError):
    def __init__(self, message: str, code: str = "invalid"):
        super().__init__(message)
        self.code = code


def callbacks_dir(state_root: Path) -> Path:
    return Path(state_root) / CALLBACKS_DIRNAME


def outbox_path(state_root: Path) -> Path:
    return callbacks_dir(state_root) / OUTBOX_FILE


def archive_path(state_root: Path) -> Path:
    return callbacks_dir(state_root) / ARCHIVE_FILE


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


@contextmanager
def _archive_lock(state_root: Path):
    cdir = callbacks_dir(state_root)
    _ensure_private_dir(cdir)
    lock_file = cdir / ARCHIVE_LOCK_FILE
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


def _read_archive_unlocked(state_root: Path) -> list[dict[str, Any]]:
    path = archive_path(state_root)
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


def _append_archive_entry(state_root: Path, entry: dict[str, Any]) -> bool:
    """Append an archive entry idempotently (deduped by `idempotency_key` / `archive_id`)."""
    idem = entry.get("idempotency_key") or entry.get("archive_id")
    with _archive_lock(state_root):
        existing = _read_archive_unlocked(state_root)
        if any((e.get("idempotency_key") or e.get("archive_id")) == idem for e in existing):
            return False
        path = archive_path(state_root)
        _reject_symlink(path.parent)
        _reject_symlink(path)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(path), flags, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            os.fchmod(fh.fileno(), 0o600)
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return True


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
        if spec.get("delivery") is not None:
            delivery = spec.get("delivery")
            if not isinstance(delivery, str) or delivery not in CALLBACK_DELIVERIES:
                raise CallbackError(
                    f"callback delivery must be one of: {', '.join(CALLBACK_DELIVERIES)}",
                    "usage",
                )
            out["delivery"] = delivery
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


def _item_type(item: dict[str, Any]) -> str | None:
    t = item.get("type")
    if isinstance(t, str) and t:
        return t
    k = item.get("kind")
    if isinstance(k, str) and k and k != "work_item":
        return k
    return None


def _merge_feedback_view(db, item: dict[str, Any] | None) -> dict[str, Any] | None:
    """Ensure a work_item dict carries private sidecar fields from its linked `feedback` record."""
    if not isinstance(item, dict):
        return item
    is_raw = item.get("kind") == "work_item" and isinstance(item.get("data"), dict)
    if is_raw:
        base = dict(item["data"])
        base["_id"] = item.get("id")
        base["_alias"] = item.get("alias")
        base["_numbers"] = numbers(item)
        if item.get("links") is not None:
            base["_links"] = item["links"]
        if item.get("rev") is not None:
            base["_rev"] = item["rev"]
    else:
        base = dict(item)
    wi_id = base.get("_id") or base.get("id")
    need_fb = any(not base.get(k) for k in ("channel_origin", "reports", "callbacks"))
    if db is not None and wi_id and need_fb:
        import work_items as work_items_mod
        try:
            fb = work_items_mod.load_feedback_for(db, item if is_raw else str(wi_id))
        except Exception:  # noqa: BLE001
            fb = None
        if isinstance(fb, dict):
            fb_data = fb.get("data") if isinstance(fb.get("data"), dict) else fb
            merged = work_items_mod.merge_sidecar(base, fb_data)
            for k in work_items_mod.PRIVATE_ONLY_FIELDS:
                if base.get(k) not in (None, [], ""):
                    merged[k] = base[k]
            return merged
    return base


def _has_any_channel_origin(item: dict[str, Any]) -> bool:
    if isinstance(item.get("channel_origin"), dict) and item["channel_origin"].get("adapter"):
        return True
    for rep in item.get("reports") or []:
        if isinstance(rep, dict) and isinstance(rep.get("channel_origin"), dict) and rep["channel_origin"].get("adapter"):
            return True
    return False


def _has_external_channel_origin(
    item: dict[str, Any],
    delivery_cfg: dict[str, Any] | None = None,
    *,
    state_root: Path | None = None,
    db=None,
) -> bool:
    """True when `item` (or its feedback sidecar / any report) has a `channel_origin` from a non-owner."""
    if db is not None:
        item = _merge_feedback_view(db, item) or item
    if not _has_any_channel_origin(item):
        return False
    cfg = delivery_cfg if isinstance(delivery_cfg, dict) else {}
    cb_cfg = cfg.get("callbacks") if isinstance(cfg.get("callbacks"), dict) else {}
    if cb_cfg.get("notify_owner_origin") is True:
        return True
    roles_cfg = cfg.get("roles") if isinstance(cfg.get("roles"), dict) else {}
    raw_owner = roles_cfg.get("owner")
    if not isinstance(raw_owner, str) or not raw_owner.strip():
        return True
    try:
        identities = handoff_routing.load_identities(state_root)
    except handoff_routing.RoutingError:
        identities = {}
    owner = handoff_routing.canonical_user(raw_owner, identities)
    if not owner:
        return True

    def _is_non_owner(actor_raw: Any, orig: dict[str, Any]) -> bool:
        candidate = actor_raw or orig.get("actor_slug") or orig.get("actor_id")
        canon = handoff_routing.canonical_user(candidate, identities)
        return canon is None or canon != owner

    orig = item.get("channel_origin")
    if isinstance(orig, dict) and orig.get("adapter"):
        if _is_non_owner(item.get("requester"), orig):
            return True
    for rep in item.get("reports") or []:
        if isinstance(rep, dict) and isinstance(rep.get("channel_origin"), dict) and rep["channel_origin"].get("adapter"):
            if _is_non_owner(rep.get("requester"), rep["channel_origin"]):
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
    if "type" in when:
        wanted = when["type"] if isinstance(when["type"], list) else [when["type"]]
        if _item_type(item) not in wanted:
            return False
    if "work_item" in when and isinstance(when["work_item"], dict):
        wi_when = when["work_item"]
        if "type" in wi_when:
            wanted = wi_when["type"] if isinstance(wi_when["type"], list) else [wi_when["type"]]
            if _item_type(item) not in wanted:
                return False
        if "status" in wi_when:
            wanted = wi_when["status"] if isinstance(wi_when["status"], list) else [wi_when["status"]]
            if item.get("status") not in wanted:
                return False
        if "bucket" in wi_when:
            wanted = wi_when["bucket"] if isinstance(wi_when["bucket"], list) else [wi_when["bucket"]]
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


def resolve_intake_collector_path(
    adapter: str,
    collector_rel: str,
    *,
    loome_root: Path | None = None,
) -> Path:
    """Validate that `collector_rel` stays strictly inside `adapters/<adapter>/intake/`."""
    if not isinstance(adapter, str) or not _SAFE_ADAPTER_RE.fullmatch(adapter.strip()):
        raise CallbackError(f"invalid adapter name {adapter!r}", "security")
    if not isinstance(collector_rel, str) or "\x00" in collector_rel or not collector_rel.strip():
        raise CallbackError(f"invalid collector path {collector_rel!r}", "security")
    if collector_rel.startswith(("/", "\\")):
        raise CallbackError(f"collector path must be relative: {collector_rel!r}", "security")
    rel = Path(collector_rel)
    if rel.is_absolute() or not rel.parts or any(part in ("", ".", "..") for part in rel.parts):
        raise CallbackError(f"collector path escapes adapter intake directory: {collector_rel!r}", "security")

    base = Path(loome_root or LOOME_ROOT)
    adapters_dir = base / "adapters"
    adapter_dir = adapters_dir / adapter.strip()
    intake_dir = adapter_dir / "intake"
    for d in (adapters_dir, adapter_dir, intake_dir):
        if d.is_symlink() or not d.is_dir():
            raise CallbackError(f"{d}: invalid adapter intake directory", "security")

    cur = intake_dir
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise CallbackError(f"{cur}: refusing to traverse or load symlink", "security")
    if not cur.is_file():
        raise CallbackError(f"{cur}: collector module not found", "not_found")
    try:
        resolved_intake = intake_dir.resolve(strict=True)
        resolved_target = cur.resolve(strict=True)
    except OSError as exc:
        raise CallbackError(f"{cur}: cannot resolve collector path: {exc}", "security") from exc
    if resolved_target == resolved_intake or not resolved_target.is_relative_to(resolved_intake):
        raise CallbackError(f"collector path {collector_rel!r} escapes {intake_dir}", "security")
    return resolved_target


def load_intake_collector(
    adapter: str,
    collector_rel: str,
    *,
    loome_root: Path | None = None,
):
    """Safely load a validated collector module under `adapters/<adapter>/intake/`."""
    resolved_target = resolve_intake_collector_path(adapter, collector_rel, loome_root=loome_root)
    base = Path(loome_root or LOOME_ROOT)
    intake_dir = (base / "adapters" / adapter.strip() / "intake").resolve(strict=True)
    rel_parts = resolved_target.relative_to(intake_dir).parts
    mod = _load_adapter_module(
        ("adapters", adapter.strip(), "intake", *rel_parts),
        f"loome_adapter_intake_collector_{adapter.strip()}",
        loome_root=base,
    )
    if mod is None:
        raise CallbackError(f"failed to load collector module {collector_rel!r} for {adapter!r}", "not_found")
    if not callable(getattr(mod, "collect", None)):
        raise CallbackError(f"collector module {collector_rel!r} for {adapter!r} lacks callable collect()", "invalid")
    return mod


def adapter_default_callbacks(
    item: dict[str, Any],
    *,
    delivery_cfg: dict[str, Any] | None = None,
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
    cb_cfg = delivery_cfg.get("callbacks") if isinstance(delivery_cfg, dict) and isinstance(delivery_cfg.get("callbacks"), dict) else None
    accepts_config = False
    try:
        sig = inspect.signature(fn)
        accepts_config = "config" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        accepts_config = False
    raw_list = (fn(item, config=cb_cfg) if (accepts_config and cb_cfg is not None) else fn(item)) or []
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
    parent_rec: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
    *,
    state_root: Path | None = None,
) -> dict[str, Any]:
    """Build a platform-agnostic structured completion payload for adapter callback handlers."""
    import media as media_mod  # noqa: PLC0415

    ctx = dict(context) if isinstance(context, dict) else {}
    item_id = item.get("_id") or item.get("id")
    item_alias = item.get("_alias") or item.get("alias")
    item_ref = str(item_alias or item_id or "")
    raw_attachments = item.get("attachments") or []
    verification_media = (
        media_mod.list_verification_images(state_root, item_ref, raw_attachments)
        if state_root is not None and item_ref
        else []
    )
    had_input_imgs = media_mod.had_input_images(raw_attachments)
    item_label = label({**item.get("_numbers", {}), "id": item_id, "alias": item_alias})
    item_type = _item_type(item)

    parent_info: dict[str, Any] | None = None
    if isinstance(parent_rec, dict):
        p_data = parent_rec.get("data") or {}
        parent_info = {
            "id": parent_rec.get("id"),
            "alias": parent_rec.get("alias"),
            "label": label(parent_rec),
            "title": p_data.get("title"),
            "type": p_data.get("type"),
            "phase": p_data.get("phase"),
            "status": p_data.get("status"),
            "repos": list(p_data.get("repos") or []),
            "external_refs": list(p_data.get("external_refs") or []),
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
            "type": item_type,
            "kind": item_type,
            "source": item.get("source"),
            "ref": item.get("ref"),
            "status": item.get("status"),
            "phase": item.get("phase"),
            "priority": item.get("priority"),
            "requester": item.get("requester"),
            "assignee": item.get("assignee"),
            "repos": list(item.get("repos") or []),
            "links": list(item.get("links") or []),
            "result": item.get("result"),
            "done_at": item.get("done_at"),
            "fixed_in": item.get("fixed_in"),
        },
        "parent": parent_info,
        "work_item": parent_info,
        "summary": str(summary).strip(),
        "verification": verification,
        "media": verification_media,
        "had_input_images": had_input_imgs,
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
    state_root: Path | None = None,
    db=None,
) -> list[dict[str, Any]]:
    """Build default callbacks for a work_item from project config, source adapter, and core defaults."""
    if db is not None:
        item = _merge_feedback_view(db, item) or item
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
    for acb in adapter_default_callbacks(item, delivery_cfg=cfg, loome_root=loome_root):
        if acb["id"] not in seen_ids:
            seen_ids.add(acb["id"])
            out.append(acb)

    raw_origin_events = cb_cfg.get("origin_notify_events")
    if (
        isinstance(raw_origin_events, list)
        and raw_origin_events
        and all(isinstance(e, str) and e in EVENTS for e in raw_origin_events)
    ):
        origin_events = list(dict.fromkeys(raw_origin_events))
    else:
        origin_events = list(ORIGIN_NOTIFY_DEFAULT_EVENTS)

    # Built-in defaults when not overridden by config.
    builtins: list[dict[str, Any]] = [
        {
            "id": "cb-builtin-unblock",
            "on": ["work_item.done", "work_item.released", "work_item.completed"],
            "kind": "unblock",
        },
        {
            "id": "cb-builtin-loop",
            "on": ["work_item.merged", "work_item.released", "work_item.completed"],
            "kind": "loop",
            "actions": ["record_fixed_in", "promote_decisions_preview", "checks_sync_hint"],
        },
        {
            "id": "cb-builtin-owner-archive",
            "on": list(ARCHIVE_DEFAULT_EVENTS),
            "kind": "archive",
        },
    ]
    if _has_external_channel_origin(item, cfg, state_root=state_root):
        builtins.append({
            "id": "cb-builtin-origin-notify",
            "on": origin_events,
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


def resolve_callback_mode(
    cb: dict[str, Any],
    item: dict[str, Any] | None,
    delivery_cfg: dict[str, Any] | None = None,
    *,
    adapter_name: str | None = None,
    loome_root: Path | None = None,
    force_draft: bool = False,
) -> str:
    """Resolve effective delivery mode (`draft` | `auto`) from callback spec & delivery policy."""
    if force_draft:
        return "draft"
    cfg = delivery_cfg if isinstance(delivery_cfg, dict) else {}
    cb_cfg = cfg.get("callbacks") if isinstance(cfg.get("callbacks"), dict) else {}

    # Check if project `callbacks.defaults` explicitly sets a mode for this callback ID.
    config_explicit_mode: str | None = None
    cb_id = cb.get("id")
    if isinstance(cb_id, str) and cb_id and item is not None:
        for raw in cb_cfg.get("defaults") or []:
            if (
                isinstance(raw, dict)
                and raw.get("id") == cb_id
                and _default_matches(raw, item)
                and raw.get("mode") in CALLBACK_MODES
            ):
                config_explicit_mode = raw["mode"]
                break

    item_source = item.get("source") if isinstance(item, dict) else None
    eff_adapter = adapter_name or (cb.get("adapter") if isinstance(cb.get("adapter"), str) else None)
    cfg_mode = _configured_adapter_mode(delivery_cfg, eff_adapter or "", item_source=item_source)

    if config_explicit_mode is not None:
        return config_explicit_mode

    adapter_default_ids = (
        {acb["id"] for acb in adapter_default_callbacks(item, delivery_cfg=cfg, loome_root=loome_root)}
        if isinstance(item, dict)
        else set()
    )
    spec_mode = cb.get("mode")

    if cb.get("adapter"):
        if cfg_mode == "draft":
            return "draft"
        if spec_mode == "auto":
            return "auto"
        if spec_mode == "draft":
            if cb.get("id") in adapter_default_ids and cfg_mode == "auto":
                return "auto"
            return "draft"
        return cfg_mode if cfg_mode in CALLBACK_MODES else "draft"

    if spec_mode in CALLBACK_MODES:
        return spec_mode
    return cfg_mode if cfg_mode in CALLBACK_MODES else "draft"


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
            delivery_cfg, hitl_type, work_item=item, state_root=state_root, now_dt=now_dt,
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
    parent_rec: dict[str, Any] | None,
    context: dict[str, Any] | None,
    template: str | None = None,
) -> tuple[str, str]:
    item_label = label({**item.get("_numbers", {}), "id": item.get("_id") or item.get("id"), "alias": item.get("_alias") or item.get("alias")})
    title = f"[{event_name}] {item_label}: {item.get('title') or ''}".strip()
    if template:
        return title, template
    lines = [f"Update for {item_label} ({item.get('title') or ''}): event `{event_name}`."]
    if parent_rec:
        p_label = label(parent_rec)
        p_phase = (parent_rec.get("data") or {}).get("phase")
        lines.append(f"Parent: {p_label} (phase: {p_phase}).")
    if item.get("result"):
        lines.append(f"Result: {item['result']}")
    if isinstance(context, dict):
        if context.get("mr_url"):
            lines.append(f"MR: {context['mr_url']}")
        if context.get("note"):
            lines.append(f"Note: {context['note']}")
    return title, "\n".join(lines)


def _delay_anchor_iso(rec_map: dict[str, dict], dep_ids: list[str], fallback_iso: str) -> str:
    """Return latest upstream `released_at` (fallback `done_at`, `updated_at`, then `fallback_iso`)."""
    best_dt: dt.datetime | None = None
    best_iso: str | None = None
    for did in dep_ids:
        rec = rec_map.get(did)
        if not rec or "error" in rec:
            continue
        data = rec.get("data") or {}
        raw = data.get("released_at") or data.get("done_at") or data.get("updated_at")
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            parsed = dt.datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        if best_dt is None or parsed > best_dt:
            best_dt = parsed
            best_iso = parsed.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return best_iso or fallback_iso


def _run_unblock(db, subject_ids: list[str]) -> list[dict[str, Any]]:
    """Find ready work items depending on `subject_ids` that now have no unresolved blockers.

    For downstream items carrying `unblock_delay` in any open state (`intake`, `needs_info`, `ready`,
    `deferred`, etc.), once ALL `depends_on` upstreams are resolved, idempotently compute and persist
    `revisit_at = anchor + unblock_delay` (where `anchor` is the latest upstream `released_at` /
    `done_at` / `updated_at` / `now`). While `revisit_at > now`, the item is withheld from `unblocked`.
    """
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
    import work_items as work_items_mod
    q = work_items_mod.WorkItems(db, None, None)
    loaded: list[dict[str, Any]] = []
    for cid in candidate_ids:
        try:
            item, _ = q.load(cid)
        except (DataError, work_items_mod.WorkItemError):
            continue
        st = item.get("status")
        if st == "ready" or (st in work_items_mod.OPEN_STATES and item.get("unblock_delay")):
            loaded.append(item)
    if not loaded:
        return []
    rec_map, blockers = q._enrich_links(loaded)
    pre_out_map = q._pre_release_links_from(rec_map, loaded)
    dep_ids_all: list[str] = []
    dep_by_item: dict[str, list[str]] = {}
    for item in loaded:
        rec = rec_map.get(item["_id"]) or {}
        d_ids = [e["dst"] for e in (rec.get("links") or {}).get("out", []) if e.get("rel") == "depends_on" and e.get("dst")]
        dep_by_item[item["_id"]] = d_ids
        dep_ids_all.extend(d_ids)
    dep_rec_map = q._fetch_map(dep_ids_all) if dep_ids_all else {}
    now_iso = work_items_mod.now()
    unblocked = []
    for item in loaded:
        delay = item.get("unblock_delay")
        item_blockers = blockers.get(item["_id"], [])
        if delay and not item_blockers:
            try:
                delta = work_items_mod.unblock_delay_timedelta(delay)
                anchor_iso = _delay_anchor_iso(dep_rec_map, dep_by_item.get(item["_id"], []), now_iso)
                anchor_dt = dt.datetime.fromisoformat(anchor_iso.replace("Z", "+00:00"))
                target_iso = (anchor_dt + delta).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            except (work_items_mod.WorkItemError, OverflowError, ValueError) as exc:
                sys.stderr.write(
                    f"WARN callback:unblock: cannot compute unblock_delay {delay!r} for {item.get('_id')}: {exc}\n"
                )
                continue
            if item.get("unblock_delay_anchor") != anchor_iso or not item.get("revisit_at"):
                def _apply_delay(cur, _anchor=anchor_iso, _target=target_iso, _delay=delay, _now=now_iso):
                    if cur.get("unblock_delay_anchor") == _anchor and cur.get("revisit_at"):
                        return {"_unchanged": True}
                    cur["revisit_at"] = _target
                    cur["unblock_delay_anchor"] = _anchor
                    cur["unblock_delay_applied_at"] = _now
                    cur["updated_at"] = _now
                    cur.setdefault("history", []).append({
                        "at": _now,
                        "by": "callback:unblock",
                        "event": "unblock_delay_applied",
                        "unblock_delay": _delay,
                        "anchor": _anchor,
                        "revisit_at": _target,
                    })
                    return {}
                try:
                    q.mutate(item["_id"], _apply_delay)
                    item["revisit_at"] = target_iso
                    item["unblock_delay_anchor"] = anchor_iso
                    item["unblock_delay_applied_at"] = now_iso
                except (DataError, work_items_mod.WorkItemError) as exc:
                    sys.stderr.write(
                        f"WARN callback:unblock: failed persisting unblock_delay for {item.get('_id')}: {exc}\n"
                    )
                    continue
        if item.get("status") != "ready":
            continue
        pre_out = pre_out_map.get(item["_id"]) or {}
        pre_links = [*pre_out.get("blocks_release", ()), *pre_out.get("warns_release", ())]
        if work_items_mod.is_ready(item, item_blockers, pre_links, now_iso=now_iso):
            unblocked.append({**item.get("_numbers", {}), "id": item["_id"], "alias": item["_alias"], "title": item.get("title")})
    return unblocked


def _run_loop_actions(
    db,
    actions: list[str],
    item: dict[str, Any] | None,
    parent_rec: dict[str, Any] | None,
    event_name: str,
) -> dict[str, Any]:
    res: dict[str, Any] = {}
    if "record_fixed_in" in actions and item is not None:
        if (item.get("bucket") == "telemetry" or item.get("source") == "telemetry") and not item.get("fixed_in"):
            res["needs_fixed_in"] = {
                **item.get("_numbers", {}),
                "id": item.get("_id") or item.get("id"),
                "alias": item.get("_alias") or item.get("alias"),
                "ref": item.get("ref"),
            }
    if "promote_decisions_preview" in actions and parent_rec is not None:
        candidates = []
        try:
            decs = db.q(kind="decision", linked=parent_rec["id"])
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
    if "checks_sync_hint" in actions and event_name in ("work_item.merged", "work_item.released", "work_item.completed"):
        res["checks_sync_recommended"] = True
    return res


def _related_work_items_for_parent(db, parent_rec: dict[str, Any]) -> list[dict[str, Any]]:
    """Return `parent_rec` plus descendant `work_item`s (via `data.parent`) that carry feedback/callbacks."""
    import work_items as work_items_mod
    q = work_items_mod.WorkItems(db, None, None)
    parent_id = parent_rec.get("id")
    if not isinstance(parent_id, str) or not parent_id:
        return []
    try:
        all_wi = db.q(kind="work_item", limit=0) or []
    except DataError:
        all_wi = []
    children_by_parent: dict[str, list[str]] = {}
    for rec in all_wi:
        if not isinstance(rec, dict) or rec.get("kind") != "work_item":
            continue
        p = (rec.get("data") or {}).get("parent")
        rid = rec.get("id")
        if isinstance(p, str) and p and isinstance(rid, str) and rid:
            children_by_parent.setdefault(p, []).append(rid)

    items: list[dict[str, Any]] = []
    try:
        root_item, _ = q.load(parent_id)
        items.append(_merge_feedback_view(db, root_item))
    except (DataError, work_items_mod.WorkItemError):
        items.append(_merge_feedback_view(db, parent_rec))

    # Cycle-safe BFS downward through the `parent` tree; only attach descendants with callbacks or origins.
    visited: set[str] = {parent_id}
    queue: list[str] = [parent_id]
    while queue:
        cur = queue.pop(0)
        for cid in children_by_parent.get(cur, []):
            if cid in visited:
                continue
            visited.add(cid)
            queue.append(cid)
            try:
                child_item, _ = q.load(cid)
            except (DataError, work_items_mod.WorkItemError):
                continue
            merged = _merge_feedback_view(db, child_item)
            if merged and (merged.get("callbacks") or _has_any_channel_origin(merged)):
                items.append(merged)
    return items


def _call_prepare_completion(
    prepare_fn,
    payload: dict[str, Any],
    *,
    callback: dict[str, Any],
    item: dict[str, Any],
    parent_rec: dict[str, Any] | None,
    context: dict[str, Any] | None,
):
    """Invoke an adapter `prepare_completion` with the canonical `parent_rec` argument."""
    kwargs: dict[str, Any] = {"callback": callback, "item": item, "context": context}
    try:
        params = inspect.signature(prepare_fn).parameters
        accepts_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if "parent_rec" in params or accepts_varkw:
            kwargs["parent_rec"] = parent_rec
    except (TypeError, ValueError):
        kwargs["parent_rec"] = parent_rec
    return prepare_fn(payload, **kwargs)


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


_RUNTIME_CONTEXT_KEYS = frozenset(("sender", "senders", "client", "clients"))


def _clean_payload_context(context: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(context, dict):
        return None
    return {k: v for k, v in context.items() if k not in _RUNTIME_CONTEXT_KEYS}


def _resolve_auto_sender(
    adapter_name: str,
    *,
    handler: Any = None,
    sender: Any = None,
    context: dict[str, Any] | None = None,
    loome_root: Path | None = None,
):
    """Resolve an auto-delivery sender callable from explicit args, context, or adapter hooks."""
    ctx = context if isinstance(context, dict) else {}
    if callable(sender):
        return sender
    if isinstance(sender, dict) and callable(sender.get(adapter_name)):
        return sender[adapter_name]
    ctx_senders = ctx.get("senders")
    if isinstance(ctx_senders, dict) and callable(ctx_senders.get(adapter_name)):
        return ctx_senders[adapter_name]
    if callable(ctx.get("sender")):
        return ctx["sender"]
    ctx_clients = ctx.get("clients")
    client = None
    if isinstance(ctx_clients, dict) and ctx_clients.get(adapter_name) is not None:
        client = ctx_clients[adapter_name]
    elif ctx.get("client") is not None:
        client = ctx["client"]
    if client is not None:
        base_send = handoff_drafts.load_sender(loome_root or LOOME_ROOT, adapter_name)

        def _client_sender(d, dry_run=False, state_root=None, _s=base_send, _c=client, **kw):
            accepts_sr = False
            try:
                sig = inspect.signature(_s)
                accepts_sr = "state_root" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                )
            except (TypeError, ValueError):
                accepts_sr = False
            extra = {"state_root": state_root} if accepts_sr and state_root is not None else {}
            return _s(d, dry_run=dry_run, client=_c, **extra)

        return _client_sender
    auto_fn = getattr(handler, "auto_deliver", None) if handler is not None else None
    if callable(auto_fn):

        def _auto_sender(d, dry_run=False, state_root=None, _fn=auto_fn, **kw):
            accepts_sr = False
            try:
                sig = inspect.signature(_fn)
                accepts_sr = "state_root" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                )
            except (TypeError, ValueError):
                accepts_sr = False
            if accepts_sr and state_root is not None:
                return _fn(d, dry_run=dry_run, state_root=state_root)
            return _fn(d, dry_run=dry_run)

        return _auto_sender
    return None


def _configured_adapter_mode(
    delivery_cfg: dict[str, Any] | None,
    adapter_name: str,
    item_source: str | None = None,
) -> str | None:
    """Return configured callback mode for `adapter_name`/`item_source` from `delivery.callbacks`, or None if unset."""
    if not isinstance(delivery_cfg, dict):
        return None
    cb_cfg = delivery_cfg.get("callbacks")
    if not isinstance(cb_cfg, dict):
        return None
    adapters_cfg = cb_cfg.get("adapters")
    if isinstance(adapters_cfg, dict) and adapter_name:
        ad_cfg = adapters_cfg.get(adapter_name)
        if isinstance(ad_cfg, dict) and ad_cfg.get("mode") in CALLBACK_MODES:
            return str(ad_cfg["mode"])
    mode_by_adapter = cb_cfg.get("mode_by_adapter")
    if isinstance(mode_by_adapter, dict) and adapter_name and mode_by_adapter.get(adapter_name) in CALLBACK_MODES:
        return str(mode_by_adapter[adapter_name])
    mode_by_source = cb_cfg.get("mode_by_source")
    if isinstance(mode_by_source, dict) and item_source and mode_by_source.get(item_source) in CALLBACK_MODES:
        return str(mode_by_source[item_source])
    if cb_cfg.get("mode") in CALLBACK_MODES:
        return str(cb_cfg["mode"])
    return None


def _try_auto_deliver_draft(
    sr: Path,
    draft: dict[str, Any],
    *,
    adapter_name: str,
    handler: Any = None,
    sender: Any = None,
    context: dict[str, Any] | None = None,
    handoff_cfg: dict[str, Any] | None = None,
    delivery_mode: str | None = None,
    repos: list[str] | None = None,
    loome_root: Path | None = None,
    now_dt: dt.datetime | None = None,
) -> dict[str, Any]:
    """Fail-closed G1+G2+trust-zone gated auto-delivery for a pending `mode="auto"` draft."""
    g1 = draft.get("g1_scan") if isinstance(draft.get("g1_scan"), dict) else {}
    if not g1.get("clean"):
        findings = g1.get("findings") or ["sensitive content"]
        return {
            "status": "drafted",
            "auto_delivered": False,
            "auto_deliver_blocked": "g1_trust_zone_violation",
            "auto_deliver_reason": f"G1 scan blocked auto-delivery: {', '.join(str(f) for f in findings)}",
        }

    trust_zone = draft.get("trust_zone") or "internal_git"
    if trust_zone == "public_oss":
        return {
            "status": "drafted",
            "auto_delivered": False,
            "auto_deliver_blocked": "public_oss_requires_human_confirm",
            "auto_deliver_reason": "Auto-delivery is disabled for trust_zone='public_oss'; human confirmation required.",
        }

    g2 = handoff_drafts.check_allowlist(
        draft["adapter"],
        draft["target_kind"],
        draft["target"],
        handoff_cfg=handoff_cfg,
        channel_origin=draft.get("channel_origin"),
        trust_zone=trust_zone,
    )
    if not g2.get("allowed"):
        return {
            "status": "drafted",
            "auto_delivered": False,
            "auto_deliver_blocked": "g2_target_not_allowed",
            "auto_deliver_reason": f"G2 allowlist blocked auto-delivery: {g2.get('reason') or 'target not allowed'}",
        }

    eff_handoff_cfg = handoff_cfg
    if delivery_mode == "local" and isinstance(handoff_cfg, dict):
        eff_handoff_cfg = {
            k: v for k, v in handoff_cfg.items()
            if k not in ("relay_adapters", "relay_fallback")
        }

    try:
        resolved_sender = (
            None
            if delivery_mode == "relay"
            else _resolve_auto_sender(
                adapter_name, handler=handler, sender=sender, context=context, loome_root=loome_root,
            )
        )
        send_res = handoff_drafts.send_draft(
            sr,
            draft["id"],
            confirm=True,
            sha256=draft["payload_sha256"],
            relay=(delivery_mode == "relay"),
            relay_mode="auto",
            sender=resolved_sender,
            loome_root=loome_root,
            handoff_cfg=eff_handoff_cfg,
            repos=repos if repos is not None else (draft.get("repos") or []),
            by="policy:auto",
            now_dt=now_dt,
        )
    except handoff_drafts.HandoffError as exc:
        if exc.code == "already_sent":
            return {"status": "already_sent", "auto_delivered": False}
        if exc.code in ("client_missing", "adapter_missing"):
            return {
                "status": "drafted",
                "auto_delivered": False,
                "auto_deliver_deferred": "no_live_client",
                "auto_deliver_reason": str(exc),
            }
        if exc.code in ("trust_zone_violation", "target_not_allowed"):
            return {
                "status": "drafted",
                "auto_delivered": False,
                "auto_deliver_blocked": exc.code,
                "auto_deliver_reason": str(exc),
            }
        return {
            "status": "drafted",
            "auto_delivered": False,
            "auto_deliver_deferred": exc.code or "send_failed",
            "auto_deliver_reason": str(exc),
        }

    if send_res.get("already_sent"):
        receipt = send_res.get("receipt") if isinstance(send_res.get("receipt"), dict) else None
        return {
            "status": "already_sent",
            "auto_delivered": False,
            "receipt_id": receipt.get("receipt_id") if receipt else None,
            "relay_id": send_res.get("relay_id"),
        }

    if send_res.get("queued"):
        return {
            "status": "queued",
            "auto_delivered": False,
            "relay_id": send_res.get("relay_id"),
        }

    receipt = send_res.get("receipt") if isinstance(send_res, dict) else None
    return {
        "status": "sent",
        "auto_delivered": True,
        "receipt_id": receipt.get("receipt_id") if isinstance(receipt, dict) else None,
        "external_ref": receipt.get("external_ref") if isinstance(receipt, dict) else None,
    }


def _build_archive_entry(
    event_name: str,
    cb_id: str,
    idem: str,
    ts: str,
    item: dict[str, Any] | None,
    parent_rec: dict[str, Any] | None,
    context: dict[str, Any] | None,
    sibling_entries: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build a structured completion archive entry for `callbacks/archive.jsonl`."""
    ctx = dict(context) if isinstance(context, dict) else {}
    if parent_rec is not None and not ctx.get("verification"):
        p_data = parent_rec.get("data") or {}
        evidences = [
            h["evidence"]
            for h in (p_data.get("phase_history") or [])
            if isinstance(h, dict) and h.get("evidence")
        ]
        if evidences:
            ctx["verification"] = evidences

    if item is not None:
        payload = build_completion_payload(event_name, item, parent_rec, ctx)
        nums = item.get("_numbers") if isinstance(item.get("_numbers"), dict) else {}
        item_id = item.get("_id") or item.get("id")
        item_alias = item.get("_alias") or item.get("alias")
        parent_info = payload.get("parent")
        links = dict(payload.get("links") or {})
        title = payload["item"]["title"]
        source = payload["item"]["source"]
        ref = payload["item"]["ref"]
        requester = payload["item"]["requester"]
        project = item.get("project")
        wi_label = payload["item"]["label"]
        summary = payload["summary"]
        verification = payload["verification"]
    else:
        p_data = (parent_rec or {}).get("data") or {}
        p_label = label(parent_rec) if parent_rec else None
        parent_info = {
            "id": parent_rec["id"],
            "alias": parent_rec.get("alias"),
            "label": p_label,
            "title": p_data.get("title"),
            "type": p_data.get("type"),
            "phase": p_data.get("phase"),
            "status": p_data.get("status"),
            "repos": list(p_data.get("repos") or []),
            "external_refs": list(p_data.get("external_refs") or []),
        } if parent_rec else None
        nums = {}
        item_id = None
        item_alias = None
        wi_label = None
        title = p_data.get("title") or ""
        source = "work_item"
        ref = p_label
        requester = None
        project = p_data.get("project")
        summary = str(ctx.get("summary") or ctx.get("note") or f"Completed {p_label or ''}".strip())
        verification = list(ctx.get("verification") or []) if isinstance(ctx.get("verification"), list) else []
        links = {
            k: v
            for k, v in {
                "mr_urls": [ctx["mr_url"]] if isinstance(ctx.get("mr_url"), str) and ctx["mr_url"].strip() else [],
                "branch": ctx.get("branch"),
                "base": ctx.get("base"),
                "commit": ctx.get("sha") or ctx.get("commit"),
                "repo": ctx.get("repo"),
            }.items()
            if v not in (None, [], "")
        }

    cb_statuses: list[dict[str, Any]] = []
    for e in sibling_entries:
        rec_summary: dict[str, Any] = {
            "callback_id": e.get("callback_id"),
            "kind": e.get("kind"),
            "status": e.get("status"),
        }
        for opt in ("mode", "adapter", "target", "draft_id", "relay_id", "receipt_id", "external_ref", "blocked_by"):
            if e.get(opt) is not None:
                rec_summary[opt] = e[opt]
        cb_statuses.append(rec_summary)

    archive_id = f"ar-{hashlib.sha256(idem.encode('utf-8')).hexdigest()[:12]}"
    return {
        "archive_id": archive_id,
        "idempotency_key": idem,
        "at": ts,
        "event": event_name,
        "callback_id": cb_id,
        "work_item_id": item_id,
        "work_item_number": nums.get("number"),
        "work_item_full_number": nums.get("full_number"),
        "work_item_alias": item_alias,
        "work_item_label": wi_label,
        "title": title,
        "source": source,
        "ref": ref,
        "requester": requester,
        "project": project,
        "summary": summary,
        "verification": verification,
        "parent": parent_info,
        "links": links,
        "callbacks": cb_statuses,
    }


def _dispatch_notify(
    sr: Path,
    *,
    cb: dict[str, Any],
    eff_mode: str,
    event_name: str,
    idem: str,
    ts: str,
    item: dict[str, Any],
    parent_rec: dict[str, Any] | None,
    adapter_name: str,
    target_kind: str,
    target_val: str,
    title: str,
    body: str,
    trust_zone: str,
    mentions: list[Any],
    channel_origin: dict[str, Any] | None,
    hitl_type: str | None = None,
    draft_meta: dict[str, Any] | None = None,
    media: list[dict[str, Any]] | None = None,
    status_check: dict[str, Any] | None = None,
    handler: Any = None,
    handoff_cfg: dict[str, Any] | None = None,
    delivery_cfg: dict[str, Any] | None = None,
    loome_root: Path | None = None,
    sender: Any = None,
    context: dict[str, Any] | None = None,
    now_dt: dt.datetime | None = None,
) -> dict[str, Any]:
    """Dispatch one notify destination in `draft` or `auto` mode while enforcing G1, G2, and G4."""
    wi_id = item.get("_id") or item.get("id")
    cb_id = cb["id"]
    repos = item.get("repos") or []
    cb_cfg = (delivery_cfg or {}).get("callbacks") if isinstance((delivery_cfg or {}).get("callbacks"), dict) else {}
    h_cfg = handoff_cfg if isinstance(handoff_cfg, dict) else {}
    relay_adapters = h_cfg.get("relay_adapters") if isinstance(h_cfg.get("relay_adapters"), list) else []
    relay_on_no_live_client = bool(cb_cfg.get("relay_on_no_live_client") or h_cfg.get("relay_fallback"))

    def _base_entry(status_val: str) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "at": ts,
            "idempotency_key": idem,
            "event": event_name,
            "callback_id": cb_id,
            "kind": "notify",
            "mode": eff_mode,
            "work_item_id": wi_id,
            "parent_id": parent_rec["id"] if parent_rec else None,
            "status": status_val,
            "adapter": adapter_name,
            "target_kind": target_kind,
            "target": target_val,
        }
        if status_check is not None:
            entry["status_check"] = status_check
        if cb.get("gate"):
            entry["gate"] = cb["gate"]
        return entry

    if eff_mode == "draft" or cb.get("adapter"):
        draft_res = handoff_drafts.create_draft(
            sr,
            adapter=adapter_name,
            target_kind=target_kind,
            target=target_val,
            body=body,
            title=title,
            trust_zone=trust_zone,
            mention=mentions,
            metadata=draft_meta,
            media=media,
            work_item_id=wi_id,
            callback_id=cb_id,
            event_name=event_name,
            hitl_type=hitl_type,
            channel_origin=channel_origin,
            idempotency_key=idem,
            handoff_cfg=handoff_cfg,
            repos=repos,
            by="callback",
            now_dt=now_dt,
        )
        auto_info: dict[str, Any] = {}
        if draft_res.get("suppressed"):
            st = "suppressed"
        elif draft_res.get("already_sent"):
            st = "already_sent"
        elif draft_res.get("status") == "queued":
            st = "queued"
            if draft_res.get("relay_id"):
                auto_info["relay_id"] = draft_res["relay_id"]
        elif eff_mode == "auto":
            auto_info = _try_auto_deliver_draft(
                sr,
                draft_res,
                adapter_name=adapter_name,
                handler=handler,
                sender=sender,
                context=context,
                handoff_cfg=handoff_cfg,
                delivery_mode=cb.get("delivery"),
                repos=repos,
                loome_root=loome_root,
                now_dt=now_dt,
            )
            st = auto_info["status"]
            if (
                auto_info.get("auto_deliver_deferred") == "no_live_client"
                and cb.get("delivery") != "local"
                and (adapter_name in relay_adapters or relay_on_no_live_client or cb.get("delivery") == "relay")
            ):
                relay_item = callback_relay.enqueue(
                    sr,
                    adapter=adapter_name,
                    target_kind=target_kind,
                    target=target_val,
                    title=title,
                    body=body,
                    mentions=mentions,
                    trust_zone=trust_zone,
                    channel_origin=channel_origin,
                    work_item_id=wi_id,
                    draft_id=draft_res.get("id"),
                    event_name=event_name,
                    callback_id=cb_id,
                    mode="auto",
                    confirmed_by="policy:auto",
                    idempotency_key=idem,
                    metadata=draft_meta,
                    media=media,
                    repos=repos,
                    handoff_cfg=handoff_cfg,
                    now_dt=now_dt,
                )
                is_sent = bool(relay_item.get("already_sent") or relay_item.get("status") == "sent")
                if is_sent:
                    rec_info = relay_item.get("receipt") if isinstance(relay_item.get("receipt"), dict) else {}
                    if draft_res.get("id"):
                        handoff_drafts.record_external_receipt(
                            sr,
                            adapter=adapter_name,
                            target_kind=target_kind,
                            target=target_val,
                            trust_zone=trust_zone,
                            payload_sha256=draft_res.get("payload_sha256") or "",
                            idempotency_key=idem,
                            by=str(rec_info.get("by") or "relay"),
                            draft_id=draft_res.get("id"),
                            work_item_id=wi_id,
                            callback_id=cb_id,
                            event_name=event_name,
                            external_ref=rec_info.get("external_ref"),
                            relay_id=relay_item.get("relay_id"),
                            now_dt=now_dt,
                        )
                    entry = _base_entry("already_sent")
                    entry["draft_id"] = draft_res.get("id")
                    entry["payload_sha256"] = draft_res.get("payload_sha256")
                    entry["relay_id"] = relay_item.get("relay_id")
                    if rec_info.get("receipt_id"):
                        entry["receipt_id"] = rec_info["receipt_id"]
                    return entry
                if draft_res.get("id") and relay_item.get("relay_id"):
                    handoff_drafts.mark_draft_queued(
                        sr,
                        draft_res["id"],
                        relay_id=relay_item["relay_id"],
                        confirmed_by="policy:auto",
                        now_dt=now_dt,
                    )
                entry = _base_entry("queued")
                entry["draft_id"] = draft_res.get("id")
                entry["payload_sha256"] = draft_res.get("payload_sha256")
                entry["relay_id"] = relay_item.get("relay_id")
                return entry
        else:
            st = "drafted"

        entry = _base_entry(st)
        entry["draft_id"] = draft_res.get("id")
        entry["payload_sha256"] = draft_res.get("payload_sha256")
        for k in (
            "auto_delivered",
            "receipt_id",
            "external_ref",
            "relay_id",
            "auto_deliver_blocked",
            "auto_deliver_deferred",
            "auto_deliver_reason",
        ):
            if k in auto_info and auto_info[k] is not None:
                entry[k] = auto_info[k]
        return entry

    # Built-in origin notify in auto mode: enforce G4, G1, public_oss guard, and G2.
    prior_receipt = handoff_drafts.find_sent_receipt(sr, idem)
    if prior_receipt is not None:
        entry = _base_entry("already_sent")
        entry["receipt_id"] = prior_receipt.get("receipt_id")
        return entry

    sup_keys = {idem}
    if wi_id and cb_id:
        sup_keys.add(f"{wi_id}:{cb_id}:{adapter_name}:{target_val}")
    if handoff_drafts.find_active_suppression(sr, sup_keys, now_dt=now_dt) is not None:
        return _base_entry("suppressed")

    prior_relay = callback_relay.find_by_idempotency_key(sr, idem)
    if prior_relay is not None:
        if prior_relay.get("status") == "sent":
            entry = _base_entry("already_sent")
            entry["relay_id"] = prior_relay.get("relay_id")
            return entry
        entry = _base_entry("queued")
        entry["relay_id"] = prior_relay.get("relay_id")
        entry["payload_sha256"] = prior_relay.get("payload_sha256")
        return entry

    norm_repos = [r.strip() for r in repos if isinstance(r, str) and r.strip()]
    norm_media = handoff_drafts._normalize_media_descriptors(media)
    combined = handoff_drafts.combined_g1_text(title, body, mentions, draft_meta, norm_media)
    g1 = handoff_drafts.scan_trust_zone(combined, trust_zone, handoff_cfg=handoff_cfg, repos=norm_repos)
    if trust_zone == "public_oss" and norm_media:
        g1["clean"] = False
        if "public_oss_media_forbidden" not in g1["findings"]:
            g1["findings"].append("public_oss_media_forbidden")
    g2 = handoff_drafts.check_allowlist(
        adapter_name, target_kind, target_val, handoff_cfg=handoff_cfg, channel_origin=channel_origin,
        trust_zone=trust_zone,
    )
    if not g1["clean"] or trust_zone == "public_oss" or not g2["allowed"]:
        draft_res = handoff_drafts.create_draft(
            sr,
            adapter=adapter_name,
            target_kind=target_kind,
            target=target_val,
            body=body,
            title=title,
            trust_zone=trust_zone,
            mention=mentions,
            metadata=draft_meta,
            media=media,
            work_item_id=wi_id,
            callback_id=cb_id,
            event_name=event_name,
            hitl_type=hitl_type,
            channel_origin=channel_origin,
            idempotency_key=idem,
            handoff_cfg=handoff_cfg,
            repos=repos,
            by="callback",
            now_dt=now_dt,
        )
        entry = _base_entry("blocked")
        entry["blocked_by"] = "g1" if not g1["clean"] else ("public_oss" if trust_zone == "public_oss" else "g2")
        entry["g1_scan"] = g1
        entry["g2_allowlist"] = g2
        entry["draft_id"] = draft_res.get("id")
        entry["payload_sha256"] = draft_res.get("payload_sha256")
        return entry

    delivery_mode = cb.get("delivery")
    local_adapters = cb_cfg.get("local_send_adapters") if isinstance(cb_cfg.get("local_send_adapters"), list) else []
    send_fn = None
    if delivery_mode != "relay":
        send_fn = _resolve_auto_sender(
            adapter_name, handler=handler, sender=sender, context=context, loome_root=loome_root,
        )
        if send_fn is None and adapter_name in local_adapters:
            try:
                send_fn = handoff_drafts.load_sender(loome_root or LOOME_ROOT, adapter_name)
            except handoff_drafts.HandoffError as exc:
                if exc.code != "adapter_missing":
                    raise
                send_fn = None

    def _create_origin_fallback_draft() -> dict[str, Any]:
        return handoff_drafts.create_draft(
            sr,
            adapter=adapter_name,
            target_kind=target_kind,
            target=target_val,
            body=body,
            title=title,
            trust_zone=trust_zone,
            mention=mentions,
            metadata=draft_meta,
            media=media,
            work_item_id=wi_id,
            callback_id=cb_id,
            event_name=event_name,
            hitl_type=hitl_type,
            channel_origin=channel_origin,
            idempotency_key=idem,
            handoff_cfg=handoff_cfg,
            repos=repos,
            by="callback",
            now_dt=now_dt,
        )

    if send_fn is not None:
        draft_shape: dict[str, Any] = {
            "adapter": adapter_name,
            "target_kind": target_kind,
            "target": target_val,
            "title": title,
            "body": body,
            "mention": mentions,
            "trust_zone": trust_zone,
            "idempotency_key": idem,
            "work_item_id": wi_id,
            "callback_id": cb_id,
            "event_name": event_name,
            "channel_origin": channel_origin,
        }
        if draft_meta:
            draft_shape["metadata"] = draft_meta
        if norm_media:
            draft_shape["media"] = norm_media
        sha = handoff_drafts.payload_hash(draft_shape)
        send_exc: Exception | None = None
        try:
            send_res = handoff_drafts._call_sender(send_fn, draft_shape, dry_run=False, state_root=sr)
        except handoff_drafts.HandoffError as exc:
            if exc.code not in ("adapter_missing", "client_missing") or delivery_mode == "local":
                send_exc = exc
        except Exception as exc:  # noqa: BLE001 - degrade cleanly so archive/sync never abort
            send_exc = exc
        else:
            ext_ref = send_res.get("external_ref") if isinstance(send_res, dict) else None
            rec_res = handoff_drafts.record_external_receipt(
                sr,
                adapter=adapter_name,
                target_kind=target_kind,
                target=target_val,
                trust_zone=trust_zone,
                payload_sha256=sha,
                idempotency_key=idem,
                by="policy:auto",
                work_item_id=wi_id,
                callback_id=cb_id,
                event_name=event_name,
                external_ref=str(ext_ref) if ext_ref is not None else None,
                now_dt=now_dt,
            )
            entry = _base_entry("executed")
            entry["receipt_id"] = rec_res["receipt"]["receipt_id"]
            entry["external_ref"] = rec_res["receipt"].get("external_ref")
            entry["payload_sha256"] = sha
            return entry

        if send_exc is not None:
            draft_res = _create_origin_fallback_draft()
            err_code = send_exc.code if isinstance(send_exc, handoff_drafts.HandoffError) else "send_failed"
            entry = _base_entry("drafted")
            entry["draft_id"] = draft_res.get("id")
            entry["payload_sha256"] = draft_res.get("payload_sha256")
            if err_code in ("trust_zone_violation", "target_not_allowed"):
                entry["auto_deliver_blocked"] = err_code
            else:
                entry["auto_deliver_deferred"] = err_code or "send_failed"
            entry["auto_deliver_reason"] = str(send_exc)
            return entry

    if delivery_mode == "local":
        draft_res = _create_origin_fallback_draft()
        entry = _base_entry("drafted")
        entry["draft_id"] = draft_res.get("id")
        entry["payload_sha256"] = draft_res.get("payload_sha256")
        entry["auto_deliver_deferred"] = "no_live_client"
        entry["auto_deliver_reason"] = f"delivery='local' configured for {adapter_name!r} with no live local sender"
        return entry

    relay_item = callback_relay.enqueue(
        sr,
        adapter=adapter_name,
        target_kind=target_kind,
        target=target_val,
        title=title,
        body=body,
        mentions=mentions,
        trust_zone=trust_zone,
        channel_origin=channel_origin,
        work_item_id=wi_id,
        event_name=event_name,
        callback_id=cb_id,
        mode="auto",
        confirmed_by="policy:auto",
        idempotency_key=idem,
        metadata=draft_meta,
        media=media,
        repos=repos,
        handoff_cfg=handoff_cfg,
        now_dt=now_dt,
    )
    is_sent = bool(relay_item.get("already_sent") or relay_item.get("status") == "sent")
    entry = _base_entry("already_sent" if is_sent else "queued")
    entry["relay_id"] = relay_item.get("relay_id")
    entry["payload_sha256"] = relay_item.get("payload_sha256")
    if is_sent:
        rec_info = relay_item.get("receipt") if isinstance(relay_item.get("receipt"), dict) else {}
        if rec_info.get("receipt_id"):
            entry["receipt_id"] = rec_info["receipt_id"]
    return entry


def emit_event(
    conf,
    db,
    state_root: Path | None,
    event_name: str,
    *,
    work_item: dict[str, Any] | None = None,
    parent_rec: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
    loome_root: Path | None = None,
    now_dt: dt.datetime | None = None,
    only_callback_ids: set[str] | None = None,
    force_draft: bool = False,
    sender: Any = None,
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
    payload_ctx = _clean_payload_context(context)

    target_items: list[dict[str, Any]] = []
    if work_item is not None:
        target_items = [_merge_feedback_view(db, work_item)]
    elif parent_rec is not None:
        target_items = _related_work_items_for_parent(db, parent_rec)

    ts = _iso_now(now_dt)
    fired: list[dict[str, Any]] = []

    with _callbacks_lock(sr):
        existing_keys = {
            e.get("idempotency_key")
            for e in _read_outbox_unlocked(sr)
            if e.get("status") in ("executed", "drafted", "sent", "queued", "blocked", "suppressed", "already_sent")
        }

        work_pairs: list[tuple[dict[str, Any] | None, list[dict[str, Any]]]] = []
        if target_items:
            for item in target_items:
                explicit = _safe_validate_callbacks(item.get("callbacks"))
                explicit_ids = {c["id"] for c in explicit}
                defaults = [
                    c for c in default_callbacks_for(item, delivery_cfg, loome_root=loome_root, state_root=sr, db=db)
                    if c["id"] not in explicit_ids
                ]
                work_pairs.append((item, explicit + defaults))
        elif parent_rec is not None:
            work_pairs.append((None, [
                {"id": "cb-builtin-unblock", "on": ["work_item.released", "work_item.completed"], "kind": "unblock"},
                {
                    "id": "cb-builtin-loop",
                    "on": ["work_item.merged", "work_item.released", "work_item.completed"],
                    "kind": "loop",
                    "actions": ["promote_decisions_preview", "checks_sync_hint"],
                },
                {
                    "id": "cb-builtin-owner-archive",
                    "on": list(ARCHIVE_DEFAULT_EVENTS),
                    "kind": "archive",
                },
            ]))

        for item, cbs in work_pairs:
            subject_id = (
                (item.get("_id") or item.get("id")) if item is not None
                else (parent_rec["id"] if parent_rec else "unknown")
            )
            scope_id = (
                f"{parent_rec['id']}:{subject_id}"
                if (parent_rec is not None and item is not None and parent_rec.get("id") != subject_id)
                else subject_id
            )
            subject_ids = list(dict.fromkeys(s for s in [
                (item.get("_id") or item.get("id")) if item else None,
                parent_rec["id"] if parent_rec else None,
            ] if s))

            ordered_cbs = [c for c in cbs if c.get("kind") != "archive"] + [c for c in cbs if c.get("kind") == "archive"]
            item_fired: list[dict[str, Any]] = []

            for cb in ordered_cbs:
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
                        "work_item_id": (item.get("_id") or item.get("id")) if item else None,
                        "parent_id": parent_rec["id"] if parent_rec else None,
                        "status": "executed",
                        "unblocked": unblocked,
                    }
                    _append_outbox_unlocked(sr, entry)
                    existing_keys.add(idem)
                    fired.append(entry)
                    item_fired.append(entry)

                elif kind == "loop":
                    idem = f"{event_name}:{scope_id}:{cb_id}"
                    if idem in existing_keys:
                        continue
                    loop_res = _run_loop_actions(db, cb.get("actions") or [], item, parent_rec, event_name)
                    entry = {
                        "at": ts,
                        "idempotency_key": idem,
                        "event": event_name,
                        "callback_id": cb_id,
                        "kind": "loop",
                        "work_item_id": (item.get("_id") or item.get("id")) if item else None,
                        "parent_id": parent_rec["id"] if parent_rec else None,
                        "status": "executed",
                        "result": loop_res,
                    }
                    _append_outbox_unlocked(sr, entry)
                    existing_keys.add(idem)
                    fired.append(entry)
                    item_fired.append(entry)

                elif kind == "notify" and item is not None:
                    if cb.get("adapter"):
                        adapter_name = cb["adapter"]
                        handler = load_callback_handler(adapter_name, loome_root=loome_root)
                        prepare_fn = getattr(handler, "prepare_completion", None) if handler is not None else None
                        if not callable(prepare_fn):
                            continue
                        payload = build_completion_payload(event_name, item, parent_rec, payload_ctx, state_root=sr)
                        prepared = _call_prepare_completion(
                            prepare_fn,
                            payload,
                            callback=cb,
                            item=item,
                            parent_rec=parent_rec,
                            context=payload_ctx,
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
                        eff_mode = resolve_callback_mode(
                            cb, item, delivery_cfg, adapter_name=adapter_name,
                            loome_root=loome_root, force_draft=force_draft,
                        )
                        trust_zone = prepared.get("trust_zone") or cb.get("trust_zone") or "internal_git"
                        outbound_media = [] if trust_zone == "public_oss" else (payload.get("media") or [])
                        status_check = prepared.get("status_check") if isinstance(prepared.get("status_check"), dict) else {}
                        norm_cp = prepared.get("completion_payload") if isinstance(prepared.get("completion_payload"), dict) else {}
                        draft_meta: dict[str, Any] = {
                            "mode": eff_mode,
                            "target_meta": prepared.get("target_meta") or cb.get("target_meta") or {},
                            "status_check": status_check,
                            "completion_payload": {
                                "event": norm_cp.get("event", payload["event"]),
                                "summary": norm_cp.get("summary", payload["summary"]),
                                "verification": norm_cp.get("verification", payload["verification"]),
                                "links": norm_cp.get("links", payload["links"]),
                            },
                        }
                        verified_origin = _verified_issue_origin(
                            item, adapter_name, target_kind, target_val, loome_root=loome_root,
                        )
                        entry = _dispatch_notify(
                            sr,
                            cb=cb,
                            eff_mode=eff_mode,
                            event_name=event_name,
                            idem=idem,
                            ts=ts,
                            item=item,
                            parent_rec=parent_rec,
                            adapter_name=adapter_name,
                            target_kind=target_kind,
                            target_val=target_val,
                            title=prepared.get("title") or "",
                            body=prepared["body"],
                            trust_zone=trust_zone,
                            mentions=prepared.get("mention") if cb.get("mention", True) else [],
                            channel_origin=verified_origin,
                            draft_meta=draft_meta,
                            media=outbound_media or None,
                            status_check=status_check,
                            handler=handler,
                            handoff_cfg=handoff_cfg,
                            delivery_cfg=delivery_cfg,
                            loome_root=loome_root,
                            sender=sender,
                            context=context,
                            now_dt=now_dt,
                        )
                        _append_outbox_unlocked(sr, entry)
                        existing_keys.add(idem)
                        fired.append(entry)
                        item_fired.append(entry)
                        continue

                    destinations = _collect_origin_targets(
                        item, cb.get("target") or "origin", delivery_cfg, sr, now_dt,
                    )
                    title, body = _render_notify_body(
                        event_name, item, parent_rec, payload_ctx, template=cb.get("template"),
                    )
                    origin_tz = cb.get("trust_zone") or "internal_im"
                    origin_payload = build_completion_payload(event_name, item, parent_rec, payload_ctx, state_root=sr)
                    origin_media = [] if origin_tz == "public_oss" else (origin_payload.get("media") or [])
                    for dest in destinations:
                        idem = f"{event_name}:{scope_id}:{cb_id}:{dest['adapter']}:{dest['target']}"
                        if idem in existing_keys:
                            continue
                        eff_mode = resolve_callback_mode(
                            cb, item, delivery_cfg, adapter_name=dest["adapter"],
                            loome_root=loome_root, force_draft=force_draft,
                        )
                        entry = _dispatch_notify(
                            sr,
                            cb=cb,
                            eff_mode=eff_mode,
                            event_name=event_name,
                            idem=idem,
                            ts=ts,
                            item=item,
                            parent_rec=parent_rec,
                            adapter_name=dest["adapter"],
                            target_kind=dest["target_kind"],
                            target_val=dest["target"],
                            title=title,
                            body=body,
                            trust_zone=origin_tz,
                            mentions=dest["mentions"] if cb.get("mention", True) else [],
                            channel_origin=dest.get("channel_origin"),
                            hitl_type=dest.get("hitl_type"),
                            draft_meta=None,
                            media=origin_media or None,
                            handoff_cfg=handoff_cfg,
                            delivery_cfg=delivery_cfg,
                            loome_root=loome_root,
                            sender=sender,
                            context=context,
                            now_dt=now_dt,
                        )
                        _append_outbox_unlocked(sr, entry)
                        existing_keys.add(idem)
                        fired.append(entry)
                        item_fired.append(entry)

                elif kind == "archive":
                    idem = f"{event_name}:{scope_id}:{cb_id}"
                    if idem in existing_keys:
                        continue
                    archive_rec = _build_archive_entry(
                        event_name, cb_id, idem, ts, item, parent_rec, payload_ctx, item_fired,
                    )
                    _append_archive_entry(sr, archive_rec)
                    entry = {
                        "at": ts,
                        "idempotency_key": idem,
                        "event": event_name,
                        "callback_id": cb_id,
                        "kind": "archive",
                        "work_item_id": (item.get("_id") or item.get("id")) if item else None,
                        "parent_id": parent_rec["id"] if parent_rec else None,
                        "status": "executed",
                        "archive_id": archive_rec["archive_id"],
                    }
                    _append_outbox_unlocked(sr, entry)
                    existing_keys.add(idem)
                    fired.append(entry)
                    item_fired.append(entry)

    return {"event": event_name, "fired": fired}


def _enrich_archive_callbacks(
    entry: dict[str, Any],
    drafts_by_id: dict[str, dict[str, Any]],
    relays_by_id: dict[str, dict[str, Any]],
    relays_by_draft_id: dict[str, dict[str, Any]],
    sent_by_idem: dict[str, dict[str, Any]],
    sent_by_draft_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Overlay live draft/relay/sent status onto an archive entry's callback summaries."""
    cbs = entry.get("callbacks")
    if not isinstance(cbs, list) or not cbs:
        return entry
    updated: list[dict[str, Any]] = []
    for cb in cbs:
        if not isinstance(cb, dict):
            continue
        cur = dict(cb)
        rid = cur.get("relay_id")
        did = cur.get("draft_id")
        if rid and rid in relays_by_id:
            rel = relays_by_id[rid]
            cur["status"] = rel.get("status") or cur.get("status")
            if rel.get("external_ref"):
                cur["external_ref"] = rel["external_ref"]
            if rel.get("error"):
                cur["error"] = rel["error"]
        elif did and did in relays_by_draft_id:
            rel = relays_by_draft_id[did]
            cur["relay_id"] = rel.get("relay_id")
            cur["status"] = rel.get("status") or cur.get("status")
            if rel.get("external_ref"):
                cur["external_ref"] = rel["external_ref"]
            if rel.get("error"):
                cur["error"] = rel["error"]
        elif did and did in sent_by_draft_id:
            rec = sent_by_draft_id[did]
            cur["status"] = "sent"
            if rec.get("external_ref"):
                cur["external_ref"] = rec["external_ref"]
        elif did and did in drafts_by_id:
            dr = drafts_by_id[did]
            dr_st = dr.get("status")
            if dr_st and not (cur.get("status") == "blocked" and dr_st == "pending"):
                cur["status"] = dr_st
            if dr.get("relay_id"):
                cur["relay_id"] = dr["relay_id"]
                rel = relays_by_id.get(dr["relay_id"])
                if rel:
                    cur["status"] = rel.get("status") or cur["status"]
                    if rel.get("external_ref"):
                        cur["external_ref"] = rel["external_ref"]
            idem = dr.get("idempotency_key")
            if idem and idem in sent_by_idem:
                cur["status"] = "sent"
                if sent_by_idem[idem].get("external_ref"):
                    cur["external_ref"] = sent_by_idem[idem]["external_ref"]
        updated.append(cur)
    return {**entry, "callbacks": updated}


def list_archive(
    state_root: Path,
    *,
    limit: int | None = 50,
    source: str | None = None,
    work_item_id: str | None = None,
) -> list[dict[str, Any]]:
    """Query completed delivery archive entries (newest first) with live callback statuses."""
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0):
        raise CallbackError("--limit must be a positive integer", "usage")
    sr = Path(state_root)
    rows = _read_archive_unlocked(sr)
    if not rows:
        return []
    drafts_by_id = {d["id"]: d for d in handoff_drafts.list_drafts(sr) if d.get("id")}
    all_relays = callback_relay.list_relay(sr, status="all")
    relays_by_id = {r["relay_id"]: r for r in all_relays if r.get("relay_id")}
    relays_by_draft_id = {r["draft_id"]: r for r in all_relays if r.get("draft_id")}
    sent_receipts = handoff_drafts.list_sent_receipts(sr)
    sent_by_idem = {
        r["idempotency_key"]: r
        for r in sent_receipts
        if r.get("idempotency_key")
    }
    sent_by_draft_id = {
        r["draft_id"]: r
        for r in sent_receipts
        if r.get("draft_id")
    }
    filtered: list[dict[str, Any]] = []
    for row in rows:
        if source and row.get("source") != source:
            continue
        if work_item_id and row.get("work_item_id") != work_item_id:
            continue
        filtered.append(
            _enrich_archive_callbacks(
                row, drafts_by_id, relays_by_id, relays_by_draft_id, sent_by_idem, sent_by_draft_id,
            )
        )
    filtered.sort(key=lambda r: (str(r.get("at") or ""), str(r.get("archive_id") or "")), reverse=True)
    if limit is not None:
        filtered = filtered[:limit]
    return filtered


def list_outbox(
    state_root: Path,
    *,
    work_item_id: str | None = None,
    status: str | None = None,
    event_name: str | None = None,
) -> list[dict[str, Any]]:
    entries = _read_outbox_unlocked(Path(state_root))
    out: list[dict[str, Any]] = []
    for e in entries:
        if work_item_id and e.get("work_item_id") != work_item_id:
            continue
        if status and e.get("status") != status:
            continue
        if event_name and e.get("event") != event_name:
            continue
        out.append(e)
    return out


_COMPLETED_WORK_ITEM_STATUSES = ("released", "done")
_COMPLETED_WORK_ITEM_PHASES = ("released", "completed", "merged")
_COMPLETION_EVENTS = frozenset(("work_item.done", "work_item.merged", "work_item.released", "work_item.completed"))


def _completion_state_for_item(db, item: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    """Return `(event_name, parent_rec)` when a work item (or its ancestor) is completed/released."""
    status = item.get("status")
    phase = item.get("phase")
    if phase == "released" or status == "released":
        return "work_item.released", None
    if phase == "completed":
        return "work_item.completed", None
    if phase == "merged":
        return "work_item.merged", None
    if status == "done":
        return "work_item.done", None
    if status not in ("in_progress", "verifying"):
        return None, None

    # Walk upward through `parent` links (cycle-safe) to detect completion on an enclosing work item.
    visited: set[str] = set()
    cur_id = item.get("_id") or item.get("id")
    if isinstance(cur_id, str):
        visited.add(cur_id)
    parent_id = item.get("parent")
    while isinstance(parent_id, str) and parent_id and parent_id not in visited:
        visited.add(parent_id)
        try:
            p_rec = db.get(parent_id)
        except DataError:
            break
        if p_rec.get("kind") != "work_item":
            break
        p_data = p_rec.get("data") or {}
        p_phase = p_data.get("phase")
        p_status = p_data.get("status")
        if p_phase == "released" or p_status == "released":
            return "work_item.released", p_rec
        if p_phase == "completed" or p_status == "done":
            return "work_item.completed", p_rec
        if p_phase == "merged":
            return "work_item.merged", p_rec
        parent_id = p_data.get("parent")

    return None, None


def _already_covered_completions(
    state_root: Path,
    work_item_id: str,
    *,
    completion_events: frozenset[str] = _COMPLETION_EVENTS,
) -> tuple[set[tuple[str, str]], set[str]]:
    """Return completion-event coverage for `work_item_id` as `((adapter, callback_id) pairs, adapter-only set)`.

    Only entries for events in `completion_events` count as covering a completion callback so
    earlier non-completion drafts (such as `work_item.mr_ready` or `work_item.test_deployed`)
    never suppress a missing completion callback.
    """
    covered_pairs: set[tuple[str, str]] = set()
    covered_adapters: set[str] = set()
    for e in _read_outbox_unlocked(state_root):
        if (
            e.get("work_item_id") == work_item_id
            and e.get("kind") == "notify"
            and e.get("adapter")
            and e.get("event") in completion_events
            and e.get("status") in ("drafted", "sent", "queued", "executed", "suppressed", "already_sent")
        ):
            ad = str(e["adapter"])
            cb_id = e.get("callback_id")
            if isinstance(cb_id, str) and cb_id:
                covered_pairs.add((ad, cb_id))
            else:
                covered_adapters.add(ad)
    for d in handoff_drafts.list_drafts(state_root, work_item_id=work_item_id):
        if (
            d.get("adapter")
            and d.get("event_name") in completion_events
            and d.get("status") in ("pending", "deferred", "queued", "sent", "rejected")
        ):
            ad = str(d["adapter"])
            cb_id = d.get("callback_id")
            if isinstance(cb_id, str) and cb_id:
                covered_pairs.add((ad, cb_id))
            else:
                covered_adapters.add(ad)
    for r in handoff_drafts.list_sent_receipts(state_root, work_item_id=work_item_id):
        if r.get("adapter") and r.get("event_name") in completion_events:
            ad = str(r["adapter"])
            cb_id = r.get("callback_id")
            if isinstance(cb_id, str) and cb_id:
                covered_pairs.add((ad, cb_id))
            else:
                covered_adapters.add(ad)
    for rel in callback_relay.list_relay(state_root, status="all", work_item_id=work_item_id):
        if rel.get("adapter") and rel.get("event_name") in completion_events:
            ad = str(rel["adapter"])
            cb_id = rel.get("callback_id")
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
    auto_deliver: bool = False,
    sender: Any = None,
    context: dict[str, Any] | None = None,
    loome_root: Path | None = None,
    now_dt: dt.datetime | None = None,
) -> dict[str, Any]:
    """Inventory, draft, or auto-deliver completion callbacks for previously completed external items.

    Platform-agnostic: discovers source adapters via `adapter_default_callbacks()` and
    `load_callback_handler()`. Dry-run by default; `--draft` creates reviewable drafts only;
    `--apply` / `--auto-deliver` respects each callback's `mode` (`"auto"` attempts G1+G2-gated
    auto-delivery and also flushes previously deferred `mode="auto"` pending drafts).
    """
    if state_root is None:
        raise CallbackError("no state root found (set LOOME_STATE_ROOT or install loome)", "usage")
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0):
        raise CallbackError("--limit must be a positive integer", "usage")

    sr = Path(state_root)
    delivery_cfg = getattr(conf, "delivery", None) if conf is not None else {}
    if not isinstance(delivery_cfg, dict):
        delivery_cfg = {}
    handoff_cfg = delivery_cfg.get("handoff") if isinstance(delivery_cfg.get("handoff"), dict) else {}
    project = getattr(conf, "project", None) if conf is not None else None

    import work_items as work_items_mod
    q = work_items_mod.WorkItems(db, project, None, delivery_cfg=delivery_cfg)
    all_items = [_merge_feedback_view(db, it) for it in q.all()]
    src_filter = set(sources) if sources else None

    missing: list[dict[str, Any]] = []
    drafted: list[dict[str, Any]] = []
    delivered: list[dict[str, Any]] = []
    already_covered: list[dict[str, Any]] = []
    ts = _iso_now(now_dt)

    for item in all_items:
        if src_filter is not None and item.get("source") not in src_filter:
            continue
        event_name, parent_rec = _completion_state_for_item(db, item)
        if event_name is None:
            continue

        explicit = _safe_validate_callbacks(item.get("callbacks"))
        explicit_ids = {c["id"] for c in explicit}
        defaults = [
            c for c in default_callbacks_for(item, delivery_cfg, loome_root=loome_root, db=db)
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
            flushed_any = False
            if create_drafts and auto_deliver:
                allowed_adapters = {c["adapter"] for c in adapter_cbs}
                cb_modes_by_id = {(c["adapter"], c["id"]): (c.get("mode") or "draft") for c in adapter_cbs}
                cb_deliveries_by_id = {(c["adapter"], c["id"]): c.get("delivery") for c in adapter_cbs}
                for pending_draft in handoff_drafts.list_drafts(sr, status="pending", work_item_id=item_id):
                    if limit is not None and (len(drafted) + len(delivered)) >= limit:
                        break
                    d_meta = pending_draft.get("metadata") if isinstance(pending_draft.get("metadata"), dict) else {}
                    ad_name = pending_draft.get("adapter")
                    if (
                        pending_draft.get("event_name") not in _COMPLETION_EVENTS
                        or ad_name not in allowed_adapters
                        or d_meta.get("mode") != "auto"
                    ):
                        continue
                    if _configured_adapter_mode(delivery_cfg, ad_name, item_source=item.get("source")) == "draft":
                        continue
                    cb_id = pending_draft.get("callback_id")
                    if (
                        isinstance(cb_id, str)
                        and (ad_name, cb_id) in cb_modes_by_id
                        and cb_modes_by_id[(ad_name, cb_id)] != "auto"
                    ):
                        continue
                    handler = load_callback_handler(ad_name, loome_root=loome_root)
                    delivery_mode = cb_deliveries_by_id.get((ad_name, cb_id)) if isinstance(cb_id, str) else None
                    auto_info = _try_auto_deliver_draft(
                        sr,
                        pending_draft,
                        adapter_name=ad_name,
                        handler=handler,
                        sender=sender,
                        context=context,
                        handoff_cfg=handoff_cfg,
                        delivery_mode=delivery_mode,
                        repos=item.get("repos") or [],
                        loome_root=loome_root,
                        now_dt=now_dt,
                    )
                    if auto_info.get("status") in ("sent", "queued"):
                        st = auto_info["status"]
                        flushed_any = True
                        with _callbacks_lock(sr):
                            outbox_rec: dict[str, Any] = {
                                "at": ts,
                                "idempotency_key": pending_draft.get("idempotency_key") or f"draft:{pending_draft['id']}",
                                "event": pending_draft.get("event_name") or event_name,
                                "callback_id": pending_draft.get("callback_id"),
                                "kind": "notify",
                                "mode": "auto",
                                "work_item_id": item_id,
                                "parent_id": parent_rec["id"] if parent_rec else None,
                                "status": st,
                                "adapter": ad_name,
                                "target_kind": pending_draft.get("target_kind"),
                                "target": pending_draft.get("target"),
                                "draft_id": pending_draft["id"],
                                "payload_sha256": pending_draft.get("payload_sha256"),
                                "auto_delivered": st == "sent",
                                "receipt_id": auto_info.get("receipt_id"),
                                "external_ref": auto_info.get("external_ref"),
                            }
                            if auto_info.get("relay_id"):
                                outbox_rec["relay_id"] = auto_info["relay_id"]
                            _append_outbox_unlocked(sr, outbox_rec)
                        deliv_rec: dict[str, Any] = {
                            **item.get("_numbers", {}),
                            "id": item_id,
                            "alias": item.get("_alias") or item.get("alias"),
                            "source": item.get("source"),
                            "ref": item.get("ref"),
                            "event": pending_draft.get("event_name") or event_name,
                            "adapter": ad_name,
                            "target": pending_draft.get("target"),
                            "status": st,
                            "mode": "auto",
                            "draft_id": pending_draft["id"],
                            "payload_sha256": pending_draft.get("payload_sha256"),
                            "auto_delivered": st == "sent",
                            "receipt_id": auto_info.get("receipt_id"),
                            "external_ref": auto_info.get("external_ref"),
                            "flushed_pending": True,
                        }
                        if auto_info.get("relay_id"):
                            deliv_rec["relay_id"] = auto_info["relay_id"]
                        delivered.append(deliv_rec)
            if not flushed_any:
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
            if limit is not None and (len(drafted) + len(delivered)) >= limit:
                break
            continue

        backfill_ctx: dict[str, Any] = dict(context) if isinstance(context, dict) else {}
        backfill_ctx["backfill"] = True
        if parent_rec is not None:
            p_data = parent_rec.get("data") or {}
            phase_hist = p_data.get("phase_history") or []
            evidences = [h["evidence"] for h in phase_hist if isinstance(h, dict) and h.get("evidence")]
            if evidences and "verification" not in backfill_ctx:
                backfill_ctx["verification"] = evidences

        clean_ctx = _clean_payload_context(backfill_ctx)
        payload = build_completion_payload(event_name, item, parent_rec, clean_ctx, state_root=sr)
        selected_cb_ids: set[str] = set()

        for cb in pending_cbs:
            if limit is not None and len(missing) >= limit:
                break
            adapter_name = cb["adapter"]
            handler = load_callback_handler(adapter_name, loome_root=loome_root)
            prepare_fn = getattr(handler, "prepare_completion", None) if handler is not None else None
            if not callable(prepare_fn):
                continue
            prepared = _call_prepare_completion(
                prepare_fn, payload, callback=cb, item=item, parent_rec=parent_rec, context=clean_ctx,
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
                "parent_id": parent_rec["id"] if parent_rec else None,
                "adapter": adapter_name,
                "mode": cb.get("mode") or "draft",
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

        if create_drafts and selected_cb_ids and (limit is None or (len(drafted) + len(delivered)) < limit):
            res = emit_event(
                conf, db, sr, event_name,
                work_item=item,
                parent_rec=parent_rec,
                context=backfill_ctx,
                loome_root=loome_root,
                now_dt=now_dt,
                only_callback_ids=selected_cb_ids,
                force_draft=(not auto_deliver),
                sender=sender,
            )
            for fired_entry in res.get("fired") or []:
                if fired_entry.get("kind") == "notify" and fired_entry.get("adapter"):
                    rec_out: dict[str, Any] = {
                        **item.get("_numbers", {}),
                        "id": item_id,
                        "alias": item.get("_alias") or item.get("alias"),
                        "source": item.get("source"),
                        "ref": item.get("ref"),
                        "event": event_name,
                        "adapter": fired_entry["adapter"],
                        "mode": fired_entry.get("mode") or "draft",
                        "target": fired_entry.get("target"),
                        "status": fired_entry.get("status"),
                        "draft_id": fired_entry.get("draft_id"),
                        "payload_sha256": fired_entry.get("payload_sha256"),
                        "status_check": fired_entry.get("status_check"),
                    }
                    for k in (
                        "auto_delivered",
                        "receipt_id",
                        "external_ref",
                        "relay_id",
                        "auto_deliver_blocked",
                        "auto_deliver_deferred",
                        "auto_deliver_reason",
                    ):
                        if k in fired_entry:
                            rec_out[k] = fired_entry[k]
                    if fired_entry.get("status") in ("sent", "queued"):
                        delivered.append(rec_out)
                    else:
                        drafted.append(rec_out)

        if limit is not None and len(missing) >= limit:
            break

    return {
        "dry_run": not create_drafts,
        "missing_count": len(missing),
        "drafted_count": len(drafted),
        "delivered_count": len(delivered),
        "already_covered_count": len(already_covered),
        "missing": missing,
        "drafted": drafted,
        "delivered": delivered,
        "already_covered": already_covered,
    }
