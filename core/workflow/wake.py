"""Wake files: `<state-root>/autopilot/wake/*` tells the autopilot tick that something changed.

Writers (work item writes, run ends, `hitl answer`) drop a file; the tick consumes them. Dropping
is best effort and never raises. Standard library only.
"""

from __future__ import annotations

from contextlib import contextmanager
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

_SAFE = re.compile(r"[^A-Za-z0-9._-]")


def wake_dir(state_root: Path | str) -> Path:
    return Path(state_root) / "autopilot" / "wake"


def run_wake_dir(state_root: Path | str) -> Path:
    return Path(state_root) / "autopilot" / "wake_runs"


def _run_wake_path(state_root: Path | str, run_id: str) -> Path:
    digest = hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:24]
    return run_wake_dir(state_root) / f"{digest}.json"


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@contextmanager
def _run_wake_lock(state_root: Path | str):
    d = run_wake_dir(state_root)
    if d.parent.is_symlink() or d.is_symlink():
        raise OSError(f"refusing symlinked wake directory: {d}")
    d.parent.mkdir(parents=True, exist_ok=True)
    d.mkdir(exist_ok=True)
    os.chmod(d, 0o700)
    lock_file = d / ".lock"
    if lock_file.is_symlink():
        raise OSError(f"refusing symlinked lock file: {lock_file}")
    fd = os.open(str(lock_file), os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def pending_wake_names(state_root: Path | str) -> list[str]:
    """Return non-hidden file names currently present in `<state-root>/autopilot/wake/`."""
    d = wake_dir(state_root)
    try:
        return sorted(
            p.name for p in d.iterdir()
            if not p.name.startswith(".consumed-") and not p.name.startswith(".")
        )
    except OSError:
        return []


def drop(state_root: Path | str | None, name: str) -> bool:
    """Create the wake file `<name>`; returns whether it was written."""
    if state_root is None:
        return False
    try:
        d = wake_dir(state_root)
        if d.parent.is_symlink() or d.is_symlink():
            return False
        d.parent.mkdir(parents=True, exist_ok=True)
        d.mkdir(exist_ok=True)
        os.chmod(d, 0o700)
        fd = os.open(str(d / (_SAFE.sub("_", name)[:80] or "wake")),
                     os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.close(fd)
        return True
    except OSError:
        return False


def consume(state_root: Path | str) -> int:
    """Rename each wake file aside, then remove it; returns how many were consumed."""
    d = wake_dir(state_root)
    n = 0
    try:
        names = sorted(p for p in d.iterdir() if not p.name.startswith(".consumed-"))
    except OSError:
        return 0
    for p in names:
        if p.is_symlink():
            try:
                os.unlink(p)  # never follow it; just remove the link
                n += 1
            except OSError:
                pass
            continue
        if p.is_dir():
            try:
                os.rmdir(p)  # an empty directory goes; a non-empty one is left and not counted
                n += 1
            except OSError:
                pass
            continue
        if not p.is_file():
            continue
        aside = p.with_name(f".consumed-{p.name}")
        try:
            os.rename(p, aside)
            os.unlink(aside)
            n += 1
        except OSError:
            continue
    return n


def _next_seq(state_root: Path | str, min_seq: int = 0) -> int:
    """Increment and persist the monotonic wake sequence number under `_run_wake_lock`."""
    seq_path = run_wake_dir(state_root) / ".seq"
    if seq_path.is_symlink():
        raise OSError(f"refusing symlinked seq file: {seq_path}")
    prev = 0
    if seq_path.is_file():
        try:
            prev = int((seq_path.read_text(encoding="utf-8") or "0").strip())
        except (OSError, ValueError):
            prev = 0
    nxt = max(prev, min_seq) + 1
    tmp = seq_path.with_name(f".seq.{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(str(nxt))
    os.replace(tmp, seq_path)
    return nxt


def drop_run(
    state_root: Path | str | None,
    run_id: str,
    *,
    token: str | None = None,
    source: str | None = None,
    touch_wake: bool = True,
    wake_name: str | None = None,
) -> bool:
    """Drop a keyed per-run wake entry under `<state-root>/autopilot/wake_runs/` and touch wake."""
    if state_root is None or not isinstance(run_id, str) or not run_id.strip():
        return False
    run_id = run_id.strip()
    try:
        with _run_wake_lock(state_root):
            path = _run_wake_path(state_root, run_id)
            if path.is_symlink():
                return False
            existing: dict[str, Any] = {}
            if path.is_file():
                try:
                    loaded = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict) and loaded.get("run_id") == run_id:
                        existing = loaded
                except (OSError, ValueError):
                    existing = {}
            tokens = list(existing.get("tokens") or [])
            if token and token not in tokens:
                tokens.append(token)
            sources = list(existing.get("sources") or [])
            if source and source not in sources:
                sources.append(source)
            wake_names = list(existing.get("wake_names") or [])
            if wake_name and wake_name not in wake_names:
                wake_names.append(wake_name)
            if touch_wake:
                wname = _SAFE.sub("_", f"run-{run_id}")[:80] or "wake"
                if wname not in wake_names:
                    wake_names.append(wname)
            prev_seq = existing.get("seq") if isinstance(existing.get("seq"), int) else 0
            seq = _next_seq(state_root, prev_seq)
            payload = {
                "run_id": run_id,
                "seq": seq,
                "tokens": tokens,
                "sources": sources,
                "wake_names": wake_names,
                "deferred": False,
                "updated_at": _now_iso(),
            }
            tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, ensure_ascii=False))
            os.replace(tmp, path)
        if touch_wake:
            drop(state_root, f"run-{run_id}")
        return True
    except OSError:
        return False


def mark_deferred(state_root: Path | str | None, run_id: str) -> bool:
    """Mark an unconsumed keyed wake entry as deferred so subsequent ticks do not skip full scan."""
    if state_root is None or not isinstance(run_id, str) or not run_id.strip():
        return False
    run_id = run_id.strip()
    try:
        with _run_wake_lock(state_root):
            path = _run_wake_path(state_root, run_id)
            if path.is_symlink() or not path.is_file():
                return False
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("run_id") != run_id:
                return False
            if data.get("deferred"):
                return True
            data["deferred"] = True
            tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(data, ensure_ascii=False))
            os.replace(tmp, path)
            return True
    except (OSError, ValueError):
        return False


def pending_runs(state_root: Path | str | None) -> list[dict[str, Any]]:
    """Return all keyed per-run wake entries, oldest updated_at first."""
    if state_root is None:
        return []
    d = run_wake_dir(state_root)
    if d.is_symlink() or not d.is_dir():
        return []
    entries: list[dict[str, Any]] = []
    try:
        paths = sorted(d.glob("*.json"))
    except OSError:
        return []
    for p in paths:
        if p.is_symlink() or p.name.startswith("."):
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get("run_id"), str) and data["run_id"]:
            entries.append(data)
    entries.sort(key=lambda e: (str(e.get("updated_at") or ""), e["run_id"]))
    return entries


def consume_run(
    state_root: Path | str | None,
    run_id: str,
    *,
    expected_updated_at: str | None = None,
    expected_tokens: list[str] | tuple[str, ...] | None = None,
    expected_seq: int | None = None,
) -> dict[str, Any] | None:
    """Atomically remove and return the keyed per-run wake entry for `run_id`.

    When `expected_seq`, `expected_updated_at`, or `expected_tokens` is provided, compare-and-delete
    ensures a concurrent `drop_run` update arriving after the caller's snapshot is not lost.
    """
    if state_root is None or not isinstance(run_id, str) or not run_id.strip():
        return None
    run_id = run_id.strip()
    try:
        with _run_wake_lock(state_root):
            path = _run_wake_path(state_root, run_id)
            if path.is_symlink():
                try:
                    os.unlink(path)
                except OSError:
                    pass
                return None
            if not path.is_file():
                return None
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = None
            if isinstance(data, dict):
                if expected_seq is not None and data.get("seq") != expected_seq:
                    return None
                if expected_updated_at is not None and data.get("updated_at") != expected_updated_at:
                    return None
                if expected_tokens is not None and list(data.get("tokens") or []) != list(expected_tokens):
                    return None
            elif expected_seq is not None or expected_updated_at is not None or expected_tokens is not None:
                return None
            aside = path.with_name(f".consumed-{path.name}.{os.getpid()}")
            os.rename(path, aside)
            os.unlink(aside)
            return data if isinstance(data, dict) else None
    except OSError:
        return None


def check_no_symlinks_under(base: Path, target: Path) -> None:
    """Raise OSError if any segment along `target` below `base` is a symlink."""
    cur = target
    while cur != base:
        if cur.is_symlink():
            raise OSError(f"refusing symlinked path: {cur}")
        parent = cur.parent
        if parent == cur:
            break
        cur = parent


def inbox_dir(state_root: Path | str, run_id: str) -> Path:
    """Per-run inbox directory under `<state-root>/autopilot/inbox/`."""
    digest = hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:20]
    return Path(state_root) / "autopilot" / "inbox" / digest


def write_inbox_message(
    state_root: Path | str,
    run_id: str,
    text: str,
    *,
    deduplicate: bool = True,
    adopted: set[str] | frozenset[str] = frozenset(),
    timestamp_ns: int | None = None,
) -> tuple[Path, str, bool]:
    """Write a message to `run_id`'s inbox atomically (0600, symlink-safe).

    Returns `(msg_path, sha256_prefix_key, duplicate)`.
    """
    sr = Path(state_root)
    d = inbox_dir(sr, run_id)
    check_no_symlinks_under(sr, d)
    d.mkdir(parents=True, exist_ok=True)
    for anc in (d.parent.parent, d.parent, d):
        try:
            os.chmod(anc, 0o700)
        except OSError:
            pass
    key = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    if deduplicate:
        waiting = [
            p for p in d.glob(f"{key}-*.msg")
            if not p.is_symlink() and p.is_file() and str(p) not in adopted
        ]
        if waiting:
            return waiting[0], key, True
    ts_ns = timestamp_ns if timestamp_ns is not None else time.time_ns()
    msg_path = d / f"{key}-{ts_ns}.msg"
    check_no_symlinks_under(sr, msg_path)
    tmp = msg_path.with_name(f".{msg_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(
        str(tmp),
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, msg_path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return msg_path, key, False


def queued_inbox_messages(state_root: Path | str, run_id: str) -> list[tuple[Path, str]]:
    """Return `(path, text)` for `run_id`'s queued inbox files, chronologically oldest first."""
    sr = Path(state_root)
    d = inbox_dir(sr, run_id)
    check_no_symlinks_under(sr, d)
    if not d.is_dir():
        return []
    candidates: list[tuple[int, str, Path]] = []
    try:
        entries = list(d.glob("*.msg"))
    except OSError:
        return []
    for p in entries:
        try:
            if p.is_symlink() or not p.is_file():
                continue
            candidates.append((p.lstat().st_mtime_ns, p.name, p))
        except OSError:
            continue
    candidates.sort(key=lambda item: (item[0], item[1]))
    out: list[tuple[Path, str]] = []
    for _mtime, _name, p in candidates:
        try:
            out.append((p, p.read_text(encoding="utf-8")))
        except (OSError, UnicodeDecodeError):
            continue
    return out
