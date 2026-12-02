"""HITL items: a private store, outlet dispatch and answer dispatch.

Design: docs/design/autopilot-and-hitl-loop.md section 8; decisions in
docs/decisions/autopilot-and-hitl.md.

Storage (`<state-root>/hitl/`, dir 0700, files 0600, symlinks refused):
- `items.jsonl`: append-only events folded into items. Every event is
  `{"ev", "id", "at", "set": {...}}`; the fold applies the `set` dicts in order.
- `.lock`: serializes appends; `.send.lock` serializes outlet sends (flush/notify).

Outlets are modules loaded by path (no registry, no names in core):
- `adapters/*/handoff/outlet.py` or `adapters/*/notify/outlet.py` declaring `OUTLET = "<name>"`;
- `send(item, config) -> receipt dict` and optionally `reply(origin, text, config) -> dict`;
- optionally `target(item, config) -> {"adapter", "target_kind", "target"} | None`, which
  core checks against the handoff G2 allowlist before sending.
`local` is built in: it only marks an item as visible in `hitl list`.

Handoff invariants on every outlet send: G1 (redaction, plus a scan before send),
G2 (allowlist for declared targets), G3 (skipped only when the owner is the sole
recipient; otherwise `confirmed=True` is required), G4 (one receipt per
(item id, outlet), never re-sent).

Tool-agnostic; Python standard library only.
"""

from __future__ import annotations

from contextlib import contextmanager
import datetime as dt
import fcntl
import importlib.util
import json
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]
if str(LOOME_ROOT) not in sys.path:
    sys.path.insert(0, str(LOOME_ROOT))

from core.handoff import drafts as drafts_mod  # noqa: E402
from core.handoff import routing as routing_mod  # noqa: E402
from core.handoff.drafts import HandoffError  # noqa: E402

signals_mod = drafts_mod.signals_mod

HITL_DIRNAME = "hitl"
ITEMS_FILE = "items.jsonl"
LOCK_FILE = ".lock"
SEND_LOCK_FILE = ".send.lock"
WAKE_REL = ("autopilot", "wake")
URGENCIES = ("blocking", "normal")
STATUSES = ("open", "closed")
POLICY_VERDICTS = ("send", "hold", "drop")
LOCAL_OUTLET = "local"
DO_NOT = "do not"  # default answer of a hard gate at its deadline
POLICY_TIMEOUT = 30
MAX_BODY = 4000
_ID_RE = re.compile(r"^H-[A-Za-z0-9]{4,32}$")
_OUTLET_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_OUTLET_DECL_RE = re.compile(r"^OUTLET\s*=\s*[\"']([a-z][a-z0-9_-]{0,31})[\"']\s*$", re.M)
_HEX_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


class HitlError(HandoffError):
    """HITL failure; a HandoffError so the delivery CLI already renders it."""


# -- paths and private files -------------------------------------------------

def hitl_dir(state_root: Path) -> Path:
    return Path(state_root) / HITL_DIRNAME


def items_path(state_root: Path) -> Path:
    return hitl_dir(state_root) / ITEMS_FILE


def _reject_symlink(path: Path) -> None:
    if path.is_symlink():
        raise HitlError(f"{path}: refusing to traverse or modify symlink", "security")


def _ensure_private_dir(path: Path) -> None:
    _reject_symlink(path)
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


@contextmanager
def _lock(state_root: Path, name: str):
    hdir = hitl_dir(state_root)
    _ensure_private_dir(hdir)
    lock_file = hdir / name
    _reject_symlink(lock_file)
    fd = os.open(str(lock_file), os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _append_event(state_root: Path, event: dict[str, Any]) -> None:
    path = items_path(state_root)
    _reject_symlink(path)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        os.fchmod(fh.fileno(), 0o600)
        fh.write(json.dumps(event, ensure_ascii=False) + "\n")


def _now_iso(now: dt.datetime | None = None) -> str:
    cur = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    return cur.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: Any) -> dt.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=dt.timezone.utc)


# -- G1 redaction ------------------------------------------------------------

def redact(text: Any, limit: int = MAX_BODY) -> str:
    """Layout-preserving redaction of secrets, tokens, emails, phones and home paths."""
    s = str(text or "")
    homes = {str(Path.home()), str(Path.home().resolve())}
    for home in sorted((h for h in homes if h and h != "/"), key=len, reverse=True):
        s = re.sub(re.escape(home) + r"(?=[/'\"\s]|$)", "~", s)
    m = signals_mod
    s = m._HOME_UNIX_RE.sub("~", s)
    s = m._PEM_RE.sub("<private-key>", s)
    s = m._AUTH_HEADER_RE.sub(r"\1<redacted>", s)
    s = m._SECRET_RE.sub(r"\1<redacted>", s)
    s = m._KNOWN_TOKEN_RE.sub("<token>", s)
    s = m._EMAIL_RE.sub("<email>", s)
    s = m._PHONE_RE.sub("<phone>", s)
    s = m._LONG_SECRET_RE.sub(lambda g: g.group(0) if _HEX_SHA_RE.match(g.group(0)) else "<id>", s)
    return s[:limit]


# -- configuration -----------------------------------------------------------

def _local_autopilot_config(state_root: Path) -> dict[str, Any]:
    # TODO(merge): drop this shim once core/workflow/autopilot_config.load is the only reader.
    path = Path(state_root) / "config" / "autopilot.json"
    try:
        if path.is_symlink() or not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def load_config(state_root: Path | None) -> dict[str, Any]:
    """`<state-root>/config/autopilot.json`; empty when absent or unreadable."""
    if state_root is None:
        return {}
    try:
        if importlib.util.find_spec("core.workflow.autopilot_config") is not None:
            from core.workflow import autopilot_config  # type: ignore[attr-defined]
            data = autopilot_config.load(state_root)
            return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 - fall back to the local reader
        pass
    return _local_autopilot_config(Path(state_root))


def configured_outlets(config: dict[str, Any]) -> list[str]:
    raw = config.get("outlets")
    if not isinstance(raw, list):
        return [LOCAL_OUTLET]
    names = [n for n in raw if isinstance(n, str) and _OUTLET_NAME_RE.fullmatch(n)]
    return names or [LOCAL_OUTLET]


# -- store -------------------------------------------------------------------

def _fold(state_root: Path) -> dict[str, dict[str, Any]]:
    path = items_path(state_root)
    _reject_symlink(hitl_dir(state_root))
    _reject_symlink(path)
    items: dict[str, dict[str, Any]] = {}
    if not path.is_file():
        return items
    try:
        with path.open("r", encoding="utf-8") as fh:
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    ev = json.loads(raw)
                except ValueError:
                    continue  # a torn last line is ignored
                if not isinstance(ev, dict) or not isinstance(ev.get("id"), str):
                    continue
                changes = ev.get("set")
                if not isinstance(changes, dict):
                    continue
                if ev.get("ev") == "open":
                    items[ev["id"]] = dict(changes)
                elif ev["id"] in items:
                    items[ev["id"]].update(changes)
                    items[ev["id"]]["updated_at"] = ev.get("at")
    except OSError:
        return {}
    return items


def _validate_id(item_id: Any) -> str:
    if not isinstance(item_id, str) or not _ID_RE.fullmatch(item_id.strip()):
        raise HitlError(f"invalid HITL item id {item_id!r}", "usage")
    return item_id.strip()


def _str_list(value: Any, name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise HitlError(f"{name} must be a list of non-empty strings", "usage")
    return [v.strip() for v in value]


def open_item(
    state_root: Path,
    *,
    hitl_type: str,
    title: str,
    body: str = "",
    choices: list[str] | None = None,
    recommended: str | None = None,
    default: str | None = None,
    deadline: str | None = None,
    urgency: str = "normal",
    origin: dict[str, Any] | None = None,
    gate: str | None = None,
    hard_gate: bool = False,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Record a new open HITL item; `title`, `body` and `choices` are G1-redacted."""
    if hitl_type not in routing_mod.HITL_TYPES:
        raise HitlError(f"unknown hitl_type {hitl_type!r}; expected: {', '.join(routing_mod.HITL_TYPES)}", "usage")
    if not isinstance(title, str) or not title.strip():
        raise HitlError("title must be a non-empty string", "usage")
    if urgency not in URGENCIES:
        raise HitlError(f"urgency must be one of: {', '.join(URGENCIES)}", "usage")
    opts = [redact(c, 200) for c in _str_list(choices, "choices")]
    for name, val in (("recommended", recommended), ("default", default)):
        if val is not None and opts and val not in opts:
            raise HitlError(f"{name} {val!r} is not one of the choices", "usage")
    if deadline is not None and _parse_iso(deadline) is None:
        raise HitlError(f"deadline is not a valid ISO timestamp: {deadline!r}", "usage")
    if origin is not None and not isinstance(origin, dict):
        raise HitlError("origin must be an object", "usage")
    ts = _now_iso(now)
    with _lock(state_root, LOCK_FILE):
        existing = _fold(state_root)
        item_id = f"H-{secrets.token_hex(4)}"
        while item_id in existing:
            item_id = f"H-{secrets.token_hex(4)}"
        item = {
            "id": item_id,
            "hitl_type": hitl_type,
            "title": redact(title.strip(), 300),
            "body": redact(body),
            "choices": opts,
            "recommended": recommended,
            "default": default,
            "deadline": deadline,
            "urgency": urgency,
            "origin": dict(origin or {}),
            "gate": gate,
            "hard_gate": bool(hard_gate),
            "status": "open",
            "close_reason": None,
            "answer": None,
            "answer_text": None,
            "answered_by": None,
            "policy": None,
            "policy_warning": None,
            "sent": {},
            "send_errors": {},
            "queued": False,
            "consumed": False,
            "created_at": ts,
            "updated_at": ts,
        }
        _append_event(state_root, {"ev": "open", "id": item_id, "at": ts, "set": item})
    return item


def get(state_root: Path, item_id: str) -> dict[str, Any]:
    item = _fold(state_root).get(_validate_id(item_id))
    if item is None:
        raise HitlError(f"HITL item {item_id!r} not found", "not_found")
    return item


def list_items(state_root: Path, status: str | None = "open") -> list[dict[str, Any]]:
    """Items oldest first; `status=None` lists all. A missing file is an empty list."""
    if status is not None and status not in STATUSES:
        raise HitlError(f"status must be one of: {', '.join(STATUSES)}", "usage")
    out = [i for i in _fold(state_root).values() if status is None or i.get("status") == status]
    out.sort(key=lambda i: (i.get("created_at") or "", i["id"]))
    return out


def _update(state_root: Path, item_id: str, changes: dict[str, Any], now: dt.datetime | None = None) -> dict[str, Any]:
    with _lock(state_root, LOCK_FILE):
        item = _fold(state_root).get(item_id)
        if item is None:
            raise HitlError(f"HITL item {item_id!r} not found", "not_found")
        ts = _now_iso(now)
        _append_event(state_root, {"ev": "update", "id": item_id, "at": ts, "set": changes})
        return {**item, **changes, "updated_at": ts}


def close_item(
    state_root: Path,
    item_id: str,
    *,
    reason: str,
    answer: str | None = None,
    answer_text: str | None = None,
    by: str | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Close an open item. Re-closing with the same answer returns it unchanged; otherwise an error."""
    item_id = _validate_id(item_id)
    if not isinstance(reason, str) or not reason.strip():
        raise HitlError("close needs a reason", "usage")
    with _lock(state_root, LOCK_FILE):
        item = _fold(state_root).get(item_id)
        if item is None:
            raise HitlError(f"HITL item {item_id!r} not found", "not_found")
        if item.get("status") == "closed":
            if answer is not None and item.get("answer") == answer and item.get("answer_text") == answer_text:
                return item
            raise HitlError(
                f"HITL item {item_id} is already closed ({item.get('close_reason')})"
                + (f" with answer {item.get('answer')!r}" if item.get("answer") is not None else ""),
                "conflict",
            )
        changes = {
            "status": "closed",
            "close_reason": reason.strip(),
            "answer": answer,
            "answer_text": answer_text,
            "answered_by": by,
            "queued": False,
        }
        ts = _now_iso(now)
        _append_event(state_root, {"ev": "close", "id": item_id, "at": ts, "set": changes})
        return {**item, **changes, "updated_at": ts}


def answers_for_run(state_root: Path, run_id: str) -> list[dict[str, Any]]:
    """Closed, answered, not yet consumed items that belong to a run."""
    return [
        i for i in list_items(state_root, status="closed")
        if i.get("answer") is not None and not i.get("consumed")
        and (i.get("origin") or {}).get("kind") == "run" and (i.get("origin") or {}).get("run_id") == run_id
    ]


def mark_consumed(state_root: Path, item_id: str) -> dict[str, Any]:
    item = get(state_root, item_id)
    if item.get("consumed"):
        return item
    return _update(state_root, item["id"], {"consumed": True})


def due_defaults(state_root: Path, now: dt.datetime | None = None) -> list[dict[str, Any]]:
    """Open items past their deadline that have a default; each copy carries `apply` (the value).

    A hard gate always applies "do not"; other items apply `default`, else `recommended`.
    Items without any value to apply stay open.
    """
    cur = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    out = []
    for item in list_items(state_root, status="open"):
        due = _parse_iso(item.get("deadline"))
        if due is None or due > cur:
            continue
        value = DO_NOT if item.get("hard_gate") else (item.get("default") or item.get("recommended"))
        if value is None:
            continue
        out.append({**item, "apply": value})
    return out


# -- outlets -----------------------------------------------------------------

def load_outlet(loome_root: Path, name: str):
    """Load the module declaring `OUTLET = "<name>"` under adapters/*/{handoff,notify}/outlet.py."""
    if not _OUTLET_NAME_RE.fullmatch(name or ""):
        raise HitlError(f"invalid outlet name {name!r}", "usage")
    adapters = Path(loome_root) / "adapters"
    candidates: list[Path] = []
    if adapters.is_dir() and not adapters.is_symlink():
        for pkg in sorted(adapters.iterdir()):
            for port in ("handoff", "notify"):
                candidates.append(pkg / port / "outlet.py")
    for path in candidates:
        if path.is_symlink() or not path.is_file():
            continue
        try:
            declared = _OUTLET_DECL_RE.search(path.read_text(encoding="utf-8"))
        except OSError:
            continue
        if not declared or declared.group(1) != name:
            continue
        spec = importlib.util.spec_from_file_location(f"loome_hitl_outlet_{name}", path)
        if spec is None or spec.loader is None:
            continue
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        if not callable(getattr(mod, "send", None)):
            raise HitlError(f"outlet {name!r} at {path} does not expose callable `send`", "adapter_invalid")
        return mod
    raise HitlError(f"no outlet adapter declares OUTLET = {name!r}", "adapter_missing")


def _route_for(delivery_cfg: dict[str, Any] | None, state_root: Path, item: dict[str, Any]) -> dict[str, Any] | None:
    try:
        return routing_mod.resolve_hitl_route(
            delivery_cfg if isinstance(delivery_cfg, dict) else {}, item["hitl_type"], state_root=state_root,
        )
    except routing_mod.RoutingError:
        return None


def _owner_only(item: dict[str, Any], route: dict[str, Any] | None) -> bool:
    """True when the owner alone receives this item (G3 is then skipped, decided 2026-12-02)."""
    if route is not None:
        return route.get("target_role") == "owner"
    return routing_mod.DEFAULT_ROUTES.get(item["hitl_type"], {}).get("role") == "owner"


def _context(state_root: Path, item: dict[str, Any], ac: dict[str, Any], handoff_cfg: dict[str, Any] | None,
             delivery_cfg: dict[str, Any] | None) -> dict[str, Any]:
    route = _route_for(delivery_cfg, state_root, item)
    return {
        "state_root": str(state_root),
        "autopilot": ac,
        "handoff": handoff_cfg if isinstance(handoff_cfg, dict) else {},
        "route": route,
        "owner_only": _owner_only(item, route),
    }


def _scan_item(item: dict[str, Any], handoff_cfg: dict[str, Any] | None) -> dict[str, Any]:
    text = "\n".join([item.get("title") or "", item.get("body") or "", *item.get("choices", [])])
    return drafts_mod.scan_trust_zone(text, "internal_im", handoff_cfg=handoff_cfg)


def _send_one(item: dict[str, Any], name: str, mod: Any, ctx: dict[str, Any], confirmed: bool) -> dict[str, Any]:
    """Apply G1-G3 and call one outlet; returns a receipt (`ok` false on refusal or failure)."""
    g1 = _scan_item(item, ctx["handoff"])
    if not g1["clean"]:
        return {"ok": False, "outlet": name, "error": "G1 trust-zone violation: " + ", ".join(g1["findings"])}
    target_fn = getattr(mod, "target", None)
    if callable(target_fn):
        tgt = target_fn(item, ctx)
        if isinstance(tgt, dict):
            g2 = drafts_mod.check_allowlist(
                str(tgt.get("adapter") or ""), str(tgt.get("target_kind") or ""), str(tgt.get("target") or ""),
                handoff_cfg=ctx["handoff"], channel_origin=(item.get("origin") or {}).get("channel_origin"),
            )
            if not g2["allowed"]:
                return {"ok": False, "outlet": name, "error": f"G2 target not allowed: {g2['reason']}"}
    if not ctx["owner_only"] and not confirmed:
        return {"ok": False, "outlet": name, "error": "G3 confirmation required: recipient is not the owner alone"}
    try:
        receipt = mod.send(item, ctx)
    except Exception as exc:  # noqa: BLE001 - an outlet failure never aborts the loop
        return {"ok": False, "outlet": name, "error": f"send failed: {exc}"}
    receipt = dict(receipt) if isinstance(receipt, dict) else {"ok": bool(receipt)}
    receipt.setdefault("ok", True)
    receipt["outlet"] = name
    receipt.setdefault("sent_at", _now_iso())
    return receipt


def _deliver(state_root: Path, item_id: str, loome_root: Path, ac: dict[str, Any], handoff_cfg, delivery_cfg,
             confirmed: bool) -> dict[str, Any]:
    """Send one item to every configured outlet that has no receipt yet (G4); update the item."""
    item = get(state_root, item_id)
    ctx = _context(state_root, item, ac, handoff_cfg, delivery_cfg)
    sent = dict(item.get("sent") or {})
    errors: dict[str, str] = {}
    for name in configured_outlets(ac):
        if name in sent:
            continue  # G4: one receipt per (item id, outlet)
        if name == LOCAL_OUTLET:
            sent[name] = {"ok": True, "outlet": name, "visible": True, "sent_at": _now_iso()}
            continue
        try:
            mod = load_outlet(loome_root, name)
        except HitlError as exc:
            errors[name] = str(exc)
            continue
        receipt = _send_one(item, name, mod, ctx, confirmed)
        if receipt.get("ok"):
            sent[name] = receipt
        else:
            errors[name] = str(receipt.get("error") or "send failed")
    pending = [n for n in configured_outlets(ac) if n not in sent]
    return _update(state_root, item_id, {"sent": sent, "send_errors": errors, "queued": bool(pending)})


def run_policy(ac: dict[str, Any], item: dict[str, Any]) -> tuple[str, str | None]:
    """The user's `notify_policy` command: item JSON on stdin, stdout `send|hold|drop`."""
    argv = ac.get("notify_policy")
    if not argv:
        return "send", None
    if not isinstance(argv, list) or not all(isinstance(a, str) and a for a in argv):
        return "send", "notify_policy must be an argv list; sending"
    try:
        proc = subprocess.run(
            argv, input=json.dumps(item, ensure_ascii=False), capture_output=True, text=True, timeout=POLICY_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return "send", f"notify_policy failed ({exc}); sending"
    verdict = (proc.stdout or "").strip().lower()
    if proc.returncode != 0 or verdict not in POLICY_VERDICTS:
        return "send", f"notify_policy exited {proc.returncode} with output {verdict[:40]!r}; sending"
    return verdict, None


def notify(
    state_root: Path,
    item: dict[str, Any] | str,
    *,
    loome_root: Path | None = None,
    handoff_cfg: dict[str, Any] | None = None,
    delivery_cfg: dict[str, Any] | None = None,
    confirmed: bool = False,
) -> dict[str, Any]:
    """Run `notify_policy`, then send a blocking item at once or queue a normal one for `flush`."""
    item_id = item["id"] if isinstance(item, dict) else item
    cur = get(state_root, item_id)
    root = Path(loome_root) if loome_root else LOOME_ROOT
    ac = load_config(state_root)
    warnings: list[str] = []
    if cur.get("status") != "open":
        return {"id": cur["id"], "action": "skipped", "reason": "closed", "warnings": warnings}
    policy = cur.get("policy")
    if policy is None:
        policy, warn = run_policy(ac, cur)
        if warn:
            warnings.append(warn)
        cur = _update(state_root, cur["id"], {"policy": policy, "policy_warning": warn})
    if policy in ("hold", "drop"):
        return {"id": cur["id"], "action": policy, "warnings": warnings}
    if cur.get("urgency") == "blocking":
        done = _deliver(state_root, cur["id"], root, ac, handoff_cfg, delivery_cfg, confirmed)
        return {"id": done["id"], "action": "sent", "sent": sorted(done["sent"]),
                "errors": done["send_errors"], "queued": done["queued"], "warnings": warnings}
    if not cur.get("queued") and not cur.get("sent"):
        cur = _update(state_root, cur["id"], {"queued": True})
    return {"id": cur["id"], "action": "queued", "queued": True, "warnings": warnings}


def flush(
    state_root: Path,
    *,
    loome_root: Path | None = None,
    handoff_cfg: dict[str, Any] | None = None,
    delivery_cfg: dict[str, Any] | None = None,
    confirmed: bool = False,
) -> list[dict[str, Any]]:
    """Send every queued open item together. Writes nothing when nothing is queued."""
    queued = [i for i in list_items(state_root, status="open")
              if i.get("queued") and i.get("policy") in (None, "send")]
    if not queued:
        return []
    root = Path(loome_root) if loome_root else LOOME_ROOT
    ac = load_config(state_root)
    results = []
    with _lock(state_root, SEND_LOCK_FILE):
        for item in queued:
            fresh = get(state_root, item["id"])  # re-read under the send lock (another flush may have run)
            if fresh.get("status") != "open" or not fresh.get("queued"):
                continue
            done = _deliver(state_root, fresh["id"], root, ac, handoff_cfg, delivery_cfg, confirmed)
            results.append({"id": done["id"], "sent": sorted(done["sent"]), "errors": done["send_errors"],
                            "queued": done["queued"]})
    return results


# -- answers -----------------------------------------------------------------

ORIGIN_RUN = "run"
ORIGIN_CHAT = "chat_thread"
RUN_MODES = ("deferred_tool", "question")


def _check_origin(origin: dict[str, Any]) -> str:
    kind = origin.get("kind")
    if kind == ORIGIN_RUN:
        if origin.get("mode") not in RUN_MODES or not origin.get("run_id"):
            raise HitlError("run origin needs mode (deferred_tool|question) and run_id", "invalid")
    elif kind == ORIGIN_CHAT:
        if not isinstance(origin.get("outlet"), str):
            raise HitlError("chat_thread origin needs an outlet name", "invalid")
    else:
        raise HitlError(f"unsupported origin kind {kind!r}", "unsupported")
    return kind


def wake_dir(state_root: Path) -> Path:
    return Path(state_root).joinpath(*WAKE_REL)


def _touch_wake(state_root: Path, item_id: str) -> Path:
    d = wake_dir(state_root)
    _ensure_private_dir(d.parent)
    _ensure_private_dir(d)
    path = d / item_id
    _reject_symlink(path)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    os.close(fd)
    return path


def answer(
    state_root: Path,
    item_id: str,
    choice: str,
    *,
    text: str | None = None,
    by: str,
    loome_root: Path | None = None,
    handoff_cfg: dict[str, Any] | None = None,
    delivery_cfg: dict[str, Any] | None = None,
    confirmed: bool = False,
) -> dict[str, Any]:
    """Validate and record an answer, then dispatch it by `origin.kind`.

    `run`: drop a wake file for the tick (which resumes the session); nothing resumes here.
    `chat_thread`: the origin outlet's `reply`; G3 is skipped only when `origin.owner_only` is true.
    """
    item = get(state_root, item_id)
    if not isinstance(by, str) or not by.strip():
        raise HitlError("answer needs --by", "usage")
    if not isinstance(choice, str) or not choice.strip():
        raise HitlError("answer needs a choice or free text", "usage")
    choice = choice.strip()
    if item.get("status") == "closed":
        # Idempotent re-answer returns the item unchanged; a different answer is an error.
        closed = close_item(state_root, item["id"], reason="answered", answer=choice, answer_text=text, by=by)
        return {"item": closed, "dispatch": {"kind": "none", "note": "already answered"}}
    allowed = list(item.get("choices") or [])
    if allowed:
        extra = {item.get("default")} - {None}
        if item.get("hard_gate"):
            extra.add(DO_NOT)
        if choice not in allowed and choice not in extra:
            raise HitlError(f"{choice!r} is not one of the choices: {', '.join(allowed)}", "usage")
    origin = item.get("origin") or {}
    kind = _check_origin(origin)  # before closing, so an unsupported item stays open
    closed = close_item(state_root, item["id"], reason="answered", answer=choice, answer_text=text, by=by.strip())
    if kind == ORIGIN_RUN:
        path = _touch_wake(state_root, closed["id"])
        return {"item": closed, "dispatch": {"kind": ORIGIN_RUN, "mode": origin["mode"], "wake": str(path)}}
    # chat_thread
    reply_text = redact(text if text else choice)
    owner_only = origin.get("owner_only") is True
    dispatch: dict[str, Any] = {"kind": ORIGIN_CHAT, "outlet": origin["outlet"]}
    if not owner_only and not confirmed:
        dispatch.update(ok=False, error="G3 confirmation required: the thread is not the owner alone")
    else:
        root = Path(loome_root) if loome_root else LOOME_ROOT
        ac = load_config(state_root)
        try:
            mod = load_outlet(root, origin["outlet"])
            reply_fn = getattr(mod, "reply", None)
            if not callable(reply_fn):
                raise HitlError(f"outlet {origin['outlet']!r} does not support reply", "adapter_invalid")
            ctx = _context(state_root, closed, ac, handoff_cfg, delivery_cfg)
            receipt = reply_fn(origin, reply_text, ctx)
            dispatch.update(receipt if isinstance(receipt, dict) else {"ok": bool(receipt)})
            dispatch.setdefault("ok", True)
        except Exception as exc:  # noqa: BLE001 - the answer is recorded; report the reply failure
            dispatch.update(ok=False, error=str(exc))
    closed = _update(state_root, closed["id"], {"reply": dispatch})
    return {"item": closed, "dispatch": dispatch}
