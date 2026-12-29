"""Human-gated outbound handoff draft store enforcing invariants G1-G4.

Storage under `<state-root>/handoff/` (dir 0700, files 0600, O_NOFOLLOW):
- `drafts/<id>.json`: pending, deferred, queued, rejected, or sent draft records.
- `sent.jsonl`: append-only idempotent delivery receipts (G4).
- `suppression.jsonl`: append-only rejection cooldown records (default 30d).

Invariants:
- G1: Trust-zone secret and internal-identifier scan before draft creation and send.
- G2: Explicit target allowlist check (fail-closed unless allowlisted or matching
      `channel_origin` when `allow_origin_targets` is enabled).
- G3: External send requires `--confirm` and exact `payload_sha256` match.
- G4: Idempotent delivery receipt written only after external send succeeds,
      producing `reporter_notified` gate evidence.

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
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]
WORKFLOW_DIR = LOOME_ROOT / "core" / "delivery-workflow"
if str(LOOME_ROOT) not in sys.path:
    sys.path.insert(0, str(LOOME_ROOT))
if str(WORKFLOW_DIR) not in sys.path:
    sys.path.append(str(WORKFLOW_DIR))

import signals as signals_mod  # noqa: E402
from core.handoff.routing import TRUST_ZONES  # noqa: E402

HANDOFF_DIRNAME = "handoff"
DRAFTS_DIRNAME = "drafts"
SENT_LOG = "sent.jsonl"
SUPPRESSION_LOG = "suppression.jsonl"
LOCK_FILE = ".lock"
DEFAULT_REJECTION_COOLDOWN_DAYS = 30
DRAFT_STATUSES = ("pending", "deferred", "queued", "rejected", "sent")
TARGET_KINDS = ("group", "dm", "issue", "review", "channel")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{4,80}$")
_SAFE_ADAPTER_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


class HandoffError(ValueError):
    def __init__(self, message: str, code: str = "invalid", extra: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.extra = extra or {}


def _uuid7() -> str:
    ms = time.time_ns() // 1_000_000
    rand = int.from_bytes(os.urandom(10), "big")
    rand_a = rand >> 68 & 0xFFF
    rand_b = rand & ((1 << 62) - 1)
    value = (ms & ((1 << 48) - 1)) << 80 | 0x7 << 76 | rand_a << 64 | 0b10 << 62 | rand_b
    return str(uuid.UUID(int=value))


def new_draft_id() -> str:
    return f"hd-{_uuid7()}"


def new_receipt_id() -> str:
    return f"hr-{_uuid7()}"


def handoff_dir(state_root: Path) -> Path:
    return Path(state_root) / HANDOFF_DIRNAME


def drafts_dir(state_root: Path) -> Path:
    return handoff_dir(state_root) / DRAFTS_DIRNAME


def sent_log_path(state_root: Path) -> Path:
    return handoff_dir(state_root) / SENT_LOG


def suppression_log_path(state_root: Path) -> Path:
    return handoff_dir(state_root) / SUPPRESSION_LOG


def _reject_symlink(path: Path) -> None:
    if path.is_symlink():
        raise HandoffError(f"{path}: refusing to traverse or modify symlink", "security")


def _ensure_private_dir(path: Path) -> None:
    _reject_symlink(path)
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


@contextmanager
def _handoff_lock(state_root: Path):
    hdir = handoff_dir(state_root)
    _ensure_private_dir(hdir)
    _ensure_private_dir(hdir / DRAFTS_DIRNAME)
    lock_file = hdir / LOCK_FILE
    _reject_symlink(lock_file)
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(lock_file), flags, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield hdir
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _append_jsonl_nofollow(path: Path, line: str) -> None:
    _reject_symlink(path.parent)
    _reject_symlink(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags, 0o600)
    except OSError as exc:
        raise HandoffError(f"{path}: cannot open file ({exc})") from exc
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        os.fchmod(fh.fileno(), 0o600)
        fh.write(line)


def _write_atomic(path: Path, text: str, mode: int = 0o600) -> None:
    _reject_symlink(path.parent)
    _reject_symlink(path)
    _ensure_private_dir(path.parent)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    _reject_symlink(path.parent)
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


def _parse_iso(value: str | None) -> dt.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=dt.timezone.utc)


def _validate_draft_id(draft_id: str) -> str:
    if not isinstance(draft_id, str) or not _SAFE_ID_RE.fullmatch(draft_id.strip()):
        raise HandoffError(f"invalid draft id {draft_id!r}", "usage")
    return draft_id.strip()


def _is_safe_media_name(name: str) -> bool:
    if not name or "\x00" in name or name.startswith(".") or "/" in name or "\\" in name or ".." in name:
        return False
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in name):
        return False
    return Path(name).name == name


_SAFE_MEDIA_ITEM_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}$")


def _normalize_media_descriptors(media: Any) -> list[dict[str, Any]]:
    """Keep only portable verification-image descriptor fields (fail-closed; never raw local paths)."""
    if not isinstance(media, list) or not media:
        return []
    out: list[dict[str, Any]] = []
    for raw in media[:10]:
        if not isinstance(raw, dict):
            continue
        # Fail closed: require explicit role == "verification" (never default missing/empty role).
        role = str(raw.get("role") or "").strip().lower()
        if role != "verification":
            continue
        name = str(raw.get("name") or "").strip()
        if not _is_safe_media_name(name):
            continue
        raw_ref = str(raw.get("item_ref") or "").strip()
        if raw_ref and (not _SAFE_MEDIA_ITEM_REF_RE.fullmatch(raw_ref) or ".." in raw_ref):
            continue
        desc: dict[str, Any] = {
            "item_ref": raw_ref,
            "name": name,
            "role": "verification",
        }
        for k in ("sha256", "mime", "alt"):
            v = raw.get(k)
            if isinstance(v, str) and v.strip():
                desc[k] = v.strip()
        b = raw.get("bytes")
        if isinstance(b, int) and not isinstance(b, bool) and b >= 0:
            desc["bytes"] = b
        out.append(desc)
    return out


def _call_sender(
    send_fn: Callable[..., dict[str, Any]],
    draft: dict[str, Any],
    *,
    dry_run: bool,
    state_root: Path | None = None,
) -> dict[str, Any]:
    """Invoke `send_fn`, forwarding `state_root` when accepted (keeps legacy test lambdas working)."""
    import inspect  # noqa: PLC0415

    accepts_sr = False
    try:
        sig = inspect.signature(send_fn)
        accepts_sr = "state_root" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        accepts_sr = False
    if accepts_sr:
        return send_fn(draft, dry_run=dry_run, state_root=state_root)
    return send_fn(draft, dry_run=dry_run)


def payload_hash(draft: dict[str, Any]) -> str:
    """Canonical SHA-256 over every field delivered externally."""
    canonical: dict[str, Any] = {
        "adapter": draft.get("adapter") or "",
        "target_kind": draft.get("target_kind") or "",
        "target": draft.get("target") or "",
        "title": draft.get("title") or "",
        "body": draft.get("body") or "",
        "mention": draft.get("mention") or [],
        "trust_zone": draft.get("trust_zone") or "internal_im",
    }
    if isinstance(draft.get("metadata"), dict) and draft["metadata"]:
        canonical["metadata"] = draft["metadata"]
    if isinstance(draft.get("media"), list) and draft["media"]:
        canonical["media"] = draft["media"]
    blob = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _collect_strings(value: Any, parts: list[str]) -> None:
    if isinstance(value, (str, int, float, bool)):
        s = str(value).strip()
        if s:
            parts.append(s)
    elif isinstance(value, dict):
        for k, v in value.items():
            k_str = str(k).strip()
            if isinstance(v, (str, int, float, bool)):
                v_str = str(v).strip()
                if k_str and v_str:
                    parts.append(f"{k_str}: {v_str}")
                elif k_str:
                    parts.append(k_str)
                elif v_str:
                    parts.append(v_str)
            else:
                if k_str:
                    parts.append(k_str)
                if v is not None:
                    _collect_strings(v, parts)
    elif isinstance(value, (list, tuple)):
        for v in value:
            _collect_strings(v, parts)


def _g1_text(
    title: str | None,
    body: str | None,
    mention: list[Any] | None = None,
    metadata: dict[str, Any] | None = None,
    media: list[dict[str, Any]] | None = None,
) -> str:
    """Combine every externally delivered text field for G1 trust-zone scanning."""
    parts: list[str] = []
    if title:
        parts.append(str(title))
    if body:
        parts.append(str(body))
    for m in mention or []:
        _collect_strings(m, parts)
    if isinstance(metadata, dict) and metadata:
        _collect_strings(metadata, parts)
    for item in media or []:
        if isinstance(item, dict):
            if item.get("name"):
                parts.append(str(item["name"]))
            if item.get("alt"):
                parts.append(str(item["alt"]))
    return "\n".join(parts)


def combined_g1_text(
    title: str | None,
    body: str | None,
    mention: list[Any] | None = None,
    metadata: dict[str, Any] | None = None,
    media: list[dict[str, Any]] | None = None,
) -> str:
    """Combine every externally delivered text field for G1 trust-zone scanning."""
    return _g1_text(title, body, mention, metadata, media)


# -- G1: Trust-zone scanner --------------------------------------------------

def scan_trust_zone(
    text: str,
    trust_zone: str,
    handoff_cfg: dict[str, Any] | None = None,
    repos: list[str] | None = None,
) -> dict[str, Any]:
    """G1: Scan outbound text for secrets/PII across all zones and internal identifiers in public_oss."""
    if trust_zone not in TRUST_ZONES:
        raise HandoffError(f"unknown trust_zone {trust_zone!r}; expected one of: {', '.join(TRUST_ZONES)}", "usage")
    findings: list[str] = []
    if text:
        hit = signals_mod.find_sensitive_data(text)
        if hit and hit not in findings:
            findings.append(hit)
        if trust_zone == "public_oss":
            cfg = handoff_cfg if isinstance(handoff_cfg, dict) else {}
            blocklist = list(cfg.get("public_oss_blocklist") or [])
            for r in repos or []:
                if isinstance(r, str) and r.strip() and r.strip() not in blocklist:
                    blocklist.append(r.strip())
            low = text.lower()
            for token in blocklist:
                if not isinstance(token, str) or len(token.strip()) < 3:
                    continue
                t = token.strip().lower()
                if t in low:
                    tag = f"internal_identifier:{token.strip()}"
                    if tag not in findings:
                        findings.append(tag)
    return {"clean": not findings, "findings": findings, "trust_zone": trust_zone}


# -- G2: Allowlist check -----------------------------------------------------

def check_allowlist(
    adapter: str,
    target_kind: str,
    target: str,
    handoff_cfg: dict[str, Any] | None = None,
    *,
    channel_origin: dict[str, Any] | None = None,
    trust_zone: str | None = None,
) -> dict[str, Any]:
    """G2: Fail-closed target allowlist check."""
    cfg = handoff_cfg if isinstance(handoff_cfg, dict) else {}
    allowed = cfg.get("allowed_targets") if isinstance(cfg.get("allowed_targets"), dict) else {}
    allow_origin = bool(cfg.get("allow_origin_targets", False))

    adapters = allowed.get("adapters")
    if adapters is not None and (not isinstance(adapters, list) or len(adapters) == 0):
        return {"allowed": False, "reason": f"adapter {adapter!r} is not in allowed_targets.adapters"}

    denied = allowed.get("denied_adapters")
    if isinstance(denied, list) and adapter in denied:
        return {"allowed": False, "reason": f"adapter {adapter!r} is denied by allowed_targets.denied_adapters"}

    # Verified stored issue origin: replying to the exact issue record that originated the
    # work item under allow_origin_targets=true (never when trust_zone is None or public_oss,
    # and never when allowed_targets.adapters is explicitly empty).
    if (
        allow_origin
        and trust_zone is not None
        and trust_zone != "public_oss"
        and target_kind == "issue"
        and isinstance(channel_origin, dict)
        and channel_origin.get("adapter") == adapter
        and channel_origin.get("conversation_type") == "issue"
        and channel_origin.get("conversation_id") == target
    ):
        return {"allowed": True, "reason": "matched issue channel_origin with allow_origin_targets=true"}

    if adapters is not None and adapter not in adapters:
        return {"allowed": False, "reason": f"adapter {adapter!r} is not in allowed_targets.adapters"}

    # Check explicit lists by target_kind or generic buckets.
    key_candidates = {
        "group": ("groups", "conversations"),
        "dm": ("users", "dms", "conversations"),
        "channel": ("channels", "conversations"),
        "issue": ("repos", "trackers"),
        "review": ("repos",),
    }.get(target_kind, ("conversations", "targets"))

    for key in key_candidates:
        vals = allowed.get(key)
        if not isinstance(vals, list):
            continue
        if target in vals:
            return {"allowed": True, "reason": f"matched allowed_targets.{key}"}
        if target_kind == "issue":
            for v in vals:
                if isinstance(v, str):
                    prefix = v.strip()
                    if prefix and (target.startswith(f"{prefix}#") or target.startswith(f"{prefix}:")):
                        return {"allowed": True, "reason": f"matched allowed_targets.{key} scope"}

    # Origin target allowlist: replying back to the exact conversation/DM/issue that originated the work item.
    if allow_origin and isinstance(channel_origin, dict) and channel_origin.get("adapter") == adapter:
        conv_type = channel_origin.get("conversation_type")
        if target_kind == "group" and conv_type == "group" and channel_origin.get("conversation_id") == target:
            return {"allowed": True, "reason": "matched group channel_origin with allow_origin_targets=true"}
        if target_kind == "dm" and conv_type == "direct" and target in (
            channel_origin.get("actor_id"),
            channel_origin.get("conversation_id"),
        ):
            return {"allowed": True, "reason": "matched direct channel_origin with allow_origin_targets=true"}
        if target_kind == "issue" and conv_type == "issue" and channel_origin.get("conversation_id") == target:
            return {"allowed": True, "reason": "matched issue channel_origin with allow_origin_targets=true"}

    return {
        "allowed": False,
        "reason": f"target {adapter}:{target_kind}:{target} is not in delivery.handoff.allowed_targets",
    }


# -- G3/G4: Draft lifecycle & dynamic sender loader --------------------------

def find_sent_receipt(state_root: Path, idempotency_key: str | None) -> dict[str, Any] | None:
    """Return the recorded G4 receipt for `idempotency_key`, or None."""
    if not idempotency_key:
        return None
    for entry in _read_jsonl(sent_log_path(state_root)):
        if entry.get("idempotency_key") == idempotency_key:
            return entry
    return None


def _find_sent_receipt(state_root: Path, idempotency_key: str | None) -> dict[str, Any] | None:
    return find_sent_receipt(state_root, idempotency_key)


def find_active_suppression(
    state_root: Path,
    keys: set[str],
    now_dt: dt.datetime | None = None,
) -> dict[str, Any] | None:
    """Return an active rejection suppression record matching any key in `keys`, or None."""
    if not keys:
        return None
    cur = (now_dt or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    for entry in reversed(_read_jsonl(suppression_log_path(state_root))):
        ekey = entry.get("suppression_key")
        if ekey not in keys:
            continue
        until = _parse_iso(entry.get("until"))
        if until is not None and cur < until:
            return entry
    return None


def _find_active_suppression(
    state_root: Path,
    keys: set[str],
    now_dt: dt.datetime | None = None,
) -> dict[str, Any] | None:
    return find_active_suppression(state_root, keys, now_dt=now_dt)


def _draft_file(state_root: Path, draft_id: str) -> Path:
    did = _validate_draft_id(draft_id)
    path = drafts_dir(state_root) / f"{did}.json"
    _reject_symlink(drafts_dir(state_root))
    _reject_symlink(path)
    return path


def _load_draft_unlocked(state_root: Path, draft_id: str) -> dict[str, Any]:
    path = _draft_file(state_root, draft_id)
    if not path.is_file():
        raise HandoffError(f"handoff draft {draft_id!r} not found", "not_found")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise HandoffError(f"cannot read draft {draft_id}: {exc}") from exc
    if not isinstance(data, dict):
        raise HandoffError(f"corrupt draft {draft_id}")
    return data


def _save_draft_unlocked(state_root: Path, draft: dict[str, Any]) -> None:
    path = _draft_file(state_root, draft["id"])
    _write_atomic(path, json.dumps(draft, ensure_ascii=False, indent=2) + "\n", mode=0o600)


def _list_drafts_unlocked(state_root: Path) -> list[dict[str, Any]]:
    ddir = drafts_dir(state_root)
    _reject_symlink(handoff_dir(state_root))
    _reject_symlink(ddir)
    if not ddir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for path in sorted(ddir.glob("*.json")):
        if path.is_symlink():
            continue
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(obj, dict) and obj.get("id"):
            out.append(obj)
    return out


def create_draft(
    state_root: Path,
    *,
    adapter: str,
    target_kind: str,
    target: str,
    body: str,
    trust_zone: str = "internal_im",
    title: str = "",
    mention: list[dict[str, Any]] | list[str] | None = None,
    metadata: dict[str, Any] | None = None,
    media: list[dict[str, Any]] | None = None,
    work_item_id: str | None = None,
    callback_id: str | None = None,
    event_name: str | None = None,
    hitl_type: str | None = None,
    channel_origin: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
    handoff_cfg: dict[str, Any] | None = None,
    repos: list[str] | None = None,
    by: str = "agent",
    now_dt: dt.datetime | None = None,
) -> dict[str, Any]:
    """Create a pending handoff draft (idempotent by idempotency_key; respects suppression cooldown)."""
    if not isinstance(adapter, str) or not _SAFE_ADAPTER_RE.fullmatch(adapter.strip()):
        raise HandoffError(f"invalid adapter name {adapter!r}", "usage")
    adapter = adapter.strip()
    if target_kind not in TARGET_KINDS:
        raise HandoffError(f"invalid target_kind {target_kind!r}; expected: {', '.join(TARGET_KINDS)}", "usage")
    if not isinstance(target, str) or not target.strip():
        raise HandoffError("target must be a non-empty string", "usage")
    target = target.strip()
    if not isinstance(body, str) or not body.strip():
        raise HandoffError("body must be a non-empty string", "usage")
    if trust_zone not in TRUST_ZONES:
        raise HandoffError(f"unknown trust_zone {trust_zone!r}", "usage")
    if metadata is not None and not isinstance(metadata, dict):
        raise HandoffError("metadata must be a JSON object", "usage")

    ts = _iso_now(now_dt)
    norm_mention = list(mention) if isinstance(mention, list) else []
    norm_meta = dict(metadata) if isinstance(metadata, dict) and metadata else None
    norm_media = _normalize_media_descriptors(media)
    idem = idempotency_key.strip() if isinstance(idempotency_key, str) and idempotency_key.strip() else None

    suppression_keys: set[str] = set()
    if idem:
        suppression_keys.add(idem)
    if work_item_id and callback_id:
        suppression_keys.add(f"{work_item_id}:{callback_id}:{adapter}:{target}")

    with _handoff_lock(state_root):
        prior_receipt = _find_sent_receipt(state_root, idem)
        if prior_receipt is not None:
            return {"status": "already_sent", "already_sent": True, "receipt": prior_receipt}

        sup = _find_active_suppression(state_root, suppression_keys, now_dt=now_dt)
        if sup is not None:
            return {"status": "suppressed", "suppressed": True, "suppression": sup}

        if idem:
            for existing in _list_drafts_unlocked(state_root):
                if existing.get("idempotency_key") == idem and existing.get("status") in ("pending", "deferred", "queued"):
                    return {**existing, "reused": True}

        norm_repos = [r.strip() for r in (repos or []) if isinstance(r, str) and r.strip()]
        combined_text = _g1_text(title, body, norm_mention, norm_meta, norm_media)
        g1 = scan_trust_zone(combined_text, trust_zone, handoff_cfg=handoff_cfg, repos=norm_repos)
        if trust_zone == "public_oss" and norm_media:
            g1["clean"] = False
            if "public_oss_media_forbidden" not in g1["findings"]:
                g1["findings"].append("public_oss_media_forbidden")
        g2 = check_allowlist(
            adapter, target_kind, target,
            handoff_cfg=handoff_cfg, channel_origin=channel_origin, trust_zone=trust_zone,
        )

        draft: dict[str, Any] = {
            "id": new_draft_id(),
            "status": "pending",
            "adapter": adapter,
            "target_kind": target_kind,
            "target": target,
            "trust_zone": trust_zone,
            "title": title or "",
            "body": body,
            "mention": norm_mention,
            "repos": norm_repos,
            "work_item_id": work_item_id,
            "callback_id": callback_id,
            "event_name": event_name,
            "hitl_type": hitl_type,
            "channel_origin": channel_origin,
            "idempotency_key": idem,
            "g1_scan": g1,
            "g2_allowlist": g2,
            "created_at": ts,
            "updated_at": ts,
            "created_by": by,
        }
        if norm_meta is not None:
            draft["metadata"] = norm_meta
        if norm_media:
            draft["media"] = norm_media
        draft["payload_sha256"] = payload_hash(draft)
        _save_draft_unlocked(state_root, draft)
        return draft


def list_sent_receipts(
    state_root: Path,
    *,
    work_item_id: str | None = None,
) -> list[dict[str, Any]]:
    """Return recorded delivery receipts from `sent.jsonl`, optionally filtered by `work_item_id`."""
    out: list[dict[str, Any]] = []
    for entry in _read_jsonl(sent_log_path(state_root)):
        if work_item_id and entry.get("work_item_id") != work_item_id:
            continue
        out.append(entry)
    return out


def list_drafts(
    state_root: Path,
    *,
    status: str | None = None,
    work_item_id: str | None = None,
) -> list[dict[str, Any]]:
    if status is not None and status not in DRAFT_STATUSES:
        raise HandoffError(f"invalid draft status {status!r}; expected: {', '.join(DRAFT_STATUSES)}", "usage")
    drafts = _list_drafts_unlocked(state_root)
    out = []
    for d in drafts:
        if status and d.get("status") != status:
            continue
        if work_item_id and d.get("work_item_id") != work_item_id:
            continue
        out.append(d)
    out.sort(key=lambda x: x.get("created_at") or "")
    return out


def get_draft(state_root: Path, draft_id: str) -> dict[str, Any]:
    return _load_draft_unlocked(state_root, draft_id)


def edit_draft(
    state_root: Path,
    draft_id: str,
    *,
    body: str | None = None,
    title: str | None = None,
    mention: list[Any] | None = None,
    metadata: dict[str, Any] | None = None,
    handoff_cfg: dict[str, Any] | None = None,
    repos: list[str] | None = None,
    by: str = "user",
    now_dt: dt.datetime | None = None,
) -> dict[str, Any]:
    if body is None and title is None and mention is None and metadata is None:
        raise HandoffError("edit needs at least one of --body, --title, --mention, or metadata", "usage")
    if metadata is not None and not isinstance(metadata, dict):
        raise HandoffError("metadata must be a JSON object", "usage")
    with _handoff_lock(state_root):
        draft = _load_draft_unlocked(state_root, draft_id)
        if draft.get("status") not in ("pending", "deferred"):
            raise HandoffError(f"draft {draft_id} is {draft.get('status')}; cannot edit", "state")
        if body is not None:
            if not isinstance(body, str) or not body.strip():
                raise HandoffError("body must be non-empty", "usage")
            draft["body"] = body
        if title is not None:
            draft["title"] = title
        if mention is not None:
            draft["mention"] = list(mention)
        if metadata is not None:
            if metadata:
                draft["metadata"] = dict(metadata)
            else:
                draft.pop("metadata", None)
        eff_repos = repos if repos is not None else draft.get("repos")
        draft_media = draft.get("media") if isinstance(draft.get("media"), list) else []
        combined = _g1_text(
            draft.get("title"), draft.get("body"), draft.get("mention"), draft.get("metadata"), draft_media,
        )
        g1 = scan_trust_zone(
            combined, draft.get("trust_zone") or "internal_im", handoff_cfg=handoff_cfg, repos=eff_repos,
        )
        if (draft.get("trust_zone") or "internal_im") == "public_oss" and draft_media:
            g1["clean"] = False
            if "public_oss_media_forbidden" not in g1["findings"]:
                g1["findings"].append("public_oss_media_forbidden")
        draft["g1_scan"] = g1
        draft["payload_sha256"] = payload_hash(draft)
        draft["updated_at"] = _iso_now(now_dt)
        draft["edited_by"] = by
        _save_draft_unlocked(state_root, draft)
        return draft


def reject_draft(
    state_root: Path,
    draft_id: str,
    *,
    reason: str,
    cooldown_days: int = DEFAULT_REJECTION_COOLDOWN_DAYS,
    by: str = "user",
    now_dt: dt.datetime | None = None,
) -> dict[str, Any]:
    if not isinstance(reason, str) or not reason.strip():
        raise HandoffError("reject needs a non-empty --reason", "usage")
    if isinstance(cooldown_days, bool) or not isinstance(cooldown_days, int) or cooldown_days < 0:
        raise HandoffError("cooldown_days must be a non-negative integer", "usage")
    cur = (now_dt or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    ts = cur.strftime("%Y-%m-%dT%H:%M:%SZ")
    until = (cur + dt.timedelta(days=cooldown_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with _handoff_lock(state_root):
        draft = _load_draft_unlocked(state_root, draft_id)
        if draft.get("status") in ("sent", "queued"):
            raise HandoffError(f"draft {draft_id} is {draft.get('status')}; cannot reject", "state")
        draft["status"] = "rejected"
        draft["rejected_at"] = ts
        draft["rejected_by"] = by
        draft["rejected_reason"] = reason.strip()
        draft["updated_at"] = ts
        _save_draft_unlocked(state_root, draft)

        sup_key = draft.get("idempotency_key") or (
            f"{draft.get('work_item_id')}:{draft.get('callback_id')}:{draft.get('adapter')}:{draft.get('target')}"
            if draft.get("work_item_id") and draft.get("callback_id")
            else f"draft:{draft_id}"
        )
        entry = {
            "suppression_key": sup_key,
            "draft_id": draft_id,
            "reason": reason.strip(),
            "by": by,
            "at": ts,
            "until": until,
        }
        _append_jsonl_nofollow(suppression_log_path(state_root), json.dumps(entry, ensure_ascii=False) + "\n")
        return {**draft, "suppression": entry}


def defer_draft(
    state_root: Path,
    draft_id: str,
    *,
    revisit_at: str,
    reason: str | None = None,
    by: str = "user",
    now_dt: dt.datetime | None = None,
) -> dict[str, Any]:
    if _parse_iso(revisit_at) is None:
        raise HandoffError(f"--revisit-at is not a valid ISO timestamp: {revisit_at!r}", "usage")
    ts = _iso_now(now_dt)
    with _handoff_lock(state_root):
        draft = _load_draft_unlocked(state_root, draft_id)
        if draft.get("status") not in ("pending", "deferred"):
            raise HandoffError(f"draft {draft_id} is {draft.get('status')}; cannot defer", "state")
        draft["status"] = "deferred"
        draft["revisit_at"] = revisit_at
        if reason:
            draft["defer_reason"] = reason.strip()
        draft["deferred_by"] = by
        draft["updated_at"] = ts
        _save_draft_unlocked(state_root, draft)
        return draft


def load_sender(loome_root: Path, adapter: str) -> Callable[..., dict[str, Any]]:
    """Dynamically load `adapters/<adapter>/handoff/sender.py:send` without naming adapters in core."""
    if not isinstance(adapter, str) or not _SAFE_ADAPTER_RE.fullmatch(adapter):
        raise HandoffError(f"invalid adapter name {adapter!r}", "usage")
    base = Path(loome_root)
    adapters_dir = base / "adapters"
    if adapters_dir.is_symlink() or not adapters_dir.is_dir():
        raise HandoffError(
            f"no handoff sender adapter found for {adapter!r} under {adapters_dir}",
            "adapter_missing",
        )
    cur = base
    for part in ("adapters", adapter, "handoff", "sender.py"):
        cur = cur / part
        if cur.is_symlink():
            raise HandoffError(
                f"refusing to load symlinked handoff sender path for {adapter!r}: {cur}",
                "security",
            )
    if not cur.is_file():
        raise HandoffError(
            f"no handoff sender adapter found for {adapter!r} at {cur}",
            "adapter_missing",
        )
    try:
        resolved_root = adapters_dir.resolve(strict=True)
        resolved_path = cur.resolve(strict=True)
    except OSError as exc:
        raise HandoffError(
            f"cannot resolve handoff sender path for {adapter!r}: {exc}",
            "adapter_missing",
        ) from exc
    if not resolved_path.is_relative_to(resolved_root):
        raise HandoffError(
            f"refusing to load handoff sender outside adapters root for {adapter!r}",
            "security",
        )
    spec = importlib.util.spec_from_file_location(f"loome_handoff_sender_{adapter}", resolved_path)
    if spec is None or spec.loader is None:
        raise HandoffError(f"cannot load sender module for {adapter!r}", "adapter_missing")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    send_fn = getattr(mod, "send", None)
    if not callable(send_fn):
        raise HandoffError(f"sender module for {adapter!r} does not expose callable `send`", "adapter_invalid")
    return send_fn


def _gate_evidence(receipt: dict[str, Any]) -> dict[str, Any]:
    return {
        "reporter_notified": {
            "status": "passed",
            "evidence": (
                f"handoff receipt {receipt['receipt_id']} -> "
                f"{receipt['adapter']}:{receipt['target']}"
            ),
            "receipt_id": receipt["receipt_id"],
            "sent_at": receipt["sent_at"],
        },
    }


def record_external_receipt(
    state_root: Path,
    *,
    adapter: str,
    target_kind: str,
    target: str,
    trust_zone: str = "internal_im",
    payload_sha256: str = "",
    idempotency_key: str,
    by: str = "relay",
    draft_id: str | None = None,
    work_item_id: str | None = None,
    callback_id: str | None = None,
    event_name: str | None = None,
    external_ref: str | None = None,
    relay_id: str | None = None,
    now_dt: dt.datetime | None = None,
) -> dict[str, Any]:
    """Record a G4 idempotent delivery receipt in `sent.jsonl` after an external send succeeds."""
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise HandoffError("idempotency_key must be non-empty", "usage")
    idem = idempotency_key.strip()
    ts = _iso_now(now_dt)

    with _handoff_lock(state_root):
        prior = _find_sent_receipt(state_root, idem)
        if prior is not None:
            if draft_id:
                try:
                    draft = _load_draft_unlocked(state_root, draft_id)
                    if draft.get("status") in ("pending", "deferred", "queued"):
                        draft["status"] = "sent"
                        draft["sent_at"] = prior.get("sent_at") or ts
                        draft["sent_by"] = prior.get("by") or by
                        draft["receipt_id"] = prior.get("receipt_id")
                        draft["updated_at"] = ts
                        _save_draft_unlocked(state_root, draft)
                except HandoffError:
                    pass
            return {
                "sent": True,
                "already_sent": True,
                "receipt": prior,
                "gate_evidence": _gate_evidence(prior),
            }

        receipt_id = new_receipt_id()
        receipt: dict[str, Any] = {
            "receipt_id": receipt_id,
            "draft_id": draft_id,
            "relay_id": relay_id,
            "idempotency_key": idem,
            "adapter": adapter,
            "target_kind": target_kind,
            "target": target,
            "trust_zone": trust_zone,
            "payload_sha256": payload_sha256,
            "sent_at": ts,
            "by": by,
            "work_item_id": work_item_id,
            "callback_id": callback_id,
            "event_name": event_name,
            "external_ref": external_ref,
        }
        _append_jsonl_nofollow(sent_log_path(state_root), json.dumps(receipt, ensure_ascii=False) + "\n")

        if draft_id:
            try:
                draft = _load_draft_unlocked(state_root, draft_id)
                if draft.get("status") in ("pending", "deferred", "queued"):
                    draft["status"] = "sent"
                    draft["sent_at"] = ts
                    draft["sent_by"] = by
                    draft["receipt_id"] = receipt_id
                    if relay_id:
                        draft["relay_id"] = relay_id
                    draft["updated_at"] = ts
                    _save_draft_unlocked(state_root, draft)
            except HandoffError:
                pass

        return {
            "sent": True,
            "already_sent": False,
            "receipt": receipt,
            "gate_evidence": _gate_evidence(receipt),
        }


def _enqueue_via_relay(
    state_root: Path,
    draft: dict[str, Any],
    *,
    by: str,
    relay_mode: str = "draft",
    handoff_cfg: dict[str, Any] | None,
    now_dt: dt.datetime | None,
) -> dict[str, Any]:
    from core.handoff import relay as callback_relay  # noqa: PLC0415

    confirmed_by = "policy:auto" if relay_mode == "auto" else by
    try:
        return callback_relay.enqueue(
            state_root,
            adapter=draft["adapter"],
            target_kind=draft["target_kind"],
            target=draft["target"],
            title=draft.get("title") or "",
            body=draft["body"],
            mentions=draft.get("mention") or [],
            trust_zone=draft.get("trust_zone") or "internal_im",
            channel_origin=draft.get("channel_origin"),
            work_item_id=draft.get("work_item_id"),
            draft_id=draft["id"],
            event_name=draft.get("event_name"),
            callback_id=draft.get("callback_id"),
            mode=relay_mode,
            confirmed_by=confirmed_by,
            idempotency_key=draft.get("idempotency_key") or f"draft:{draft['id']}",
            metadata=draft.get("metadata"),
            media=draft.get("media"),
            repos=draft.get("repos") or [],
            handoff_cfg=handoff_cfg,
            now_dt=now_dt,
        )
    except callback_relay.RelayError as exc:
        raise HandoffError(str(exc), exc.code, extra=getattr(exc, "extra", None)) from exc


def mark_draft_queued(
    state_root: Path,
    draft_id: str,
    *,
    relay_id: str,
    confirmed_by: str = "policy:auto",
    now_dt: dt.datetime | None = None,
) -> dict[str, Any]:
    """Mark a pending/deferred draft as `queued` in the callback relay (G3-locked)."""
    ts = _iso_now(now_dt)
    with _handoff_lock(state_root):
        draft = _load_draft_unlocked(state_root, draft_id)
        if draft.get("status") in ("pending", "deferred"):
            draft["status"] = "queued"
            draft["relay_id"] = relay_id
            draft["confirmed_by"] = confirmed_by
            draft["updated_at"] = ts
            _save_draft_unlocked(state_root, draft)
        return draft


def send_draft(
    state_root: Path,
    draft_id: str,
    *,
    confirm: bool = False,
    sha256: str | None = None,
    dry_run: bool = False,
    relay: bool = False,
    relay_mode: str = "draft",
    sender: Callable[..., dict[str, Any]] | None = None,
    loome_root: Path | None = None,
    handoff_cfg: dict[str, Any] | None = None,
    repos: list[str] | None = None,
    by: str = "user",
    now_dt: dt.datetime | None = None,
) -> dict[str, Any]:
    """G1-G4 gated outbound send (or relay enqueue when `--relay` / configured). Never sends without --confirm and exact --sha256."""
    if relay_mode not in ("draft", "auto"):
        raise HandoffError(f"invalid relay_mode {relay_mode!r}; expected 'draft' or 'auto'", "usage")
    cfg = handoff_cfg if isinstance(handoff_cfg, dict) else {}
    with _handoff_lock(state_root):
        draft = _load_draft_unlocked(state_root, draft_id)
        if draft.get("status") == "sent":
            raise HandoffError(
                f"draft {draft_id} was already sent (receipt {draft.get('receipt_id')})",
                "already_sent",
                extra={"receipt_id": draft.get("receipt_id")},
            )
        if draft.get("status") == "queued":
            raise HandoffError(
                f"draft {draft_id} is already queued in callback relay ({draft.get('relay_id')})",
                "already_queued",
                extra={"relay_id": draft.get("relay_id")},
            )
        if draft.get("status") not in ("pending", "deferred"):
            raise HandoffError(f"draft {draft_id} is {draft.get('status')}; cannot send", "state")

        # Re-verify idempotency_key against sent.jsonl (G4), including fallback draft:<id> for crash recovery.
        idem = draft.get("idempotency_key")
        idem_lookup = idem or f"draft:{draft_id}"
        prior = _find_sent_receipt(state_root, idem_lookup)
        if prior is not None:
            raise HandoffError(
                f"idempotency key {idem_lookup!r} was already delivered (receipt {prior.get('receipt_id')})",
                "already_sent",
                extra={"receipt": prior},
            )

        # Re-verify G1 trust-zone scan on live content (including title, body, mention, metadata, media, and stored repos).
        eff_repos = repos if repos is not None else draft.get("repos")
        draft_media = draft.get("media") if isinstance(draft.get("media"), list) else []
        combined = _g1_text(
            draft.get("title"), draft.get("body"), draft.get("mention"), draft.get("metadata"), draft_media,
        )
        g1 = scan_trust_zone(
            combined, draft.get("trust_zone") or "internal_im", handoff_cfg=handoff_cfg, repos=eff_repos,
        )
        if (draft.get("trust_zone") or "internal_im") == "public_oss" and draft_media:
            g1["clean"] = False
            if "public_oss_media_forbidden" not in g1["findings"]:
                g1["findings"].append("public_oss_media_forbidden")
        if not g1["clean"]:
            raise HandoffError(
                f"G1 trust-zone violation ({g1['trust_zone']}): {', '.join(g1['findings'])}",
                "trust_zone_violation",
                extra={"findings": g1["findings"], "trust_zone": g1["trust_zone"]},
            )

        # Re-verify G2 target allowlist.
        g2 = check_allowlist(
            draft["adapter"], draft["target_kind"], draft["target"],
            handoff_cfg=handoff_cfg, channel_origin=draft.get("channel_origin"),
            trust_zone=draft.get("trust_zone"),
        )
        if not g2["allowed"]:
            raise HandoffError(
                f"G2 target not allowed: {g2['reason']}",
                "target_not_allowed",
                extra={"reason": g2["reason"]},
            )

        current_sha = payload_hash(draft)
        if current_sha != draft.get("payload_sha256"):
            raise HandoffError(
                "draft payload changed on disk since last hash; re-inspect before sending",
                "sha256_mismatch",
                extra={"expected": current_sha, "stored": draft.get("payload_sha256")},
            )

        relay_adapters = cfg.get("relay_adapters") if isinstance(cfg.get("relay_adapters"), list) else []
        relay_fallback = bool(cfg.get("relay_fallback", False))
        use_relay = bool(relay or (sender is None and draft["adapter"] in relay_adapters))

        send_fn = sender
        if send_fn is None and not use_relay:
            try:
                send_fn = load_sender(loome_root or LOOME_ROOT, draft["adapter"])
            except HandoffError as exc:
                if relay_fallback and exc.code == "adapter_missing":
                    use_relay = True
                else:
                    raise

        if dry_run:
            if not use_relay:
                assert send_fn is not None
                try:
                    preview = _call_sender(send_fn, draft, dry_run=True, state_root=state_root)
                    return {
                        "dry_run": True,
                        "draft_id": draft_id,
                        "payload_sha256": current_sha,
                        "g1_scan": g1,
                        "g2_allowlist": g2,
                        "preview": preview,
                    }
                except HandoffError as exc:
                    if relay_fallback and exc.code == "client_missing":
                        use_relay = True
                    else:
                        raise
            return {
                "dry_run": True,
                "relay": True,
                "draft_id": draft_id,
                "payload_sha256": current_sha,
                "g1_scan": g1,
                "g2_allowlist": g2,
                "preview": {"relay": True, "adapter": draft["adapter"], "target": draft["target"]},
            }

        # G3: Explicit confirmation + exact SHA-256 match required.
        if not confirm:
            raise HandoffError(
                f"G3 confirmation required: pass --confirm and --sha256 {current_sha}",
                "confirm_required",
                extra={"payload_sha256": current_sha},
            )
        if not isinstance(sha256, str) or sha256.strip() != current_sha:
            raise HandoffError(
                "G3 sha256 mismatch: pass exact --sha256 matching the reviewed draft",
                "sha256_mismatch",
                extra={"expected": current_sha, "got": sha256},
            )

        if not use_relay:
            assert send_fn is not None
            try:
                send_res = _call_sender(send_fn, draft, dry_run=False, state_root=state_root)
            except HandoffError as exc:
                if relay_fallback and exc.code in ("adapter_missing", "client_missing"):
                    use_relay = True
                else:
                    raise
            except Exception as exc:
                raise HandoffError(f"external send failed: {exc}", "send_failed") from exc

        if use_relay:
            relay_item = _enqueue_via_relay(
                state_root, draft, by=by, relay_mode=relay_mode, handoff_cfg=handoff_cfg, now_dt=now_dt,
            )
            ts = _iso_now(now_dt)
            if relay_item.get("already_sent") or relay_item.get("status") == "sent":
                receipt = relay_item.get("receipt") if isinstance(relay_item.get("receipt"), dict) else None
                draft["status"] = "sent"
                if receipt and receipt.get("receipt_id"):
                    draft["receipt_id"] = receipt["receipt_id"]
                if relay_item.get("relay_id"):
                    draft["relay_id"] = relay_item["relay_id"]
                draft["sent_by"] = (receipt or {}).get("by") or relay_item.get("acked_by") or by
                draft["sent_at"] = (receipt or {}).get("sent_at") or relay_item.get("acked_at") or ts
                draft["updated_at"] = ts
                _save_draft_unlocked(state_root, draft)
                return {
                    "sent": True,
                    "already_sent": True,
                    "queued": False,
                    "draft_id": draft_id,
                    "relay_id": relay_item.get("relay_id"),
                    "receipt": receipt,
                    "relay_item": relay_item,
                }
            draft["status"] = "queued"
            draft["relay_id"] = relay_item["relay_id"]
            draft["confirmed_by"] = "policy:auto" if relay_mode == "auto" else by
            draft["updated_at"] = ts
            _save_draft_unlocked(state_root, draft)
            return {
                "queued": True,
                "sent": False,
                "draft_id": draft_id,
                "relay_id": relay_item["relay_id"],
                "relay_item": relay_item,
            }

        # G4: Record idempotent receipt and produce reporter_notified gate evidence.
        ts = _iso_now(now_dt)
        receipt_id = new_receipt_id()
        receipt = {
            "receipt_id": receipt_id,
            "draft_id": draft_id,
            "idempotency_key": idem or f"draft:{draft_id}",
            "adapter": draft["adapter"],
            "target_kind": draft["target_kind"],
            "target": draft["target"],
            "trust_zone": draft["trust_zone"],
            "payload_sha256": current_sha,
            "sent_at": ts,
            "by": by,
            "work_item_id": draft.get("work_item_id"),
            "callback_id": draft.get("callback_id"),
            "event_name": draft.get("event_name"),
            "external_ref": (send_res or {}).get("external_ref") if isinstance(send_res, dict) else None,
        }
        _append_jsonl_nofollow(sent_log_path(state_root), json.dumps(receipt, ensure_ascii=False) + "\n")

        draft["status"] = "sent"
        draft["sent_at"] = ts
        draft["sent_by"] = by
        draft["receipt_id"] = receipt_id
        draft["updated_at"] = ts
        _save_draft_unlocked(state_root, draft)

        return {
            "sent": True,
            "draft_id": draft_id,
            "receipt": receipt,
            "adapter_result": send_res,
            "gate_evidence": _gate_evidence(receipt),
        }
