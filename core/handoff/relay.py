"""Cross-environment callback relay queue decoupling execution hosts from runtime delivery hosts.

Storage under `<state-root>/callbacks/` (dir 0700, files 0600, O_NOFOLLOW, flock):
- `relay_queue.jsonl`: append-only G1-checked, G2-checked outbound dispatch items.
- `relay_receipts.jsonl`: append-only consumer delivery receipts (`sent` | `failed`).

On consumer `ack --status sent`, a G4 idempotent receipt is recorded both in
`callbacks/relay_receipts.jsonl` and in `handoff/sent.jsonl` (producing
`reporter_notified` gate evidence).

Tool-agnostic; Python standard library only.
"""

from __future__ import annotations

from contextlib import contextmanager
import datetime as dt
import fcntl
import json
import os
import re
import socket
import sys
import time
import uuid
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]
if str(LOOME_ROOT) not in sys.path:
    sys.path.insert(0, str(LOOME_ROOT))

from core.handoff import drafts as handoff_drafts  # noqa: E402
from core.handoff import routing as handoff_routing  # noqa: E402

CALLBACKS_DIRNAME = "callbacks"
RELAY_QUEUE_FILE = "relay_queue.jsonl"
RELAY_RECEIPTS_FILE = "relay_receipts.jsonl"
RELAY_LOCK_FILE = ".relay.lock"
RELAY_STATUSES = ("pending", "sent", "failed")
RELAY_ACK_STATUSES = ("sent", "failed")
RELAY_MODES = ("auto", "draft")
_SAFE_ADAPTER_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{4,80}$")


class RelayError(ValueError):
    def __init__(self, message: str, code: str = "invalid", extra: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.extra = extra or {}


def _uuid7() -> str:
    ms = time.time_ns() // 1_000_000
    rand = int.from_bytes(os.urandom(10), "big")
    rand_a = (rand >> 68) & 0xFFF
    rand_b = rand & ((1 << 62) - 1)
    value = (ms & ((1 << 48) - 1)) << 80 | 0x7 << 76 | rand_a << 64 | 0b10 << 62 | rand_b
    return str(uuid.UUID(int=value))


def new_relay_id() -> str:
    return f"cr-{_uuid7()}"


def new_relay_receipt_id() -> str:
    return f"crr-{_uuid7()}"


def callbacks_dir(state_root: Path) -> Path:
    return Path(state_root) / CALLBACKS_DIRNAME


def relay_queue_path(state_root: Path) -> Path:
    return callbacks_dir(state_root) / RELAY_QUEUE_FILE


def relay_receipts_path(state_root: Path) -> Path:
    return callbacks_dir(state_root) / RELAY_RECEIPTS_FILE


def _reject_symlink(path: Path) -> None:
    if path.is_symlink():
        raise RelayError(f"{path}: refusing to traverse or modify symlink", "security")


def _ensure_private_dir(path: Path) -> None:
    _reject_symlink(path)
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


@contextmanager
def _relay_lock(state_root: Path):
    cdir = callbacks_dir(state_root)
    _ensure_private_dir(cdir)
    lock_file = cdir / RELAY_LOCK_FILE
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


def _append_jsonl_nofollow(path: Path, obj: dict[str, Any]) -> None:
    _reject_symlink(path.parent)
    _reject_symlink(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        os.fchmod(fh.fileno(), 0o600)
        fh.write(json.dumps(obj, ensure_ascii=False) + "\n")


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


def _origin_host() -> str:
    env_host = os.environ.get("LOOME_HOST")
    if isinstance(env_host, str) and env_host.strip():
        return env_host.strip()
    return socket.gethostname() or "unknown"


def _fold_receipts(
    receipts: list[dict[str, Any]],
    handoff_sent: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Fold receipts into latest status maps by `relay_id` and `idempotency_key` (`sent` is terminal)."""
    sent_by_relay: dict[str, dict[str, Any]] = {}
    sent_by_idem: dict[str, dict[str, Any]] = {}
    failed_by_relay: dict[str, dict[str, Any]] = {}

    for rec in handoff_sent:
        idem = rec.get("idempotency_key")
        if isinstance(idem, str) and idem.strip():
            sent_by_idem.setdefault(idem.strip(), rec)
        rid = rec.get("relay_id")
        if isinstance(rid, str) and rid.strip():
            sent_by_relay.setdefault(rid.strip(), rec)

    for r in receipts:
        rid = r.get("relay_id")
        idem = r.get("idempotency_key")
        st = r.get("status")
        if st == "sent":
            if isinstance(rid, str) and rid.strip():
                sent_by_relay.setdefault(rid.strip(), r)
            if isinstance(idem, str) and idem.strip():
                sent_by_idem.setdefault(idem.strip(), r)
        elif st == "failed" and isinstance(rid, str) and rid.strip():
            prev = failed_by_relay.get(rid.strip())
            if prev is None or str(r.get("at") or "") >= str(prev.get("at") or ""):
                failed_by_relay[rid.strip()] = r

    return sent_by_relay, sent_by_idem, failed_by_relay


def _with_status(
    item: dict[str, Any],
    sent_by_relay: dict[str, dict[str, Any]],
    sent_by_idem: dict[str, dict[str, Any]],
    failed_by_relay: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    rid = str(item.get("relay_id") or "")
    idem = str(item.get("idempotency_key") or "")
    sent_rec = sent_by_relay.get(rid) or (sent_by_idem.get(idem) if idem else None)
    if sent_rec is not None:
        return {
            **item,
            "status": "sent",
            "acked_at": sent_rec.get("at") or sent_rec.get("sent_at"),
            "acked_by": sent_rec.get("by"),
            "external_ref": sent_rec.get("external_ref"),
            "error": None,
        }
    fail_rec = failed_by_relay.get(rid)
    if fail_rec is not None:
        return {
            **item,
            "status": "failed",
            "acked_at": fail_rec.get("at"),
            "acked_by": fail_rec.get("by"),
            "external_ref": fail_rec.get("external_ref"),
            "error": fail_rec.get("error"),
        }
    return {**item, "status": "pending"}


def _compute_payload_sha(
    *,
    adapter: str,
    target_kind: str,
    target: str,
    title: str,
    body: str,
    mentions: list[Any],
    trust_zone: str,
    metadata: dict[str, Any] | None = None,
    media: list[dict[str, Any]] | None = None,
) -> str:
    draft_shape: dict[str, Any] = {
        "adapter": adapter,
        "target_kind": target_kind,
        "target": target,
        "title": title,
        "body": body,
        "mention": mentions,
        "trust_zone": trust_zone,
    }
    if metadata:
        draft_shape["metadata"] = metadata
    if media:
        draft_shape["media"] = media
    return handoff_drafts.payload_hash(draft_shape)


def prune_relay_media(state_root: Path, relay_id: str) -> bool:
    """Remove `<state-root>/callbacks/relay_media/<safe-relay-id>/` if present and non-symlinked."""
    import shutil  # noqa: PLC0415

    if not isinstance(relay_id, str) or not _SAFE_ID_RE.fullmatch(relay_id.strip()):
        return False
    rid = relay_id.strip()
    if rid.startswith(".") or "/" in rid or "\\" in rid or ".." in rid:
        return False
    cdir = callbacks_dir(state_root)
    if cdir.is_symlink():
        return False
    rm_root = cdir / "relay_media"
    if rm_root.is_symlink():
        return False
    target = rm_root / rid
    if target.is_symlink() or not target.is_dir():
        return False
    try:
        if target.resolve(strict=True).parent != rm_root.resolve(strict=True):
            return False
        shutil.rmtree(target)
        return True
    except OSError:
        return False


def find_by_idempotency_key(state_root: Path, idempotency_key: str | None) -> dict[str, Any] | None:
    """Return an existing relay item (with folded status) matching `idempotency_key`, or None."""
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        return None
    idem = idempotency_key.strip()
    sr = Path(state_root)
    queue = _read_jsonl(relay_queue_path(sr))
    receipts = _read_jsonl(relay_receipts_path(sr))
    handoff_sent = handoff_drafts.list_sent_receipts(sr)
    sent_r, sent_i, failed_r = _fold_receipts(receipts, handoff_sent)
    for item in queue:
        if item.get("idempotency_key") == idem:
            return _with_status(item, sent_r, sent_i, failed_r)
    return None


def enqueue(
    state_root: Path,
    *,
    adapter: str,
    target_kind: str,
    target: str,
    body: str,
    title: str = "",
    mentions: list[Any] | None = None,
    trust_zone: str = "internal_im",
    channel_origin: dict[str, Any] | None = None,
    work_item_id: str | None = None,
    draft_id: str | None = None,
    event_name: str | None = None,
    callback_id: str | None = None,
    mode: str = "auto",
    confirmed_by: str = "policy:auto",
    idempotency_key: str | None = None,
    metadata: dict[str, Any] | None = None,
    media: list[dict[str, Any]] | None = None,
    repos: list[str] | None = None,
    handoff_cfg: dict[str, Any] | None = None,
    now_dt: dt.datetime | None = None,
) -> dict[str, Any]:
    """Enqueue a G1-checked, G2-checked, G4-idempotent callback relay item."""
    if not isinstance(adapter, str) or not _SAFE_ADAPTER_RE.fullmatch(adapter.strip()):
        raise RelayError(f"invalid adapter name {adapter!r}", "usage")
    adapter = adapter.strip()
    if target_kind not in handoff_drafts.TARGET_KINDS:
        raise RelayError(
            f"invalid target_kind {target_kind!r}; expected: {', '.join(handoff_drafts.TARGET_KINDS)}",
            "usage",
        )
    if not isinstance(target, str) or not target.strip():
        raise RelayError("target must be a non-empty string", "usage")
    target = target.strip()
    if not isinstance(body, str) or not body.strip():
        raise RelayError("body must be a non-empty string", "usage")
    if trust_zone not in handoff_routing.TRUST_ZONES:
        raise RelayError(f"unknown trust_zone {trust_zone!r}", "usage")
    if mode not in RELAY_MODES:
        raise RelayError(f"invalid relay mode {mode!r}; expected: {', '.join(RELAY_MODES)}", "usage")
    if mode == "auto" and trust_zone == "public_oss":
        raise RelayError("auto relay is forbidden for public_oss trust zone", "trust_zone_violation")
    if metadata is not None and not isinstance(metadata, dict):
        raise RelayError("metadata must be a JSON object", "usage")

    sr = Path(state_root)
    norm_mentions = list(mentions) if isinstance(mentions, list) else []
    norm_repos = [r.strip() for r in (repos or []) if isinstance(r, str) and r.strip()]
    norm_meta = dict(metadata) if isinstance(metadata, dict) and metadata else None
    norm_media = handoff_drafts._normalize_media_descriptors(media)
    norm_title = str(title or "")
    norm_body = str(body)

    if trust_zone == "public_oss" and norm_media:
        raise RelayError(
            "G1 trust-zone violation (public_oss): public_oss_media_forbidden",
            "trust_zone_violation",
            extra={"findings": ["public_oss_media_forbidden"], "trust_zone": trust_zone},
        )

    # G1: Trust-zone secret/PII & public_oss blocklist check (fail closed).
    combined = handoff_drafts.combined_g1_text(norm_title, norm_body, norm_mentions, norm_meta, norm_media)
    g1 = handoff_drafts.scan_trust_zone(
        combined, trust_zone, handoff_cfg=handoff_cfg, repos=norm_repos,
    )
    if not g1["clean"]:
        raise RelayError(
            f"G1 trust-zone violation ({g1['trust_zone']}): {', '.join(g1['findings'])}",
            "trust_zone_violation",
            extra={"findings": g1["findings"], "trust_zone": g1["trust_zone"]},
        )

    # G2: Fail-closed target allowlist check.
    g2 = handoff_drafts.check_allowlist(
        adapter, target_kind, target, handoff_cfg=handoff_cfg,
        channel_origin=channel_origin, trust_zone=trust_zone,
    )
    if not g2["allowed"]:
        raise RelayError(
            f"G2 target not allowed: {g2['reason']}",
            "target_not_allowed",
            extra={"reason": g2["reason"]},
        )

    relay_id = new_relay_id()
    idem = idempotency_key.strip() if isinstance(idempotency_key, str) and idempotency_key.strip() else f"relay:{relay_id}"

    # G4: Check sent.jsonl before acquiring relay lock (keeps lock order handoff -> relay).
    prior_sent = handoff_drafts.find_sent_receipt(sr, idem)
    if prior_sent is not None:
        return {
            "relay_id": prior_sent.get("relay_id") or relay_id,
            "idempotency_key": idem,
            "status": "sent",
            "already_sent": True,
            "receipt": prior_sent,
        }

    staged_media: list[dict[str, Any]] = []
    skipped_media: list[str] = []
    staging_dir: Path | None = None
    try:
        if norm_media:
            import shutil  # noqa: PLC0415

            dw_dir = str(LOOME_ROOT / "core" / "delivery-workflow")
            if dw_dir not in sys.path:
                sys.path.append(dw_dir)
            import media as media_mod  # noqa: PLC0415

            try:
                rm_root = media_mod.relay_media_root(sr)
                staging_dir = rm_root / f".staging-{relay_id}-{uuid.uuid4().hex[:8]}"
                staged_media, skipped_media = media_mod.stage_relay_media(
                    sr, relay_id, norm_media, target_dir=staging_dir,
                )
            except media_mod.MediaError as exc:
                raise RelayError(str(exc), exc.code, extra=getattr(exc, "extra", None)) from exc
            if not staged_media and staging_dir is not None and staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)
                staging_dir = None

        sha = _compute_payload_sha(
            adapter=adapter,
            target_kind=target_kind,
            target=target,
            title=norm_title,
            body=norm_body,
            mentions=norm_mentions,
            trust_zone=trust_zone,
            metadata=norm_meta,
            media=staged_media or None,
        )
        ts = _iso_now(now_dt)

        with _relay_lock(sr):
            queue = _read_jsonl(relay_queue_path(sr))
            receipts = _read_jsonl(relay_receipts_path(sr))
            sent_r, sent_i, failed_r = _fold_receipts(receipts, [])
            for existing in queue:
                if existing.get("idempotency_key") == idem:
                    if staging_dir is not None and staging_dir.exists():
                        import shutil  # noqa: PLC0415
                        shutil.rmtree(staging_dir, ignore_errors=True)
                        staging_dir = None
                    folded = _with_status(existing, sent_r, sent_i, failed_r)
                    out = {**folded, "reused": True}
                    if folded.get("status") == "sent":
                        out["already_sent"] = True
                    return out

            record: dict[str, Any] = {
                "relay_id": relay_id,
                "idempotency_key": idem,
                "adapter": adapter,
                "target_kind": target_kind,
                "target": target,
                "mentions": norm_mentions,
                "title": norm_title,
                "body": norm_body,
                "trust_zone": trust_zone,
                "channel_origin": channel_origin,
                "work_item_id": work_item_id,
                "event_name": event_name,
                "mode": mode,
                "confirmed_by": confirmed_by,
                "payload_sha256": sha,
                "created_at": ts,
                "origin_host": _origin_host(),
                "status": "pending",
            }
            if draft_id:
                record["draft_id"] = draft_id
            if callback_id:
                record["callback_id"] = callback_id
            if norm_meta is not None:
                record["metadata"] = norm_meta
            if staged_media:
                record["media"] = staged_media
            if skipped_media:
                record["media_skipped"] = skipped_media
            if staging_dir is not None and staging_dir.is_dir():
                final_dir = staging_dir.parent / relay_id
                if final_dir.exists() and not final_dir.is_symlink():
                    import shutil  # noqa: PLC0415
                    shutil.rmtree(final_dir, ignore_errors=True)
                os.replace(staging_dir, final_dir)
                staging_dir = None
            _append_jsonl_nofollow(relay_queue_path(sr), record)
            return record
    finally:
        if staging_dir is not None and staging_dir.exists():
            import shutil  # noqa: PLC0415
            shutil.rmtree(staging_dir, ignore_errors=True)


def list_relay(
    state_root: Path,
    *,
    adapter: str | None = None,
    status: str | None = "pending",
    work_item_id: str | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """List relay queue entries filtered by adapter, folded status (`pending|sent|failed|all`), and work item."""
    if status is not None and status != "all" and status not in RELAY_STATUSES:
        raise RelayError(
            f"invalid relay status {status!r}; expected: {', '.join((*RELAY_STATUSES, 'all'))}",
            "usage",
        )
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0):
        raise RelayError("--limit must be a positive integer", "usage")

    sr = Path(state_root)
    queue = _read_jsonl(relay_queue_path(sr))
    receipts = _read_jsonl(relay_receipts_path(sr))
    handoff_sent = handoff_drafts.list_sent_receipts(sr)
    sent_r, sent_i, failed_r = _fold_receipts(receipts, handoff_sent)

    out: list[dict[str, Any]] = []
    for raw in queue:
        item = _with_status(raw, sent_r, sent_i, failed_r)
        if adapter and item.get("adapter") != adapter:
            continue
        if status and status != "all" and item.get("status") != status:
            continue
        if work_item_id and item.get("work_item_id") != work_item_id:
            continue
        out.append(item)
    out.sort(key=lambda r: (str(r.get("created_at") or ""), str(r.get("relay_id") or "")))
    if limit is not None:
        out = out[:limit]
    return out


def get_relay(state_root: Path, relay_id: str) -> dict[str, Any]:
    """Return a single relay item with folded status, or raise `not_found`."""
    if not isinstance(relay_id, str) or not _SAFE_ID_RE.fullmatch(relay_id.strip()):
        raise RelayError(f"invalid relay_id {relay_id!r}", "usage")
    rid = relay_id.strip()
    sr = Path(state_root)
    queue = _read_jsonl(relay_queue_path(sr))
    receipts = _read_jsonl(relay_receipts_path(sr))
    handoff_sent = handoff_drafts.list_sent_receipts(sr)
    sent_r, sent_i, failed_r = _fold_receipts(receipts, handoff_sent)
    for raw in queue:
        if raw.get("relay_id") == rid:
            return _with_status(raw, sent_r, sent_i, failed_r)
    raise RelayError(f"relay item {rid!r} not found", "not_found")


def ack_relay(
    state_root: Path,
    relay_id: str,
    *,
    status: str,
    by: str,
    external_ref: str | None = None,
    error: str | None = None,
    now_dt: dt.datetime | None = None,
) -> dict[str, Any]:
    """Record a consumer delivery receipt (`sent` | `failed`).

    `sent` writes a G4 idempotent receipt both to `callbacks/relay_receipts.jsonl`
    and to `handoff/sent.jsonl` (producing `reporter_notified` gate evidence).
    """
    if not isinstance(relay_id, str) or not _SAFE_ID_RE.fullmatch(relay_id.strip()):
        raise RelayError(f"invalid relay_id {relay_id!r}", "usage")
    rid = relay_id.strip()
    if status not in RELAY_ACK_STATUSES:
        raise RelayError(f"ack status must be one of: {', '.join(RELAY_ACK_STATUSES)}", "usage")
    if not isinstance(by, str) or not by.strip():
        raise RelayError("ack requires non-empty --by <consumer>", "usage")
    consumer = by.strip()
    ts = _iso_now(now_dt)
    sr = Path(state_root)

    target_item: dict[str, Any] | None = None
    existing_sent: dict[str, Any] | None = None
    relay_receipt: dict[str, Any] | None = None

    with _relay_lock(sr):
        queue = _read_jsonl(relay_queue_path(sr))
        for raw in queue:
            if raw.get("relay_id") == rid:
                target_item = raw
                break
        if target_item is None:
            raise RelayError(f"relay item {rid!r} not found", "not_found")

        idem = str(target_item.get("idempotency_key") or f"relay:{rid}")
        receipts = _read_jsonl(relay_receipts_path(sr))
        sent_r, sent_i, _ = _fold_receipts(receipts, [])
        existing_sent = sent_r.get(rid) or sent_i.get(idem)

        if existing_sent is None:
            relay_receipt = {
                "receipt_id": new_relay_receipt_id(),
                "relay_id": rid,
                "idempotency_key": idem,
                "status": status,
                "by": consumer,
                "at": ts,
                "consumer_host": _origin_host(),
                "external_ref": external_ref.strip() if isinstance(external_ref, str) and external_ref.strip() else None,
                "error": error.strip() if isinstance(error, str) and error.strip() else None,
            }
            _append_jsonl_nofollow(relay_receipts_path(sr), relay_receipt)

    # Lock order: release _relay_lock BEFORE acquiring _handoff_lock inside record_external_receipt.
    assert target_item is not None
    idem = str(target_item.get("idempotency_key") or f"relay:{rid}")

    if existing_sent is not None:
        eff_ext_ref = existing_sent.get("external_ref") or external_ref
        handoff_res = handoff_drafts.record_external_receipt(
            sr,
            adapter=target_item["adapter"],
            target_kind=target_item["target_kind"],
            target=target_item["target"],
            trust_zone=target_item.get("trust_zone") or "internal_im",
            payload_sha256=target_item.get("payload_sha256") or "",
            idempotency_key=idem,
            by=str(existing_sent.get("by") or consumer),
            draft_id=target_item.get("draft_id"),
            work_item_id=target_item.get("work_item_id"),
            callback_id=target_item.get("callback_id"),
            event_name=target_item.get("event_name"),
            external_ref=eff_ext_ref,
            relay_id=rid,
            now_dt=now_dt,
        )
        prune_relay_media(sr, rid)
        return {
            "relay_id": rid,
            "idempotency_key": idem,
            "status": "sent",
            "already_sent": True,
            "relay_receipt": existing_sent,
            "receipt": handoff_res["receipt"],
            "gate_evidence": handoff_res["gate_evidence"],
        }

    if status == "failed":
        return {
            "relay_id": rid,
            "idempotency_key": idem,
            "status": "failed",
            "already_sent": False,
            "relay_receipt": relay_receipt,
        }

    assert relay_receipt is not None
    handoff_res = handoff_drafts.record_external_receipt(
        sr,
        adapter=target_item["adapter"],
        target_kind=target_item["target_kind"],
        target=target_item["target"],
        trust_zone=target_item.get("trust_zone") or "internal_im",
        payload_sha256=target_item.get("payload_sha256") or "",
        idempotency_key=idem,
        by=consumer,
        draft_id=target_item.get("draft_id"),
        work_item_id=target_item.get("work_item_id"),
        callback_id=target_item.get("callback_id"),
        event_name=target_item.get("event_name"),
        external_ref=relay_receipt.get("external_ref"),
        relay_id=rid,
        now_dt=now_dt,
    )
    prune_relay_media(sr, rid)
    return {
        "relay_id": rid,
        "idempotency_key": idem,
        "status": "sent",
        "already_sent": bool(handoff_res.get("already_sent")),
        "relay_receipt": relay_receipt,
        "receipt": handoff_res["receipt"],
        "gate_evidence": handoff_res["gate_evidence"],
    }


def sync_sent_receipts_to_handoff(state_root: Path) -> int:
    """Ensure every `sent` entry in `relay_receipts.jsonl` is reflected in `handoff/sent.jsonl`."""
    sr = Path(state_root)
    queue_by_rid: dict[str, dict[str, Any]] = {}
    queue_by_idem: dict[str, dict[str, Any]] = {}
    for item in _read_jsonl(relay_queue_path(sr)):
        if not isinstance(item, dict):
            continue
        if not (
            isinstance(item.get("adapter"), str) and item["adapter"].strip()
            and isinstance(item.get("target_kind"), str) and item["target_kind"].strip()
            and isinstance(item.get("target"), str) and item["target"].strip()
        ):
            continue
        rid_val = item.get("relay_id")
        if isinstance(rid_val, str) and rid_val:
            queue_by_rid[rid_val] = item
        idem_val = item.get("idempotency_key")
        if isinstance(idem_val, str) and idem_val:
            queue_by_idem[idem_val] = item
    receipts = _read_jsonl(relay_receipts_path(sr))
    synced = 0
    for rec in receipts:
        if not isinstance(rec, dict) or rec.get("status") != "sent":
            continue
        rid = str(rec.get("relay_id") or "")
        rec_idem = str(rec.get("idempotency_key") or "")
        item = (queue_by_rid.get(rid) if rid else None) or (queue_by_idem.get(rec_idem) if rec_idem else None)
        if item is None:
            continue
        idem = rec_idem or str(item.get("idempotency_key") or (f"relay:{rid}" if rid else ""))
        if not idem or handoff_drafts.find_sent_receipt(sr, idem) is not None:
            continue
        res = handoff_drafts.record_external_receipt(
            sr,
            adapter=item["adapter"].strip(),
            target_kind=item["target_kind"].strip(),
            target=item["target"].strip(),
            trust_zone=item.get("trust_zone") or "internal_im",
            payload_sha256=item.get("payload_sha256") or "",
            idempotency_key=idem,
            by=str(rec.get("by") or "relay"),
            draft_id=item.get("draft_id"),
            work_item_id=item.get("work_item_id"),
            callback_id=item.get("callback_id"),
            event_name=item.get("event_name"),
            external_ref=rec.get("external_ref"),
            relay_id=rid or item.get("relay_id"),
        )
        if not res.get("already_sent"):
            synced += 1
        eff_rid = rid or item.get("relay_id")
        if eff_rid:
            prune_relay_media(sr, str(eff_rid))
    return synced
