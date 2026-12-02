"""Tier-1 machine-local private input ledger for full user-input traceability.

Records all authorized inbound channel, bot, and manual user inputs into
`<state-root>/inputs/<yyyy-mm>.jsonl` (dir 0700, file 0600, O_NOFOLLOW,
90-day retention, never Git-synced). Dispositions (`promoted_to:<alias>`,
`attached_to:<alias>`, `answered_on_spot`, `staged_obs:<id>`) live in
`<state-root>/inputs/dispositions.json` so monthly JSONL logs stay append-only.

Tool-agnostic; Python standard library only.
"""

from __future__ import annotations

from contextlib import contextmanager
import datetime as dt
import fcntl
import json
import os
import re
import tempfile
import time
import uuid
from pathlib import Path

import signals as signals_mod

RETENTION_DAYS = 90
MAX_SUMMARY = 1000
MAX_EXCERPT = 500
INPUTS_DIRNAME = "inputs"
DISPOSITIONS_FILE = "dispositions.json"
LOCK_FILE = ".lock"
_MONTH_FILE_RE = re.compile(r"^(\d{4})-(\d{2})\.jsonl$")
_SAFE_ADAPTER_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
CONV_TYPES = ("direct", "group", "session", "unknown")


class InputLedgerError(ValueError):
    def __init__(self, message: str, code: str = "invalid"):
        super().__init__(message)
        self.code = code


def _uuid7() -> str:
    ms = time.time_ns() // 1_000_000
    rand = int.from_bytes(os.urandom(10), "big")
    rand_a = rand >> 68 & 0xFFF
    rand_b = rand & ((1 << 62) - 1)
    value = (ms & ((1 << 48) - 1)) << 80 | 0x7 << 76 | rand_a << 64 | 0b10 << 62 | rand_b
    return str(uuid.UUID(int=value))


def new_input_id() -> str:
    return f"inp-{_uuid7()}"


def inputs_dir(state_root: Path) -> Path:
    return Path(state_root) / INPUTS_DIRNAME


def dispositions_path(state_root: Path) -> Path:
    return inputs_dir(state_root) / DISPOSITIONS_FILE


def _reject_symlink(path: Path) -> None:
    if path.is_symlink():
        raise InputLedgerError(f"{path}: refusing to traverse or modify symlink")


def _ensure_private_dir(path: Path) -> None:
    _reject_symlink(path)
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


@contextmanager
def _inputs_lock(state_root: Path):
    idir = inputs_dir(state_root)
    _ensure_private_dir(idir)
    lock_file = idir / LOCK_FILE
    _reject_symlink(lock_file)
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(lock_file), flags, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield idir
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _append_jsonl_nofollow(path: Path, line: str) -> None:
    _reject_symlink(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags, 0o600)
    except OSError as exc:
        raise InputLedgerError(f"{path}: cannot open input ledger ({exc})") from exc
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


def _redact_long(text: str | None, limit: int) -> str:
    """Redact secrets/tokens/home paths while preserving readable length up to `limit`."""
    if not text:
        return ""
    s = str(text)
    homes = {str(Path.home()), str(Path.home().resolve())}
    for home in sorted((h for h in homes if h and h != "/"), key=len, reverse=True):
        s = re.sub(re.escape(home) + r"(?=[/'\"\s]|$)", "~", s)
    s = signals_mod._HOME_UNIX_RE.sub("~", s)
    s = signals_mod._AUTH_HEADER_RE.sub(r"\1<redacted>", s)
    s = signals_mod._SECRET_RE.sub(r"\1<redacted>", s)
    s = signals_mod._KNOWN_TOKEN_RE.sub("<token>", s)
    s = signals_mod._EMAIL_RE.sub("<email>", s)
    s = signals_mod._PHONE_RE.sub("<phone>", s)
    s = signals_mod._LONG_SECRET_RE.sub("<id>", s)
    return " ".join(s.split())[: max(0, limit)]


def validate_channel_origin(origin: dict | None) -> dict | None:
    """Validate and normalize a channel-agnostic origin envelope (never names a specific tool in core)."""
    if origin is None:
        return None
    if not isinstance(origin, dict):
        raise InputLedgerError("channel_origin must be a JSON object", "usage")
    out: dict = {}
    adapter = origin.get("adapter")
    if adapter is not None:
        if not isinstance(adapter, str) or not _SAFE_ADAPTER_RE.match(adapter.strip()):
            raise InputLedgerError(f"invalid channel_origin.adapter {adapter!r}", "usage")
        out["adapter"] = adapter.strip()
    conv_type = origin.get("conversation_type")
    if conv_type is not None:
        ct = str(conv_type).strip()
        if ct not in CONV_TYPES:
            raise InputLedgerError(
                f"channel_origin.conversation_type must be one of {', '.join(CONV_TYPES)}", "usage"
            )
        out["conversation_type"] = ct
    for key in (
        "conversation_id",
        "reply_to_message_id",
        "actor_id",
        "actor_slug",
        "display_name",
        "run_id",
        "thread_id",
    ):
        val = origin.get(key)
        if val is None or val == "":
            continue
        if not isinstance(val, str):
            raise InputLedgerError(f"channel_origin.{key} must be a string", "usage")
        cleaned = val.strip()[:256]
        if cleaned:
            out[key] = cleaned
    return out or None


def validate_input(entry: dict) -> dict:
    """Validate, normalize, and redact one Tier-1 input record."""
    if not isinstance(entry, dict):
        raise InputLedgerError("input entry must be a JSON object", "usage")
    adapter = str(entry.get("adapter") or "manual").strip()
    if not _SAFE_ADAPTER_RE.match(adapter):
        raise InputLedgerError(f"invalid adapter {adapter!r}", "usage")
    at_raw = entry.get("at") or signals_mod.iso_now()
    try:
        at_dt = signals_mod.parse_iso(at_raw)
    except signals_mod.SignalError as exc:
        raise InputLedgerError(str(exc), "usage") from exc
    at = at_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    raw_origin = entry.get("channel_origin")
    origin = validate_channel_origin(raw_origin) if raw_origin is not None else None
    if origin is None:
        inferred = {
            "adapter": adapter,
            "conversation_type": entry.get("conversation_type"),
            "conversation_id": entry.get("conversation_id"),
            "reply_to_message_id": entry.get("message_id") or entry.get("reply_to_message_id"),
            "actor_id": entry.get("actor_id"),
            "actor_slug": entry.get("actor_slug") or entry.get("requester"),
            "display_name": entry.get("display_name"),
            "run_id": entry.get("run_id"),
        }
        inferred = {k: v for k, v in inferred.items() if v not in (None, "")}
        origin = validate_channel_origin(inferred) if inferred else {"adapter": adapter}
    elif "adapter" not in origin:
        origin["adapter"] = adapter

    source = str(entry.get("source") or "other").strip() or "other"
    ref = str(entry.get("ref") or "").strip()[:256]
    summary = _redact_long(entry.get("summary") or entry.get("text") or "", MAX_SUMMARY)
    if not summary:
        raise InputLedgerError("input requires non-empty text or summary", "usage")
    repos_raw = entry.get("repos") or []
    if isinstance(repos_raw, str):
        repos_raw = [repos_raw]
    if not isinstance(repos_raw, list) or not all(isinstance(r, str) for r in repos_raw):
        raise InputLedgerError("repos must be a list of strings", "usage")
    repos = [r.strip() for r in repos_raw if r.strip()]

    input_id = str(entry.get("input_id") or "").strip() or new_input_id()
    if not re.fullmatch(r"inp-[A-Za-z0-9_-]{8,64}", input_id):
        raise InputLedgerError(f"invalid input_id {input_id!r}", "usage")

    disposition = str(entry.get("disposition") or "pending").strip()[:120]
    out: dict = {
        "input_id": input_id,
        "at": at,
        "adapter": adapter,
        "source": source,
        "ref": ref,
        "summary": summary,
        "channel_origin": origin,
        "repos": repos,
        "disposition": disposition,
    }
    if entry.get("project"):
        out["project"] = str(entry["project"]).strip()
    return out


def _load_dispositions_unlocked(state_root: Path) -> dict[str, dict]:
    p = dispositions_path(state_root)
    if p.is_symlink() or not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _prune_unlocked(state_root: Path, *, retention_days: int = RETENTION_DAYS,
                    now_dt: dt.datetime | None = None) -> dict:
    idir = inputs_dir(state_root)
    _reject_symlink(idir)
    if not idir.is_dir():
        return {"removed_files": 0, "removed_inputs": 0}
    ref_now = (now_dt or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    cutoff = ref_now - dt.timedelta(days=retention_days)
    removed_files = 0
    removed_inputs = 0
    kept_ids: set[str] = set()

    for path in sorted(idir.iterdir()):
        if path.is_symlink() or not path.is_file():
            continue
        m = _MONTH_FILE_RE.match(path.name)
        if not m:
            continue
        year, month = int(m.group(1)), int(m.group(2))
        if not (1 <= month <= 12):
            continue
        next_month = dt.datetime(
            year + (1 if month == 12 else 0),
            1 if month == 12 else month + 1,
            1,
            tzinfo=dt.timezone.utc,
        )
        if next_month <= cutoff:
            try:
                with path.open("r", encoding="utf-8", errors="replace") as fh:
                    removed_inputs += sum(1 for ln in fh if ln.strip())
            except OSError:
                pass
            path.unlink(missing_ok=True)
            removed_files += 1
            continue
        month_start = dt.datetime(year, month, 1, tzinfo=dt.timezone.utc)
        kept_lines: list[str] = []
        dropped = 0
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for raw in fh:
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                        ev_dt = signals_mod.parse_iso(obj.get("at", ""))
                    except (ValueError, signals_mod.SignalError):
                        dropped += 1
                        continue
                    if month_start < cutoff and ev_dt < cutoff:
                        dropped += 1
                    else:
                        kept_lines.append(line)
                        if isinstance(obj.get("input_id"), str):
                            kept_ids.add(obj["input_id"])
        except OSError:
            continue
        if dropped:
            removed_inputs += dropped
            if kept_lines:
                _write_atomic(path, "\n".join(kept_lines) + "\n", mode=0o600)
            else:
                path.unlink(missing_ok=True)
                removed_files += 1

    if removed_inputs:
        disps = _load_dispositions_unlocked(state_root)
        pruned_disps = {k: v for k, v in disps.items() if k in kept_ids}
        if len(pruned_disps) != len(disps):
            _write_atomic(
                dispositions_path(state_root),
                json.dumps(pruned_disps, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                mode=0o600,
            )
    return {"removed_files": removed_files, "removed_inputs": removed_inputs}


def append_input(
    state_root: Path,
    entry: dict,
    *,
    retention_days: int = RETENTION_DAYS,
    now_dt: dt.datetime | None = None,
) -> dict:
    """Validate, redact, and append one input event to `<state-root>/inputs/<yyyy-mm>.jsonl`."""
    if isinstance(retention_days, bool) or not isinstance(retention_days, int) or retention_days < 0:
        raise InputLedgerError("retention_days must be a non-negative integer", "usage")
    clean = validate_input(entry)
    ev_dt = signals_mod.parse_iso(clean["at"])
    with _inputs_lock(state_root) as idir:
        month_file = idir / f"{ev_dt.strftime('%Y-%m')}.jsonl"
        _append_jsonl_nofollow(month_file, json.dumps(clean, ensure_ascii=False, separators=(",", ":")) + "\n")
        if retention_days > 0:
            _prune_unlocked(state_root, retention_days=retention_days, now_dt=now_dt)
    return clean


def mark_disposition(
    state_root: Path,
    input_id: str,
    disposition: str,
    *,
    intake_ref: str | None = None,
    now_dt: dt.datetime | None = None,
) -> dict:
    """Update the disposition overlay for `input_id` without rewriting monthly JSONL files."""
    if not isinstance(input_id, str) or not input_id.strip():
        raise InputLedgerError("input_id is required", "usage")
    if not isinstance(disposition, str) or not disposition.strip():
        raise InputLedgerError("disposition is required", "usage")
    ts = (now_dt or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    rec = {"disposition": disposition.strip(), "updated_at": ts}
    if intake_ref:
        rec["intake_ref"] = intake_ref
    with _inputs_lock(state_root):
        disps = _load_dispositions_unlocked(state_root)
        disps[input_id.strip()] = rec
        _write_atomic(
            dispositions_path(state_root),
            json.dumps(disps, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            mode=0o600,
        )
    return {"input_id": input_id.strip(), **rec}


def load_inputs(
    state_root: Path,
    *,
    since_days: int | None = None,
    now_dt: dt.datetime | None = None,
) -> list[dict]:
    """Load Tier-1 input records with current disposition overlay applied."""
    idir = inputs_dir(state_root)
    _reject_symlink(idir)
    if not idir.is_dir():
        return []
    ref_now = (now_dt or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    cutoff = ref_now - dt.timedelta(days=since_days) if since_days is not None else None
    disps = _load_dispositions_unlocked(state_root)
    out: list[dict] = []
    for path in sorted(idir.iterdir()):
        if path.is_symlink() or not path.is_file() or not _MONTH_FILE_RE.match(path.name):
            continue
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for raw in fh:
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(obj, dict) or not obj.get("input_id"):
                        continue
                    if cutoff is not None:
                        try:
                            if signals_mod.parse_iso(obj.get("at", "")) < cutoff:
                                continue
                        except signals_mod.SignalError:
                            continue
                    overlay = disps.get(obj["input_id"])
                    if isinstance(overlay, dict):
                        obj = {**obj, "disposition": overlay.get("disposition", obj.get("disposition", "pending"))}
                        if overlay.get("intake_ref"):
                            obj["intake_ref"] = overlay["intake_ref"]
                    out.append(obj)
        except OSError:
            continue
    out.sort(key=lambda e: (e.get("at", ""), e.get("input_id", "")), reverse=True)
    return out


def get_input(state_root: Path, input_id: str) -> dict:
    target = input_id.strip()
    for item in load_inputs(state_root):
        if item.get("input_id") == target:
            return item
    raise InputLedgerError(f"input not found: {input_id}", "not_found")


def query_inputs(
    state_root: Path,
    *,
    adapter: str | None = None,
    actor: str | None = None,
    conversation_id: str | None = None,
    disposition: str | None = None,
    text: str | None = None,
    since_days: int | None = None,
    limit: int = 50,
    now_dt: dt.datetime | None = None,
) -> list[dict]:
    """Filter Tier-1 inputs by structural fields and optional substring search."""
    items = load_inputs(state_root, since_days=since_days, now_dt=now_dt)
    out: list[dict] = []
    needle = text.lower() if isinstance(text, str) and text.strip() else None
    for item in items:
        origin = item.get("channel_origin") or {}
        if adapter and item.get("adapter") != adapter:
            continue
        if actor and actor not in (origin.get("actor_slug"), origin.get("actor_id"), origin.get("display_name")):
            continue
        if conversation_id and origin.get("conversation_id") != conversation_id:
            continue
        if disposition and item.get("disposition") != disposition:
            continue
        if needle and needle not in str(item.get("summary") or "").lower():
            continue
        out.append(item)
        if limit and len(out) >= limit:
            break
    return out


def prune_inputs(
    state_root: Path,
    *,
    retention_days: int = RETENTION_DAYS,
    now_dt: dt.datetime | None = None,
) -> dict:
    if isinstance(retention_days, bool) or not isinstance(retention_days, int) or retention_days <= 0:
        raise InputLedgerError("retention_days must be a positive integer", "usage")
    idir = inputs_dir(state_root)
    _reject_symlink(idir)
    if not idir.is_dir():
        return {"removed_files": 0, "removed_inputs": 0}
    with _inputs_lock(state_root):
        return _prune_unlocked(state_root, retention_days=retention_days, now_dt=now_dt)
