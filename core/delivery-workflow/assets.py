"""Sidecar asset registry, zero-invasion stock scan, private read telemetry,
and host-independent Git anchor drift detection.

Design: docs/design/sedimentation-and-handoff-layer.md §9 & §10.1 (A9).
Two-tier storage:
  - Shared versioned registry: `<project>/.loome/asset-registry.jsonl`
  - Private local telemetry: `<state-root>/telemetry/asset_health.jsonl`
    (directory mode `0700`, file mode `0600`, `O_NOFOLLOW`, symlink rejection; PV-1/PV-3)
  - Private telemetry state: `<state-root>/telemetry/asset_health_state.json`
    (stores `telemetry_enabled_at` for the cold-start watermark `max(baseline_at, telemetry_enabled_at)`)

Python standard library only; names no host tool.
"""

from __future__ import annotations

from contextlib import contextmanager
import datetime as dt
import fcntl
import hashlib
import json
import math
import os
import posixpath
import re
import subprocess
import tempfile
from pathlib import Path

ASSET_TYPES = ("check", "doc", "rule")
ORIGINS = ("stock", "incremental")
STATUSES = ("draft", "active", "suspect", "probation", "shadow_demoted", "retired")
ACCESS_KINDS = ("direct", "shell")

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "draft": frozenset(("active",)),
    "active": frozenset(("suspect", "probation", "shadow_demoted")),
    "suspect": frozenset(("active", "retired")),
    "probation": frozenset(("active", "retired")),
    "shadow_demoted": frozenset(("active", "retired")),
    "retired": frozenset(),
}

REGISTRY_REL = Path(".loome") / "asset-registry.jsonl"
RECORDS_REL = Path(".loome") / "records.loome.jsonl"
TELEMETRY_DIRNAME = "telemetry"
TELEMETRY_FILENAME = "asset_health.jsonl"
TELEMETRY_STATE_FILENAME = "asset_health_state.json"
TELEMETRY_LOCK_FILENAME = ".asset_health.lock"

DEFAULT_DOC_DIRS = ("docs",)
DEFAULT_RULE_FILES = (".loome/config/rules.md", "AGENTS.md")
IGNORED_DIR_NAMES = frozenset((".git", "node_modules", ".loome", "__pycache__", ".venv", "venv"))

# Prompt rule four-signal evaluation defaults (RFC §9.3 & B1 winner).
# Budget limits match core/hooks/session_rules.py (BUDGET=9000, TOKEN_BUDGET=2450).
RULE_ATTRIBUTION_PIPELINE = "V3_replay_hybrid_judge+V2_did_shadow_canary"
DEFAULT_RULE_BUDGET_CHARS = 9000
DEFAULT_RULE_BUDGET_TOKENS = 2450
DEFAULT_BUDGET_WARNING_RATIO = 0.80
DEFAULT_SHADOW_MIN_DAYS = 14
DEFAULT_SHADOW_MAX_DAYS = 30
DEFAULT_QUIET_DAYS = 30
RULE_MIN_SESSIONS = 30
RULE_Z_SIGNIFICANT = 1.645
RULE_REBOUND_Z_THRESHOLD = 1.645
RULE_OVERRIDE_MIN_COUNT = 2
_REVERSIBLE_RULE_ACTIONS = {
    "probation": "probation",
    "shadow_demote": "shadow_demoted",
    "restore_active": "active",
}

_HEX_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_GIT_SEP = "\x1f"


class AssetError(ValueError):
    """Structured error raised for invalid asset registry or telemetry operations."""

    def __init__(self, message: str, code: str = "invalid") -> None:
        super().__init__(message)
        self.code = code


def iso_now(now_dt: dt.datetime | None = None) -> str:
    cur = now_dt if now_dt is not None else dt.datetime.now(dt.timezone.utc)
    return cur.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str) -> dt.datetime:
    if not isinstance(value, str) or not value.strip():
        raise AssetError(f"invalid ISO-8601 timestamp: {value!r}")
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(s)
    except ValueError as exc:
        raise AssetError(f"invalid ISO-8601 timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def format_iso(ts: dt.datetime) -> str:
    return ts.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def registry_path(project_root: Path) -> Path:
    return Path(project_root) / REGISTRY_REL


def telemetry_dir(state_root: Path) -> Path:
    return Path(state_root) / TELEMETRY_DIRNAME


def telemetry_path(state_root: Path) -> Path:
    return telemetry_dir(state_root) / TELEMETRY_FILENAME


def telemetry_state_path(state_root: Path) -> Path:
    return telemetry_dir(state_root) / TELEMETRY_STATE_FILENAME


def make_asset_id(asset_type: str, path_or_ref: str) -> str:
    """Deterministic short asset ID derived from asset type and canonical path/ref."""
    if asset_type not in ASSET_TYPES:
        raise AssetError(f"invalid asset_type {asset_type!r} (valid: {', '.join(ASSET_TYPES)})")
    raw = f"{asset_type}:{path_or_ref}".encode("utf-8")
    return f"A-{hashlib.sha256(raw).hexdigest()[:10]}"


def compute_dedup_key(
    host: str,
    session_id: str,
    tool_call_id_or_step: str,
    canonical_rel_path: str,
) -> str:
    """Idempotent read-event dedup key: sha1(host, session_id, tool_call_id_or_step, canonical_rel_path)."""
    payload = "\x00".join((
        str(host).strip(),
        str(session_id).strip(),
        str(tool_call_id_or_step).strip(),
        str(canonical_rel_path).strip(),
    ))
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def canonicalize_rel_path(value: str, *, project_root: Path | None = None, allow_ref: bool = False) -> str:
    """Normalize a file path to POSIX relative form without escaping `project_root`."""
    if not isinstance(value, str) or not value.strip():
        raise AssetError("path_or_ref must be a non-empty string")
    raw = value.strip().replace("\\", "/")
    if allow_ref and not raw.startswith("/") and "/" not in raw and not raw.startswith("."):
        return raw
    if raw.startswith("/"):
        if project_root is None:
            raise AssetError(f"absolute path requires project_root: {value!r}")
        root_res = Path(project_root).resolve()
        candidate = Path(raw).resolve()
        try:
            rel = candidate.relative_to(root_res)
        except ValueError as exc:
            raise AssetError(f"path escapes project root: {value!r}") from exc
        norm = rel.as_posix()
    else:
        norm = posixpath.normpath(raw)
    if norm == "." or not norm:
        raise AssetError(f"invalid empty relative path: {value!r}")
    if norm == ".." or norm.startswith("../"):
        raise AssetError(f"path escapes project root: {value!r}")
    return norm


def effective_cold_start_at(baseline_at: str, telemetry_enabled_at: str) -> str:
    """Cold-start anti-false-eviction watermark: max(baseline_at, telemetry_enabled_at)."""
    return format_iso(max(parse_iso(baseline_at), parse_iso(telemetry_enabled_at)))


# --- private & symlink-safe storage helpers (PV-1) ----------------------------


def _reject_symlink(path: Path) -> None:
    if path.is_symlink():
        raise AssetError(f"{path}: refusing to traverse or modify symlink", "security")


def _ensure_private_dir(path: Path) -> None:
    _reject_symlink(path)
    path.mkdir(parents=True, exist_ok=True)
    _reject_symlink(path)
    os.chmod(path, 0o700)


def _ensure_dir(path: Path) -> None:
    _reject_symlink(path)
    path.mkdir(parents=True, exist_ok=True)
    _reject_symlink(path)


@contextmanager
def _telemetry_lock(state_root: Path):
    tdir = telemetry_dir(state_root)
    _ensure_private_dir(tdir)
    lock_file = tdir / TELEMETRY_LOCK_FILENAME
    _reject_symlink(lock_file)
    flags = os.O_WRONLY | os.O_CREAT | _O_NOFOLLOW
    try:
        fd = os.open(str(lock_file), flags, 0o600)
    except OSError as exc:
        raise AssetError(f"{lock_file}: cannot open telemetry lock file ({exc})", "security") from exc
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _append_jsonl_nofollow(path: Path, payload: str, *, mode: int = 0o600) -> None:
    _reject_symlink(path.parent)
    _reject_symlink(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | _O_NOFOLLOW
    try:
        fd = os.open(str(path), flags, mode)
    except OSError as exc:
        raise AssetError(f"{path}: cannot open log file ({exc})", "security") from exc
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        os.fchmod(fh.fileno(), mode)
        fh.write(payload)


def _read_jsonl_nofollow(path: Path) -> list[dict]:
    _reject_symlink(path.parent)
    _reject_symlink(path)
    if not path.is_file():
        return []
    flags = os.O_RDONLY | _O_NOFOLLOW
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        raise AssetError(f"{path}: cannot read log file ({exc})", "security") from exc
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


def _read_json_nofollow(path: Path) -> dict | None:
    _reject_symlink(path.parent)
    _reject_symlink(path)
    if not path.is_file():
        return None
    flags = os.O_RDONLY | _O_NOFOLLOW
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        raise AssetError(f"{path}: cannot read state file ({exc})", "security") from exc
    with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as fh:
        try:
            obj = json.loads(fh.read())
        except ValueError:
            return None
    return obj if isinstance(obj, dict) else None


def _write_atomic(path: Path, text: str, *, mode: int = 0o600, private_dir: bool = True) -> None:
    _reject_symlink(path.parent)
    _reject_symlink(path)
    if private_dir:
        _ensure_private_dir(path.parent)
    else:
        _ensure_dir(path.parent)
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


def _load_telemetry_state_unlocked(state_root: Path) -> dict:
    data = _read_json_nofollow(telemetry_state_path(state_root))
    return dict(data) if data else {}


def _ensure_telemetry_enabled_at_unlocked(
    state_root: Path,
    *,
    now_dt: dt.datetime | None = None,
    override_at: str | None = None,
) -> str:
    state = _load_telemetry_state_unlocked(state_root)
    existing = state.get("telemetry_enabled_at")
    if isinstance(existing, str) and existing.strip():
        return format_iso(parse_iso(existing))
    enabled_at = format_iso(parse_iso(override_at)) if override_at else iso_now(now_dt)
    state["telemetry_enabled_at"] = enabled_at
    _write_atomic(
        telemetry_state_path(state_root),
        json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        mode=0o600,
        private_dir=True,
    )
    return enabled_at


def get_telemetry_enabled_at(state_root: Path) -> str | None:
    tdir = telemetry_dir(state_root)
    _reject_symlink(tdir)
    if not tdir.is_dir():
        return None
    state = _load_telemetry_state_unlocked(state_root)
    val = state.get("telemetry_enabled_at")
    if isinstance(val, str) and val.strip():
        return format_iso(parse_iso(val))
    return None


# --- git helpers (host-independent) -------------------------------------------


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
    )


@contextmanager
def _registry_lock(reg_file: Path):
    """Serialize registry read-modify-write inside a user-owned 0700 lock dir without polluting `.loome/`."""
    lock_dir = Path(tempfile.gettempdir()) / f"loome-locks-{os.getuid()}"
    _reject_symlink(lock_dir)
    lock_dir.mkdir(mode=0o700, exist_ok=True)
    _reject_symlink(lock_dir)
    st = os.lstat(lock_dir)
    if st.st_uid != os.getuid():
        raise AssetError(f"{lock_dir}: lock directory is not owned by current user", "security")
    os.chmod(lock_dir, 0o700)
    key = hashlib.sha256(os.path.realpath(str(reg_file)).encode("utf-8")).hexdigest()[:16]
    lock_file = lock_dir / f"asset-registry-{key}.lock"
    _reject_symlink(lock_file)
    flags = os.O_WRONLY | os.O_CREAT | _O_NOFOLLOW
    try:
        fd = os.open(str(lock_file), flags, 0o600)
    except OSError as exc:
        raise AssetError(f"{lock_file}: cannot open registry lock file ({exc})", "security") from exc
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _safe_child_path(root: Path, rel_posix: str) -> Path | None:
    """Return `root / rel_posix` if no segment under `root` is a symlink and it resolves inside `root`."""
    root_res = root.resolve()
    cur = root_res
    for part in Path(rel_posix).parts:
        if part in ("", "."):
            continue
        if part == "..":
            return None
        cur = cur / part
        if cur.is_symlink():
            return None
    try:
        cur.resolve().relative_to(root_res)
    except ValueError:
        return None
    return cur


def _validate_git_ref(ref: str) -> str:
    if not isinstance(ref, str) or not ref.strip():
        raise AssetError(f"invalid git ref: {ref!r}", "usage")
    s = ref.strip()
    if s.startswith("-") or any(c.isspace() for c in s) or "\x00" in s:
        raise AssetError(f"invalid git ref: {ref!r}", "usage")
    return s


def _git_head_commit(repo_root: Path, ref: str = "HEAD") -> str:
    safe_ref = _validate_git_ref(ref)
    proc = _git(repo_root, "rev-parse", "--verify", f"{safe_ref}^{{commit}}")
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def _git_last_commit_for_path(repo_root: Path, rel_path: str) -> tuple[str, str]:
    """Return `(commit_sha, commit_iso_utc)` from `git log -1`, or `('', '')` if unavailable."""
    proc = _git(repo_root, "log", "-1", f"--format=%H{_GIT_SEP}%cI", "--", rel_path)
    if proc.returncode != 0 or not proc.stdout.strip():
        return "", ""
    parts = proc.stdout.strip().splitlines()[0].split(_GIT_SEP, 1)
    sha = parts[0].strip() if parts else ""
    ts = ""
    if len(parts) == 2 and parts[1].strip():
        try:
            ts = format_iso(parse_iso(parts[1].strip()))
        except AssetError:
            ts = ""
    return sha, ts


def _git_diff_anchors(
    repo_root: Path,
    verified_commit: str,
    head_ref: str,
    anchors: list[str],
) -> tuple[bool, str, list[str], str]:
    """Run host-independent `git diff --stat <verified_commit>..HEAD -- <anchors>`.

    Returns `(drifted, stat_text, changed_files, error_message)`.
    """
    if not _HEX_COMMIT_RE.fullmatch(verified_commit):
        return False, "", [], f"invalid verified_commit: {verified_commit!r}"
    if not anchors:
        return False, "", [], ""
    rev_range = f"{verified_commit}..{head_ref}"
    stat_proc = _git(repo_root, "diff", "--stat", rev_range, "--", *anchors)
    if stat_proc.returncode != 0:
        err = (stat_proc.stderr or stat_proc.stdout or "git diff failed").strip()
        return False, "", [], err
    stat_text = stat_proc.stdout.strip()
    if not stat_text:
        return False, "", [], ""
    names_proc = _git(repo_root, "diff", "--name-only", rev_range, "--", *anchors)
    changed_files = [
        line.strip()
        for line in names_proc.stdout.splitlines()
        if line.strip()
    ] if names_proc.returncode == 0 else []
    return True, stat_text, changed_files, ""


# --- registry validation & IO -------------------------------------------------


def validate_asset(record: dict) -> dict:
    """Validate and normalize one shared sidecar registry record."""
    if not isinstance(record, dict):
        raise AssetError("asset record must be a JSON object")

    asset_type = record.get("asset_type")
    if not isinstance(asset_type, str) or asset_type not in ASSET_TYPES:
        raise AssetError(f"invalid asset_type {asset_type!r} (valid: {', '.join(ASSET_TYPES)})")

    origin = record.get("origin") or "incremental"
    if not isinstance(origin, str) or origin not in ORIGINS:
        raise AssetError(f"invalid origin {origin!r} (valid: {', '.join(ORIGINS)})")

    status = record.get("status") or ("active" if origin == "stock" else "draft")
    if not isinstance(status, str) or status not in STATUSES:
        raise AssetError(f"invalid status {status!r} (valid: {', '.join(STATUSES)})")

    raw_path = record.get("path_or_ref")
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise AssetError("asset.path_or_ref must be a non-empty string")
    path_or_ref = canonicalize_rel_path(raw_path, allow_ref=(asset_type == "check"))

    asset_id = record.get("asset_id")
    if not asset_id:
        asset_id = make_asset_id(asset_type, path_or_ref)
    elif not isinstance(asset_id, str) or not asset_id.strip():
        raise AssetError("asset.asset_id must be a non-empty string")
    else:
        asset_id = asset_id.strip()

    baseline_commit = str(record.get("baseline_commit") or "").strip()
    if baseline_commit and not _HEX_COMMIT_RE.fullmatch(baseline_commit):
        raise AssetError(f"invalid baseline_commit: {baseline_commit!r}")
    verified_commit = str(record.get("verified_commit") or baseline_commit).strip()
    if verified_commit and not _HEX_COMMIT_RE.fullmatch(verified_commit):
        raise AssetError(f"invalid verified_commit: {verified_commit!r}")

    baseline_at_raw = record.get("baseline_at") or iso_now()
    baseline_at = format_iso(parse_iso(baseline_at_raw))
    verified_at_raw = record.get("verified_at") or baseline_at
    verified_at = format_iso(parse_iso(verified_at_raw))

    raw_anchors = record.get("anchors") or []
    if not isinstance(raw_anchors, (list, tuple)):
        raise AssetError("asset.anchors must be a list of strings")
    anchors = sorted({
        canonicalize_rel_path(a, allow_ref=False)
        for a in raw_anchors
        if isinstance(a, str) and a.strip()
    })

    origin_fp = str(record.get("origin_signal_fingerprint") or "").strip()

    out: dict = {
        "asset_id": asset_id,
        "path_or_ref": path_or_ref,
        "asset_type": asset_type,
        "origin": origin,
        "baseline_commit": baseline_commit,
        "baseline_at": baseline_at,
        "verified_commit": verified_commit,
        "verified_at": verified_at,
        "anchors": anchors,
        "origin_signal_fingerprint": origin_fp,
        "status": status,
    }
    if record.get("updated_at"):
        out["updated_at"] = format_iso(parse_iso(record["updated_at"]))
    if record.get("status_reason"):
        out["status_reason"] = str(record["status_reason"]).strip()
    return out


def load_registry(path: Path) -> list[dict]:
    """Load and validate the shared sidecar registry, failing closed on any malformed entry."""
    _reject_symlink(path.parent)
    _reject_symlink(path)
    if not path.is_file():
        return []
    flags = os.O_RDONLY | _O_NOFOLLOW
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        raise AssetError(f"{path}: cannot read asset registry ({exc})", "security") from exc
    items: list[dict] = []
    with os.fdopen(fd, "r", encoding="utf-8") as fh:
        for lineno, raw in enumerate(fh, 1):
            line = raw.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError as exc:
                raise AssetError(f"{path}:{lineno}: malformed JSON in asset registry ({exc})", "invalid") from exc
            if not isinstance(obj, dict):
                raise AssetError(f"{path}:{lineno}: asset registry line must be a JSON object", "invalid")
            try:
                items.append(validate_asset(obj))
            except AssetError as exc:
                raise AssetError(f"{path}:{lineno}: invalid asset record: {exc}", "invalid") from exc
    return items


def save_registry(path: Path, records: list[dict]) -> None:
    body = "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in records)
    _write_atomic(path, body, mode=0o644, private_dir=False)


def _resolve_asset_index(records: list[dict], ref: str) -> int:
    target = ref.strip()
    for idx, rec in enumerate(records):
        if rec["asset_id"] == target:
            return idx
    for idx, rec in enumerate(records):
        if rec["path_or_ref"] == target:
            return idx
    raise AssetError(f"asset not found: {target}", "not_found")


# --- public API ---------------------------------------------------------------


def register_asset(
    project_root: Path,
    *,
    path_or_ref: str,
    asset_type: str,
    origin: str = "incremental",
    status: str | None = None,
    anchors: list[str] | tuple[str, ...] | None = None,
    origin_signal_fingerprint: str = "",
    baseline_commit: str | None = None,
    baseline_at: str | None = None,
    verified_commit: str | None = None,
    verified_at: str | None = None,
    registry: Path | None = None,
    now_dt: dt.datetime | None = None,
) -> dict:
    """Register one asset in the shared sidecar registry."""
    if asset_type not in ASSET_TYPES:
        raise AssetError(f"invalid asset_type {asset_type!r} (valid: {', '.join(ASSET_TYPES)})", "usage")
    reg_file = Path(registry) if registry is not None else registry_path(project_root)
    canon = canonicalize_rel_path(path_or_ref, project_root=project_root, allow_ref=(asset_type == "check"))

    norm_anchors = [
        canonicalize_rel_path(a, project_root=project_root, allow_ref=False)
        for a in (anchors or ())
        if isinstance(a, str) and a.strip()
    ]

    git_sha, git_ts = "", ""
    if asset_type != "check":
        git_sha, git_ts = _git_last_commit_for_path(project_root, canon)
    now_str = iso_now(now_dt)

    b_commit = baseline_commit if baseline_commit is not None else git_sha
    b_at = baseline_at if baseline_at is not None else (git_ts or now_str)
    v_commit = verified_commit if verified_commit is not None else b_commit
    v_at = verified_at if verified_at is not None else b_at

    rec = validate_asset({
        "path_or_ref": canon,
        "asset_type": asset_type,
        "origin": origin,
        "status": status or ("active" if origin == "stock" else "draft"),
        "baseline_commit": b_commit,
        "baseline_at": b_at,
        "verified_commit": v_commit,
        "verified_at": v_at,
        "anchors": norm_anchors,
        "origin_signal_fingerprint": origin_signal_fingerprint,
    })

    with _registry_lock(reg_file):
        records = load_registry(reg_file)
        for existing in records:
            if existing["asset_id"] == rec["asset_id"] or existing["path_or_ref"] == rec["path_or_ref"]:
                raise AssetError(
                    f"asset already registered: {existing['asset_id']} ({existing['path_or_ref']})",
                    "conflict",
                )
        records.append(rec)
        save_registry(reg_file, records)
    return {"created": True, "registry": str(reg_file), "record": rec}


def _check_ref_from_data(data: dict, fallback_id: str | None, fallback_alias: str | None) -> str:
    """Prefer user-facing number from `legacy`, matching core/store/model.py:user_number."""
    legacy = data.get("legacy")
    if isinstance(legacy, list):
        first = next((x.strip() for x in legacy if isinstance(x, str) and x.strip()), None)
        if first:
            return first.rsplit("/", 1)[-1] or first
    for cand in (fallback_alias, fallback_id):
        if isinstance(cand, str) and cand.strip():
            return cand.strip()
    return ""


def _checks_from_export(rec_file: Path) -> list[str]:
    """Parse real loome store export_lines format (`type='version'|'head'|'link_event'`).

    Excludes retired, draft, and superseded checks, and prefers `data.legacy` user numbers.
    """
    versions: dict[str, dict] = {}
    heads: list[dict] = []
    link_events: list[dict] = []
    for obj in _read_jsonl_nofollow(rec_file):
        t = obj.get("type")
        if t == "version":
            h = obj.get("hash")
            if isinstance(h, str) and h:
                versions[h] = obj
        elif t == "head" and obj.get("kind") == "check":
            heads.append(obj)
        elif t == "link_event":
            link_events.append(obj)

    removed_ids = {
        eid
        for ev in link_events
        if ev.get("op") == "remove"
        for eid in (ev.get("removes") or ())
        if isinstance(eid, str)
    }
    superseded_ids = {
        ev.get("dst")
        for ev in link_events
        if ev.get("op") == "add"
        and ev.get("event_id") not in removed_ids
        and ev.get("rel") == "supersedes"
        and isinstance(ev.get("dst"), str)
    }

    refs: list[str] = []
    for head in heads:
        rec_id = head.get("id")
        if rec_id in superseded_ids:
            continue
        head_hash = head.get("head")
        ver = versions.get(head_hash) if isinstance(head_hash, str) else None
        data = (ver.get("data") if isinstance(ver, dict) else None) or {}
        if not isinstance(data, dict):
            data = {}
        status = data.get("status")
        if status in ("retired", "draft"):
            continue
        ref = _check_ref_from_data(data, rec_id, head.get("alias"))
        if ref:
            refs.append(ref)
    return refs


def _checks_from_provider(checks_provider) -> list[str]:
    """Filter live check records returned by a core/store `Data.q(kind='check')`-like provider."""
    rows = checks_provider()
    if not isinstance(rows, list):
        return []
    refs: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        data = row.get("data") or {}
        if not isinstance(data, dict):
            data = {}
        if data.get("status") in ("retired", "draft"):
            continue
        if row.get("superseded_by"):
            continue
        links = row.get("links")
        if isinstance(links, dict):
            incoming = links.get("in") or ()
            if isinstance(incoming, list) and any(
                isinstance(lk, dict) and lk.get("rel") == "supersedes"
                for lk in incoming
            ):
                continue
        elif isinstance(links, list) and any(
            isinstance(lk, dict) and lk.get("rel") == "supersedes" and lk.get("direction") == "in"
            for lk in links
        ):
            continue
        ref = (
            row.get("number")
            or _check_ref_from_data(data, row.get("id"), row.get("alias"))
        )
        if isinstance(ref, str) and ref.strip():
            refs.append(ref.strip())
    return refs


def _discover_stock_candidates(
    project_root: Path,
    *,
    doc_dirs: list[str] | None = None,
    rule_files: list[str] | None = None,
    include_checks: bool = True,
    checks_provider=None,
) -> list[tuple[str, str]]:
    """Zero-invasion discovery of existing docs, rules, and checks.

    Returns sorted list of `(asset_type, path_or_ref)` pairs without modifying any file.
    """
    found_files: dict[str, str] = {}
    found_checks: set[str] = set()
    root = Path(project_root).resolve()

    scan_doc_dirs = list(doc_dirs) if doc_dirs is not None else list(DEFAULT_DOC_DIRS)
    for rel_dir in scan_doc_dirs:
        try:
            canon_dir = canonicalize_rel_path(rel_dir, project_root=root, allow_ref=False)
        except AssetError:
            continue
        target = _safe_child_path(root, canon_dir)
        if target is None or not target.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
            dirnames[:] = sorted(
                d for d in dirnames
                if d not in IGNORED_DIR_NAMES and not (Path(dirpath) / d).is_symlink()
            )
            for fname in sorted(filenames):
                if not fname.lower().endswith(".md"):
                    continue
                fpath = Path(dirpath) / fname
                if fpath.is_symlink() or not fpath.is_file():
                    continue
                try:
                    rel = fpath.resolve().relative_to(root).as_posix()
                except ValueError:
                    continue
                found_files.setdefault(rel, "doc")

    scan_rules = list(rule_files) if rule_files is not None else list(DEFAULT_RULE_FILES)
    for rel_rule in scan_rules:
        try:
            canon_rule = canonicalize_rel_path(rel_rule, project_root=root, allow_ref=False)
        except AssetError:
            continue
        fpath = _safe_child_path(root, canon_rule)
        if fpath is None or not fpath.is_file():
            continue
        # Explicit rule files take precedence over doc directory scans.
        found_files[canon_rule] = "rule"

    if include_checks:
        rec_file = _safe_child_path(root, RECORDS_REL.as_posix())
        if rec_file is not None and rec_file.is_file():
            for ref in _checks_from_export(rec_file):
                found_checks.add(ref)
        elif checks_provider is not None:
            for ref in _checks_from_provider(checks_provider):
                found_checks.add(ref)

    found = [(asset_type, path) for path, asset_type in found_files.items()]
    found.extend(("check", ref) for ref in found_checks)
    return sorted(found, key=lambda pair: (pair[0], pair[1]))


def scan_stock(
    project_root: Path,
    *,
    registry: Path | None = None,
    state_root: Path | None = None,
    doc_dirs: list[str] | None = None,
    rule_files: list[str] | None = None,
    include_checks: bool = True,
    checks_provider=None,
    register: bool = False,
    telemetry_enabled_at: str | None = None,
    now_dt: dt.datetime | None = None,
) -> dict:
    """Scan existing project assets without modifying historical file contents.

    When `register=True`, registers newly discovered items as `origin="stock"` in the
    shared sidecar registry. Existing entries are never duplicated or overwritten.
    """
    root = Path(project_root).resolve()
    reg_file = Path(registry) if registry is not None else registry_path(root)
    now_str = iso_now(now_dt)

    if state_root is not None and register:
        with _telemetry_lock(state_root):
            enabled_at = _ensure_telemetry_enabled_at_unlocked(
                state_root, now_dt=now_dt, override_at=telemetry_enabled_at
            )
    elif telemetry_enabled_at is not None:
        enabled_at = format_iso(parse_iso(telemetry_enabled_at))
    elif state_root is not None:
        enabled_at = get_telemetry_enabled_at(state_root) or now_str
    else:
        enabled_at = now_str

    def _run_scan() -> dict:
        existing = load_registry(reg_file)
        existing_keys = {r["path_or_ref"] for r in existing}
        candidates = _discover_stock_candidates(
            root,
            doc_dirs=doc_dirs,
            rule_files=rule_files,
            include_checks=include_checks,
            checks_provider=checks_provider,
        )

        added: list[dict] = []
        skipped: list[str] = []
        preview: list[dict] = []

        for asset_type, path_or_ref in candidates:
            if path_or_ref in existing_keys:
                skipped.append(path_or_ref)
                continue
            git_sha, git_ts = ("", "") if asset_type == "check" else _git_last_commit_for_path(root, path_or_ref)
            baseline_at = git_ts or now_str
            rec = validate_asset({
                "path_or_ref": path_or_ref,
                "asset_type": asset_type,
                "origin": "stock",
                "baseline_commit": git_sha,
                "baseline_at": baseline_at,
                "verified_commit": git_sha,
                "verified_at": baseline_at,
                "anchors": [],
                "origin_signal_fingerprint": "",
                "status": "active",
            })
            item_info = {
                **rec,
                "cold_start_watermark": effective_cold_start_at(rec["baseline_at"], enabled_at),
            }
            preview.append(item_info)
            if register:
                existing.append(rec)
                added.append(item_info)
                existing_keys.add(path_or_ref)

        if register and added:
            save_registry(reg_file, existing)

        return {
            "registry": str(reg_file),
            "registered": register,
            "telemetry_enabled_at": enabled_at,
            "discovered_count": len(candidates),
            "added_count": len(added),
            "skipped_count": len(skipped),
            "added": added if register else [],
            "candidates": preview if not register else [],
            "skipped": skipped,
        }

    if register:
        with _registry_lock(reg_file):
            return _run_scan()
    return _run_scan()


def list_assets(
    project_root: Path,
    *,
    registry: Path | None = None,
    asset_types: list[str] | tuple[str, ...] | None = None,
    origins: list[str] | tuple[str, ...] | None = None,
    statuses: list[str] | tuple[str, ...] | None = None,
) -> dict:
    reg_file = Path(registry) if registry is not None else registry_path(project_root)
    records = load_registry(reg_file)
    type_set = set(asset_types or ())
    origin_set = set(origins or ())
    status_set = set(statuses or ())
    filtered = [
        r for r in records
        if (not type_set or r["asset_type"] in type_set)
        and (not origin_set or r["origin"] in origin_set)
        and (not status_set or r["status"] in status_set)
    ]
    return {"registry": str(reg_file), "count": len(filtered), "items": filtered}


def transition_asset(
    project_root: Path,
    ref: str,
    target_status: str,
    *,
    registry: Path | None = None,
    confirm: bool = False,
    reason: str = "",
    verified_commit: str | None = None,
    refresh_verified: bool = False,
    now_dt: dt.datetime | None = None,
) -> dict:
    """Validate and apply an AssetHealth lifecycle transition."""
    if target_status not in STATUSES:
        raise AssetError(f"invalid target status {target_status!r} (valid: {', '.join(STATUSES)})", "usage")
    reg_file = Path(registry) if registry is not None else registry_path(project_root)
    if target_status == "retired" and not confirm:
        raise AssetError("retiring an asset requires --confirm (user confirmation)", "usage")

    with _registry_lock(reg_file):
        records = load_registry(reg_file)
        idx = _resolve_asset_index(records, ref)
        rec = dict(records[idx])
        prev = rec["status"]
        allowed = ALLOWED_TRANSITIONS.get(prev, frozenset())
        if target_status not in allowed:
            raise AssetError(
                f"invalid transition {prev!r} -> {target_status!r} "
                f"(allowed from {prev!r}: {', '.join(sorted(allowed)) or 'none'})",
                "conflict",
            )

        now_str = iso_now(now_dt)
        rec["status"] = target_status
        rec["updated_at"] = now_str
        if reason:
            rec["status_reason"] = reason.strip()

        if verified_commit is not None:
            vc = verified_commit.strip()
            if not _HEX_COMMIT_RE.fullmatch(vc):
                raise AssetError(f"invalid verified_commit: {vc!r}", "usage")
            rec["verified_commit"] = vc
            rec["verified_at"] = now_str
        elif refresh_verified:
            head = _git_head_commit(project_root)
            if not head:
                raise AssetError("cannot resolve HEAD commit to refresh verified_commit", "invalid")
            rec["verified_commit"] = head
            rec["verified_at"] = now_str

        rec = validate_asset(rec)
        records[idx] = rec
        save_registry(reg_file, records)
    return {
        "registry": str(reg_file),
        "previous_status": prev,
        "record": rec,
    }


def check_drift(
    project_root: Path,
    *,
    registry: Path | None = None,
    asset_ids: list[str] | tuple[str, ...] | None = None,
    head_ref: str = "HEAD",
    mark_suspect: bool = False,
    now_dt: dt.datetime | None = None,
) -> dict:
    """Host-independent Git anchor drift check (`git diff --stat <verified_commit>..HEAD -- <anchors>`)."""
    root = Path(project_root).resolve()
    reg_file = Path(registry) if registry is not None else registry_path(root)
    safe_head_ref = _validate_git_ref(head_ref)
    head_commit = _git_head_commit(root, safe_head_ref)
    if not head_commit:
        raise AssetError(f"cannot resolve git ref to a commit: {head_ref!r}", "invalid")
    filter_ids = set(asset_ids or ())
    now_str = iso_now(now_dt)

    def _run_drift() -> dict:
        records = load_registry(reg_file)
        results: list[dict] = []
        drifted_count = 0
        marked_count = 0
        changed = False

        for idx, rec in enumerate(records):
            if filter_ids and rec["asset_id"] not in filter_ids and rec["path_or_ref"] not in filter_ids:
                continue
            if rec["status"] == "retired":
                continue
            if not rec["verified_commit"] or not rec["anchors"]:
                continue
            drifted, stat_text, changed_files, err = _git_diff_anchors(
                root, rec["verified_commit"], head_commit, rec["anchors"]
            )
            entry: dict = {
                "asset_id": rec["asset_id"],
                "path_or_ref": rec["path_or_ref"],
                "asset_type": rec["asset_type"],
                "status": rec["status"],
                "verified_commit": rec["verified_commit"],
                "head_commit": head_commit,
                "anchors": rec["anchors"],
                "drifted": drifted,
                "stat": stat_text,
                "changed_files": changed_files,
            }
            if err:
                entry["error"] = err
            if drifted:
                drifted_count += 1
                if mark_suspect and rec["status"] == "active":
                    updated = dict(rec)
                    updated["status"] = "suspect"
                    updated["updated_at"] = now_str
                    updated["status_reason"] = f"anchor drift detected against {head_commit[:12]}"
                    records[idx] = updated
                    entry["status"] = "suspect"
                    entry["marked_suspect"] = True
                    marked_count += 1
                    changed = True
            results.append(entry)

        if changed:
            save_registry(reg_file, records)

        return {
            "registry": str(reg_file),
            "head_commit": head_commit,
            "checked_count": len(results),
            "drifted_count": drifted_count,
            "marked_suspect_count": marked_count,
            "results": results,
        }

    if mark_suspect:
        with _registry_lock(reg_file):
            return _run_drift()
    return _run_drift()


def record_read(
    state_root: Path,
    project_root: Path,
    *,
    host: str,
    session_id: str,
    tool_call_id: str,
    path_or_ref: str,
    access_kind: str = "direct",
    registry: Path | None = None,
    at: str | None = None,
    now_dt: dt.datetime | None = None,
) -> dict:
    """Record a managed-asset read event into private `<state-root>/telemetry/asset_health.jsonl`.

    Enforces:
      - Managed-path allowlist (ignores unregistered paths such as business source code).
      - Idempotent `dedup_key = sha1(host, session_id, tool_call_id_or_step, canonical_rel_path)`.
      - `PV-1`: `0700` dir, `0600` file, `O_NOFOLLOW`, symlink rejection.
    """
    if not isinstance(host, str) or not host.strip():
        raise AssetError("host must be a non-empty string", "usage")
    if not isinstance(session_id, str) or not session_id.strip():
        raise AssetError("session_id must be a non-empty string", "usage")
    if not isinstance(tool_call_id, str) or not tool_call_id.strip():
        raise AssetError("tool_call_id must be a non-empty string", "usage")
    if access_kind not in ACCESS_KINDS:
        raise AssetError(f"invalid access_kind {access_kind!r} (valid: {', '.join(ACCESS_KINDS)})", "usage")

    reg_file = Path(registry) if registry is not None else registry_path(project_root)
    records = load_registry(reg_file)
    try:
        canon = canonicalize_rel_path(path_or_ref, project_root=project_root, allow_ref=True)
    except AssetError:
        return {"recorded": False, "deduplicated": False, "reason": "unregistered"}

    matched = None
    for rec in records:
        if rec["asset_id"] == path_or_ref.strip() or rec["path_or_ref"] == canon:
            matched = rec
            break
    if matched is None:
        return {"recorded": False, "deduplicated": False, "reason": "unregistered"}

    dedup_key = compute_dedup_key(host, session_id, tool_call_id, matched["path_or_ref"])
    event_at = format_iso(parse_iso(at)) if at else iso_now(now_dt)
    event = {
        "asset_id": matched["asset_id"],
        "dedup_key": dedup_key,
        "host": host.strip(),
        "access_kind": access_kind,
        "at": event_at,
    }

    with _telemetry_lock(state_root):
        _ensure_telemetry_enabled_at_unlocked(state_root, now_dt=now_dt)
        tpath = telemetry_path(state_root)
        existing = _read_jsonl_nofollow(tpath)
        for item in existing:
            if item.get("dedup_key") == dedup_key:
                return {
                    "recorded": False,
                    "deduplicated": True,
                    "dedup_key": dedup_key,
                    "event": item,
                }
        _append_jsonl_nofollow(
            tpath,
            json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n",
            mode=0o600,
        )

    return {
        "recorded": True,
        "deduplicated": False,
        "dedup_key": dedup_key,
        "event": event,
    }


def _group_health_bucket(items: list[dict]) -> dict:
    by_status: dict[str, int] = {}
    for item in items:
        st = item["status"]
        by_status[st] = by_status.get(st, 0) + 1
    return {
        "total": len(items),
        "by_status": by_status,
        "items": items,
    }


def health_summary(
    project_root: Path,
    state_root: Path,
    *,
    registry: Path | None = None,
    telemetry_enabled_at: str | None = None,
    now_dt: dt.datetime | None = None,
) -> dict:
    """Aggregate AssetHealth split between Stock Health and Incremental Delta (§9.2)."""
    reg_file = Path(registry) if registry is not None else registry_path(project_root)
    records = load_registry(reg_file)
    ref_now = (now_dt or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    now_str = format_iso(ref_now)

    if telemetry_enabled_at is not None:
        enabled_at = format_iso(parse_iso(telemetry_enabled_at))
    else:
        enabled_at = get_telemetry_enabled_at(state_root) or now_str

    tpath = telemetry_path(state_root)
    events = _read_jsonl_nofollow(tpath) if tpath.parent.is_dir() or tpath.is_symlink() else []

    counts: dict[str, int] = {}
    hosts: dict[str, dict[str, int]] = {}
    last_hit: dict[str, str] = {}
    seen_keys: set[str] = set()

    for ev in events:
        dk = ev.get("dedup_key")
        if isinstance(dk, str) and dk:
            if dk in seen_keys:
                continue
            seen_keys.add(dk)
        aid = ev.get("asset_id")
        if not isinstance(aid, str) or not aid:
            continue
        counts[aid] = counts.get(aid, 0) + 1
        host = str(ev.get("host") or "unknown")
        hmap = hosts.setdefault(aid, {})
        hmap[host] = hmap.get(host, 0) + 1
        ev_at = ev.get("at")
        if isinstance(ev_at, str) and ev_at:
            prev = last_hit.get(aid)
            if prev is None or parse_iso(ev_at) > parse_iso(prev):
                last_hit[aid] = format_iso(parse_iso(ev_at))

    stock_items: list[dict] = []
    inc_items: list[dict] = []
    for rec in records:
        aid = rec["asset_id"]
        hit_at = last_hit.get(aid)
        if rec["origin"] == "stock":
            clock_start = effective_cold_start_at(rec["baseline_at"], enabled_at)
        else:
            clock_start = rec["baseline_at"]
        anchor_dt = parse_iso(clock_start)
        if hit_at:
            hit_dt = parse_iso(hit_at)
            if hit_dt > anchor_dt:
                anchor_dt = hit_dt
        unused_days = max(0, (ref_now - anchor_dt).days)
        entry = {
            **rec,
            "read_count": counts.get(aid, 0),
            "hosts": hosts.get(aid, {}),
            "last_hit_at": hit_at,
            "clock_start_at": clock_start,
            "unused_days": unused_days,
        }
        if rec["origin"] == "stock":
            stock_items.append(entry)
        else:
            inc_items.append(entry)

    return {
        "registry": str(reg_file),
        "telemetry_path": str(tpath),
        "telemetry_enabled_at": enabled_at,
        "as_of": now_str,
        "stock": _group_health_bucket(stock_items),
        "incremental": _group_health_bucket(inc_items),
    }


# --- four-signal prompt rule evaluation (RFC §9.3, B1 winner) -----------------

RULE_EVAL_MODES = ("v2", "v3")


def _as_dict(value, field: str) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise AssetError(f"{field} must be a JSON object", "invalid")
    return value


def _as_int(value, field: str, *, default: int = 0, min_value: int | None = None) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise AssetError(f"{field} must be an integer", "invalid")
    if min_value is not None and value < min_value:
        raise AssetError(f"{field} must be >= {min_value}", "invalid")
    return value


def _as_float(value, field: str, *, default: float = 0.0, min_value: float | None = None) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AssetError(f"{field} must be a finite number", "invalid")
    out = float(value)
    if not math.isfinite(out):
        raise AssetError(f"{field} must be a finite number", "invalid")
    if min_value is not None and out < min_value:
        raise AssetError(f"{field} must be >= {min_value}", "invalid")
    return out


def _as_float_list(value, field: str) -> list[float]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise AssetError(f"{field} must be a list of numbers", "invalid")
    out: list[float] = []
    for idx, item in enumerate(value):
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise AssetError(f"{field}[{idx}] must be a finite number", "invalid")
        fv = float(item)
        if not math.isfinite(fv):
            raise AssetError(f"{field}[{idx}] must be a finite number", "invalid")
        out.append(fv)
    return out


def _validate_rule_eval_params(
    *,
    budget_chars: int,
    budget_tokens: int,
    warning_ratio: float,
    shadow_min_days: int,
    shadow_max_days: int,
    quiet_days: int,
) -> None:
    if isinstance(budget_chars, bool) or not isinstance(budget_chars, int) or budget_chars <= 0:
        raise AssetError(f"budget_chars must be a positive integer (got {budget_chars!r})", "usage")
    if isinstance(budget_tokens, bool) or not isinstance(budget_tokens, int) or budget_tokens <= 0:
        raise AssetError(f"budget_tokens must be a positive integer (got {budget_tokens!r})", "usage")
    if (
        isinstance(warning_ratio, bool)
        or not isinstance(warning_ratio, (int, float))
        or not math.isfinite(float(warning_ratio))
        or not (0.0 < float(warning_ratio) <= 1.0)
    ):
        raise AssetError(f"warning_ratio must be in (0, 1] (got {warning_ratio!r})", "usage")
    if isinstance(shadow_min_days, bool) or not isinstance(shadow_min_days, int) or shadow_min_days < 1:
        raise AssetError(f"shadow_min_days must be >= 1 (got {shadow_min_days!r})", "usage")
    if isinstance(shadow_max_days, bool) or not isinstance(shadow_max_days, int) or shadow_max_days < shadow_min_days:
        raise AssetError(
            f"shadow_max_days ({shadow_max_days!r}) must be >= shadow_min_days ({shadow_min_days!r})",
            "usage",
        )
    if isinstance(quiet_days, bool) or not isinstance(quiet_days, int) or quiet_days < 1:
        raise AssetError(f"quiet_days must be >= 1 (got {quiet_days!r})", "usage")


def _validate_rule_metrics(raw: dict | None, label: str = "metrics") -> dict:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise AssetError(f"{label} must be a JSON object", "invalid")
    out: dict = {
        "citations": _as_int(raw.get("citations"), f"{label}.citations", default=0, min_value=0),
        "overrides": _as_int(raw.get("overrides"), f"{label}.overrides", default=0, min_value=0),
    }
    if "unused_days" in raw and raw["unused_days"] is not None:
        out["unused_days"] = _as_int(raw["unused_days"], f"{label}.unused_days", min_value=0)
    if "chars" in raw and raw["chars"] is not None:
        out["chars"] = _as_int(raw["chars"], f"{label}.chars", min_value=0)
    if "estimated_tokens" in raw and raw["estimated_tokens"] is not None:
        out["estimated_tokens"] = _as_int(raw["estimated_tokens"], f"{label}.estimated_tokens", min_value=0)

    origin = _as_dict(raw.get("origin_signal"), f"{label}.origin_signal")
    if origin is not None:
        parsed_origin = {
            k: _as_int(origin.get(k), f"{label}.origin_signal.{k}", default=0, min_value=0)
            for k in (
                "pre_events", "pre_sessions", "post_events", "post_sessions",
                "control_pre_events", "control_pre_sessions",
                "control_post_events", "control_post_sessions",
            )
        }
        for ev_key, sess_key in (
            ("pre_events", "pre_sessions"),
            ("post_events", "post_sessions"),
            ("control_pre_events", "control_pre_sessions"),
            ("control_post_events", "control_post_sessions"),
        ):
            if parsed_origin[ev_key] > parsed_origin[sess_key]:
                raise AssetError(
                    f"{label}.origin_signal.{ev_key} ({parsed_origin[ev_key]}) cannot exceed {sess_key} ({parsed_origin[sess_key]})",
                    "invalid",
                )
        out["origin_signal"] = parsed_origin

    shadow = _as_dict(raw.get("shadow_canary"), f"{label}.shadow_canary")
    if shadow is not None:
        base_rate = _as_float(shadow.get("baseline_rate"), f"{label}.shadow_canary.baseline_rate", default=0.0, min_value=0.0)
        if base_rate > 1.0:
            raise AssetError(
                f"{label}.shadow_canary.baseline_rate ({base_rate}) must be <= 1.0",
                "invalid",
            )
        s_events = _as_int(shadow.get("shadow_events"), f"{label}.shadow_canary.shadow_events", default=0, min_value=0)
        s_sessions = _as_int(shadow.get("shadow_sessions"), f"{label}.shadow_canary.shadow_sessions", default=0, min_value=0)
        if s_events > s_sessions:
            raise AssetError(
                f"{label}.shadow_canary.shadow_events ({s_events}) cannot exceed shadow_sessions ({s_sessions})",
                "invalid",
            )
        out["shadow_canary"] = {
            "window_days": _as_int(shadow.get("window_days"), f"{label}.shadow_canary.window_days", default=0, min_value=0),
            "baseline_rate": base_rate,
            "shadow_events": s_events,
            "shadow_sessions": s_sessions,
        }

    replay = _as_dict(raw.get("replay_ablation"), f"{label}.replay_ablation")
    if replay is not None:
        jc = replay.get("judge_calibrated", False)
        if not isinstance(jc, bool):
            raise AssetError(f"{label}.replay_ablation.judge_calibrated must be a boolean", "invalid")
        tasks_total = _as_int(replay.get("tasks_total"), f"{label}.replay_ablation.tasks_total", default=0, min_value=0)
        rule_on_pass = _as_int(replay.get("rule_on_pass"), f"{label}.replay_ablation.rule_on_pass", default=0, min_value=0)
        rule_off_pass = _as_int(replay.get("rule_off_pass"), f"{label}.replay_ablation.rule_off_pass", default=0, min_value=0)
        if rule_on_pass > tasks_total:
            raise AssetError(
                f"{label}.replay_ablation.rule_on_pass ({rule_on_pass}) cannot exceed tasks_total ({tasks_total})",
                "invalid",
            )
        if rule_off_pass > tasks_total:
            raise AssetError(
                f"{label}.replay_ablation.rule_off_pass ({rule_off_pass}) cannot exceed tasks_total ({tasks_total})",
                "invalid",
            )
        sr_caught = _as_int(
            replay.get("seeded_regressions_caught"), f"{label}.replay_ablation.seeded_regressions_caught", default=0, min_value=0
        )
        sr_total = _as_int(
            replay.get("seeded_regressions_total"), f"{label}.replay_ablation.seeded_regressions_total", default=0, min_value=0
        )
        if sr_caught > sr_total:
            raise AssetError(
                f"{label}.replay_ablation.seeded_regressions_caught ({sr_caught}) cannot exceed seeded_regressions_total ({sr_total})",
                "invalid",
            )
        out["replay_ablation"] = {
            "tasks_total": tasks_total,
            "rule_on_pass": rule_on_pass,
            "rule_off_pass": rule_off_pass,
            "seeded_regressions_caught": sr_caught,
            "seeded_regressions_total": sr_total,
            "judge_scores_on": _as_float_list(replay.get("judge_scores_on"), f"{label}.replay_ablation.judge_scores_on"),
            "judge_scores_off": _as_float_list(replay.get("judge_scores_off"), f"{label}.replay_ablation.judge_scores_off"),
            "judge_calibrated": jc,
        }
    return out


def _estimate_rule_tokens(text: str) -> int:
    """High token estimate matching core/hooks/session_rules.py."""
    ascii_chars = sum(1 for c in text if ord(c) < 128)
    return ascii_chars // 3 + (len(text) - ascii_chars) + 1


def _did_z_score(
    t_pre_k: int,
    t_pre_n: int,
    t_post_k: int,
    t_post_n: int,
    c_pre_k: int,
    c_pre_n: int,
    c_post_k: int,
    c_post_n: int,
) -> tuple[float, float]:
    """Matched-repo difference-in-differences `(post_t - pre_t) - (post_c - pre_c)` and z-score."""
    if min(t_pre_n, t_post_n, c_pre_n, c_post_n) <= 0:
        return 0.0, 0.0
    pt1, pt2 = t_pre_k / t_pre_n, t_post_k / t_post_n
    pc1, pc2 = c_pre_k / c_pre_n, c_post_k / c_post_n
    did = (pt2 - pt1) - (pc2 - pc1)
    var = (
        pt1 * (1.0 - pt1) / t_pre_n
        + pt2 * (1.0 - pt2) / t_post_n
        + pc1 * (1.0 - pc1) / c_pre_n
        + pc2 * (1.0 - pc2) / c_post_n
    )
    se = math.sqrt(max(var, 0.0))
    return did, (did / se if se > 0.0 else 0.0)


def _shadow_rebound_z_score(shadow_events: int, shadow_sessions: int, baseline_rate: float) -> tuple[float, float]:
    """One-sample z-test comparing shadow-window recurrence against baseline rate."""
    if shadow_sessions <= 0:
        return 0.0, 0.0
    p_shadow = shadow_events / shadow_sessions
    p0 = max(baseline_rate, 0.005)
    se = math.sqrt(p0 * (1.0 - p0) / shadow_sessions)
    return p_shadow - baseline_rate, ((p_shadow - baseline_rate) / se if se > 0.0 else 0.0)


def _measure_rule_size(project_root: Path, rec: dict, metrics: dict) -> tuple[int, int]:
    """Return `(chars, estimated_tokens)` from explicit metrics override or safe file read."""
    if "chars" in metrics and metrics["chars"] is not None:
        chars = metrics["chars"]
        if "estimated_tokens" in metrics and metrics["estimated_tokens"] is not None:
            return chars, metrics["estimated_tokens"]
        return chars, chars // 3 + 1
    fpath = _safe_child_path(project_root, rec["path_or_ref"])
    if fpath is not None and fpath.is_file():
        text = fpath.read_text(encoding="utf-8", errors="replace")
        return len(text), _estimate_rule_tokens(text)
    return 0, 0


def _evaluate_shadow_canary(
    shadow: dict,
    *,
    shadow_min_days: int,
    shadow_max_days: int,
) -> dict:
    """Evaluate a live `shadow_demoted` canary window with safety-first rollback."""
    w_days = shadow["window_days"]
    base_rate = shadow["baseline_rate"]
    s_events = shadow["shadow_events"]
    s_sessions = shadow["shadow_sessions"]
    r_delta, r_z = _shadow_rebound_z_score(s_events, s_sessions, base_rate)
    sig = {
        "window_days": w_days,
        "shadow_events": s_events,
        "shadow_sessions": s_sessions,
        "rebound_delta": round(r_delta, 4),
        "rebound_z": round(r_z, 3),
    }

    if s_sessions <= 0:
        return {
            "action": "hold_shadow",
            "reason": f"shadow canary has zero observed sessions ({w_days}/{shadow_min_days}d)",
            "signal": sig,
        }
    if s_events > 0 and r_z >= RULE_REBOUND_Z_THRESHOLD:
        return {
            "action": "restore_active",
            "reason": f"origin signal rebounded during shadow canary (day {w_days}, z={r_z:.2f})",
            "signal": sig,
        }
    if w_days < shadow_min_days:
        return {
            "action": "hold_shadow",
            "reason": f"shadow canary in progress ({w_days}/{shadow_min_days}d)",
            "signal": sig,
        }
    if s_events == 0 or r_z < 1.0:
        return {
            "action": "propose_retire",
            "reason": (
                f"no origin-signal rebound after {min(w_days, shadow_max_days)}d shadow canary "
                "(requires user --confirm)"
            ),
            "signal": sig,
        }
    if w_days >= shadow_max_days:
        return {
            "action": "restore_active",
            "reason": f"ambiguous mild rebound persisted through max shadow window ({w_days}/{shadow_max_days}d); restoring conservatively",
            "signal": sig,
        }
    return {
        "action": "hold_shadow",
        "reason": f"ambiguous mild rebound during shadow canary ({w_days}/{shadow_max_days}d, z={r_z:.2f})",
        "signal": sig,
    }


def _evaluate_replay_signal(
    rec: dict,
    metrics: dict,
    replay: dict,
    *,
    shadow_min_days: int,
    shadow_max_days: int,
    quiet_days: int,
) -> dict | None:
    """Evaluate V3 offline dev/bench/ replay ablation + calibrated hybrid judge signal.

    Returns `None` when replay has no tasks, no calibrated judge scores, and no seeded regressions.
    """
    tasks_total = replay["tasks_total"]
    on_pass = replay["rule_on_pass"]
    off_pass = replay["rule_off_pass"]
    sr_caught = replay["seeded_regressions_caught"]
    sr_total = replay["seeded_regressions_total"]
    scores_on = replay["judge_scores_on"]
    scores_off = replay["judge_scores_off"]
    calibrated = replay["judge_calibrated"]
    citations = metrics["citations"]
    overrides = metrics["overrides"]
    unused_days = metrics.get("unused_days", 0)
    shadow = metrics.get("shadow_canary")
    status = rec["status"]

    has_tasks = tasks_total > 0
    has_judge = calibrated and bool(scores_on) and bool(scores_off)
    if not has_tasks and not has_judge and sr_total <= 0:
        return None

    effective_action = "restore_active" if status == "shadow_demoted" else "keep"
    if sr_total > 0 and sr_caught > 0:
        return {
            "action": effective_action,
            "reason": f"offline replay caught {sr_caught}/{sr_total} seeded regression(s) under rule-off",
            "pipeline": "V3_replay_hybrid_judge",
            "signal": {
                "used_replay": True,
                "seeded_regressions_caught": sr_caught,
                "seeded_regressions_total": sr_total,
            },
        }

    if not has_tasks and not has_judge:
        return None

    pass_delta = (on_pass - off_pass) / tasks_total if has_tasks else 0.0
    mean_on = sum(scores_on) / len(scores_on) if scores_on else 0.0
    mean_off = sum(scores_off) / len(scores_off) if scores_off else 0.0
    judge_delta = mean_on - mean_off if has_judge else 0.0
    sig_info = {
        "used_replay": True,
        "pass_delta": round(pass_delta, 4),
        "judge_delta": round(judge_delta, 4),
        "judge_calibrated": calibrated,
    }

    if (has_tasks and pass_delta >= 0.15) or (has_judge and judge_delta >= 0.12):
        return {
            "action": effective_action,
            "reason": f"replay ablation shows protective lift (pass_delta={pass_delta:+.2f}, judge_delta={judge_delta:+.2f})",
            "pipeline": "V3_replay_hybrid_judge",
            "signal": sig_info,
        }

    # For shadow_demoted rules, live shadow-canary rebound / window guards always win
    # before any zero-lift or negative-lift eviction verdict.
    if status == "shadow_demoted":
        if isinstance(shadow, dict):
            canary = _evaluate_shadow_canary(
                shadow, shadow_min_days=shadow_min_days, shadow_max_days=shadow_max_days
            )
            return {
                "action": canary["action"],
                "reason": canary["reason"],
                "pipeline": "V3_replay_hybrid_judge",
                "signal": {**sig_info, **canary["signal"]},
            }
        return {
            "action": "hold_insufficient_data",
            "reason": "shadow_demoted rule lacks canary telemetry for safe eviction",
            "pipeline": "V3_replay_hybrid_judge",
            "signal": sig_info,
        }

    if status != "active":
        return {
            "action": "hold_insufficient_data",
            "reason": f"non-active status ({status}) does not take active-only replay actions",
            "pipeline": "V3_replay_hybrid_judge",
            "signal": sig_info,
        }

    if (overrides >= RULE_OVERRIDE_MIN_COUNT and overrides > citations) or (has_tasks and pass_delta < -0.02) or (has_judge and judge_delta < -0.02):
        return {
            "action": "probation",
            "reason": "replay shows zero/negative lift or user overrides dominate",
            "pipeline": "V3_replay_hybrid_judge",
            "signal": sig_info,
        }

    if (has_tasks or has_judge) and (not has_tasks or abs(pass_delta) <= 0.02) and (not has_judge or abs(judge_delta) <= 0.02):
        if unused_days >= quiet_days and citations == 0:
            return {
                "action": "shadow_demote",
                "reason": "zero replay lift and long-quiet with zero citations",
                "pipeline": "V3_replay_hybrid_judge",
                "signal": sig_info,
            }
        return {
            "action": "probation",
            "reason": "zero replay lift on active rule; consider upgrading to deterministic guard/test",
            "pipeline": "V3_replay_hybrid_judge",
            "signal": sig_info,
        }

    return {
        "action": "hold_insufficient_data",
        "reason": "ambiguous replay ablation",
        "pipeline": "V3_replay_hybrid_judge",
        "signal": sig_info,
    }


def evaluate_rule_signals(
    record: dict,
    metrics: dict | None = None,
    *,
    budget_pressure: bool = False,
    chars: int = 0,
    estimated_tokens: int = 0,
    shadow_min_days: int = DEFAULT_SHADOW_MIN_DAYS,
    shadow_max_days: int = DEFAULT_SHADOW_MAX_DAYS,
    quiet_days: int = DEFAULT_QUIET_DAYS,
    mode: str = "v3",
) -> dict:
    """Evaluate one managed prompt rule across the four RFC §9.3 signals.

    `mode="v3"` (default, Track B B1 winner) runs `V3_replay_hybrid_judge` when usable
    offline `replay_ablation` data is supplied and falls back conservatively to
    `V2_did_shadow_canary`. `mode="v2"` runs only `V2_did_shadow_canary`.
    Never auto-retires (returns `propose_retire` with `requires_confirm=True`).
    """
    if mode not in RULE_EVAL_MODES:
        raise AssetError(f"invalid evaluation mode {mode!r} (valid: {', '.join(RULE_EVAL_MODES)})", "usage")
    _validate_rule_eval_params(
        budget_chars=DEFAULT_RULE_BUDGET_CHARS,
        budget_tokens=DEFAULT_RULE_BUDGET_TOKENS,
        warning_ratio=DEFAULT_BUDGET_WARNING_RATIO,
        shadow_min_days=shadow_min_days,
        shadow_max_days=shadow_max_days,
        quiet_days=quiet_days,
    )
    ref_label = str(record.get("path_or_ref") or record.get("asset_id") or "rule")
    m = _validate_rule_metrics(metrics, label=f"metrics[{ref_label}]")
    status = record["status"]
    citations = m["citations"]
    overrides = m["overrides"]
    unused_days = m.get("unused_days", 0)
    shadow = m.get("shadow_canary")
    replay = m.get("replay_ablation")
    origin_sig = m.get("origin_signal")

    did_val = 0.0
    z_did = 0.0
    has_did = False
    t_post_k = t_post_n = t_pre_k = t_pre_n = 0
    c_post_k = c_post_n = 0
    if isinstance(origin_sig, dict):
        t_pre_k = origin_sig["pre_events"]
        t_pre_n = origin_sig["pre_sessions"]
        t_post_k = origin_sig["post_events"]
        t_post_n = origin_sig["post_sessions"]
        c_pre_k = origin_sig["control_pre_events"]
        c_pre_n = origin_sig["control_pre_sessions"]
        c_post_k = origin_sig["control_post_events"]
        c_post_n = origin_sig["control_post_sessions"]
        if min(t_pre_n, t_post_n, c_pre_n, c_post_n) >= RULE_MIN_SESSIONS:
            did_val, z_did = _did_z_score(t_pre_k, t_pre_n, t_post_k, t_post_n, c_pre_k, c_pre_n, c_post_k, c_post_n)
            has_did = True

    effect_bonus = max(0.0, -did_val * 50.0) if has_did else 0.0
    density = max(0.0, (citations - overrides) + effect_bonus) / max(chars, 1)

    signals = {
        "origin_signal_suppression": {
            "available": has_did,
            "did": round(did_val, 4) if has_did else None,
            "z_did": round(z_did, 3) if has_did else None,
        },
        "citations_vs_overrides": {
            "citations": citations,
            "overrides": overrides,
        },
        "shadow_canary_or_replay": {
            "has_shadow_canary": isinstance(shadow, dict),
            "has_replay_ablation": isinstance(replay, dict),
        },
        "byte_value_density": {
            "chars": chars,
            "estimated_tokens": estimated_tokens,
            "budget_pressure": budget_pressure,
            "density": round(density, 6),
        },
    }

    base = {
        "asset_id": record["asset_id"],
        "path_or_ref": record["path_or_ref"],
        "status": status,
        "requires_confirm": False,
        "signals": signals,
    }

    if status == "retired":
        return {
            **base,
            "action": "none",
            "pipeline": "none",
            "reason": "already retired",
        }

    # Winner V3: offline replay ablation + calibrated hybrid rubric judge.
    if mode == "v3" and isinstance(replay, dict):
        v3 = _evaluate_replay_signal(
            record,
            m,
            replay,
            shadow_min_days=shadow_min_days,
            shadow_max_days=shadow_max_days,
            quiet_days=quiet_days,
        )
        if v3 is not None:
            signals["shadow_canary_or_replay"].update(v3["signal"])
            return {
                **base,
                "action": v3["action"],
                "pipeline": v3["pipeline"],
                "reason": v3["reason"],
                "requires_confirm": (v3["action"] == "propose_retire"),
            }

    # Fallback V2: shadow canary (14-30d) + matched-repo DID + citations/overrides + budget density.
    if status == "shadow_demoted":
        if isinstance(shadow, dict):
            canary = _evaluate_shadow_canary(
                shadow, shadow_min_days=shadow_min_days, shadow_max_days=shadow_max_days
            )
            signals["shadow_canary_or_replay"].update(canary["signal"])
            return {
                **base,
                "action": canary["action"],
                "pipeline": "V2_did_shadow_canary",
                "reason": canary["reason"],
                "requires_confirm": (canary["action"] == "propose_retire"),
            }
        return {
            **base,
            "action": "hold_insufficient_data",
            "pipeline": "V2_did_shadow_canary",
            "reason": "shadow_demoted rule lacks canary telemetry for safe eviction",
        }

    if status != "active":
        return {
            **base,
            "action": "hold_insufficient_data",
            "pipeline": "V2_did_shadow_canary",
            "reason": f"non-active status ({status}) is held pending manual transition",
        }

    if overrides >= RULE_OVERRIDE_MIN_COUNT and overrides > citations:
        return {
            **base,
            "action": "probation",
            "pipeline": "V2_did_shadow_canary",
            "reason": "repeated user overrides exceed explicit citations",
        }

    if has_did:
        if z_did <= -RULE_Z_SIGNIFICANT:
            return {
                **base,
                "action": "keep",
                "pipeline": "V2_did_shadow_canary",
                "reason": "matched-repo DID shows statistically significant suppression",
            }
        if z_did >= RULE_Z_SIGNIFICANT:
            return {
                **base,
                "action": "probation",
                "pipeline": "V2_did_shadow_canary",
                "reason": "matched-repo DID shows worsening recurrence relative to control",
            }
        t_post_rate = t_post_k / t_post_n
        c_post_rate = c_post_k / c_post_n
        if (
            unused_days >= quiet_days
            and citations == 0
            and t_post_rate <= 0.06
            and abs(t_post_rate - c_post_rate) <= 0.02
        ):
            return {
                **base,
                "action": "shadow_demote",
                "pipeline": "V2_did_shadow_canary",
                "reason": f"no causal DID effect and unused >= {quiet_days}d with zero citations; enter {shadow_min_days}-{shadow_max_days}d shadow canary",
            }
        if (
            t_pre_k >= 10
            and t_post_k >= 10
            and abs(did_val) <= 0.03
            and citations <= 1
        ):
            return {
                **base,
                "action": "probation",
                "pipeline": "V2_did_shadow_canary",
                "reason": "persistent origin-signal recurrence with zero causal suppression; upgrade to guard/test",
            }

    if budget_pressure and citations == 0 and unused_days >= quiet_days and density < 0.002:
        return {
            **base,
            "action": "shadow_demote",
            "pipeline": "V2_did_shadow_canary",
            "reason": "low byte-value density under context-budget warning pressure",
        }

    return {
        **base,
        "action": "hold_insufficient_data",
        "pipeline": "V2_did_shadow_canary",
        "reason": "insufficient observational/replay evidence to change status",
    }


def evaluate_rules(
    project_root: Path,
    state_root: Path | None = None,
    *,
    registry: Path | None = None,
    metrics_by_ref: dict[str, dict] | None = None,
    budget_chars: int = DEFAULT_RULE_BUDGET_CHARS,
    budget_tokens: int = DEFAULT_RULE_BUDGET_TOKENS,
    warning_ratio: float = DEFAULT_BUDGET_WARNING_RATIO,
    shadow_min_days: int = DEFAULT_SHADOW_MIN_DAYS,
    shadow_max_days: int = DEFAULT_SHADOW_MAX_DAYS,
    quiet_days: int = DEFAULT_QUIET_DAYS,
    apply: bool = False,
    now_dt: dt.datetime | None = None,
) -> dict:
    """Evaluate all registered `asset_type == 'rule'` assets with RFC §9.3 four signals.

    Read-only by default (`apply=False`). When `apply=True` (opt-in), applies ONLY
    reversible transitions (`active -> probation`, `active -> shadow_demoted`,
    `shadow_demoted -> active`); retirement always requires explicit user `--confirm`.
    """
    _validate_rule_eval_params(
        budget_chars=budget_chars,
        budget_tokens=budget_tokens,
        warning_ratio=warning_ratio,
        shadow_min_days=shadow_min_days,
        shadow_max_days=shadow_max_days,
        quiet_days=quiet_days,
    )
    if metrics_by_ref is not None and not isinstance(metrics_by_ref, dict):
        raise AssetError("metrics_by_ref must be a JSON object", "invalid")

    root = Path(project_root).resolve()
    reg_file = Path(registry) if registry is not None else registry_path(root)
    records = load_registry(reg_file)
    rule_records = [r for r in records if r["asset_type"] == "rule"]

    # Validate every entry in metrics_by_ref up front so bad entries fail loudly.
    validated_metrics: dict[str, dict] = {}
    for key, val in (metrics_by_ref or {}).items():
        if not isinstance(key, str) or not key.strip():
            raise AssetError("metrics keys must be non-empty strings", "invalid")
        validated_metrics[key] = _validate_rule_metrics(val, label=f"metrics[{key}]")

    # Derive unused_days from telemetry when metrics don't supply it explicitly.
    derived_unused: dict[str, int] = {}
    if state_root is not None:
        summary = health_summary(root, state_root, registry=reg_file, now_dt=now_dt)
        for bucket in (summary["stock"]["items"], summary["incremental"]["items"]):
            for item in bucket:
                if item["asset_type"] == "rule":
                    derived_unused[item["asset_id"]] = int(item["unused_days"])

    # Measure total active rule occupancy against BUDGET / TOKEN_BUDGET.
    sizes: dict[str, tuple[int, int]] = {}
    total_chars = 0
    total_tokens = 0
    for rec in rule_records:
        m = validated_metrics.get(rec["asset_id"]) or validated_metrics.get(rec["path_or_ref"]) or {}
        chars, tokens = _measure_rule_size(root, rec, m)
        sizes[rec["asset_id"]] = (chars, tokens)
        if rec["status"] == "active":
            total_chars += chars
            total_tokens += tokens

    char_ratio = total_chars / budget_chars
    token_ratio = total_tokens / budget_tokens
    budget_pressure = (char_ratio >= warning_ratio) or (token_ratio >= warning_ratio)
    has_head = bool(_git_head_commit(root)) if apply else False

    evaluations: list[dict] = []
    applied: list[dict] = []
    for rec in rule_records:
        raw_m = validated_metrics.get(rec["asset_id"]) or validated_metrics.get(rec["path_or_ref"]) or {}
        m = dict(raw_m)
        if "unused_days" not in m and rec["asset_id"] in derived_unused:
            m["unused_days"] = derived_unused[rec["asset_id"]]
        chars, tokens = sizes[rec["asset_id"]]
        ev = evaluate_rule_signals(
            rec,
            m,
            budget_pressure=budget_pressure,
            chars=chars,
            estimated_tokens=tokens,
            shadow_min_days=shadow_min_days,
            shadow_max_days=shadow_max_days,
            quiet_days=quiet_days,
            mode="v3",
        )
        evaluations.append(ev)

        if apply:
            target = _REVERSIBLE_RULE_ACTIONS.get(ev["action"])
            if target and target in ALLOWED_TRANSITIONS.get(rec["status"], frozenset()):
                res = transition_asset(
                    root,
                    rec["asset_id"],
                    target,
                    registry=reg_file,
                    confirm=False,
                    reason=f"B1 evaluate-rules ({ev['pipeline']}): {ev['reason']}",
                    refresh_verified=(target == "active" and has_head),
                    now_dt=now_dt,
                )
                applied.append({
                    "asset_id": rec["asset_id"],
                    "previous_status": res["previous_status"],
                    "new_status": target,
                    "action": ev["action"],
                })

    eviction_rank = sorted(
        [
            {
                "asset_id": ev["asset_id"],
                "path_or_ref": ev["path_or_ref"],
                "chars": ev["signals"]["byte_value_density"]["chars"],
                "density": ev["signals"]["byte_value_density"]["density"],
                "action": ev["action"],
            }
            for ev in evaluations
            if ev["status"] == "active"
        ],
        key=lambda row: (row["density"], -row["chars"], row["asset_id"]),
    )

    return {
        "registry": str(reg_file),
        "pipeline": RULE_ATTRIBUTION_PIPELINE,
        "read_only": not apply,
        "rule_count": len(rule_records),
        "budget": {
            "chars": total_chars,
            "limit_chars": budget_chars,
            "char_ratio": round(char_ratio, 4),
            "tokens": total_tokens,
            "limit_tokens": budget_tokens,
            "token_ratio": round(token_ratio, 4),
            "warning_ratio": warning_ratio,
            "pressure": budget_pressure,
        },
        "evaluations": evaluations,
        "eviction_rank": eviction_rank if budget_pressure else [],
        "applied": applied,
    }
