"""HITL items: a private store, outlet dispatch and answer dispatch.

Design: docs/design/autopilot-and-hitl-loop.md section 8; decisions in
docs/decisions.md (autopilot-and-hitl decisions).

Storage (`<state-root>/hitl/`, dir 0700, files 0600, symlinks refused):
- `items.jsonl`: append-only events folded into items. Every event is
  `{"ev", "id", "at", "set": {...}}`; the fold applies the `set` dicts in order.
- `.lock`: serializes appends; `.send.lock` serializes outlet sends (flush/notify).

Outlets are modules loaded by path (no registry, no names in core). The configured
outlet name is the adapter directory: `<name>` loads `adapters/<name>/handoff/outlet.py`,
else `adapters/<name>/notify/outlet.py`. Contract (every hook receives only the item
fields an outlet needs and a small context `{"owner_dm": {...} | None}`):
- `send(item, ctx) -> receipt dict`;
- `target(item, ctx) -> {"adapter", "target_kind", "target"}` (required, fail closed), or
  `{"owner_device": True}` for a notice that only ever reaches the owner's own machine;
- optional `reply(origin, text, ctx)` with `reply_target(origin, ctx)` (same shape, required for reply).
`local` is built in: it only marks an item as sent to the local outlet; `hitl list` shows every open item, queued or not.

Handoff invariants on every outlet send: G1 (redaction, plus a scan before send),
G2 (allowlist check of the declared target), G3 (skipped only when the declared target
is the owner alone: the owner's device, or a direct message to the routing owner DM;
otherwise `confirmed=True` is required), G4 (one receipt per (item id, outlet) and per
(item id, "reply"), never re-sent).

Tool-agnostic; Python standard library only.
"""

from __future__ import annotations

from contextlib import contextmanager
import datetime as dt
import fcntl
import importlib.util
import json
import math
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
from core.handoff import structured_hitl as structured_mod  # noqa: E402
from core.handoff.drafts import HandoffError  # noqa: E402
from core.workflow import wake as wake_mod  # noqa: E402

signals_mod = drafts_mod.signals_mod

HITL_DIRNAME = "hitl"
ITEMS_FILE = "items.jsonl"
OPS_RECOVERY_FILE = "ops_recovery.jsonl"
LOCK_FILE = ".lock"
SEND_LOCK_FILE = ".send.lock"
WAKE_REL = ("autopilot", "wake")
URGENCIES = ("blocking", "normal")
STATUSES = ("open", "closed")
OPS_RECOVERY_STATUSES = ("open", "resolved")
ADMISSION_CLASSES = ("human_reply", "hard_gate", "explicit_review", "notice", "ops_recovery")
POLICY_VERDICTS = ("send", "hold", "drop")
LOCAL_OUTLET = "local"
DO_NOT = "do not"  # default answer of a hard gate at its deadline
POLICY_TIMEOUT = 30
MAX_BODY = 4000
# Optional quick replies: text an outlet may offer as a one-tap reply (`label` shown, `text` sent).
QUICK_REPLIES_MAX = 12
QUICK_LABEL_MAX = 40
QUICK_TEXT_MAX = 500
_ID_RE = re.compile(r"^H-[A-Za-z0-9]{4,32}$")
_OUTLET_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


class HitlError(HandoffError):
    """HITL failure; a HandoffError so the delivery CLI already renders it."""


# -- paths and private files -------------------------------------------------

def hitl_dir(state_root: Path) -> Path:
    return Path(state_root) / HITL_DIRNAME


def items_path(state_root: Path) -> Path:
    return hitl_dir(state_root) / ITEMS_FILE


def ops_recovery_path(state_root: Path) -> Path:
    return hitl_dir(state_root) / OPS_RECOVERY_FILE


def _append_ops_event(state_root: Path, event: dict[str, Any]) -> None:
    path = ops_recovery_path(state_root)
    _reject_symlink(path)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        os.fchmod(fh.fileno(), 0o600)
        fh.write(json.dumps(event, ensure_ascii=False) + "\n")


def _fold_ops_recovery(state_root: Path) -> dict[str, dict[str, Any]]:
    path = ops_recovery_path(state_root)
    _reject_symlink(hitl_dir(state_root))
    _reject_symlink(path)
    records: dict[str, dict[str, Any]] = {}
    if not path.is_file():
        return records
    try:
        with path.open("r", encoding="utf-8") as fh:
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    ev = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(ev, dict) or not isinstance(ev.get("id"), str):
                    continue
                changes = ev.get("set")
                if not isinstance(changes, dict):
                    continue
                if ev.get("ev") == "record":
                    records[ev["id"]] = dict(changes)
                elif ev["id"] in records:
                    records[ev["id"]].update(changes)
                    records[ev["id"]]["updated_at"] = ev.get("at")
    except OSError:
        return {}
    return records


def _sanitize_ops_meta(meta: Any) -> dict[str, Any]:
    if not isinstance(meta, dict):
        return {}
    return {redact(str(k), 100): _redact_question_value(v) for k, v in meta.items()}


def record_ops_recovery(
    state_root: Path,
    *,
    code: str,
    title: str,
    detail: str = "",
    source: str = "",
    action: str = "retry",
    work_item_id: str | None = None,
    run_id: str | None = None,
    branch_head: str | None = None,
    dedupe_key: str | None = None,
    meta: dict[str, Any] | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Record or increment a system recovery item in the physically separate `ops_recovery.jsonl` queue."""
    if not isinstance(code, str) or not code.strip():
        raise HitlError("ops_recovery requires a non-empty code", "usage")
    if not isinstance(title, str) or not title.strip():
        raise HitlError("ops_recovery requires a non-empty title", "usage")
    clean_code = redact(code.strip(), 100)
    clean_source = redact(str(source or "").strip(), 100)
    clean_action = redact(str(action or "retry").strip(), 100)
    raw_dkey = (
        str(dedupe_key).strip()
        if (dedupe_key is not None and str(dedupe_key).strip())
        else f"{clean_source}:{code.strip()}:{work_item_id or ''}:{run_id or ''}"
    )
    dkey = sanitize_dedupe_key(raw_dkey, 300)
    ts = _now_iso(now)
    binding = {
        k: sanitize_binding_value(v, 200) for k, v in (
            ("work_item_id", work_item_id),
            ("run_id", run_id),
            ("branch_head", branch_head),
        ) if v
    }
    clean_meta = _sanitize_ops_meta(meta)
    with _lock(state_root, LOCK_FILE):
        existing = _fold_ops_recovery(state_root)
        matched = next(
            (r for r in existing.values() if r.get("dedupe_key") == dkey and r.get("status") == "open"),
            None,
        )
        if matched is not None:
            rec_id = matched["id"]
            changes = {
                "count": int(matched.get("count") or 1) + 1,
                "detail": redact(detail, 1000) if detail else matched.get("detail", ""),
                "action": clean_action or matched.get("action", "retry"),
                "updated_at": ts,
            }
            if binding:
                changes["binding"] = {**(matched.get("binding") or {}), **binding}
            if clean_meta:
                changes["meta"] = {**(matched.get("meta") or {}), **clean_meta}
            _append_ops_event(state_root, {"ev": "update", "id": rec_id, "at": ts, "set": changes})
            return {**matched, **changes}
        rec_id = f"OR-{secrets.token_hex(4)}"
        while rec_id in existing:
            rec_id = f"OR-{secrets.token_hex(4)}"
        rec = {
            "id": rec_id,
            "channel": "ops_recovery",
            "status": "open",
            "code": clean_code,
            "source": clean_source,
            "action": clean_action,
            "title": redact(title.strip(), 300),
            "detail": redact(detail, 1000),
            "dedupe_key": dkey,
            "binding": binding,
            "meta": clean_meta,
            "count": 1,
            "close_reason": None,
            "created_at": ts,
            "updated_at": ts,
        }
        _append_ops_event(state_root, {"ev": "record", "id": rec_id, "at": ts, "set": rec})
        return rec


def list_ops_recovery(state_root: Path, status: str | None = "open") -> list[dict[str, Any]]:
    """List items in the separate `ops_recovery` queue, newest updated first."""
    if status is not None and status not in OPS_RECOVERY_STATUSES:
        raise HitlError(f"ops_recovery status must be one of: {', '.join(OPS_RECOVERY_STATUSES)}", "usage")
    out = [
        r for r in _fold_ops_recovery(state_root).values()
        if status is None or r.get("status") == status
    ]
    out.sort(key=lambda r: (r.get("updated_at") or "", r["id"]), reverse=True)
    return out


def resolve_ops_recovery(
    state_root: Path,
    ref: str,
    *,
    reason: str = "resolved",
    by: str = "autopilot",
    now: dt.datetime | None = None,
) -> dict[str, Any] | None:
    """Resolve an open `ops_recovery` record by id or dedupe_key."""
    if not isinstance(reason, str) or not reason.strip():
        raise HitlError("ops_recovery resolve requires a non-empty reason", "usage")
    if not isinstance(by, str) or not by.strip():
        raise HitlError("ops_recovery resolve requires a non-empty by", "usage")
    clean_reason = redact(reason.strip(), 200)
    clean_by = redact(by.strip(), 100)
    ts = _now_iso(now)
    sanitized_ref = sanitize_dedupe_key(str(ref).strip(), 300) if isinstance(ref, str) else ""
    redacted_ref = redact(str(ref).strip(), 300) if isinstance(ref, str) else ""
    with _lock(state_root, LOCK_FILE):
        records = _fold_ops_recovery(state_root)
        target = records.get(ref) or next(
            (r for r in records.values()
             if r.get("dedupe_key") in (ref, sanitized_ref, redacted_ref) and r.get("status") == "open"),
            None,
        )
        if target is None:
            return None
        if target.get("status") == "resolved":
            return target
        changes = {"status": "resolved", "close_reason": clean_reason, "resolved_by": clean_by, "updated_at": ts}
        _append_ops_event(state_root, {"ev": "resolve", "id": target["id"], "at": ts, "set": changes})
        return {**target, **changes}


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

_STRUCTURED_ID_RE = re.compile(
    r"(?<![A-Za-z0-9_-])("
    r"[a-z]{2,4}-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"|(?:run|diag)-[0-9]{8,14}T?[0-9]{0,6}Z?-[0-9a-f]{4,32}"
    r"|H-[A-Za-z0-9]{4,32}"
    r"|OR-[0-9a-f]{4,32}"
    r"|multi:[0-9a-f]{8,64}"
    r"|[0-9a-f]{40}"
    r")(?![A-Za-z0-9_-])"
)


def _redact_text(text: Any, limit: int, *, preserve_structured_ids: bool = False) -> str:
    """Layout-preserving G1 redaction of secrets, tokens, emails, phones and home paths."""
    s = str(text or "")
    homes = {str(Path.home()), str(Path.home().resolve())}
    for home in sorted((h for h in homes if h and h != "/"), key=len, reverse=True):
        s = re.sub(re.escape(home) + r"(?=[/'\"\s]|$)", "~", s)
    m = signals_mod
    s = m._PEM_BLOCK_RE.sub("<private-key>", s)
    s = m.redact_credentials(s)
    s = m._HOME_UNIX_RE.sub("~", s)
    s = m._KNOWN_TOKEN_RE.sub("<token>", s)
    s = m._EMAIL_RE.sub("<email>", s)
    if preserve_structured_ids:
        parts = _STRUCTURED_ID_RE.split(s)
        for i in range(0, len(parts), 2):
            parts[i] = m.redact_phones_and_ids(parts[i], preserve_git_sha=True)
        s = "".join(parts)
    else:
        s = m.redact_phones_and_ids(s, preserve_git_sha=True)
    return s[:limit]


def _sanitize_structured_text(text: Any, limit: int) -> str:
    """G1-redact credentials, tokens, emails, phones and home paths while preserving structured loome IDs."""
    return _redact_text(text, limit, preserve_structured_ids=True)


def sanitize_binding_value(value: Any, limit: int = 200) -> str:
    """Sanitize a binding field (`work_item_id`, `run_id`, `branch_head`) while keeping structured loome IDs."""
    return _sanitize_structured_text(value, limit)


def sanitize_dedupe_key(value: Any, limit: int = 300) -> str:
    """Sanitize an `ops_recovery` dedupe key while keeping structured loome IDs."""
    return _sanitize_structured_text(value, limit)


def redact(text: Any, limit: int = MAX_BODY) -> str:
    """Layout-preserving redaction of secrets, tokens, emails, phones and home paths."""
    return _redact_text(text, limit, preserve_structured_ids=False)


# -- configuration -----------------------------------------------------------

def _local_autopilot_config(state_root: Path) -> dict[str, Any]:
    # TODO(merge): drop this shim once core/workflow/autopilot_config.load is the only reader.
    path = Path(state_root) / "config" / "autopilot.json"
    if path.is_symlink():
        raise HitlError(f"{path}: refusing to read symlink", "security")
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise HitlError(f"invalid autopilot config {path}: {exc}", "invalid") from exc
    if not isinstance(data, dict):
        raise HitlError(f"invalid autopilot config {path}: not a JSON object", "invalid")
    return data


def load_config(state_root: Path | None) -> dict[str, Any]:
    """`<state-root>/config/autopilot.json`; empty when absent or unreadable."""
    if state_root is None:
        return {}
    if importlib.util.find_spec("core.workflow.autopilot_config") is not None:
        from core.workflow import autopilot_config  # type: ignore[attr-defined]
        try:
            data = autopilot_config.load(state_root)
        except ValueError as exc:
            symlink = getattr(autopilot_config, "AutopilotConfigSymlinkError", ())
            code = "security" if symlink and isinstance(exc, symlink) else "invalid"
            raise HitlError(str(exc), code) from exc
        if not isinstance(data, dict):
            raise HitlError("invalid autopilot config: not an object", "invalid")
        return data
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


def _quick_replies(value: Any) -> list[dict[str, str]]:
    """Validate `[{"label", "text"}]` (an outlet shows `label` and sends `text` back as the owner's reply)."""
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > QUICK_REPLIES_MAX:
        raise HitlError(f"quick_replies must be a list of at most {QUICK_REPLIES_MAX} entries", "usage")
    out = []
    for entry in value:
        if not (isinstance(entry, dict) and set(entry) == {"label", "text"}
                and all(isinstance(entry[k], str) and entry[k].strip() for k in ("label", "text"))):
            raise HitlError("each quick reply must be {\"label\": <text>, \"text\": <text>}", "usage")
        if len(entry["label"]) > QUICK_LABEL_MAX or len(entry["text"]) > QUICK_TEXT_MAX:
            raise HitlError(f"quick reply label is at most {QUICK_LABEL_MAX} and text at most {QUICK_TEXT_MAX} "
                            "characters", "usage")
        out.append({"label": redact(entry["label"].strip(), QUICK_LABEL_MAX),
                    "text": redact(entry["text"].strip(), QUICK_TEXT_MAX)})
    return out


def _redact_question_value(val: Any) -> Any:
    if isinstance(val, str):
        return redact(val, 500)
    if isinstance(val, list):
        return [_redact_question_value(v) for v in val[:50]]
    if isinstance(val, dict):
        return {redact(str(k), 100): _redact_question_value(v) for k, v in val.items()}
    return val


_STRUCTURED_PAYLOAD_ID_KEYS = frozenset({
    "id", "ref", "work_item_id", "work_item_ref", "run_id", "cluster_key", "cluster_ref",
    "branch", "base", "post_merge_sha", "plan_id", "proposal_id", "failure_key", "label",
    "member_ids", "target_repo", "repo", "repos", "component", "signal_kind", "source",
    "kind", "subtype", "code", "failure_code", "error_code", "gate", "duplicate_of",
})
_MAX_PAYLOAD_LIST = 50
_MAX_PAYLOAD_STR = 1000
_MAX_PAYLOAD_DEPTH = 6


def _sanitize_payload_value(val: Any, *, key: str = "", depth: int = 0) -> Any:
    if depth >= _MAX_PAYLOAD_DEPTH:
        return None
    if val is None or isinstance(val, (bool, int, float)):
        return val
    if isinstance(val, str):
        if key in _STRUCTURED_PAYLOAD_ID_KEYS or key.endswith(("_id", "_ref")):
            return _sanitize_structured_text(val, _MAX_PAYLOAD_STR)
        return redact(val, _MAX_PAYLOAD_STR)
    if isinstance(val, list):
        return [_sanitize_payload_value(v, key=key, depth=depth + 1) for v in val[:_MAX_PAYLOAD_LIST]]
    if isinstance(val, dict):
        return {
            redact(str(k), 100): _sanitize_payload_value(v, key=str(k), depth=depth + 1)
            for k, v in list(val.items())[:100]
        }
    return redact(str(val), _MAX_PAYLOAD_STR)


def sanitize_payload(value: Any) -> dict[str, Any]:
    """Validate and G1-redact a structured HITL `payload` dict."""
    if not isinstance(value, dict):
        raise HitlError("payload must be an object", "usage")
    kind = value.get("kind")
    if not isinstance(kind, str) or not kind.strip():
        raise HitlError("payload requires a non-empty string 'kind'", "usage")
    cleaned = _sanitize_payload_value(value, depth=0)
    cleaned["kind"] = redact(kind.strip(), 80)
    return cleaned


def _sanitize_questions(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise HitlError("questions must be a list of objects", "usage")
    out: list[dict[str, Any]] = []
    for entry in value:
        if not isinstance(entry, dict):
            raise HitlError("each question must be an object", "usage")
        out.append({redact(str(k), 100): _redact_question_value(v) for k, v in entry.items()})
    return out


def _deny_admission(
    state_root: Path,
    message: str,
    *,
    title: str = "",
    body: str = "",
    work_item_id: str | None = None,
    run_id: str | None = None,
    branch_head: str | None = None,
    caller: str = "",
    error_code: str | None = None,
    admission_class: str | None = None,
    origin: dict[str, Any] | None = None,
    now: dt.datetime | None = None,
) -> None:
    """Zero-silent-drop fallback: record ops_recovery + emit telemetry signal before raising admission_denied."""
    clean_title = (title or "").strip() or f"HITL admission denied ({admission_class or 'unknown'})"
    detail_parts = [message]
    if error_code:
        detail_parts.append(f"error_code={error_code}")
    if caller:
        detail_parts.append(f"caller={caller}")
    if body and body.strip():
        detail_parts.append(f"body={body.strip()[:300]}")
    raw_dkey = (
        f"hitl:admission_denied:{caller or 'unknown'}:{error_code or 'none'}"
        if not (work_item_id or run_id)
        else None
    )
    try:
        record_ops_recovery(
            state_root,
            code="hitl_admission_denied",
            title=clean_title,
            detail=" | ".join(detail_parts),
            source="hitl:admission_denied",
            action="triage",
            work_item_id=work_item_id,
            run_id=run_id,
            branch_head=branch_head,
            dedupe_key=raw_dkey,
            meta={
                "reason": message,
                **({"caller": caller} if caller else {}),
                **({"error_code": error_code} if error_code else {}),
                **({"admission_class": admission_class} if admission_class else {}),
                **({"origin_kind": origin.get("kind")} if isinstance(origin, dict) and origin.get("kind") else {}),
                **({"record_kind": origin.get("record_kind")} if isinstance(origin, dict) and origin.get("record_kind") else {}),
            },
            now=now,
        )
    except Exception:  # noqa: BLE001 - never mask HitlError("admission_denied")
        pass
    try:
        signals_mod.append_event(
            state_root,
            {
                "at": _now_iso(now),
                "kind": "tool_error",
                "host": "loome",
                "session": sanitize_binding_value(run_id or work_item_id, 200) or "hitl",
                "repo": "loome",
                "detail": f"hitl_admission_denied: {message}",
                "features": {
                    "component": "hitl",
                    "error_class": "hitl_admission_denied",
                    **({"admission_class": str(admission_class)} if admission_class else {}),
                },
            },
            now_dt=now,
        )
    except Exception:  # noqa: BLE001 - telemetry failure never masks admission_denied
        pass
    raise HitlError(message, "admission_denied")


def _open_item(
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
    quick_replies: list[dict[str, str]] | None = None,
    outcome: dict[str, Any] | None = None,
    payload: dict[str, Any] | None = None,
    callback_token: str | None = None,
    admission_class: str | None = None,
    questions: list[dict[str, Any]] | None = None,
    error_code: str | None = None,
    human_review_required: bool = False,
    work_item_id: str | None = None,
    run_id: str | None = None,
    branch_head: str | None = None,
    review_status: str | None = None,
    review_path: str | None = None,
    denials: list[dict[str, Any]] | None = None,
    apply_status: dict[str, Any] | None = None,
    review: dict[str, Any] | None = None,
    git_stats: list[dict[str, Any]] | None = None,
    now: dt.datetime | None = None,
    _caller: str = "",
) -> dict[str, Any]:
    """Internal fail-closed HITL writer; external callers must use one of the 4 strong-typed entrypoints."""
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
    quick = _quick_replies(quick_replies)
    if deadline is not None and _parse_iso(deadline) is None:
        raise HitlError(f"deadline is not a valid ISO timestamp: {deadline!r}", "usage")
    if origin is not None and not isinstance(origin, dict):
        raise HitlError("origin must be an object", "usage")
    origin_dict = dict(origin or {})
    clean_payload = sanitize_payload(payload) if payload is not None else None
    clean_questions = _sanitize_questions(questions)
    clean_denials = structured_mod.normalize_denials(denials, redact)
    clean_apply_status = structured_mod.normalize_apply_status(apply_status, redact)
    clean_review = structured_mod.normalize_review(review, redact)
    clean_git_stats = structured_mod.normalize_git_stats(git_stats, redact)
    resolved_run_id = run_id or origin_dict.get("run_id")
    resolved_wi_id = work_item_id or origin_dict.get("work_item") or (
        origin_dict.get("ref") if origin_dict.get("record_kind") == "work_item" else None
    )
    deny_ctx = {
        "title": title,
        "body": body,
        "work_item_id": str(resolved_wi_id) if resolved_wi_id else None,
        "run_id": str(resolved_run_id) if resolved_run_id else None,
        "branch_head": branch_head,
        "caller": _caller,
        "error_code": error_code,
        "admission_class": admission_class,
        "origin": origin_dict,
        "now": now,
    }
    has_questions = bool(
        any(bool(q) for q in clean_questions)
        or (isinstance(outcome, dict) and isinstance(outcome.get("needs"), list) and any(bool(q) for q in outcome["needs"]))
    )
    if admission_class is not None:
        if admission_class not in ADMISSION_CLASSES:
            raise HitlError(
                f"unknown admission_class {admission_class!r}; expected: {', '.join(ADMISSION_CLASSES)}",
                "usage",
            )
        if admission_class == "ops_recovery":
            _deny_admission(
                state_root,
                "ops_recovery items must not enter the human HITL inbox; call record_ops_recovery()",
                **deny_ctx,
            )
        if admission_class == "human_reply" and not has_questions:
            _deny_admission(
                state_root,
                "admission_class='human_reply' requires non-empty questions[] or outcome.needs[]",
                **deny_ctx,
            )
        if admission_class == "hard_gate" and not hard_gate:
            _deny_admission(
                state_root,
                "admission_class='hard_gate' requires hard_gate=True",
                **deny_ctx,
            )
        if admission_class == "explicit_review" and not human_review_required:
            _deny_admission(
                state_root,
                "admission_class='explicit_review' requires human_review_required=True",
                **deny_ctx,
            )
        if admission_class == "notice" and (origin_dict.get("kind") != "notice" or bool(opts)):
            _deny_admission(
                state_root,
                "admission_class='notice' requires origin.kind == 'notice' and empty choices",
                **deny_ctx,
            )
    resolved_admission = admission_class
    if resolved_admission is None:
        if origin_dict.get("kind") == "notice" and not opts:
            resolved_admission = "notice"
        elif hard_gate:
            resolved_admission = "hard_gate"
        elif human_review_required:
            resolved_admission = "explicit_review"
        elif has_questions:
            resolved_admission = "human_reply"
    if resolved_admission not in ("human_reply", "hard_gate", "explicit_review", "notice"):
        _deny_admission(
            state_root,
            "HITL admission denied: unable to resolve a valid admission_class (use ask_human, request_hard_gate, request_acceptance, or post_notice)",
            **deny_ctx,
        )
    if error_code and not hard_gate:
        _deny_admission(
            state_root,
            f"internal error_code {error_code!r} cannot enter the human HITL inbox without hard_gate=True; use record_ops_recovery()",
            **deny_ctx,
        )
    if (
        origin_dict.get("kind") == ORIGIN_RUN
        or (origin_dict.get("kind") != ORIGIN_NOTICE and origin_dict.get("record_kind") == "work_item")
    ) and not (isinstance(resolved_wi_id, str) and resolved_wi_id.strip()):
        _deny_admission(
            state_root,
            "run/work_item HITL items require non-empty binding.work_item_id",
            **deny_ctx,
        )
    binding = {
        k: sanitize_binding_value(v, 200) for k, v in (
            ("work_item_id", resolved_wi_id),
            ("run_id", resolved_run_id),
            ("branch_head", branch_head),
            ("review_status", review_status),
            ("review_path", review_path),
        ) if v
    }
    if callback_token is not None:
        if not isinstance(callback_token, str) or not callback_token.strip():
            raise HitlError("callback_token must be a non-empty string", "usage")
        resolved_token: str | None = callback_token.strip()
    elif origin_dict.get("kind") == ORIGIN_RUN:
        resolved_token = f"cb-{secrets.token_hex(6)}"
    else:
        resolved_token = None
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
            "quick_replies": quick,
            **({"outcome": outcome} if outcome is not None else {}),
            **({"payload": clean_payload} if clean_payload is not None else {}),
            **({"admission_class": resolved_admission} if resolved_admission is not None else {}),
            **({"questions": clean_questions} if clean_questions else {}),
            **({"denials": clean_denials} if clean_denials else {}),
            **({"apply_status": clean_apply_status} if clean_apply_status is not None else {}),
            **({"review": clean_review} if clean_review is not None else {}),
            **({"git_stats": clean_git_stats} if clean_git_stats else {}),
            **({"binding": binding} if binding else {}),
            "recommended": recommended,
            "default": default,
            "deadline": deadline,
            "urgency": urgency,
            "origin": origin_dict,
            **({"callback_token": resolved_token} if resolved_token is not None else {}),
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


def ask_human(
    state_root: Path,
    *,
    work_item_id: str,
    title: str,
    questions: list[dict[str, Any]] | None = None,
    outcome: dict[str, Any] | None = None,
    body: str = "",
    hitl_type: str = "clarification",
    choices: list[str] | None = None,
    recommended: str | None = None,
    default: str | None = None,
    deadline: str | None = None,
    urgency: str = "normal",
    origin: dict[str, Any] | None = None,
    gate: str | None = None,
    quick_replies: list[dict[str, str]] | None = None,
    callback_token: str | None = None,
    run_id: str | None = None,
    branch_head: str | None = None,
    review_status: str | None = None,
    review_path: str | None = None,
    denials: list[dict[str, Any]] | None = None,
    apply_status: dict[str, Any] | None = None,
    review: dict[str, Any] | None = None,
    git_stats: list[dict[str, Any]] | None = None,
    payload: dict[str, Any] | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    if not isinstance(work_item_id, str) or not work_item_id.strip():
        _deny_admission(
            state_root,
            "ask_human requires non-empty work_item_id",
            title=title,
            body=body,
            run_id=run_id,
            branch_head=branch_head,
            caller="ask_human",
            admission_class="human_reply",
            origin=origin,
            now=now,
        )
    return _open_item(
        state_root,
        hitl_type=hitl_type,
        title=title,
        body=body,
        choices=choices,
        recommended=recommended,
        default=default,
        deadline=deadline,
        urgency=urgency,
        origin=origin,
        gate=gate,
        hard_gate=False,
        quick_replies=quick_replies,
        outcome=outcome,
        callback_token=callback_token,
        admission_class="human_reply",
        questions=questions,
        work_item_id=work_item_id.strip(),
        run_id=run_id,
        branch_head=branch_head,
        review_status=review_status,
        review_path=review_path,
        denials=denials,
        apply_status=apply_status,
        review=review,
        git_stats=git_stats,
        payload=payload,
        now=now,
        _caller="ask_human",
    )


def request_hard_gate(
    state_root: Path,
    *,
    work_item_id: str,
    gate: str,
    title: str,
    body: str = "",
    hitl_type: str = "permission_admin",
    choices: list[str] | None = None,
    recommended: str | None = None,
    default: str | None = None,
    deadline: str | None = None,
    urgency: str = "normal",
    origin: dict[str, Any] | None = None,
    quick_replies: list[dict[str, str]] | None = None,
    outcome: dict[str, Any] | None = None,
    callback_token: str | None = None,
    error_code: str | None = None,
    run_id: str | None = None,
    branch_head: str | None = None,
    review_status: str | None = None,
    review_path: str | None = None,
    denials: list[dict[str, Any]] | None = None,
    apply_status: dict[str, Any] | None = None,
    review: dict[str, Any] | None = None,
    git_stats: list[dict[str, Any]] | None = None,
    payload: dict[str, Any] | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Strong-typed HITL entrypoint for explicit hard gates (`admission_class='hard_gate'`)."""
    if not isinstance(work_item_id, str) or not work_item_id.strip():
        _deny_admission(
            state_root,
            "request_hard_gate requires non-empty work_item_id",
            title=title,
            body=body,
            run_id=run_id,
            branch_head=branch_head,
            caller="request_hard_gate",
            error_code=error_code,
            admission_class="hard_gate",
            origin=origin,
            now=now,
        )
    if not isinstance(gate, str) or not gate.strip():
        _deny_admission(
            state_root,
            "request_hard_gate requires explicit non-empty gate",
            title=title,
            body=body,
            work_item_id=work_item_id.strip(),
            run_id=run_id,
            branch_head=branch_head,
            caller="request_hard_gate",
            error_code=error_code,
            admission_class="hard_gate",
            origin=origin,
            now=now,
        )
    return _open_item(
        state_root,
        hitl_type=hitl_type,
        title=title,
        body=body,
        choices=choices,
        recommended=recommended,
        default=default,
        deadline=deadline,
        urgency=urgency,
        origin=origin,
        gate=gate.strip(),
        hard_gate=True,
        quick_replies=quick_replies,
        outcome=outcome,
        callback_token=callback_token,
        admission_class="hard_gate",
        error_code=error_code,
        work_item_id=work_item_id.strip(),
        run_id=run_id,
        branch_head=branch_head,
        review_status=review_status,
        review_path=review_path,
        denials=denials,
        apply_status=apply_status,
        review=review,
        git_stats=git_stats,
        payload=payload,
        now=now,
        _caller="request_hard_gate",
    )


def request_acceptance(
    state_root: Path,
    *,
    work_item_id: str,
    run_id: str,
    branch_head: str | None = None,
    title: str,
    body: str = "",
    hitl_type: str = "acceptance_release",
    choices: list[str] | None = None,
    recommended: str | None = None,
    default: str | None = None,
    deadline: str | None = None,
    urgency: str = "normal",
    origin: dict[str, Any] | None = None,
    gate: str | None = "H4",
    quick_replies: list[dict[str, str]] | None = None,
    outcome: dict[str, Any] | None = None,
    callback_token: str | None = None,
    review_status: str | None = None,
    review_path: str | None = None,
    denials: list[dict[str, Any]] | None = None,
    apply_status: dict[str, Any] | None = None,
    review: dict[str, Any] | None = None,
    git_stats: list[dict[str, Any]] | None = None,
    payload: dict[str, Any] | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Strong-typed HITL entrypoint for clean branch acceptance (`admission_class='explicit_review'`).

    Signature intentionally omits `error_code` and rejects non-clean review verdicts (`ops_error`/`fail`).
    """
    if not isinstance(work_item_id, str) or not work_item_id.strip():
        _deny_admission(
            state_root,
            "request_acceptance requires non-empty work_item_id",
            title=title,
            body=body,
            run_id=run_id,
            branch_head=branch_head,
            caller="request_acceptance",
            admission_class="explicit_review",
            origin=origin,
            now=now,
        )
    if not isinstance(run_id, str) or not run_id.strip():
        _deny_admission(
            state_root,
            "request_acceptance requires non-empty run_id",
            title=title,
            body=body,
            work_item_id=work_item_id.strip(),
            branch_head=branch_head,
            caller="request_acceptance",
            admission_class="explicit_review",
            origin=origin,
            now=now,
        )
    clean_review = structured_mod.normalize_review(review, redact)
    clean_apply = structured_mod.normalize_apply_status(apply_status, redact)
    rev_status_from_review = (clean_review or {}).get("status")
    rev_code_from_review = (clean_review or {}).get("code") or ""
    rev_status_from_code = structured_mod.classify_review_code(review_status) if review_status else None
    norm_rs = review_status.strip().lower() if isinstance(review_status, str) else ""
    origin_fc = origin.get("failure_code") if isinstance(origin, dict) else None
    apply_code = (clean_apply or {}).get("code") or ""
    if (
        rev_status_from_review in ("ops_error", "fail")
        or rev_code_from_review in structured_mod.OPS_ERROR_CODES
        or rev_code_from_review in structured_mod.FAIL_CODES
        or rev_status_from_code in ("ops_error", "fail")
        or norm_rs in ("ops_error", "fail")
        or norm_rs in structured_mod.OPS_ERROR_CODES
        or norm_rs in structured_mod.FAIL_CODES
        or (isinstance(origin_fc, str) and bool(origin_fc.strip()))
        or (clean_apply is not None and (
            clean_apply.get("not_applied")
            or clean_apply.get("state") in ("not_applied", "warning")
            or apply_code in structured_mod.OPS_ERROR_CODES
            or apply_code in structured_mod.FAIL_CODES
        ))
    ):
        _deny_admission(
            state_root,
            "request_acceptance rejected non-clean review/apply state",
            title=title,
            body=body,
            work_item_id=work_item_id.strip(),
            run_id=run_id.strip(),
            branch_head=branch_head,
            caller="request_acceptance",
            admission_class="explicit_review",
            origin=origin,
            now=now,
        )
    return _open_item(
        state_root,
        hitl_type=hitl_type,
        title=title,
        body=body,
        choices=choices,
        recommended=recommended,
        default=default,
        deadline=deadline,
        urgency=urgency,
        origin=origin,
        gate=gate,
        hard_gate=False,
        quick_replies=quick_replies,
        outcome=outcome,
        callback_token=callback_token,
        admission_class="explicit_review",
        human_review_required=True,
        work_item_id=work_item_id.strip(),
        run_id=run_id.strip(),
        branch_head=branch_head,
        review_status=review_status,
        review_path=review_path,
        denials=denials,
        apply_status=apply_status,
        review=review,
        git_stats=git_stats,
        payload=payload,
        now=now,
        _caller="request_acceptance",
    )


def post_notice(
    state_root: Path,
    *,
    title: str,
    body: str = "",
    hitl_type: str = "triage_decision",
    urgency: str = "normal",
    origin: dict[str, Any] | None = None,
    gate: str | None = None,
    quick_replies: list[dict[str, str]] | None = None,
    outcome: dict[str, Any] | None = None,
    work_item_id: str | None = None,
    run_id: str | None = None,
    branch_head: str | None = None,
    payload: dict[str, Any] | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Strong-typed HITL entrypoint for zero-choice informational notices (`admission_class='notice'`)."""
    notice_origin = {**dict(origin or {}), "kind": ORIGIN_NOTICE}
    return _open_item(
        state_root,
        hitl_type=hitl_type,
        title=title,
        body=body,
        choices=[],
        urgency=urgency,
        origin=notice_origin,
        gate=gate,
        hard_gate=False,
        quick_replies=quick_replies,
        outcome=outcome,
        admission_class="notice",
        work_item_id=work_item_id,
        run_id=run_id,
        branch_head=branch_head,
        payload=payload,
        now=now,
        _caller="post_notice",
    )


def open_item(state_root: Path, **kwargs: Any) -> dict[str, Any]:
    """Fail-closed compatibility alias; external production code must use the 4 typed entrypoints."""
    return _open_item(state_root, _caller="open_item", **kwargs)


def get(state_root: Path, item_id: str) -> dict[str, Any]:
    item = _fold(state_root).get(_validate_id(item_id))
    if item is None:
        raise HitlError(f"HITL item {item_id!r} not found", "not_found")
    return item


def is_notice(item: dict[str, Any]) -> bool:
    """True for zero-choice informational notices/digests (`origin.kind == 'notice'`)."""
    origin = item.get("origin") or {}
    return origin.get("kind") == "notice" and not item.get("choices")


def list_items(state_root: Path, status: str | None = "open", *, include_notices: bool = True) -> list[dict[str, Any]]:
    """Items oldest first; `status=None` lists all. A missing file is an empty list."""
    if status is not None and status not in STATUSES:
        raise HitlError(f"status must be one of: {', '.join(STATUSES)}", "usage")
    out = [
        i for i in _fold(state_root).values()
        if (status is None or i.get("status") == status) and (include_notices or not is_notice(i))
    ]
    out.sort(key=lambda i: i.get("created_at") or "")
    return out


def _update(state_root: Path, item_id: str, changes: dict[str, Any], now: dt.datetime | None = None) -> dict[str, Any]:
    with _lock(state_root, LOCK_FILE):
        item = _fold(state_root).get(item_id)
        if item is None:
            raise HitlError(f"HITL item {item_id!r} not found", "not_found")
        ts = _now_iso(now)
        _append_event(state_root, {"ev": "update", "id": item_id, "at": ts, "set": changes})
        return {**item, **changes, "updated_at": ts}


def _close(
    state_root: Path,
    item_id: str,
    *,
    reason: str,
    answer: str | None,
    answer_text: str | None,
    by: str | None,
    now: dt.datetime | None = None,
    answer_meta: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Close under the store lock; the flag says whether this call did the closing."""
    item_id = _validate_id(item_id)
    if not isinstance(reason, str) or not reason.strip():
        raise HitlError("close needs a reason", "usage")
    with _lock(state_root, LOCK_FILE):
        item = _fold(state_root).get(item_id)
        if item is None:
            raise HitlError(f"HITL item {item_id!r} not found", "not_found")
        if item.get("status") == "closed":
            if (answer is not None and item.get("answer") == answer and item.get("answer_text") == answer_text
                    and (answer_meta is None or item.get("answer_meta") == answer_meta)):
                return item, False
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
        if answer_meta is not None:
            changes["answer_meta"] = dict(answer_meta)
        ts = _now_iso(now)
        _append_event(state_root, {"ev": "close", "id": item_id, "at": ts, "set": changes})
        return {**item, **changes, "updated_at": ts}, True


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
    return _close(state_root, item_id, reason=reason, answer=answer, answer_text=answer_text, by=by, now=now)[0]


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


# Types whose deadline never applies a default: triage (H1) stays as it is and acceptance
# or release (H4, H5) keeps waiting.
WAIT_TYPES = frozenset({"triage_decision", "acceptance_release"})


def due_defaults(state_root: Path, now: dt.datetime | None = None) -> list[dict[str, Any]]:
    """Open items past their deadline with a value to apply; each copy carries `apply`.

    Only an explicit `default` is ever applied (never `recommended`); a hard gate applies
    "do not". Triage and acceptance/release items, and items without a default, stay open.
    """
    cur = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    out = []
    for item in list_items(state_root, status="open"):
        due = _parse_iso(item.get("deadline"))
        if due is None or due > cur or item.get("hitl_type") in WAIT_TYPES:
            continue
        value = DO_NOT if item.get("hard_gate") else item.get("default")
        if value is None:
            continue
        out.append({**item, "apply": value})
    return out


# -- outlets -----------------------------------------------------------------

ITEM_FIELDS = ("id", "hitl_type", "title", "body", "choices", "recommended", "deadline", "urgency", "quick_replies",
               "outcome")


def load_outlet(loome_root: Path, name: str):
    """Load `adapters/<name>/handoff/outlet.py`, else `adapters/<name>/notify/outlet.py`, by path."""
    if not _OUTLET_NAME_RE.fullmatch(name or ""):
        raise HitlError(f"invalid outlet name {name!r}", "usage")
    for port in ("handoff", "notify"):
        path = Path(loome_root) / "adapters" / name / port / "outlet.py"
        if path.is_symlink() or not path.is_file():
            continue
        spec = importlib.util.spec_from_file_location(f"loome_hitl_outlet_{name}", path)
        if spec is None or spec.loader is None:
            continue
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        if not callable(getattr(mod, "send", None)):
            raise HitlError(f"outlet {name!r} at {path} does not expose callable `send`", "adapter_invalid")
        return mod
    raise HitlError(f"no outlet adapter for {name!r} (adapters/{name}/handoff|notify/outlet.py)", "adapter_missing")


def _route_for(delivery_cfg: dict[str, Any] | None, state_root: Path, item: dict[str, Any]) -> dict[str, Any] | None:
    try:
        return routing_mod.resolve_hitl_route(
            delivery_cfg if isinstance(delivery_cfg, dict) else {}, item["hitl_type"], state_root=state_root,
        )
    except routing_mod.RoutingError:
        return None


def _owner_dm(delivery_cfg: dict[str, Any] | None, state_root: Path) -> dict[str, str] | None:
    """The routing owner's direct-message address `{"adapter", "target"}`, if identities define one."""
    cfg = delivery_cfg if isinstance(delivery_cfg, dict) else {}
    roles = cfg.get("roles") if isinstance(cfg.get("roles"), dict) else {}
    hcfg = cfg.get("hitl") if isinstance(cfg.get("hitl"), dict) else {}
    ids = routing_mod.load_identities(state_root)
    owner = routing_mod.canonical_user(roles.get("owner"), ids)
    default_adapter = hcfg.get("default_adapter") if isinstance(hcfg.get("default_adapter"), str) else None
    actor = routing_mod.resolve_channel_actor(owner, default_adapter, ids)
    target = actor and (actor.get("actor_id") or actor.get("conversation_id"))
    return {"adapter": actor["adapter"], "target": str(target)} if target else None


def _context(state_root: Path, item: dict[str, Any], handoff_cfg: dict[str, Any] | None,
             delivery_cfg: dict[str, Any] | None) -> dict[str, Any]:
    route = _route_for(delivery_cfg, state_root, item)
    zone = (route or {}).get("trust_zone") or routing_mod.DEFAULT_ROUTES.get(item["hitl_type"], {}).get("trust_zone")
    settings = load_config(state_root).get("outlet_settings")
    return {
        "handoff": handoff_cfg if isinstance(handoff_cfg, dict) else {},
        "trust_zone": zone if zone in routing_mod.TRUST_ZONES else "internal_im",
        "owner_dm": _owner_dm(delivery_cfg, state_root),
        "outlet_settings": settings if isinstance(settings, dict) else {},
    }


def _outlet_ctx(ctx: dict[str, Any], name: str) -> dict[str, Any]:
    """What an outlet sees: the owner's DM address and its own `outlet_settings` entry."""
    own = (ctx.get("outlet_settings") or {}).get(name)
    return {"owner_dm": ctx["owner_dm"], "settings": dict(own) if isinstance(own, dict) else {}}


def _check_target(tgt: Any, ctx: dict[str, Any], channel_origin: Any,
                  allow_device: bool = True) -> tuple[bool, str | None]:
    """G2 for a declared target; returns `(owner_only, error)`. A missing target fails closed.

    Replies pass `allow_device=False`: a reply always goes through G2 and G3."""
    if not isinstance(tgt, dict):
        return False, "outlet declares no target (fail closed)"
    if tgt.get("owner_device") is True:
        if not allow_device:
            return False, "an owner-device target cannot receive a reply"
        return True, None  # the owner's own machine: no external recipient to allowlist
    adapter, kind, target = (str(tgt.get(k) or "") for k in ("adapter", "target_kind", "target"))
    g2 = drafts_mod.check_allowlist(adapter, kind, target, handoff_cfg=ctx["handoff"],
                                    channel_origin=channel_origin if isinstance(channel_origin, dict) else None)
    if not g2["allowed"]:
        return False, f"G2 target not allowed: {g2['reason']}"
    dm = ctx["owner_dm"]
    return bool(kind == "dm" and dm and dm["adapter"] == adapter and dm["target"] == target), None


def _scan_text(text: str, ctx: dict[str, Any]) -> list[str]:
    return drafts_mod.scan_trust_zone(text, ctx["trust_zone"], handoff_cfg=ctx["handoff"])["findings"]


# Stands in an outlet's copy for the words of a run that G1 does not let out.
WITHHELD = "(not sent: this may contain a credential; `hitl show` on the host has the redacted text)"


def _findings(view: dict[str, Any], ctx: dict[str, Any]) -> list[str]:
    """G1 findings over everything an outlet would get of an item."""
    quick = [part for q in view.get("quick_replies") or [] for part in (q["label"], q["text"])]
    return _scan_text("\n".join([view.get("title") or "", view.get("body") or "", *(view.get("choices") or []), *quick,
                                 *_strings(view.get("outcome")), *_strings(view.get("payload"))]), ctx)


def _sendable(view: dict[str, Any], ctx: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """What may leave of an item, and the G1 findings that stop it. A question with an `outcome` quotes a
    run's own words: when G1 stops it, all of them are withheld (the secret may stand on any other line than
    the word that gives it away), so the owner still hears of the question. The copy passes the same scan."""
    findings = _findings(view, ctx)
    if not findings or not view.get("outcome"):
        return view, findings
    details = (view["body"] or "").rpartition("\n\n")[2]  # the mechanics are the last paragraph
    copy = {**view, "body": f"{WITHHELD}\n\n{details}", "outcome": {"summary": WITHHELD}}
    if view.get("payload") is not None:
        copy["payload"] = {"kind": (view["payload"] or {}).get("kind", "unknown"), "withheld": True}
    return (view, findings) if _findings(copy, ctx) else (copy, [])


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    parts = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    return [s for v in parts for s in _strings(v)]


def _send_one(item: dict[str, Any], name: str, ctx: dict[str, Any], loome_root: Path, confirmed: bool) -> dict[str, Any]:
    """Load one outlet and apply G1-G3 and the send; returns a receipt (`ok` false on any failure)."""
    def fail(msg: str) -> dict[str, Any]:
        return {"ok": False, "outlet": name, "error": msg}
    try:
        mod = load_outlet(loome_root, name)
        view = {k: item.get(k) for k in ITEM_FIELDS}
        view, findings = _sendable(view, ctx)
        if findings:
            return fail("G1 trust-zone violation: " + ", ".join(findings))
        target_fn = getattr(mod, "target", None)
        tgt = target_fn(view, _outlet_ctx(ctx, name)) if callable(target_fn) else None
        owner_only, err = _check_target(tgt, ctx, (item.get("origin") or {}).get("channel_origin"))
        if err:
            return fail(err)
        if not owner_only and not confirmed:
            return fail("G3 confirmation required: recipient is not the owner alone")
        receipt = mod.send(view, _outlet_ctx(ctx, name))
    except Exception as exc:  # noqa: BLE001 - one outlet's failure never aborts the others
        return fail(f"{type(exc).__name__}: {exc}")
    receipt = dict(receipt) if isinstance(receipt, dict) else {"ok": bool(receipt)}
    receipt.setdefault("ok", True)
    receipt["outlet"] = name
    receipt.setdefault("sent_at", _now_iso())
    return receipt


def _deliver(state_root: Path, item_id: str, loome_root: Path, ac: dict[str, Any], handoff_cfg, delivery_cfg,
             confirmed: bool) -> dict[str, Any]:
    """Send one item to every configured outlet without a receipt yet (G4). Caller holds the send lock."""
    item = get(state_root, item_id)  # re-read under the lock: another process may have sent already
    if item.get("status") != "open":
        return item
    try:
        ctx, ctx_err = _context(state_root, item, handoff_cfg, delivery_cfg), None
    except Exception as exc:  # noqa: BLE001 - a bad routing or identities config must not abort the flush
        ctx, ctx_err = None, f"context failed: {type(exc).__name__}: {exc}"
    sent = dict(item.get("sent") or {})
    errors: dict[str, str] = {}
    for name in configured_outlets(ac):
        if name in sent:
            continue  # G4: one receipt per (item id, outlet)
        if name == LOCAL_OUTLET:
            sent[name] = {"ok": True, "outlet": name, "visible": True, "sent_at": _now_iso()}
            continue
        if ctx is None:
            errors[name] = ctx_err or "context failed"
            continue
        receipt = _send_one(item, name, ctx, loome_root, confirmed)
        if receipt.get("ok"):
            sent[name] = receipt
        else:
            errors[name] = str(receipt.get("error") or "send failed")
    pending = [n for n in configured_outlets(ac) if n not in sent]
    done = _update(state_root, item_id, {"sent": sent, "send_errors": errors, "queued": bool(pending)})
    origin = done.get("origin") or {}
    if not pending and (origin.get("kind"), origin.get("record_kind")) == WORK_ITEM_OVERVIEW:
        try:
            done = _close(state_root, item_id, reason="notice", answer=None, answer_text=None, by="notice")[0]
        except HitlError as exc:
            if exc.code != "conflict":
                raise
            done = get(state_root, item_id)
    return done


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
        with _lock(state_root, SEND_LOCK_FILE):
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
    only: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Send every queued open item together (only those in `only` when given). Writes nothing when nothing is queued."""
    queued = [i for i in list_items(state_root, status="open")
              if i.get("queued") and i.get("policy") in (None, "send") and (only is None or i["id"] in only)]
    if not queued:
        return []
    root = Path(loome_root) if loome_root else LOOME_ROOT
    ac = load_config(state_root)
    results = []
    with _lock(state_root, SEND_LOCK_FILE):
        for item in queued:
            fresh = get(state_root, item["id"])
            if fresh.get("status") != "open" or not fresh.get("queued"):
                continue
            done = _deliver(state_root, fresh["id"], root, ac, handoff_cfg, delivery_cfg, confirmed)
            results.append({"id": done["id"], "sent": sorted(done["sent"]), "errors": done["send_errors"],
                            "queued": done["queued"]})
    return results


# -- answers -----------------------------------------------------------------

ORIGIN_RUN = "run"
ORIGIN_CHAT = "chat_thread"
# A record owned by another CLI (for example a work item): answering only closes the item
# and hands the answer back; the owning CLI applies it.
ORIGIN_RECORD = "record"
ORIGIN_EXTERNAL_WAIT = "external_wait"
ORIGIN_NOTICE = "notice"
ORIGIN_SUMMARY = "summary"
EMPTY_ORIGIN_KINDS = (None, "", ORIGIN_NOTICE, ORIGIN_SUMMARY)
# The work-item overview (`origin` kind and record_kind): nothing to answer, so it closes once every configured
# outlet took it. Other notices are closed by whoever opened them.
WORK_ITEM_OVERVIEW = ("notice", "work_item")
RUN_MODES = ("deferred_tool", "question")


def _check_origin(origin: dict[str, Any]) -> str:
    kind = origin.get("kind")
    if kind in EMPTY_ORIGIN_KINDS:
        return kind or ORIGIN_NOTICE
    if kind == ORIGIN_RUN:
        if origin.get("mode") not in RUN_MODES or not origin.get("run_id"):
            raise HitlError("run origin needs mode (deferred_tool|question) and run_id", "invalid")
    elif kind == ORIGIN_CHAT:
        if not isinstance(origin.get("outlet"), str):
            raise HitlError("chat_thread origin needs an outlet name", "invalid")
    elif kind == ORIGIN_RECORD:
        if not (isinstance(origin.get("record_kind"), str) and origin["record_kind"].strip()
                and isinstance(origin.get("ref"), str) and origin["ref"].strip()):
            raise HitlError("record origin needs record_kind and ref", "invalid")
    elif kind == ORIGIN_EXTERNAL_WAIT:
        if not (isinstance(origin.get("wait_id"), str) and origin["wait_id"].strip()):
            raise HitlError("external_wait origin needs wait_id", "invalid")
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


def _reply(state_root: Path, item_id: str, loome_root: Path, handoff_cfg, delivery_cfg, reply_text: str,
           confirmed: bool) -> dict[str, Any]:
    """Send the thread reply once (G4 key `(item id, "reply")`); retries only after a recorded failure."""
    with _lock(state_root, SEND_LOCK_FILE):
        item = get(state_root, item_id)
        prior = item.get("reply")
        if isinstance(prior, dict) and prior.get("ok"):
            return prior
        origin = item.get("origin") or {}
        dispatch: dict[str, Any] = {"kind": ORIGIN_CHAT, "outlet": origin["outlet"]}
        try:
            ctx = _context(state_root, item, handoff_cfg, delivery_cfg)
            mod = load_outlet(loome_root, origin["outlet"])
            reply_fn = getattr(mod, "reply", None)
            target_fn = getattr(mod, "reply_target", None)
            if not callable(reply_fn):
                raise HitlError(f"outlet {origin['outlet']!r} does not support reply", "adapter_invalid")
            owner_only, err = _check_target(
                target_fn(origin, _outlet_ctx(ctx, origin["outlet"])) if callable(target_fn) else None,
                ctx, origin.get("channel_origin") or origin.get("thread"), allow_device=False,
            )
            findings = _scan_text(reply_text, ctx)
            if err:
                dispatch.update(ok=False, error=err)
            elif findings:
                dispatch.update(ok=False, error="G1 trust-zone violation: " + ", ".join(findings))
            elif not owner_only and not confirmed:
                dispatch.update(ok=False, error=f"G3 confirmation required: the thread is not the owner alone; "
                                                f"reply text: {reply_text!r}")
            else:
                receipt = reply_fn(origin, reply_text, _outlet_ctx(ctx, origin["outlet"]))
                dispatch.update(receipt if isinstance(receipt, dict) else {"ok": bool(receipt)})
                dispatch.setdefault("ok", True)
        except Exception as exc:  # noqa: BLE001 - the answer is recorded; report the reply failure
            dispatch.update(ok=False, error=f"{type(exc).__name__}: {exc}")
        _update(state_root, item_id, {"reply": dispatch})
        return dispatch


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
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate and record an answer, then dispatch it by `origin.kind` (once).

    `meta` is optional structured data stored with the answer (`answer_meta`) and returned in a
    `record` dispatch; an identical re-answer may repeat it or omit it, but not change it.

    `run`: drop a wake file for the tick (which resumes the session); nothing resumes here.
    `record`: only closes and returns the dispatch for the record's owning CLI to apply.
    `chat_thread`: the origin outlet's `reply`, under G1, G2 and G3 on the outlet's declared
    reply target (G3 is skipped only for a direct message to the owner). A reply that was
    refused or failed is retried by an identical re-answer, e.g. with `confirmed=True`.
    """
    item = get(state_root, item_id)
    if not isinstance(by, str) or not by.strip():
        raise HitlError("answer needs --by", "usage")
    if not isinstance(choice, str) or not choice.strip():
        raise HitlError("answer needs a choice or free text", "usage")
    choice = choice.strip()
    if item.get("status") == "open":
        allowed = list(item.get("choices") or [])
        if allowed:
            extra = {item.get("default")} - {None}
            if item.get("hard_gate"):
                extra.add(DO_NOT)
            if choice not in allowed and choice not in extra:
                raise HitlError(f"{choice!r} is not one of the choices: {', '.join(allowed)}", "usage")
        _check_origin(item.get("origin") or {})  # before closing, so an unsupported item stays open
    closed, did_close = _close(state_root, item["id"], reason="answered", answer=choice, answer_text=text,
                               by=by.strip(), answer_meta=meta)
    origin = closed.get("origin") or {}
    kind = origin.get("kind")
    if kind == ORIGIN_RUN:
        # Touched on every identical re-answer too (idempotent): this closes the crash window
        # between closing the item and dropping the wake file.
        path = _touch_wake(state_root, closed["id"])
        token = closed.get("callback_token") or closed["id"]
        wake_mod.drop_run(
            state_root, origin["run_id"], token=token, source="hitl_answer",
            touch_wake=False, wake_name=closed["id"],
        )
        return {
            "item": closed,
            "dispatch": {
                "kind": ORIGIN_RUN,
                "mode": origin["mode"],
                "run_id": origin["run_id"],
                "callback_token": closed.get("callback_token"),
                "wake": str(path),
            },
        }
    if kind == ORIGIN_RECORD:
        return {"item": closed, "dispatch": {
            "kind": ORIGIN_RECORD, "record_kind": origin["record_kind"], "ref": origin["ref"],
            "basis": origin.get("basis"), "answer": closed.get("answer"), "text": closed.get("answer_text"),
            "meta": closed.get("answer_meta")}}
    if kind == ORIGIN_EXTERNAL_WAIT:
        path = _touch_wake(state_root, closed["id"])
        return {"item": closed, "dispatch": {
            "kind": ORIGIN_EXTERNAL_WAIT,
            "did_close": did_close,
            "wait_id": origin["wait_id"],
            "run_id": origin.get("run_id"),
            "work_item_ref": origin.get("work_item_ref"),
            "answer": closed.get("answer"),
            "text": closed.get("answer_text"),
            "wake": str(path),
        }}
    if kind in EMPTY_ORIGIN_KINDS:
        return {"item": closed, "dispatch": {"kind": ORIGIN_NOTICE if kind == ORIGIN_NOTICE else "none"}}
    if kind != ORIGIN_CHAT:
        return {"item": closed, "dispatch": {"kind": "none", "note": "already answered"}}
    prior = closed.get("reply")
    if not did_close and isinstance(prior, dict) and prior.get("ok"):
        return {"item": closed, "dispatch": prior}
    root = Path(loome_root) if loome_root else LOOME_ROOT
    dispatch = _reply(state_root, closed["id"], root, handoff_cfg, delivery_cfg, redact(text if text else choice),
                      confirmed)
    return {"item": get(state_root, closed["id"]), "dispatch": dispatch}


def _item_age_days(item: dict[str, Any], cur: dt.datetime) -> float | None:
    ts = _parse_iso(item.get("created_at")) or _parse_iso(item.get("updated_at"))
    if ts is None:
        return None
    return (cur - ts).total_seconds() / 86400.0


def _is_noted_notice(item: dict[str, Any]) -> bool:
    origin = item.get("origin") or {}
    return origin.get("kind") in EMPTY_ORIGIN_KINDS and list(item.get("choices") or []) == ["noted"]


TERMINAL_RUN_STATUSES = frozenset({"done", "ready", "closed", "failed"})


def sweep(
    state_root: Path,
    *,
    older_than_days: float = 7,
    notices: bool = True,
    noted_notices: bool = True,
    stale_runs: bool = False,
    apply: bool = False,
    by: str | None = None,
    now: dt.datetime | None = None,
    run_status: Any = None,
) -> dict[str, Any]:
    """Find (and optionally close) stale HITL notices and obsolete run H6 items."""
    if (isinstance(older_than_days, bool) or not isinstance(older_than_days, (int, float))
            or not math.isfinite(older_than_days) or older_than_days < 0):
        raise HitlError("--older-than-days must be a finite non-negative number", "usage")
    if apply and (not isinstance(by, str) or not by.strip()):
        raise HitlError("sweep --apply needs --by", "usage")
    cur = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    candidates: list[dict[str, Any]] = []
    closed: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for item in list_items(state_root, status="open"):
        age = _item_age_days(item, cur)
        if age is None or age < older_than_days:
            continue
        age_rounded = round(max(0.0, age), 2)
        if item.get("hard_gate"):
            skipped.append({"id": item["id"], "title": item["title"], "reason": "hard_gate"})
            continue
        if (item.get("origin") or {}).get("purpose") == "failure_escalation":
            skipped.append({"id": item["id"], "title": item["title"], "reason": "failure_escalation"})
            continue
        if (item.get("outcome") or {}).get("needs"):
            skipped.append({"id": item["id"], "title": item["title"], "reason": "has_outcome_needs"})
            continue
        category = action = close_reason = close_answer = None
        is_n = notices and is_notice(item)
        is_nn = not is_n and notices and noted_notices and _is_noted_notice(item)
        if is_n or is_nn:
            if item.get("urgency") == "blocking":
                skipped.append({"id": item["id"], "title": item["title"], "reason": "blocking"})
                continue
            if is_n:
                category, action, close_reason = "notice", "close:expired_notice", "expired_notice"
            else:
                category, action, close_reason, close_answer = "noted_notice", "answer:noted", "answered", "noted"
        elif stale_runs and item.get("gate") == "H6" and (item.get("origin") or {}).get("kind") == ORIGIN_RUN:
            if not callable(run_status):
                skipped.append({"id": item["id"], "title": item["title"], "reason": "unverified_run_state"})
                continue
            run_id = (item.get("origin") or {}).get("run_id")
            status = run_status(run_id) if run_id else None
            if status in TERMINAL_RUN_STATUSES:
                category, action, close_reason = "stale_run", "close:swept_stale", "swept_stale"
            elif status is None:
                if item.get("urgency") == "blocking":
                    skipped.append({"id": item["id"], "title": item["title"], "reason": "blocking"})
                    continue
                if list(item.get("choices") or []) == ["keep waiting"]:
                    skipped.append({"id": item["id"], "title": item["title"], "reason": "prepare_failed_blocker"})
                    continue
                category, action, close_reason = "stale_run", "close:swept_stale", "swept_stale"
            else:
                skipped.append({"id": item["id"], "title": item["title"], "reason": "active_run"})
                continue
        if category is None:
            continue
        entry = {
            "id": item["id"],
            "title": item["title"],
            "category": category,
            "age_days": age_rounded,
            "action": action,
        }
        candidates.append(entry)
        if apply:
            try:
                res = close_item(state_root, item["id"], reason=close_reason, answer=close_answer,
                                 by=by.strip(), now=cur)
                closed.append({**entry, "status": res["status"], "close_reason": res["close_reason"]})
            except HitlError as exc:
                skipped.append({"id": item["id"], "title": item["title"], "reason": str(exc)})
    return {
        "dry_run": not apply,
        "candidates": candidates,
        "closed": closed,
        "skipped": skipped,
    }
