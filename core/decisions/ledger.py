"""Private, machine-local capture ledger for user prompts and assistant replies.

Stores raw user inputs and the preceding assistant message in
`<state-root>/capture/ledger.jsonl` (mode 0600, dir 0700). Never exported or
synced. Retains entries for 90 days (RETENTION_DAYS) and prunes expired ones.

Tool-agnostic; Python standard library only.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None

RETENTION_DAYS = 90
DEFAULT_NOTICE_COUNT = 5
DEFAULT_NOTICE_AGE_HOURS = 24.0
PRUNE_INTERVAL_SECONDS = 86_400
CAPTURE_DIRNAME = "capture"
LEDGER_FILENAME = "ledger.jsonl"
CURSOR_FILENAME = "cursor.json"
METRICS_FILENAME = "metrics.json"
PRUNE_STAMP = ".prune-stamp"
LOCK_FILENAME = ".lock"

IN_SCOPE_REPO_KINDS = ("loome", "project", "business")

# Automated or relayed payloads that must not enter the user-decision ledger.
# Protocol-syntax wrappers and exact harness prompt headers only (no free-text wordlists).
NOISE_PREFIXES = (
    "<system-reminder>",
    "<task-notification>",
    "<cross-session-message",
    "<agent-message ",
    "<artifact-content-authored-by-others",
    "<command-name>",
    "<local-command-",
    "<t3_code_instructions>",
    "This session is being continued from a previous conversation",
    "[Request interrupted by user",
    'Implement this ready work item up to "branch ready, not pushed".',
    "Reproduce this reported bug. Do not fix it.",
    "Your previous process stopped unexpectedly.",
    "Automatic continuation (",
    "<USER_REQUEST>\nImplement this ready work item",
    "<USER_REQUEST>\nReproduce this reported bug.",
)
RELAY_PREAMBLE_RE = re.compile(r"^Another \S+ session sent a message:")
AUTOPILOT_WORKTREE_MARKER = "/autopilot/worktrees/"
# Values of the prompt hook's `source` field that name a machine-injected turn (a host may
# omit it while rolling it out; then only the wrapper tags above tell).
MACHINE_SOURCES = frozenset({
    "system",
    "loop_wakeup",
    "schedule_wakeup",
    "poll_event",
    "autopilot",
    "auto_continue",
    "subagent",
})
O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso_now(dt: datetime | None = None) -> str:
    return (dt or now_utc()).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_ts(text: str | None) -> datetime | None:
    if not text or not isinstance(text, str):
        return None
    raw = text.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _reject_symlink(path: Path) -> None:
    if path.is_symlink():
        raise OSError(f"refusing symlink in capture directory: {path}")


def resolve_state_root(install_root: Path) -> Path:
    """Resolve state root identically to install/loome_install/common.resolve_state_root().

    Precedence: LOOME_STATE_ROOT > config/loome.json state_root > <install_root>/local.
    Relative paths resolve against install_root.parent ($HOME or repo root).
    """
    host = install_root.parent
    env = os.environ.get("LOOME_STATE_ROOT")
    if env:
        p = Path(env).expanduser()
        return p.resolve() if p.is_absolute() else (host / p).resolve()
    cfg = install_root / "config" / "loome.json"
    if cfg.is_file():
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
            sr = data.get("state_root") if isinstance(data, dict) else None
            if isinstance(sr, str) and sr:
                p = Path(sr).expanduser()
                return p.resolve() if p.is_absolute() else (host / p).resolve()
        except (OSError, ValueError):
            pass
    return install_root / "local"


def capture_dir(state_root: Path, *, create: bool = False) -> Path:
    d = Path(state_root) / CAPTURE_DIRNAME
    _reject_symlink(d)
    if create:
        d.mkdir(parents=True, exist_ok=True)
        _reject_symlink(d)
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass
    return d


def ledger_path(state_root: Path) -> Path:
    return capture_dir(state_root) / LEDGER_FILENAME


def cursor_path(state_root: Path) -> Path:
    return capture_dir(state_root) / CURSOR_FILENAME


def metrics_path(state_root: Path) -> Path:
    return capture_dir(state_root) / METRICS_FILENAME


@contextlib.contextmanager
def _capture_lock(state_root: Path):
    """Serialize capture ledger/cursor/metrics writes across concurrent hooks and reviews."""
    d = capture_dir(state_root, create=True)
    lock_file = d / LOCK_FILENAME
    _reject_symlink(lock_file)
    fd = os.open(lock_file, os.O_CREAT | os.O_RDWR | O_NOFOLLOW, 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def is_autopilot_worktree(cwd: str | None) -> bool:
    """True when cwd sits inside an ephemeral autopilot worktree directory."""
    if not cwd or not isinstance(cwd, str):
        return False
    return AUTOPILOT_WORKTREE_MARKER in cwd.replace("\\", "/")


def is_machine_source(source: object) -> bool:
    """True when a hook/entry `source` field explicitly names a machine-injected turn."""
    return isinstance(source, str) and source.strip().lower() in MACHINE_SOURCES


def is_noise(text: str | None) -> bool:
    if not isinstance(text, str):
        return True
    s = text.strip()
    if not s:
        return True
    if any(s.startswith(p) for p in NOISE_PREFIXES) or RELAY_PREAMBLE_RE.match(s):
        return True
    if "<cross-session-message" in s[:400] or "<task-notification>" in s[:200]:
        return True
    return False


def is_machine_entry(entry: dict) -> bool:
    """True when a ledger entry came from a machine source, autopilot worktree, or noise payload."""
    if not isinstance(entry, dict):
        return True
    if is_machine_source(entry.get("source")):
        return True
    if is_autopilot_worktree(entry.get("cwd")):
        return True
    if entry.get("event") in ("user_prompt", "ask_user_question") and is_noise(entry.get("text")):
        return True
    return False


def _git_root_fast(cwd: str | None) -> Path | None:
    """Walk upward from cwd to find the enclosing git checkout without spawning git."""
    if not cwd:
        return None
    try:
        cur = Path(cwd).expanduser().resolve()
    except OSError:
        return None
    if cur.is_file():
        cur = cur.parent
    for candidate in (cur, *cur.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def _mapped_business_repos(install_root: Path | None) -> set[Path]:
    """Read mapped business repo roots from local/repos.json (`projects: {proj: [repo, ...]}`)."""
    out: set[Path] = set()
    roots = []
    if install_root is not None:
        roots.append(install_root)
    user_root = Path(os.path.expanduser("~")) / ".loome"
    if user_root not in roots:
        roots.append(user_root)
    for root in roots:
        path = root / "local" / "repos.json"
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        projects = data.get("projects") if isinstance(data, dict) else None
        if not isinstance(projects, dict):
            continue
        for entry in projects.values():
            repos = entry if isinstance(entry, list) else (
                entry.get("repos") if isinstance(entry, dict) else None
            )
            if isinstance(repos, dict):
                candidates = list(repos.values())
            elif isinstance(repos, list):
                candidates = [item.get("path") if isinstance(item, dict) else item for item in repos]
            else:
                candidates = []
            for rpath in candidates:
                if isinstance(rpath, str) and rpath:
                    try:
                        out.add(Path(rpath).expanduser().resolve())
                    except OSError:
                        pass
    return out


def _central_config(top: Path, install_root: Path | None) -> bool:
    """The repo's project config sits in the central place (loome_install.projectcfg)."""
    inst = Path(__file__).resolve().parents[2] / "install"
    try:
        sys.path.insert(0, str(inst))
        from loome_install import projectcfg  # noqa: PLC0415
        for root in dict.fromkeys((install_root, Path(os.path.expanduser("~")) / ".loome")):
            if root is not None and getattr(projectcfg.project_config(top, root, mapped=False),
                                            "central", False):
                return True
    except Exception:  # noqa: BLE001 - never block capture
        pass
    finally:
        if sys.path and sys.path[0] == str(inst):
            sys.path.pop(0)
    return False


def classify_repo(cwd: str | None, install_root: Path | None = None) -> tuple[str | None, str]:
    """Return (repo_name, repo_kind) where repo_kind is loome|project|business|other."""
    top = _git_root_fast(cwd)
    if top is None:
        return None, "other"
    if (top / "install" / "loome.py").is_file() and (top / "core" / "router.md").is_file():
        return top.name, "loome"
    if (top / ".loome" / "config").is_dir() or _central_config(top, install_root):
        return top.name, "project"
    if top in _mapped_business_repos(install_root):
        return top.name, "business"
    return top.name, "other"


def is_bot_environment(install_root: Path | None = None) -> bool:
    """True when the restored environment is 'bot' (bot capture comes later)."""
    roots = [r for r in (install_root, Path(os.path.expanduser("~")) / ".loome") if r is not None]
    for root in roots:
        path = root / "local" / "environment.json"
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("env") == "bot":
            return True
    return False


def retention_days_for(install_root: Path | None = None) -> int:
    env_val = os.environ.get("LOOME_CAPTURE_RETENTION_DAYS")
    if env_val:
        try:
            days = int(env_val)
            if days > 0:
                return days
        except ValueError:
            pass
    if install_root is not None:
        cfg_path = install_root / "config" / "loome.json"
        if cfg_path.is_file():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
                days = (data.get("capture") or {}).get("retention_days")
                if isinstance(days, int) and days > 0:
                    return days
            except (OSError, ValueError, AttributeError):
                pass
    return RETENTION_DAYS


def make_entry_id(session_id: str, turn_id: str, event: str, text: str, ts: str) -> str:
    seed = f"{session_id}\0{turn_id}\0{ts}\0{event}\0{text}"
    return "cap-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]


def _write_private_atomic(path: Path, text: str) -> None:
    _reject_symlink(path.parent)
    _reject_symlink(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def append_entry(state_root: Path, entry: dict, *, retention_days: int = RETENTION_DAYS,
                 now_dt: datetime | None = None) -> dict:
    """Append one entry to ledger.jsonl with 0600 permissions under lock; prune daily."""
    with _capture_lock(state_root):
        d = capture_dir(state_root, create=True)
        path = d / LEDGER_FILENAME
        _reject_symlink(path)
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | O_NOFOLLOW, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        stamp = d / PRUNE_STAMP
        now_ts = (now_dt or now_utc()).timestamp()
        should_prune = False
        try:
            if not stamp.exists() or (now_ts - stamp.stat().st_mtime) >= PRUNE_INTERVAL_SECONDS:
                should_prune = True
        except OSError:
            should_prune = False
        if should_prune:
            try:
                _prune_unlocked(state_root, retention_days=retention_days, now_dt=now_dt)
                _write_private_atomic(stamp, iso_now(now_dt) + "\n")
            except OSError:
                pass
    return entry


def read_entries(state_root: Path, *, max_age_days: int | None = RETENTION_DAYS,
                 now_dt: datetime | None = None, include_noise: bool = False) -> list[dict]:
    """Ledger entries, oldest first. Machine/autopilot/noise `user_prompt` and `ask_user_question`
    entries are left out, so they are neither reviewed nor recorded as the user's words; `include_noise` keeps them."""
    path = ledger_path(state_root)
    if path.is_symlink() or not path.is_file():
        return []
    cutoff = ((now_dt or now_utc()) - timedelta(days=max_age_days)) if max_age_days is not None else None
    out: list[dict] = []
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict) or not item.get("id"):
            continue
        if cutoff is not None:
            dt = parse_ts(item.get("ts"))
            if dt is not None and dt < cutoff:
                continue
        if not include_noise and item.get("event") in ("user_prompt", "ask_user_question") and is_machine_entry(item):
            continue
        out.append(item)
    return out


def load_cursor(state_root: Path) -> dict:
    path = cursor_path(state_root)
    if path.is_symlink() or not path.is_file():
        return {"reviewed_ids": [], "recorded": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"reviewed_ids": [], "recorded": {}}
    if not isinstance(data, dict):
        return {"reviewed_ids": [], "recorded": {}}
    reviewed = [x for x in data.get("reviewed_ids", []) if isinstance(x, str)]
    recorded = data.get("recorded") if isinstance(data.get("recorded"), dict) else {}
    return {"reviewed_ids": reviewed, "recorded": recorded}


def save_cursor(state_root: Path, cursor: dict) -> None:
    capture_dir(state_root, create=True)
    body = json.dumps(cursor, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    _write_private_atomic(cursor_path(state_root), body)


def mark_reviewed(state_root: Path, ids: list[str], *, recorded_ref: str | None = None) -> dict:
    with _capture_lock(state_root):
        cursor = load_cursor(state_root)
        seen = set(cursor["reviewed_ids"])
        added = []
        for ident in ids:
            if ident not in seen:
                cursor["reviewed_ids"].append(ident)
                seen.add(ident)
                added.append(ident)
            if recorded_ref:
                refs = cursor["recorded"].setdefault(ident, [])
                if recorded_ref not in refs:
                    refs.append(recorded_ref)
        save_cursor(state_root, cursor)
    return {"marked": added, "total_reviewed": len(cursor["reviewed_ids"])}


def mark_noise_reviewed(state_root: Path, *, dry_run: bool = False,
                        retention_days: int = RETENTION_DAYS,
                        now_dt: datetime | None = None) -> dict:
    """Batch-mark existing unreviewed machine/autopilot/noise user turns as reviewed (non_decision).

    Leaves the raw ledger intact (append-only); only advances cursor.json.
    """
    entries = read_entries(state_root, max_age_days=retention_days, now_dt=now_dt, include_noise=True)
    cursor = load_cursor(state_root)
    reviewed = set(cursor["reviewed_ids"])
    matched: list[str] = []
    reasons: dict[str, int] = {"machine_source": 0, "autopilot_worktree": 0, "noise_prefix": 0}
    for e in entries:
        if e.get("event") not in ("user_prompt", "ask_user_question"):
            continue
        eid = e.get("id")
        if not eid or eid in reviewed:
            continue
        if is_machine_source(e.get("source")):
            matched.append(eid)
            reasons["machine_source"] += 1
        elif is_autopilot_worktree(e.get("cwd")):
            matched.append(eid)
            reasons["autopilot_worktree"] += 1
        elif is_noise(e.get("text")):
            matched.append(eid)
            reasons["noise_prefix"] += 1
    if dry_run or not matched:
        return {
            "dry_run": dry_run,
            "matched": len(matched),
            "marked_count": 0,
            "reasons": reasons,
            "total_reviewed": len(reviewed),
        }
    res = mark_reviewed(state_root, matched)
    return {
        "dry_run": False,
        "matched": len(matched),
        "marked_count": len(res["marked"]),
        "reasons": reasons,
        "total_reviewed": res["total_reviewed"],
    }


def load_metrics(state_root: Path) -> dict:
    path = metrics_path(state_root)
    base = {"proposed": 0, "accepted": 0, "already_recorded_in_session": 0, "skipped": 0}
    if path.is_symlink() or not path.is_file():
        return base
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return base
    if not isinstance(data, dict):
        return base
    for k in base:
        if isinstance(data.get(k), int):
            base[k] = data[k]
    return base


def update_metrics(state_root: Path, **deltas: int) -> dict:
    with _capture_lock(state_root):
        m = load_metrics(state_root)
        for k, v in deltas.items():
            if k in m and isinstance(v, int):
                m[k] += v
        capture_dir(state_root, create=True)
        _write_private_atomic(metrics_path(state_root), json.dumps(m, indent=2, sort_keys=True) + "\n")
    return m


def _prune_unlocked(state_root: Path, *, retention_days: int = RETENTION_DAYS,
                    now_dt: datetime | None = None) -> dict:
    path = ledger_path(state_root)
    if path.is_symlink() or not path.is_file():
        return {"kept": 0, "dropped": 0, "retention_days": retention_days}
    all_entries = read_entries(state_root, max_age_days=None, include_noise=True)
    cutoff = (now_dt or now_utc()) - timedelta(days=retention_days)
    kept = []
    for e in all_entries:
        dt = parse_ts(e.get("ts"))
        if dt is None or dt >= cutoff:
            kept.append(e)
    dropped = len(all_entries) - len(kept)
    if dropped > 0:
        body = "".join(json.dumps(e, ensure_ascii=False, separators=(",", ":")) + "\n" for e in kept)
        _write_private_atomic(path, body)
        kept_ids = {e["id"] for e in kept}
        cursor = load_cursor(state_root)
        cursor["reviewed_ids"] = [x for x in cursor["reviewed_ids"] if x in kept_ids]
        cursor["recorded"] = {k: v for k, v in cursor["recorded"].items() if k in kept_ids}
        save_cursor(state_root, cursor)
    return {"kept": len(kept), "dropped": dropped, "retention_days": retention_days}


def prune(state_root: Path, *, retention_days: int = RETENTION_DAYS,
          now_dt: datetime | None = None) -> dict:
    """Drop ledger entries older than retention_days under lock."""
    with _capture_lock(state_root):
        return _prune_unlocked(state_root, retention_days=retention_days, now_dt=now_dt)


def pair_turns(entries: list[dict], *, reviewed_ids: set[str] | None = None,
               include_all_scopes: bool = False) -> list[dict]:
    """Pair each unreviewed user turn with the preceding (and following) assistant message."""
    by_session: dict[str, list[dict]] = {}
    for e in entries:
        sid = str(e.get("session_id") or "")
        by_session.setdefault(sid, []).append(e)

    pairs: list[dict] = []
    reviewed = reviewed_ids or set()
    for sid, items in by_session.items():
        for i, e in enumerate(items):
            if e.get("event") not in ("user_prompt", "ask_user_question"):
                continue
            if e["id"] in reviewed:
                continue
            if not include_all_scopes and e.get("repo_kind", "other") not in IN_SCOPE_REPO_KINDS:
                continue
            prev_text, prev_ts = "", ""
            for j in range(i - 1, -1, -1):
                if items[j].get("event") == "assistant_stop" and items[j].get("text"):
                    prev_text = items[j]["text"]
                    prev_ts = items[j].get("ts") or ""
                    break
            next_text = ""
            for j in range(i + 1, len(items)):
                if items[j].get("event") in ("user_prompt", "ask_user_question"):
                    break
                if items[j].get("event") == "assistant_stop" and items[j].get("text"):
                    next_text = items[j]["text"][:600]
                    break
            pair = {
                "ledger_id": e["id"],
                "event": e["event"],
                "ts": e.get("ts") or "",
                "host": e.get("host") or "unknown",
                "session_id": sid,
                "turn_id": e.get("turn_id") or "",
                "cwd": e.get("cwd") or "",
                "repo": e.get("repo"),
                "repo_kind": e.get("repo_kind") or "other",
                "user_text": e.get("text") or "",
                "prev_assistant": prev_text[-2000:] if len(prev_text) > 2000 else prev_text,
                "prev_assistant_ts": prev_ts,
            }
            if next_text:
                pair["next_assistant"] = next_text
            if e.get("questions"):
                pair["questions"] = e["questions"]
            pairs.append(pair)
    pairs.sort(key=lambda p: (p["ts"], p["ledger_id"]))
    return pairs


def pending_summary(state_root: Path, *, min_count: int = DEFAULT_NOTICE_COUNT,
                    max_age_hours: float = DEFAULT_NOTICE_AGE_HOURS,
                    retention_days: int = RETENTION_DAYS,
                    now_dt: datetime | None = None) -> dict:
    """Fast summary of unreviewed in-scope user turns, used by SessionStart and status."""
    now = now_dt or now_utc()
    entries = read_entries(state_root, max_age_days=retention_days, now_dt=now)
    cursor = load_cursor(state_root)
    reviewed = set(cursor["reviewed_ids"])
    pending = [
        e for e in entries
        if e.get("event") in ("user_prompt", "ask_user_question")
        and e["id"] not in reviewed
        and e.get("repo_kind", "other") in IN_SCOPE_REPO_KINDS
    ]
    oldest_dt = None
    oldest_ts = None
    for e in pending:
        dt = parse_ts(e.get("ts"))
        if dt is not None and (oldest_dt is None or dt < oldest_dt):
            oldest_dt = dt
            oldest_ts = e.get("ts")
    age_hours = round((now - oldest_dt).total_seconds() / 3600.0, 2) if oldest_dt else 0.0
    should_notify = bool(pending) and (len(pending) >= min_count or age_hours >= max_age_hours)
    return {
        "pending_count": len(pending),
        "total_user_turns": sum(1 for e in entries if e.get("event") in ("user_prompt", "ask_user_question")),
        "reviewed_count": len(reviewed),
        "oldest_pending_ts": oldest_ts,
        "oldest_age_hours": age_hours,
        "should_notify": should_notify,
    }
