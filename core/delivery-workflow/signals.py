"""Automatic feedback chain signals: redaction, fingerprints, local event log,
90-day retention, deterministic grouping, and transcript event collection.

Design: docs/design/automatic-feedback-chain.md §5 and §12 Step 3.
Event log path: <state-root>/feedback/events/<yyyy-mm>.jsonl (private, local-only, 0600).
Python standard library only; names no host tool.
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
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]

KINDS = (
    "tool_error",
    "permission",
    "nudge",
    "correction",
    "bot_failure",
    "test_failure",
    "flake",
    "review_finding",
    "decision_conflict",
    "sysmon_anomaly",
)

# Kinds whose groups are read by the permission audit (auditing-permission-prompts) instead of becoming
# one intake item per fingerprint; the events are recorded and grouped like any other kind.
AUDIT_ROUTED_KINDS = ("permission",)

RETENTION_DAYS = 90
TRIGGER_RETENTION_DAYS = 7
MAX_DETAIL = 200
DEFAULT_THRESHOLDS = {"group_count": 3, "group_sessions": 2, "window_days": 14}
FINGERPRINT_KEYS = ("tool", "error_class", "command_head", "rule_id", "check_id", "mech", "code")
NO_SESSION_ENVS = ("bot", "cloud")

# Redaction patterns (PV-2): secrets, auth headers, tokens, emails, phone numbers, home paths.
_SECRET_KEY = r"(?:token|secret|password|passwd|cookie|authorization|api[_-]?key|bearer|private[_-]?key)"
# Multi-part HTTP credentials cannot be cropped at the first token. Mask the
# entire field, including folded continuations and partially redacted old reports.
_MULTI_FIELD_RE = re.compile(
    r"""(?i)(\bcookie[ \t]*:|\bauthorization[ \t]*:(?=\s*(?:digest\b|<redacted>["',;])))"""
    r"""\s*[^\r\n]*(?:\r?\n[ \t][^\r\n]*)*"""
)
# Identify quoted values before a token rule can consume the first word.
# With no ':' or '=', avoid starting inside a value such as password=mysecret.
_KEY_SEP = r"""(?:\\?["'])?[\s=:]+"""
_QUOTED_VALUE_RE = re.compile(
    rf"""(?i)(?:authorization{_KEY_SEP}[a-z][a-z0-9.!#$%&'*+^_~|-]*\s+"""
    rf"""|{_SECRET_KEY}(?:\\?["'])?\s*[:=][\s=:]*"""
    rf"""|(?<![\w.=-])[\w.-]*{_SECRET_KEY}\s+|bearer\s+)"""
    # A quoted key after a scheme belongs to the next assignment.
    rf"""(\\?["'])(?![\w.-]*{_SECRET_KEY}\1\s*[:=])"""
)
# Leave the next assignment for _SECRET_RE, even after a folded scheme.
# Trailing '=' padding is part of the credential unless followed by a value.
_ASSIGNMENT = rf"""[\w.-]*{_SECRET_KEY}["']?\s*[:=][\s"']+[^\s"',;:=]"""
_AUTH_VALUE = (
    r"""(?:\\?["']<redacted>\\?["']|"""
    rf"""(?:["']\s*)?(?!{_ASSIGNMENT})"""
    rf"""(?:[\w.-]*{_SECRET_KEY}\s+(?:["']\s*)?"""
    rf"""(?![\w.-]*{_SECRET_KEY}[\s:="']|[\w.-]+:))?[^\s"',;]+)"""
)
_AUTH_HEADER_RE = re.compile(
    rf"(?i)(authorization[\s:=\"']+)[a-z][a-z0-9.!#$%&'*+^_~|-]*\s+{_AUTH_VALUE}"
)
_SECRET_SEP = r"""(?:[\s=:"']|\\["'])+"""
_SECRET_RE = re.compile(
    rf"(?i)({_SECRET_KEY}{_SECRET_SEP})(?:bearer\s+{_AUTH_VALUE}|<redacted>(?=\\[\"'])|[^\s\"',;]+)"
)
_KNOWN_TOKEN_RE = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"sk-[A-Za-z0-9_-]{20,}|AIza[A-Za-z0-9_-]{25,}|xox[baprs]-[A-Za-z0-9-]{16,})\b"
)
_LONG_SECRET_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?=[A-Za-z0-9_-]*[A-Za-z])(?=[A-Za-z0-9_-]*\d)"
    r"[A-Za-z0-9_-]{32,}(?![A-Za-z0-9_-])"
)
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?\d{1,3}[-.\s]?)?(?:1[3-9]\d{9}|\d{3}[-.\s]\d{3}[-.\s]\d{4})(?!\d)")
_HOME_UNIX_RE = re.compile(r"/(?:Users|home)/[^/\s\"']+")
_MONTH_FILE_RE = re.compile(r"^(\d{4})-(\d{2})\.jsonl$")
_TRIGGER_FILE_RE = re.compile(r"^trigger-([0-9a-f]{16})\.(json|lock|status\.json)$")
# A repo is a name, not a "<repo>:<branch>" pair (the store parses ":" as one), an escaped
# string or multi-line text.
_REPO_NAME_RE = re.compile(r"[^:\\\x00-\x1f\x7f]+")


class SignalError(ValueError):
    def __init__(self, message: str, code: str = "invalid"):
        super().__init__(message)
        self.code = code


def iso_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str) -> dt.datetime:
    if not isinstance(value, str) or not value.strip():
        raise SignalError(f"invalid ISO timestamp: {value!r}")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError as exc:
        raise SignalError(f"invalid ISO timestamp {value!r}: {exc}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def redact_credentials(text: str) -> str:
    """Mask complete quoted values, including truncated output, before bare tokens."""
    text = _MULTI_FIELD_RE.sub(r"\1 <redacted>", text)
    parts = []
    start = 0
    in_string = False
    while match := _QUOTED_VALUE_RE.search(text, start):
        opener = match[1]
        quote = opener[-1]
        prefix = text[start:match.end()]
        parts.extend((prefix, "<redacted>"))
        # JSON string wrappers double backslashes but leave single quotes literal.
        for token in re.finditer(r'\\.|"', prefix, re.DOTALL):
            if token[0] == '"':
                in_string = not in_string
        escaped = len(opener) == 2 or (quote == "'" and in_string)
        pos = match.end()
        while True:
            end = text.find(quote, pos)
            if end < 0:
                start = len(text)
                break
            # A literal quote closes after an even run of backslashes. In
            # JSON-escaped text a closing delimiter has 1 mod 4 backslashes.
            i = end
            while i > pos and text[i - 1] == "\\":
                i -= 1
            if (end - i) % (4 if escaped else 2) == len(opener) - 1:
                if opener == '"':
                    in_string = not in_string
                parts.append(opener)
                start = end + 1
                break
            pos = end + 1
    parts.append(text[start:])
    text = _AUTH_HEADER_RE.sub(r"\1<redacted>", "".join(parts))
    return _SECRET_RE.sub(r"\1<redacted>", text)


def redact(text: str | None, max_len: int = MAX_DETAIL) -> str:
    """Redact secrets, tokens, emails, phone numbers, and home paths; cap at <= 200 chars (PV-2)."""
    if not text:
        return ""
    s = str(text)
    homes = {str(Path.home()), str(Path.home().resolve())}
    for home in sorted((h for h in homes if h and h != "/"), key=len, reverse=True):
        s = re.sub(re.escape(home) + r"(?=[/'\"\s]|$)", "~", s)
    s = redact_credentials(s)
    s = _HOME_UNIX_RE.sub("~", s)
    s = _KNOWN_TOKEN_RE.sub("<token>", s)
    s = _EMAIL_RE.sub("<email>", s)
    s = redact_phones_and_ids(s)
    s = " ".join(s.split())
    limit = max(0, min(max_len, MAX_DETAIL))
    return s[:limit]


_PEM_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
# The whole key: up to its end line, or to the end of the text when that was cut off.
_PEM_BLOCK_RE = re.compile(_PEM_RE.pattern + r".*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.DOTALL)
_GIT_SHA_RE = re.compile(r"(?<![A-Za-z0-9_-])([0-9a-f]{40})(?![A-Za-z0-9_-])")


def redact_phones_and_ids(text: str, *, preserve_git_sha: bool = False) -> str:
    """Run after credential and email redaction. Keep phone matches out of commit IDs."""
    # Captured SHAs occupy odd positions. A phone's optional prefix could otherwise
    # consume the last digits of a SHA immediately before a real phone number.
    parts = _GIT_SHA_RE.split(text) if preserve_git_sha else [text]
    for i in range(0, len(parts), 2):
        parts[i] = _PHONE_RE.sub("<phone>", _LONG_SECRET_RE.sub("<id>", parts[i]))
    return "".join(parts)


def find_sensitive_data(text: str) -> str | None:
    """Return a short category name if `text` contains unredacted sensitive data, else None.

    Non-truncating and whitespace-preserving (for scanning multi-line Markdown drafts before send).
    Plain 40-char lowercase hex git commit SHAs are allowed; secrets/tokens/emails/phones/home paths are not.
    """
    if not text:
        return None
    homes = {str(Path.home()), str(Path.home().resolve())}
    for home in sorted((h for h in homes if h and h != "/"), key=len, reverse=True):
        if re.search(re.escape(home) + r"(?=[/'\"\s]|$)", text):
            return "home path"
    if _HOME_UNIX_RE.search(text):
        return "home path"
    if _PEM_RE.search(text):
        return "private key"
    if _AUTH_HEADER_RE.search(text):
        return "authorization header"
    if _QUOTED_VALUE_RE.search(text) or _SECRET_RE.search(text):
        return "secret assignment"
    if _KNOWN_TOKEN_RE.search(text):
        return "token"
    if _EMAIL_RE.search(text):
        return "email address"
    text = _GIT_SHA_RE.sub("<sha>", text)
    if _LONG_SECRET_RE.search(text):
        return "long credential-like string"
    if _PHONE_RE.search(text):
        return "phone number"
    return None


def normalize_features(features: dict | None, kind: str = "") -> dict[str, str]:
    """Keep only normalized, redacted non-text feature keys used for fingerprinting (PV-2)."""
    if not isinstance(features, dict):
        return {}
    out: dict[str, str] = {}
    for key in FINGERPRINT_KEYS:
        val = features.get(key)
        if isinstance(val, str) and val.strip():
            # Redact BEFORE lowercasing so case-sensitive path/token patterns match.
            cleaned = redact(val, 80).strip()
            # tool_error keeps command_head case (`git -C` is not `git -c`); other kinds stay
            # lowercased so their already-filed fingerprints do not change.
            if not (kind == "tool_error" and key == "command_head"):
                cleaned = cleaned.lower()
            if cleaned:
                out[key] = cleaned
    return out


# Wrapper messages (hook refusals, tool_use_error) sit at the head of the text.
_WRAPPER_RULES = (
    ("guard_rm", re.compile(r"rm[-_]guard", re.I)),
    ("guard_secret", re.compile(r"secret[-_]guard", re.I)),
    ("guard_worktree", re.compile(r"isolated git worktree", re.I)),
    ("not_read_yet", re.compile(r"has not been read yet", re.I)),
    ("modified_since_read", re.compile(r"modified since read", re.I)),
    ("hook_timeout", re.compile(r"hook did not respond", re.I)),
)
# Command output is only trusted for its first words, so a later quote of these phrases
# (for example inside a test assertion) does not decide the class.
_OUTPUT_RULES = (
    ("operation_not_permitted", re.compile(r"operation not permitted", re.I)),
    ("no_such_file", re.compile(r"no such file|does not exist", re.I)),
)
_EXIT_CODE_RE = re.compile(r"\bexit(?: code)?[ :]+(-?\d+)", re.I)
_CREATED_AT_META_RE = re.compile(
    r"(?:\bCreated At:\s*\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\s*)",
    re.I,
)
_AUTOPILOT_WORKTREE_MARKER = "/autopilot/worktrees/"
_WRAPPER_SPAN, _OUTPUT_SPAN = 160, 100


def strip_ephemeral_tool_error_meta(text: str, *, collapse_ws: bool = False) -> str:
    """Remove per-call wrapper timestamps (e.g. `Created At: ...`) from tool_error text.

    Preserves line boundaries by default so credential redaction (`_MULTI_FIELD_RE`) runs first.
    """
    if not text:
        return ""
    cleaned = _CREATED_AT_META_RE.sub("", text)
    return " ".join(cleaned.split()) if collapse_ws else cleaned


def resolve_canonical_repo_root(path: Path) -> Path:
    """Resolve a linked git worktree path back to its main repository root (pure file read)."""
    try:
        resolved = Path(path).resolve()
    except OSError:
        return Path(path)
    git_marker = resolved / ".git"
    if git_marker.is_symlink() or not git_marker.is_file():
        return resolved
    try:
        text = git_marker.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return resolved
    if text.startswith("gitdir:"):
        raw_dir = text.split(":", 1)[1].strip()
        gd = Path(raw_dir)
        try:
            gd = (gd if gd.is_absolute() else (resolved / gd)).resolve()
            # Standard linked worktree layout: <main>/.git/worktrees/<name>
            if gd.parent.name == "worktrees" and gd.parent.parent.name == ".git":
                return gd.parent.parent.parent.resolve()
        except OSError:
            return resolved
    return resolved


def is_autopilot_worktree_path(path: Path | str | None) -> bool:
    """True when `path` lies inside an ephemeral autopilot worktree directory."""
    if not path:
        return False
    return _AUTOPILOT_WORKTREE_MARKER in str(path).replace("\\", "/")


def classify_tool_error(text: str) -> str:
    """Coarse, redaction-safe class of a tool error; the text itself is never kept.

    Classes: guard_rm, guard_secret, guard_worktree, not_read_yet, modified_since_read,
    hook_timeout, operation_not_permitted, no_such_file, exit_1, exit_2, exit_126, exit_127,
    exit_other (any other code, including -1 and 128+ signal exits), generic.
    """
    text = str(text or "")
    head = text[:_WRAPPER_SPAN]
    for name, rx in _WRAPPER_RULES:
        if rx.search(head):
            return name
    m = _EXIT_CODE_RE.search(text[:80])
    body = text[m.end():] if m else text
    for name, rx in _OUTPUT_RULES:
        if rx.search(body[:_OUTPUT_SPAN]):
            return name
    if m:
        return f"exit_{m.group(1)}" if m.group(1) in ("1", "2", "126", "127") else "exit_other"
    return "generic"


def fingerprint(kind: str, features: dict | None = None) -> str:
    """Deterministic 12-hex fingerprint from kind + normalized non-text features (§5.2)."""
    if kind not in KINDS:
        raise SignalError(f"unknown signal kind {kind!r} (valid: {', '.join(KINDS)})")
    norm = normalize_features(features, kind)
    payload = json.dumps({"kind": kind, "features": norm}, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def validate_event(event: dict) -> dict:
    """Validate, normalize, and redact one signal event."""
    if not isinstance(event, dict):
        raise SignalError("event must be a JSON object")
    kind = event.get("kind")
    if not isinstance(kind, str) or kind not in KINDS:
        raise SignalError(f"invalid event kind {kind!r} (valid: {', '.join(KINDS)})")
    at_raw = event.get("at") or iso_now()
    at_dt = parse_iso(at_raw)
    at = at_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    def _str(name: str, default: str = "") -> str:
        v = event.get(name)
        if v is None:
            return default
        if not isinstance(v, str):
            raise SignalError(f"event.{name} must be a string")
        return v.strip()

    host = _str("host", "unknown") or "unknown"
    session = _str("session", "unknown") or "unknown"
    repo = _str("repo", "")
    if repo and not _REPO_NAME_RE.fullmatch(repo):
        # Keep the signal, drop an unusable repo (e.g. text a transcript reader took for a cwd).
        repo = ""
    subject_version = _str("subject_version", "")
    raw_features = event.get("features")
    detail_raw = _str("detail", "")
    if kind == "tool_error":
        detail_raw = strip_ephemeral_tool_error_meta(detail_raw)
        if isinstance(raw_features, dict):
            feats_copy = dict(raw_features)
            if isinstance(feats_copy.get("command_head"), str):
                feats_copy["command_head"] = strip_ephemeral_tool_error_meta(
                    feats_copy["command_head"], collapse_ws=True
                )
            if feats_copy.get("error_class") in (None, "", "tool_error"):
                # Hosts emit the literal "tool_error"; derive the real class here so every host shares one rule.
                feats_copy["error_class"] = classify_tool_error(redact(detail_raw, MAX_DETAIL))
            raw_features = feats_copy
    features = normalize_features(raw_features, kind)
    fp = _str("fingerprint", "")
    if not fp:
        fp = fingerprint(kind, features)
    elif not re.fullmatch(r"[A-Za-z0-9_.:-]{4,64}", fp):
        raise SignalError(f"invalid fingerprint {fp!r}")
    detail = redact(detail_raw, MAX_DETAIL)

    out: dict = {
        "at": at,
        "host": host,
        "session": session,
        "repo": repo,
        "kind": kind,
        "fingerprint": fp,
        "subject_version": subject_version,
        "detail": detail,
    }
    if features:
        out["features"] = features
    return out


def feedback_dir(state_root: Path) -> Path:
    return Path(state_root) / "feedback"


def events_dir(state_root: Path) -> Path:
    return feedback_dir(state_root) / "events"


def groups_path(state_root: Path) -> Path:
    return feedback_dir(state_root) / "groups.json"


def _reject_symlink(path: Path) -> None:
    if path.is_symlink():
        raise SignalError(f"{path}: refusing to traverse or modify symlink")


def _ensure_private_dir(path: Path) -> None:
    _reject_symlink(path)
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def _check_feedback_dirs(state_root: Path, *, create: bool = False) -> tuple[Path, Path]:
    fdir = feedback_dir(state_root)
    edir = events_dir(state_root)
    _reject_symlink(fdir)
    _reject_symlink(edir)
    if create:
        _ensure_private_dir(fdir)
        _ensure_private_dir(edir)
    return fdir, edir


@contextmanager
def _feedback_lock(state_root: Path):
    fdir, _ = _check_feedback_dirs(state_root, create=True)
    lock_file = fdir / ".lock"
    _reject_symlink(lock_file)
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(lock_file), flags, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _append_jsonl_nofollow(path: Path, payload: str) -> None:
    _reject_symlink(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags, 0o600)
    except OSError as exc:
        raise SignalError(f"{path}: cannot open event log ({exc})") from exc
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        os.fchmod(fh.fileno(), 0o600)
        fh.write(payload)


def _event_dedup_key(ev: dict) -> tuple:
    return (
        ev.get("at", ""),
        ev.get("host", ""),
        ev.get("session", ""),
        ev.get("kind", ""),
        ev.get("fingerprint", ""),
        ev.get("detail", ""),
    )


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


def append_event(state_root: Path, event: dict, *, retention_days: int = RETENTION_DAYS,
                 now_dt: dt.datetime | None = None) -> dict:
    """Validate, redact, and append one event to <state-root>/feedback/events/<yyyy-mm>.jsonl."""
    if retention_days < 0 or isinstance(retention_days, bool):
        raise SignalError("retention_days must be a non-negative integer", "usage")
    clean = validate_event(event)
    ev_dt = parse_iso(clean["at"])
    with _feedback_lock(state_root):
        _, edir = _check_feedback_dirs(state_root, create=True)
        month_file = edir / f"{ev_dt.strftime('%Y-%m')}.jsonl"
        _append_jsonl_nofollow(month_file, json.dumps(clean, ensure_ascii=False) + "\n")
        if retention_days > 0:
            _prune_unlocked(state_root, retention_days=retention_days, now_dt=now_dt)
    return clean


def append_events(state_root: Path, events: list[dict], *, retention_days: int = RETENTION_DAYS,
                  now_dt: dt.datetime | None = None) -> dict:
    """Validate, redact, deduplicate, and append a batch of events under one lock."""
    if isinstance(retention_days, bool) or not isinstance(retention_days, int) or retention_days < 0:
        raise SignalError("retention_days must be a non-negative integer", "usage")
    ref_now = (now_dt or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    cutoff = (ref_now - dt.timedelta(days=retention_days)) if retention_days > 0 else None
    with _feedback_lock(state_root):
        _, edir = _check_feedback_dirs(state_root, create=True)
        existing = {_event_dedup_key(e) for e in load_events(state_root)}
        appended = 0
        skipped = 0
        by_month: dict[str, list[dict]] = {}
        for raw in events:
            try:
                ev = validate_event(raw)
            except SignalError:
                skipped += 1
                continue
            ev_dt = parse_iso(ev["at"])
            if cutoff is not None and ev_dt < cutoff:
                skipped += 1
                continue
            key = _event_dedup_key(ev)
            if key in existing:
                skipped += 1
                continue
            existing.add(key)
            month = ev_dt.strftime("%Y-%m")
            by_month.setdefault(month, []).append(ev)
            appended += 1
        for month, items in sorted(by_month.items()):
            payload = "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in items)
            _append_jsonl_nofollow(edir / f"{month}.jsonl", payload)
        pruned = _prune_unlocked(state_root, retention_days=retention_days, now_dt=now_dt) if retention_days > 0 else {
            "removed_files": 0, "removed_events": 0
        }
    return {"appended": appended, "skipped": skipped, "pruned": pruned}


def _prune_unlocked(state_root: Path, *, retention_days: int = RETENTION_DAYS,
                    now_dt: dt.datetime | None = None) -> dict:
    _, edir = _check_feedback_dirs(state_root, create=False)
    if not edir.is_dir():
        return {"removed_files": 0, "removed_events": 0}
    ref_now = (now_dt or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    cutoff = ref_now - dt.timedelta(days=retention_days)
    removed_files = 0
    removed_events = 0
    for path in sorted(edir.iterdir()):
        if path.is_symlink() or not path.is_file():
            continue
        m = _MONTH_FILE_RE.match(path.name)
        if not m:
            continue
        year, month = int(m.group(1)), int(m.group(2))
        if not (1 <= month <= 12):
            continue
        next_month = dt.datetime(year + (1 if month == 12 else 0), 1 if month == 12 else month + 1,
                                 1, tzinfo=dt.timezone.utc)
        if next_month <= cutoff:
            try:
                with path.open("r", encoding="utf-8", errors="replace") as fh:
                    removed_events += sum(1 for ln in fh if ln.strip())
            except OSError:
                pass
            path.unlink(missing_ok=True)
            removed_files += 1
            continue
        month_start = dt.datetime(year, month, 1, tzinfo=dt.timezone.utc)
        if month_start < cutoff:
            kept: list[str] = []
            dropped = 0
            try:
                with path.open("r", encoding="utf-8", errors="replace") as fh:
                    for raw in fh:
                        line = raw.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                            ev_dt = parse_iso(obj.get("at", ""))
                        except (ValueError, SignalError):
                            dropped += 1
                            continue
                        if ev_dt < cutoff:
                            dropped += 1
                        else:
                            kept.append(line)
            except OSError:
                continue
            if dropped:
                removed_events += dropped
                if kept:
                    _write_atomic(path, "\n".join(kept) + "\n", mode=0o600)
                else:
                    path.unlink(missing_ok=True)
                    removed_files += 1
    return {"removed_files": removed_files, "removed_events": removed_events}


def prune_events(state_root: Path, *, retention_days: int = RETENTION_DAYS,
                 now_dt: dt.datetime | None = None) -> dict:
    """Delete signal events and monthly files older than `retention_days` (default 90, PV-4)."""
    if isinstance(retention_days, bool) or not isinstance(retention_days, int) or retention_days <= 0:
        raise SignalError("retention_days must be a positive integer", "usage")
    fdir = feedback_dir(state_root)
    _reject_symlink(fdir)
    if not fdir.is_dir():
        return {"removed_files": 0, "removed_events": 0}
    with _feedback_lock(state_root):
        return _prune_unlocked(state_root, retention_days=retention_days, now_dt=now_dt)


def prune_trigger_files(
    state_root: Path,
    *,
    max_age_days: int = TRIGGER_RETENTION_DAYS,
    now_dt: dt.datetime | None = None,
    keep_tags: set[str] | None = None,
) -> dict:
    """Delete expired `trigger-<16hex>.{json,lock,status.json}` files in `<state-root>/feedback/`.

    Groups files by tag so a `.lock` or `.status.json` is never removed while another file of the
    same tag is still fresh. Symlinks, tags in `keep_tags`, and tags whose `.lock` is currently
    held are skipped.
    """
    if isinstance(max_age_days, bool) or not isinstance(max_age_days, int) or max_age_days <= 0:
        raise SignalError("max_age_days must be a positive integer", "usage")
    fdir = feedback_dir(state_root)
    _reject_symlink(fdir)
    if not fdir.is_dir():
        return {"removed_files": 0, "removed_tags": 0, "skipped_locked": 0}

    ref_ts = (now_dt or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc).timestamp()
    cutoff = ref_ts - max_age_days * 86400
    protected = set(keep_tags or ())

    by_tag: dict[str, dict[str, Path]] = {}
    for entry in sorted(fdir.iterdir()):
        m = _TRIGGER_FILE_RE.match(entry.name)
        if not m:
            continue
        if entry.is_symlink() or not entry.is_file():
            continue
        tag, suffix = m.group(1), m.group(2)
        by_tag.setdefault(tag, {})[suffix] = entry

    def _newest_mtime(files: dict[str, Path]) -> float | None:
        mtimes: list[float] = []
        for p in files.values():
            try:
                mtimes.append(p.stat().st_mtime)
            except OSError:
                continue
        return max(mtimes) if mtimes else None

    def _unlink_tag(files: dict[str, Path]) -> int:
        removed = 0
        for suffix in ("status.json", "json", "lock"):
            p = files.get(suffix)
            if p is None or p.is_symlink():
                continue
            try:
                p.unlink()
                removed += 1
            except FileNotFoundError:
                pass
            except OSError:
                continue
        return removed

    removed_files = 0
    removed_tags = 0
    skipped_locked = 0
    for tag, files in sorted(by_tag.items()):
        if tag in protected:
            continue
        newest = _newest_mtime(files)
        if newest is None or newest > cutoff:
            continue
        lock_path = files.get("lock")
        if lock_path is not None:
            flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(str(lock_path), flags)
            except FileNotFoundError:
                fd = -1
            except OSError:
                skipped_locked += 1
                continue
            if fd >= 0:
                try:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except OSError:
                        skipped_locked += 1
                        continue
                    recheck = _newest_mtime(files)
                    if recheck is None or recheck > cutoff:
                        continue
                    count = _unlink_tag(files)
                    if count:
                        removed_files += count
                        removed_tags += 1
                finally:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
                    os.close(fd)
                continue
        count = _unlink_tag(files)
        if count:
            removed_files += count
            removed_tags += 1

    return {"removed_files": removed_files, "removed_tags": removed_tags, "skipped_locked": skipped_locked}


def load_events(state_root: Path, *, window_days: int | None = None,
                now_dt: dt.datetime | None = None) -> list[dict]:
    """Load events from <state-root>/feedback/events/*.jsonl."""
    _, edir = _check_feedback_dirs(state_root, create=False)
    if not edir.is_dir():
        return []
    ref_now = (now_dt or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    cutoff = ref_now - dt.timedelta(days=window_days) if window_days is not None else None
    out: list[dict] = []
    for path in sorted(edir.iterdir()):
        if path.is_symlink() or not path.is_file() or not _MONTH_FILE_RE.match(path.name):
            continue
        try:
            with path.open("r", encoding="utf-8") as fh:
                for raw in fh:
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                        ev = validate_event(obj)
                    except (ValueError, SignalError):
                        continue
                    if cutoff is not None and parse_iso(ev["at"]) < cutoff:
                        continue
                    out.append(ev)
        except (OSError, UnicodeDecodeError):
            continue
    out.sort(key=lambda e: (e["at"], e["fingerprint"], e["session"]))
    return out


def import_events(state_root: Path, source_path: Path, *, retention_days: int = RETENTION_DAYS,
                  now_dt: dt.datetime | None = None) -> dict:
    """Import events from an external JSONL file with redaction, dedup, and 90-day prune."""
    if isinstance(retention_days, bool) or not isinstance(retention_days, int) or retention_days <= 0:
        raise SignalError("retention_days must be a positive integer", "usage")
    src = Path(source_path)
    if src.is_symlink():
        raise SignalError(f"{src}: refusing to read symlink", "usage")
    if not src.is_file():
        raise SignalError(f"signals import source not found: {src}", "usage")

    with _feedback_lock(state_root):
        _, edir = _check_feedback_dirs(state_root, create=True)
        existing = {_event_dedup_key(e) for e in load_events(state_root)}
        imported = 0
        skipped = 0
        errors: list[str] = []
        by_month: dict[str, list[dict]] = {}

        try:
            with src.open("r", encoding="utf-8") as fh:
                for lineno, raw in enumerate(fh, 1):
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                        ev = validate_event(obj)
                    except (ValueError, SignalError) as exc:
                        errors.append(f"{src}:{lineno}: {exc}")
                        continue
                    key = _event_dedup_key(ev)
                    if key in existing:
                        skipped += 1
                        continue
                    existing.add(key)
                    month = parse_iso(ev["at"]).strftime("%Y-%m")
                    by_month.setdefault(month, []).append(ev)
                    imported += 1
        except UnicodeDecodeError as exc:
            raise SignalError(f"{src}: invalid UTF-8 ({exc})") from exc

        for month, evs in sorted(by_month.items()):
            month_file = edir / f"{month}.jsonl"
            payload = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in evs)
            _append_jsonl_nofollow(month_file, payload)

        pruned = _prune_unlocked(state_root, retention_days=retention_days, now_dt=now_dt)
    return {
        "imported": imported,
        "skipped": skipped,
        "errors": errors,
        "pruned": pruned,
    }


def _positive_int(value, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise SignalError(f"threshold {name} must be a positive integer", "usage")
    return value


def group_events(events: list[dict], *, thresholds: dict | None = None,
                 thresholds_by_kind: dict | None = None,
                 now_dt: dt.datetime | None = None, state_root: Path | None = None) -> dict:
    """Deterministically group events by fingerprint and evaluate thresholds (§5.2).

    `thresholds_by_kind` optionally overrides `group_count`, `group_sessions`, or
    `window_days` for specific signal kinds (for example raising the bar for noisy
    `tool_error` events without suppressing high-signal kinds).
    """
    th = {**DEFAULT_THRESHOLDS, **(thresholds or {})}
    group_count = _positive_int(th["group_count"], "group_count")
    group_sessions = _positive_int(th["group_sessions"], "group_sessions")
    window_days = _positive_int(th["window_days"], "window_days")

    kind_overrides: dict[str, dict[str, int]] = {}
    if thresholds_by_kind is not None:
        if not isinstance(thresholds_by_kind, dict):
            raise SignalError("thresholds_by_kind must be an object", "usage")
        for kind_name, spec in thresholds_by_kind.items():
            if kind_name not in KINDS:
                raise SignalError(f"unknown signal kind in thresholds_by_kind: {kind_name!r}", "usage")
            if not isinstance(spec, dict):
                raise SignalError(f"thresholds_by_kind.{kind_name} must be an object", "usage")
            merged = {
                "group_count": group_count,
                "group_sessions": group_sessions,
                "window_days": window_days,
            }
            for k in ("group_count", "group_sessions", "window_days"):
                if k in spec:
                    merged[k] = _positive_int(spec[k], f"{kind_name}.{k}")
            kind_overrides[kind_name] = merged

    ref_now = (now_dt or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)

    buckets: dict[str, list[dict]] = {}
    for ev in events:
        buckets.setdefault(ev["fingerprint"], []).append(ev)

    groups: list[dict] = []
    for fp, evs in sorted(buckets.items()):
        evs_sorted = sorted(evs, key=lambda e: e["at"])
        ev_kind = evs_sorted[0]["kind"]
        eff = kind_overrides.get(ev_kind, {
            "group_count": group_count,
            "group_sessions": group_sessions,
            "window_days": window_days,
        })
        cutoff = ref_now - dt.timedelta(days=eff["window_days"])
        win = [e for e in evs_sorted if parse_iso(e["at"]) >= cutoff]
        sessions = sorted({e["session"] for e in evs_sorted if e.get("session")})
        win_sessions = sorted({e["session"] for e in win if e.get("session")})
        repos = sorted({e["repo"] for e in evs_sorted if e.get("repo")})
        hosts = sorted({e["host"] for e in evs_sorted if e.get("host")})
        versions = list(dict.fromkeys(e["subject_version"] for e in evs_sorted if e.get("subject_version")))
        samples = list(dict.fromkeys(e["detail"] for e in evs_sorted if e.get("detail")))[:3]
        crosses = len(win) >= eff["group_count"] and len(win_sessions) >= eff["group_sessions"]
        group_entry = {
            "fingerprint": fp,
            "kind": ev_kind,
            "count": len(evs_sorted),
            "window_count": len(win),
            "sessions": sessions,
            "window_sessions": win_sessions,
            "repos": repos,
            "hosts": hosts,
            "first_seen": evs_sorted[0]["at"],
            "last_seen": evs_sorted[-1]["at"],
            "versions": versions,
            "latest_version": versions[-1] if versions else "",
            "sample_details": samples,
            "crosses_threshold": crosses,
            "route": "audit" if ev_kind in AUDIT_ROUTED_KINDS else "intake",
        }
        for key in ("tool", "error_class", "command_head"):
            for ev in evs_sorted:
                feats = ev.get("features")
                if isinstance(feats, dict) and feats.get(key):
                    group_entry[key] = feats[key]
                    break
        groups.append(group_entry)

    groups.sort(key=lambda g: (-int(g["crosses_threshold"]), -g["window_count"], g["fingerprint"]))
    result = {
        "thresholds": {"group_count": group_count, "group_sessions": group_sessions, "window_days": window_days},
        **({"thresholds_by_kind": kind_overrides} if kind_overrides else {}),
        "total_events": len(events),
        "total_groups": len(groups),
        "crossing": [g for g in groups if g["crosses_threshold"]],
        "groups": groups,
    }
    if state_root is not None:
        with _feedback_lock(state_root):
            _write_atomic(groups_path(state_root), json.dumps(result, indent=2, ensure_ascii=False) + "\n", mode=0o600)
    return result


def gc_trigger_files(state_root: Path, *, max_age_days: int = 7, now: float | None = None) -> int:
    """Remove stale, unlocked `trigger-<tag>.*` files left behind by ephemeral worktrees."""
    fdir = feedback_dir(state_root)
    if fdir.is_symlink() or not fdir.is_dir():
        return 0
    cutoff = (now if now is not None else dt.datetime.now(dt.timezone.utc).timestamp()) - (max_age_days * 86_400)
    by_tag: dict[str, list[Path]] = {}
    for path in fdir.iterdir():
        if path.is_symlink() or not path.is_file():
            continue
        name = path.name
        if not name.startswith("trigger-"):
            continue
        if name.endswith(".status.json"):
            tag = name[len("trigger-"):-len(".status.json")]
        elif name.endswith(".json"):
            tag = name[len("trigger-"):-len(".json")]
        elif name.endswith(".lock"):
            tag = name[len("trigger-"):-len(".lock")]
        else:
            continue
        if tag:
            by_tag.setdefault(tag, []).append(path)

    removed = 0
    for tag, paths in by_tag.items():
        lock_path = fdir / f"trigger-{tag}.lock"
        fd = None
        if lock_path.is_symlink():
            continue
        if lock_path.is_file():
            try:
                fd = os.open(str(lock_path), os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if os.fstat(fd).st_ino != lock_path.stat().st_ino:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    os.close(fd)
                    continue
            except OSError:
                if fd is not None:
                    os.close(fd)
                continue
        try:
            # Re-stat every file under the lock before deciding to delete.
            mtimes = []
            for p in paths:
                if p.is_symlink():
                    mtimes = []
                    break
                try:
                    mtimes.append(p.stat().st_mtime)
                except OSError:
                    continue
            if not mtimes or max(mtimes) >= cutoff:
                continue
            # Unlink non-lock files first, and unlink `.lock` last while holding the lock.
            non_locks = [p for p in paths if p != lock_path]
            for p in non_locks:
                try:
                    if not p.is_symlink():
                        p.unlink(missing_ok=True)
                        removed += 1
                except OSError:
                    pass
            if lock_path in paths and not lock_path.is_symlink():
                try:
                    lock_path.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    pass
        finally:
            if fd is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)
    return removed


def _load_json_dict(path: Path) -> dict:
    if path.is_symlink() or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def person_pipeline_state(install_root: Path | None = None,
                          user_root: Path | None = None) -> tuple[dict, str | None]:
    """Return (person_pipeline_dict, env_name), respecting both install_root and user_root."""
    uroot = user_root if user_root is not None else (Path.home() / ".loome")
    roots = [r for r in (install_root, uroot) if r is not None]
    env_name: str | None = None
    for r in roots:
        ed = _load_json_dict(r / "local" / "environment.json")
        name = ed.get("env")
        if isinstance(name, str):
            if name in NO_SESSION_ENVS:
                return {}, name
            env_name = env_name or name

    env_data = _load_json_dict(uroot / "local" / "environment.json")
    delivery = env_data.get("delivery")
    if isinstance(delivery, dict) and isinstance(delivery.get("pipeline"), dict):
        return delivery["pipeline"], env_name

    target_env = env_name or "local"
    pfile = _load_json_dict(uroot / "user" / "environments" / f"{target_env}.json")
    pdel = pfile.get("delivery")
    if isinstance(pdel, dict) and isinstance(pdel.get("pipeline"), dict):
        return pdel["pipeline"], env_name or target_env
    return {}, env_name


def sessions_consent_allowed(install_root: Path | None = None,
                             user_root: Path | None = None) -> bool:
    """True only when PV-1 consent (`sessions: true`) is set and env is not bot/cloud (PV-6)."""
    person_pipe, env_name = person_pipeline_state(install_root=install_root, user_root=user_root)
    if env_name in NO_SESSION_ENVS:
        return False
    return person_pipe.get("sessions") is True


def collect_transcript_events(loome_root: Path | None = None, env: dict | None = None, *,
                              since_days: int = 14, user_root: Path | None = None,
                              hosts: list[str] | None = None, warnings: list[str] | None = None) -> list[dict]:
    """Discover host adapters' transcript readers and collect normalized signal events.

    Enforces PV-1 (sessions: true consent) and PV-6 (refuses bot/cloud environments).
    Core names no host tool: discovers adapters/*/transcripts/transcripts.py dynamically.
    `hosts` (adapter names) limits discovery; None reads every adapter. A reader that fails to load or run is
    skipped and named in `warnings`.
    """
    root = loome_root or LOOME_ROOT
    env_map = env if env is not None else os.environ
    if user_root is None:
        home_val = env_map.get("HOME")
        uroot = (Path(home_val).expanduser() / ".loome") if home_val else (Path.home() / ".loome")
    else:
        uroot = user_root
    if not sessions_consent_allowed(install_root=root, user_root=uroot):
        return []
    adapters_dir = root / "adapters"
    if not adapters_dir.is_dir():
        return []
    collected: list[dict] = []
    for mod_path in sorted(adapters_dir.glob("*/transcripts/transcripts.py")):
        host_name = mod_path.parents[1].name
        if hosts is not None and host_name not in hosts:
            continue
        spec = importlib.util.spec_from_file_location(f"loome_tx_{host_name.replace('-', '_')}", mod_path)
        if spec is None or spec.loader is None:
            continue
        mod = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(mod)
        except Exception as exc:  # noqa: BLE001
            if warnings is not None:
                warnings.append(f"transcript reader {host_name!r} failed to load: {type(exc).__name__}")
            continue
        if not (hasattr(mod, "discover_transcripts") and hasattr(mod, "emit_events")):
            continue
        try:
            for tx_path in mod.discover_transcripts(env_map, since_days=since_days):
                for raw_ev in mod.emit_events(tx_path):
                    try:
                        ev = validate_event(raw_ev)
                    except SignalError:
                        continue
                    collected.append(ev)
        except Exception as exc:  # noqa: BLE001
            if warnings is not None:
                warnings.append(f"transcript reader {host_name!r} failed: {type(exc).__name__}")
    return collected
