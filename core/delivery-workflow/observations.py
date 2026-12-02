"""Machine-local private observation staging queue (`<state-root>/observations/queue.jsonl`).

Design: docs/design/sedimentation-and-handoff-layer.md §3.1, §4.3, §10.1 (A2).
Privacy & security:
  - PV-1: private, machine-local only (`0700` dir, `0600` files, `O_NOFOLLOW`, symlink rejection).
  - PV-2: redacts secrets, tokens, emails, phone numbers, and home paths reusing `signals.py`.
  - PV-4: 90-day automatic and explicit retention pruning.
  - No hardcoded natural-language copy enumerations; deterministic structural schema and dedup only.

Python standard library only; names no host tool.
"""

from __future__ import annotations

from contextlib import contextmanager
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import tempfile
import time
import uuid
from pathlib import Path

import signals as signals_mod

SOURCES = ("observation", "capture", "signal", "drift", "intake")
KINDS = (
    "decision_candidate",
    "pitfall",
    "doc_gap",
    "config_rule",
    "blocker",
    "upstream_bug",
    "work_item",
)
OWNERS = ("personal", "project", "framework", "external")
SEVERITIES = ("low", "medium", "high", "blocker")
STATUSES = ("pending", "batched", "promoted", "dropped")

SEVERITY_RANK = {name: idx for idx, name in enumerate(SEVERITIES)}
ACTIVE_STATUSES = frozenset(("pending", "batched"))

RETENTION_DAYS = signals_mod.RETENTION_DAYS
SUPPRESSION_COOLDOWN_DAYS = 30
MAX_SUMMARY = 500
MAX_EVIDENCE_REF = 240
MAX_REASON = 240

OBSERVATIONS_DIRNAME = "observations"
QUEUE_FILENAME = "queue.jsonl"
SUPPRESSION_FILENAME = "suppression.jsonl"
LOCK_FILENAME = ".lock"

_FINGERPRINT_RE = re.compile(r"^[A-Za-z0-9_.:-]{4,64}$")
_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.S,
)
_REDACTED_ASSIGN_RE = re.compile(
    r"(?i)(?:authorization[\s:=]+(?:(?:bearer|basic|token)\s+)|"
    r"(?:token|secret|password|passwd|cookie|authorization|api[_-]?key|bearer|private[_-]?key)[\s=:\"']+)<redacted>"
)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


class ObservationError(ValueError):
    def __init__(self, message: str, code: str = "invalid"):
        super().__init__(message)
        self.code = code


def iso_now(now_dt: dt.datetime | None = None) -> str:
    cur = now_dt if now_dt is not None else dt.datetime.now(dt.timezone.utc)
    return cur.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str) -> dt.datetime:
    try:
        return signals_mod.parse_iso(value)
    except signals_mod.SignalError as exc:
        raise ObservationError(str(exc), "invalid") from None


def make_id(now_dt: dt.datetime | None = None) -> str:
    """Generate an RFC-9562 UUIDv7 observation ID (`obs-<uuid7>`)."""
    ms = int(now_dt.timestamp() * 1000) if now_dt is not None else (time.time_ns() // 1_000_000)
    ms &= (1 << 48) - 1
    rand_bytes = bytearray(os.urandom(10))
    ts_bytes = ms.to_bytes(6, "big")
    raw = bytearray(ts_bytes + rand_bytes)
    raw[6] = (raw[6] & 0x0F) | 0x70  # version 7
    raw[8] = (raw[8] & 0x3F) | 0x80  # RFC 4122 / 9562 variant
    return f"obs-{uuid.UUID(bytes=bytes(raw))}"


def redact_text(text: str | None, *, max_len: int = MAX_SUMMARY, preserve_git_sha: bool = False) -> str:
    """Redact secrets, tokens, emails, phones, PEM blocks, and home paths reusing signals.py (PV-2)."""
    if not text:
        return ""
    s = str(text)
    s = _PEM_BLOCK_RE.sub("<private-key>", s)
    s = signals_mod._PEM_RE.sub("<private-key>", s)
    homes = {str(Path.home()), str(Path.home().resolve())}
    for home in sorted((h for h in homes if h and h != "/"), key=len, reverse=True):
        s = re.sub(re.escape(home) + r"(?=[/'\"\s]|$)", "~", s)
    s = signals_mod._HOME_UNIX_RE.sub("~", s)
    s = signals_mod._AUTH_HEADER_RE.sub(r"\1<redacted>", s)
    s = signals_mod._SECRET_RE.sub(r"\1<redacted>", s)
    s = signals_mod._KNOWN_TOKEN_RE.sub("<token>", s)
    s = signals_mod._EMAIL_RE.sub("<email>", s)
    s = signals_mod._PHONE_RE.sub("<phone>", s)

    def _replace_long_secret(match: re.Match) -> str:
        tok = match.group(0)
        if preserve_git_sha and signals_mod._HEX_SHA_RE.match(tok):
            return tok
        return "<id>"

    s = signals_mod._LONG_SECRET_RE.sub(_replace_long_secret, s)
    s = " ".join(s.split())
    if max_len >= 0:
        s = s[:max_len]
    # Verify no unredacted sensitive data survives (ignore already-redacted <redacted> placeholders).
    leftover = signals_mod.find_sensitive_data(_REDACTED_ASSIGN_RE.sub("", s))
    if leftover is not None:
        raise ObservationError(f"unredacted {leftover} detected in observation text", "sensitive")
    return s


def _clean_str_list(values: list[str] | tuple[str, ...] | None, field: str, *, max_item_len: int = 160) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, (list, tuple)):
        raise ObservationError(f"observation.{field} must be a list of strings")
    out: set[str] = set()
    for item in values:
        if not isinstance(item, str):
            raise ObservationError(f"observation.{field} items must be strings")
        cleaned = redact_text(item, max_len=max_item_len, preserve_git_sha=True).strip()
        if cleaned:
            out.add(cleaned)
    return sorted(out)


def compute_fingerprint(
    kind: str,
    summary: str,
    *,
    repos: list[str] | tuple[str, ...] = (),
    scopes: list[str] | tuple[str, ...] = (),
    suggested_owner: str = "project",
) -> str:
    """Deterministic 12-hex SHA-256 over normalized structural fields + redacted summary."""
    if kind not in KINDS:
        raise ObservationError(f"invalid observation kind {kind!r} (valid: {', '.join(KINDS)})")
    if suggested_owner not in OWNERS:
        raise ObservationError(f"invalid suggested_owner {suggested_owner!r} (valid: {', '.join(OWNERS)})")
    norm_summary = " ".join(str(summary or "").lower().split())
    payload = json.dumps(
        {
            "kind": kind.lower(),
            "owner": suggested_owner.lower(),
            "repos": sorted({r.strip().lower() for r in repos if isinstance(r, str) and r.strip()}),
            "scopes": sorted({s.strip().lower() for s in scopes if isinstance(s, str) and s.strip()}),
            "summary": norm_summary,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def validate_record(record: dict) -> dict:
    """Validate, normalize, and redact one observation staging record."""
    if not isinstance(record, dict):
        raise ObservationError("observation must be a JSON object")

    source = record.get("source") or "observation"
    if not isinstance(source, str) or source not in SOURCES:
        raise ObservationError(f"invalid source {source!r} (valid: {', '.join(SOURCES)})")

    kind = record.get("kind")
    if not isinstance(kind, str) or kind not in KINDS:
        raise ObservationError(f"invalid kind {kind!r} (valid: {', '.join(KINDS)})")

    owner = record.get("suggested_owner") or "project"
    if not isinstance(owner, str) or owner not in OWNERS:
        raise ObservationError(f"invalid suggested_owner {owner!r} (valid: {', '.join(OWNERS)})")

    severity = record.get("severity") or "medium"
    if not isinstance(severity, str) or severity not in SEVERITIES:
        raise ObservationError(f"invalid severity {severity!r} (valid: {', '.join(SEVERITIES)})")

    status = record.get("status") or "pending"
    if not isinstance(status, str) or status not in STATUSES:
        raise ObservationError(f"invalid status {status!r} (valid: {', '.join(STATUSES)})")

    raw_summary = record.get("summary")
    if not isinstance(raw_summary, str) or not raw_summary.strip():
        raise ObservationError("observation.summary must be a non-empty string")
    summary = redact_text(raw_summary, max_len=MAX_SUMMARY)
    if not summary:
        raise ObservationError("observation.summary must be non-empty after redaction")

    raw_ev = record.get("evidence_ref", "")
    if raw_ev is None:
        raw_ev = ""
    if not isinstance(raw_ev, str):
        raise ObservationError("observation.evidence_ref must be a string")
    evidence_ref = redact_text(raw_ev, max_len=MAX_EVIDENCE_REF, preserve_git_sha=True)

    repos = _clean_str_list(record.get("repos"), "repos")
    scopes = _clean_str_list(record.get("scopes"), "scopes")

    at_raw = record.get("at") or record.get("created_at") or iso_now()
    at_dt = parse_iso(at_raw)
    at = at_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    last_seen_raw = record.get("last_seen") or at
    last_seen_dt = parse_iso(last_seen_raw)
    last_seen = last_seen_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    count = record.get("count", 1)
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        raise ObservationError("observation.count must be a positive integer")

    obs_id = record.get("id")
    if obs_id is None or obs_id == "":
        obs_id = make_id(at_dt)
    elif not isinstance(obs_id, str) or not obs_id.strip():
        raise ObservationError("observation.id must be a non-empty string")
    else:
        obs_id = obs_id.strip()

    fp = record.get("fingerprint")
    if fp is None or fp == "":
        fp = compute_fingerprint(kind, summary, repos=repos, scopes=scopes, suggested_owner=owner)
    elif not isinstance(fp, str) or not _FINGERPRINT_RE.fullmatch(fp.strip()):
        raise ObservationError(f"invalid fingerprint {fp!r}")
    else:
        fp = fp.strip()

    out: dict = {
        "id": obs_id,
        "at": at,
        "created_at": at,
        "last_seen": last_seen,
        "count": count,
        "source": source,
        "kind": kind,
        "summary": summary,
        "evidence_ref": evidence_ref,
        "repos": repos,
        "scopes": scopes,
        "suggested_owner": owner,
        "severity": severity,
        "status": status,
        "fingerprint": fp,
    }
    if record.get("updated_at"):
        out["updated_at"] = parse_iso(record["updated_at"]).strftime("%Y-%m-%dT%H:%M:%SZ")
    if record.get("status_reason"):
        out["status_reason"] = redact_text(str(record["status_reason"]), max_len=MAX_REASON)
    if record.get("promoted_to"):
        out["promoted_to"] = redact_text(str(record["promoted_to"]), max_len=MAX_EVIDENCE_REF, preserve_git_sha=True)
    return out


# --- private storage helpers (PV-1) ------------------------------------------


def observations_dir(state_root: Path) -> Path:
    return Path(state_root) / OBSERVATIONS_DIRNAME


def queue_path(state_root: Path) -> Path:
    return observations_dir(state_root) / QUEUE_FILENAME


def suppression_path(state_root: Path) -> Path:
    return observations_dir(state_root) / SUPPRESSION_FILENAME


def _reject_symlink(path: Path) -> None:
    if path.is_symlink():
        raise ObservationError(f"{path}: refusing to traverse or modify symlink", "security")


def _ensure_private_dir(path: Path) -> None:
    _reject_symlink(path)
    path.mkdir(parents=True, exist_ok=True)
    _reject_symlink(path)
    os.chmod(path, 0o700)


@contextmanager
def _observations_lock(state_root: Path):
    odir = observations_dir(state_root)
    _ensure_private_dir(odir)
    lock_file = odir / LOCK_FILENAME
    _reject_symlink(lock_file)
    flags = os.O_WRONLY | os.O_CREAT | _O_NOFOLLOW
    try:
        fd = os.open(str(lock_file), flags, 0o600)
    except OSError as exc:
        raise ObservationError(f"{lock_file}: cannot open lock file ({exc})", "security") from exc
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _append_jsonl_nofollow(path: Path, payload: str) -> None:
    _reject_symlink(path.parent)
    _reject_symlink(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | _O_NOFOLLOW
    try:
        fd = os.open(str(path), flags, 0o600)
    except OSError as exc:
        raise ObservationError(f"{path}: cannot open observation log ({exc})", "security") from exc
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        os.fchmod(fh.fileno(), 0o600)
        fh.write(payload)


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


def _read_jsonl_nofollow(path: Path) -> list[dict]:
    _reject_symlink(path.parent)
    _reject_symlink(path)
    if not path.is_file():
        return []
    flags = os.O_RDONLY | _O_NOFOLLOW
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        raise ObservationError(f"{path}: cannot read observation log ({exc})", "security") from exc
    out: list[dict] = []
    with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as fh:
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
    return out


def _load_queue_unlocked(state_root: Path) -> list[dict]:
    path = queue_path(state_root)
    items: list[dict] = []
    for raw in _read_jsonl_nofollow(path):
        try:
            items.append(validate_record(raw))
        except ObservationError:
            continue
    return items


def _save_queue_unlocked(state_root: Path, records: list[dict]) -> None:
    body = "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in records)
    _write_atomic(queue_path(state_root), body, mode=0o600)


def _load_suppressions_unlocked(state_root: Path) -> list[dict]:
    path = suppression_path(state_root)
    entries: list[dict] = []
    for raw in _read_jsonl_nofollow(path):
        fp = raw.get("fingerprint")
        until = raw.get("until")
        if not (isinstance(fp, str) and fp and isinstance(until, str) and until):
            continue
        try:
            parse_iso(until)
        except ObservationError:
            continue
        entries.append(raw)
    return entries


def _save_suppressions_unlocked(state_root: Path, entries: list[dict]) -> None:
    body = "".join(json.dumps(e, ensure_ascii=False, separators=(",", ":")) + "\n" for e in entries)
    _write_atomic(suppression_path(state_root), body, mode=0o600)


def _active_suppression(entries: list[dict], fp: str, ref_now: dt.datetime) -> dict | None:
    for entry in reversed(entries):
        if entry.get("fingerprint") != fp:
            continue
        if parse_iso(entry["until"]) > ref_now:
            return entry
    return None


def _prune_unlocked(
    state_root: Path,
    *,
    retention_days: int = RETENTION_DAYS,
    now_dt: dt.datetime | None = None,
) -> dict:
    ref_now = (now_dt or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    cutoff = ref_now - dt.timedelta(days=retention_days)

    qpath = queue_path(state_root)
    removed = 0
    kept: list[dict] = []
    if qpath.exists() or qpath.is_symlink():
        _reject_symlink(qpath)
        all_items = _load_queue_unlocked(state_root)
        for item in all_items:
            ts = parse_iso(item.get("last_seen") or item["at"])
            if ts < cutoff:
                removed += 1
            else:
                kept.append(item)
        if removed:
            _save_queue_unlocked(state_root, kept)

    spath = suppression_path(state_root)
    sup_removed = 0
    if spath.exists() or spath.is_symlink():
        _reject_symlink(spath)
        all_sup = _load_suppressions_unlocked(state_root)
        live_sup = [e for e in all_sup if parse_iso(e["until"]) >= ref_now]
        sup_removed = len(all_sup) - len(live_sup)
        if sup_removed:
            _save_suppressions_unlocked(state_root, live_sup)

    return {
        "kept": len(kept),
        "removed": removed,
        "suppressions_removed": sup_removed,
        "retention_days": retention_days,
    }


# --- public API --------------------------------------------------------------


def add_observation(
    state_root: Path,
    *,
    kind: str,
    summary: str,
    source: str = "observation",
    evidence_ref: str = "",
    repos: list[str] | tuple[str, ...] | None = None,
    scopes: list[str] | tuple[str, ...] | None = None,
    suggested_owner: str = "project",
    severity: str = "medium",
    fingerprint: str | None = None,
    at: str | None = None,
    force: bool = False,
    retention_days: int = RETENTION_DAYS,
    now_dt: dt.datetime | None = None,
) -> dict:
    """Validate, redact, deduplicate by fingerprint, and stage an observation locally."""
    if isinstance(retention_days, bool) or not isinstance(retention_days, int) or retention_days < 0:
        raise ObservationError("retention_days must be a non-negative integer", "usage")

    ref_now = (now_dt or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    clean = validate_record({
        "at": at or iso_now(ref_now),
        "source": source,
        "kind": kind,
        "summary": summary,
        "evidence_ref": evidence_ref,
        "repos": list(repos or ()),
        "scopes": list(scopes or ()),
        "suggested_owner": suggested_owner,
        "severity": severity,
        "status": "pending",
        "fingerprint": fingerprint or "",
    })

    with _observations_lock(state_root):
        if retention_days > 0:
            _prune_unlocked(state_root, retention_days=retention_days, now_dt=ref_now)

        if not force:
            sup_entries = _load_suppressions_unlocked(state_root)
            hit = _active_suppression(sup_entries, clean["fingerprint"], ref_now)
            if hit is not None:
                return {
                    "record": None,
                    "created": False,
                    "deduplicated": False,
                    "suppressed": True,
                    "suppression": hit,
                }

        items = _load_queue_unlocked(state_root)
        for idx, existing in enumerate(items):
            if existing["fingerprint"] == clean["fingerprint"] and existing["status"] in ACTIVE_STATUSES:
                merged = dict(existing)
                merged["count"] = int(existing.get("count", 1)) + 1
                merged["last_seen"] = max(existing["last_seen"], clean["at"])
                merged["repos"] = sorted(set(existing["repos"]) | set(clean["repos"]))
                merged["scopes"] = sorted(set(existing["scopes"]) | set(clean["scopes"]))
                if SEVERITY_RANK[clean["severity"]] > SEVERITY_RANK[existing["severity"]]:
                    merged["severity"] = clean["severity"]
                if not merged.get("evidence_ref") and clean["evidence_ref"]:
                    merged["evidence_ref"] = clean["evidence_ref"]
                items[idx] = merged
                _save_queue_unlocked(state_root, items)
                return {
                    "record": merged,
                    "created": False,
                    "deduplicated": True,
                    "suppressed": False,
                }

        _append_jsonl_nofollow(
            queue_path(state_root),
            json.dumps(clean, ensure_ascii=False, separators=(",", ":")) + "\n",
        )
    return {
        "record": clean,
        "created": True,
        "deduplicated": False,
        "suppressed": False,
    }


def list_observations(
    state_root: Path,
    *,
    statuses: list[str] | tuple[str, ...] | None = None,
    kinds: list[str] | tuple[str, ...] | None = None,
    owners: list[str] | tuple[str, ...] | None = None,
    severities: list[str] | tuple[str, ...] | None = None,
    repos: list[str] | tuple[str, ...] | None = None,
    limit: int | None = None,
) -> dict:
    """List staged observations filtered by status, kind, owner, severity, or repo."""
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0):
        raise ObservationError("limit must be a positive integer", "usage")
    odir = observations_dir(state_root)
    _reject_symlink(odir)
    if not odir.is_dir():
        return {"count": 0, "total": 0, "items": []}

    all_items = _load_queue_unlocked(state_root)
    status_set = set(statuses or ())
    kind_set = set(kinds or ())
    owner_set = set(owners or ())
    sev_set = set(severities or ())
    repo_set = set(repos or ())

    filtered = [
        item for item in all_items
        if (not status_set or item["status"] in status_set)
        and (not kind_set or item["kind"] in kind_set)
        and (not owner_set or item["suggested_owner"] in owner_set)
        and (not sev_set or item["severity"] in sev_set)
        and (not repo_set or bool(repo_set & set(item["repos"])))
    ]
    # Sort severity desc, last_seen desc, id asc.
    filtered.sort(key=lambda r: r["id"])
    filtered.sort(key=lambda r: r["last_seen"], reverse=True)
    filtered.sort(key=lambda r: SEVERITY_RANK.get(r["severity"], 0), reverse=True)

    total = len(filtered)
    if limit is not None:
        filtered = filtered[:limit]
    return {"count": len(filtered), "total": total, "items": filtered}


def update_status(
    state_root: Path,
    ref: str,
    status: str,
    *,
    reason: str = "",
    promoted_to: str = "",
    suppress: bool = False,
    cooldown_days: int = SUPPRESSION_COOLDOWN_DAYS,
    now_dt: dt.datetime | None = None,
) -> dict:
    """Transition an observation by ID (or unique fingerprint) to a new status."""
    if not isinstance(ref, str) or not ref.strip():
        raise ObservationError("observation reference is required", "usage")
    if status not in STATUSES:
        raise ObservationError(f"invalid status {status!r} (valid: {', '.join(STATUSES)})", "usage")
    if isinstance(cooldown_days, bool) or not isinstance(cooldown_days, int) or cooldown_days <= 0:
        raise ObservationError("cooldown_days must be a positive integer", "usage")

    target_ref = ref.strip()
    ref_now = (now_dt or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    clean_reason = redact_text(reason, max_len=MAX_REASON) if reason else ""
    clean_promoted = redact_text(promoted_to, max_len=MAX_EVIDENCE_REF, preserve_git_sha=True) if promoted_to else ""

    with _observations_lock(state_root):
        items = _load_queue_unlocked(state_root)
        matches = [i for i, item in enumerate(items) if item["id"] == target_ref]
        if not matches:
            fp_matches = [i for i, item in enumerate(items) if item["fingerprint"] == target_ref]
            if len(fp_matches) > 1:
                active = [i for i in fp_matches if items[i]["status"] in ACTIVE_STATUSES]
                matches = active if len(active) == 1 else fp_matches
            else:
                matches = fp_matches

        if not matches:
            raise ObservationError(f"observation not found: {target_ref}", "not_found")
        if len(matches) > 1:
            raise ObservationError(
                f"ambiguous observation reference {target_ref!r} matches {len(matches)} records; pass full obs-... id",
                "conflict",
            )

        idx = matches[0]
        rec = dict(items[idx])
        prev_status = rec["status"]
        rec["status"] = status
        rec["updated_at"] = iso_now(ref_now)
        if clean_reason:
            rec["status_reason"] = clean_reason
        if clean_promoted:
            rec["promoted_to"] = clean_promoted
        items[idx] = rec
        _save_queue_unlocked(state_root, items)

        sup_entry = None
        if suppress and status == "dropped":
            until_dt = ref_now + dt.timedelta(days=cooldown_days)
            sup_entry = {
                "fingerprint": rec["fingerprint"],
                "obs_id": rec["id"],
                "at": iso_now(ref_now),
                "until": iso_now(until_dt),
                "reason": clean_reason,
            }
            _append_jsonl_nofollow(
                suppression_path(state_root),
                json.dumps(sup_entry, ensure_ascii=False, separators=(",", ":")) + "\n",
            )

    out: dict = {
        "record": rec,
        "previous_status": prev_status,
        "suppressed": sup_entry is not None,
    }
    if sup_entry is not None:
        out["suppression"] = sup_entry
    return out


def prune_observations(
    state_root: Path,
    *,
    retention_days: int = RETENTION_DAYS,
    now_dt: dt.datetime | None = None,
) -> dict:
    """Delete staged observations older than `retention_days` (default 90, PV-4) and expired suppressions."""
    if isinstance(retention_days, bool) or not isinstance(retention_days, int) or retention_days <= 0:
        raise ObservationError("retention_days must be a positive integer", "usage")
    odir = observations_dir(state_root)
    _reject_symlink(odir)
    if not odir.is_dir():
        return {"kept": 0, "removed": 0, "suppressions_removed": 0, "retention_days": retention_days}
    with _observations_lock(state_root):
        return _prune_unlocked(state_root, retention_days=retention_days, now_dt=now_dt)
