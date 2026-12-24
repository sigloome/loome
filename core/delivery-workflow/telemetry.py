"""Host-neutral incremental transcript telemetry (SQLite offset bookmark cache).

Discovers host transcript adapters through the existing `adapters/*/transcripts/transcripts.py`
extension point (adapters implementing `discover_telemetry_files(env)` and
`parse_telemetry_line(rec, state)`). Stores byte offsets, inodes, and parser continuity state in
`<state-root>/telemetry/metrics.db` so repeated polls incur zero hook overhead and skip unchanged
files with a single `stat()`. Standard library only; no tool names.
"""

from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
import datetime as dt
import fcntl
import importlib.util
import json
import math
import os
import sqlite3
import stat
import threading
import time
from pathlib import Path
from typing import Any, Mapping

import quota_runs
import signals

LOOME_ROOT = Path(__file__).resolve().parents[2]
SYSMON_ENV = "LOOME_SYSMON_PLUGIN"
CTX_ALERT_THRESHOLD = 200_000
API_SLOW_ALERT_MS = 60_000
SERIAL_SINGLE_TOOL_STREAK = 5
MAX_FILE_READ_BYTES = 16 * 1024 * 1024
MAX_WINDOW_MIN = 365 * 24 * 60
MAX_ACTIVE_MIN = 30 * 24 * 60

_ADAPTER_CACHE_LOCK = threading.Lock()
_ADAPTER_CACHE: dict[
    str,
    tuple[tuple[tuple[str, int, int], ...], list[tuple[str, Any]], list[str]],
] = {}
_SYSMON_CACHE: dict[str, tuple[tuple[str, int, int], Any]] = {}


class TelemetryError(ValueError):
    """Error raised for invalid telemetry CLI options or state."""

    def __init__(self, message: str, code: str = "invalid") -> None:
        super().__init__(message)
        self.code = code


def default_db_path(state_root: Path) -> Path:
    return Path(state_root) / "telemetry" / "metrics.db"


def _utc_iso(ts_ms: int) -> str:
    return dt.datetime.fromtimestamp(ts_ms / 1000.0, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _percentile(values: list[int], pct: float) -> int:
    if not values:
        return 0
    s = sorted(values)
    idx = int(math.ceil((pct / 100.0) * len(s))) - 1
    idx = max(0, min(len(s) - 1, idx))
    return int(s[idx])


def _cache_hit_rate(input_uncached: int, cache_read: int, cache_write: int) -> float:
    denom = input_uncached + cache_read + cache_write
    if denom <= 0:
        return 0.0
    return round(cache_read / denom, 4)


def consent_status(
    *,
    env: Mapping[str, str] | None = None,
    install_root: Path | None = None,
    user_root: Path | None = None,
) -> tuple[bool, str | None]:
    """Enforce PV-1 (`sessions: true`) and PV-6 (refuse `bot`/`cloud` environments)."""
    eff_env = os.environ if env is None else env
    if user_root is None:
        home_val = eff_env.get("HOME")
        uroot = (Path(home_val).expanduser() / ".loome") if home_val else (Path.home() / ".loome")
    else:
        uroot = Path(user_root)
    iroot = Path(install_root) if install_root is not None else LOOME_ROOT
    person_pipe, env_name = signals.person_pipeline_state(install_root=iroot, user_root=uroot)
    if env_name in signals.NO_SESSION_ENVS:
        return False, f"telemetry disabled in {env_name} environment"
    if person_pipe.get("sessions") is not True:
        return False, "transcript consent disabled (set delivery.pipeline.sessions=true to enable)"
    return True, None


@contextmanager
def _sync_lock(target_db: Path, *, chmod_parent: bool = False):
    existed = target_db.parent.exists()
    target_db.parent.mkdir(parents=True, exist_ok=True)
    if chmod_parent or not existed:
        try:
            os.chmod(target_db.parent, 0o700)
        except OSError:
            pass
    lock_file = target_db.with_name(f"{target_db.name}.lock")
    if lock_file.is_symlink():
        raise TelemetryError(f"telemetry lock path must not be a symlink: {lock_file}", "invalid")
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(lock_file), flags, 0o600)
    except OSError as exc:
        raise TelemetryError(f"cannot open telemetry lock file: {exc}", "invalid") from exc
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _open_db(path: Path, *, chmod_parent: bool = False) -> sqlite3.Connection:
    if path.is_symlink():
        raise TelemetryError(f"telemetry database path must not be a symlink: {path}", "invalid")
    existed = path.parent.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    if chmod_parent or not existed:
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    conn = None
    try:
        conn = sqlite3.connect(str(path), timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS bookmarks (
                path TEXT PRIMARY KEY,
                host TEXT NOT NULL,
                session_id TEXT NOT NULL,
                inode INTEGER NOT NULL,
                byte_offset INTEGER NOT NULL,
                file_size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                state_json TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                host TEXT NOT NULL,
                session_id TEXT NOT NULL,
                source_path TEXT,
                ts_ms INTEGER NOT NULL,
                kind TEXT NOT NULL,
                model TEXT,
                dedup_key TEXT,
                duration_ms INTEGER NOT NULL DEFAULT 0,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                cache_write_tokens INTEGER NOT NULL DEFAULT 0,
                context_tokens INTEGER NOT NULL DEFAULT 0,
                tool_calls INTEGER NOT NULL DEFAULT 0,
                tool_name TEXT,
                UNIQUE(host, session_id, dedup_key)
            );
            CREATE INDEX IF NOT EXISTS idx_events_ts_ms ON events(ts_ms);
            CREATE INDEX IF NOT EXISTS idx_events_session ON events(host, session_id, ts_ms);
            """
        )
        cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(events)").fetchall()}
        if "source_path" not in cols:
            conn.execute("ALTER TABLE events ADD COLUMN source_path TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_events_source_path ON events(host, session_id, source_path)")
    except sqlite3.Error as exc:
        if conn is not None:
            conn.close()
        raise TelemetryError(f"failed to open telemetry db: {exc}", code="invalid") from exc
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return conn


def _open_db_readonly(path: Path) -> sqlite3.Connection:
    if path.is_symlink():
        raise TelemetryError(f"telemetry database path must not be a symlink: {path}", "invalid")
    conn = None
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
    except sqlite3.Error as exc:
        if conn is not None:
            conn.close()
        raise TelemetryError(f"failed to open telemetry db: {exc}", code="invalid") from exc
    return conn


def discover_adapters(adapters_root: Path | None = None) -> tuple[list[tuple[str, Any]], list[str]]:
    """Load and cache `adapters/*/transcripts/transcripts.py` modules exposing telemetry hooks."""
    root = Path(adapters_root) if adapters_root is not None else (LOOME_ROOT / "adapters")
    if not root.is_dir():
        return [], []
    cache_key = str(root.resolve())
    candidates: list[tuple[Path, str, int, int]] = []
    sig_items: list[tuple[str, int, int]] = []
    for mod_path in sorted(root.glob("*/transcripts/transcripts.py")):
        try:
            st = mod_path.stat()
        except OSError:
            continue
        pstr = str(mod_path)
        candidates.append((mod_path, pstr, st.st_mtime_ns, st.st_size))
        sig_items.append((pstr, st.st_mtime_ns, st.st_size))
    sig = tuple(sig_items)
    with _ADAPTER_CACHE_LOCK:
        cached = _ADAPTER_CACHE.get(cache_key)
        if cached is not None and cached[0] == sig:
            return cached[1], list(cached[2])
        mods: list[tuple[str, Any]] = []
        errors: list[str] = []
        for mod_path, _pstr, _mtime_ns, _size in candidates:
            adapter = mod_path.parents[1].name
            mod_name = f"_loome_telemetry_{adapter.replace('-', '_')}"
            spec = importlib.util.spec_from_file_location(mod_name, mod_path)
            if spec is None or spec.loader is None:
                errors.append(f"{adapter}: cannot load transcripts module")
                continue
            mod = importlib.util.module_from_spec(spec)
            try:
                spec.loader.exec_module(mod)
            except Exception as exc:  # noqa: BLE001 - isolate broken adapter
                errors.append(f"{adapter}: {type(exc).__name__}: {exc}")
                continue
            if callable(getattr(mod, "discover_telemetry_files", None)) and callable(
                getattr(mod, "parse_telemetry_line", None)
            ):
                mods.append((adapter, mod))
        _ADAPTER_CACHE[cache_key] = (sig, mods, errors)
        return mods, list(errors)


def discover_sysmon(adapters_root: Path | None = None, *, env: Mapping[str, str] | None = None) -> Any | None:
    """Load and cache the sysmon plugin (`$LOOME_SYSMON_PLUGIN` or the single `adapters/*/sysmon/collector.py`)."""
    eff_env = os.environ if env is None else env
    override = eff_env.get(SYSMON_ENV)
    if override:
        if override.strip().lower() in ("0", "false", "off", "none"):
            return None
        mod_path = Path(override).expanduser()
        if not mod_path.is_file():
            return None
    else:
        root = Path(adapters_root) if adapters_root is not None else (LOOME_ROOT / "adapters")
        if not root.is_dir():
            return None
        found = sorted(root.glob("*/sysmon/collector.py"))
        if len(found) != 1:
            return None
        mod_path = found[0]
    try:
        st = mod_path.stat()
    except OSError:
        return None
    pstr = str(mod_path.resolve())
    sig = (pstr, st.st_mtime_ns, st.st_size)
    with _ADAPTER_CACHE_LOCK:
        cached = _SYSMON_CACHE.get(pstr)
        if cached is not None and cached[0] == sig:
            return cached[1]
        mod_name = f"_loome_sysmon_{abs(hash(pstr))}"
        spec = importlib.util.spec_from_file_location(mod_name, mod_path)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        wrote = os.environ.get("PYTHONDONTWRITEBYTECODE")
        prev_bc = None
        try:
            import sys as _sys
            prev_bc = _sys.dont_write_bytecode
            _sys.dont_write_bytecode = True
            spec.loader.exec_module(mod)
        except Exception:  # noqa: BLE001 - isolate broken sysmon plugin
            return None
        finally:
            if prev_bc is not None:
                import sys as _sys
                _sys.dont_write_bytecode = prev_bc
            _ = wrote
        if not callable(getattr(mod, "snapshot", None)):
            return None
        _SYSMON_CACHE[pstr] = (sig, mod)
        return mod


def _load_sysmon_context(state_root: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Read active runs and last-tick admission state without importing autopilot."""
    active_runs: list[dict[str, Any]] = []
    adm: dict[str, Any] = {}
    last_tick = Path(state_root) / "autopilot" / "last_tick.json"
    if not last_tick.parent.is_symlink() and not last_tick.is_symlink() and last_tick.is_file():
        try:
            data = json.loads(last_tick.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("admission"), dict):
                adm = dict(data["admission"])
        except (OSError, ValueError):
            pass
    runs_db = Path(state_root) / "workflow" / "runs.db"
    if not runs_db.parent.is_symlink() and not runs_db.is_symlink() and runs_db.is_file():
        conn = None
        try:
            conn = _open_db_readonly(runs_db)
            rows = conn.execute(
                "SELECT run_id, work_item_ref, kind, host, pid FROM runs WHERE status = 'running'"
            ).fetchall()
            for r in rows:
                active_runs.append({
                    "run_id": r["run_id"],
                    "work_item_ref": r["work_item_ref"],
                    "kind": r["kind"],
                    "host": r["host"],
                    "pid": r["pid"],
                })
        except (sqlite3.Error, TelemetryError):
            pass
        finally:
            if conn is not None:
                conn.close()
    return active_runs, adm


def _sysmon_summary(
    state_root: Path,
    *,
    refresh: bool,
    now_ms: int,
    env: Mapping[str, str],
    adapters_root: Path | None,
    include_sysmon: bool,
    sysmon_plugin: Any = None,
) -> dict[str, Any] | None:
    if not include_sysmon:
        return None
    mod = sysmon_plugin if sysmon_plugin is not None else discover_sysmon(adapters_root=adapters_root, env=env)
    if mod is None:
        return None
    try:
        active_runs, adm = _load_sysmon_context(state_root)
        return mod.snapshot(
            state_root,
            active_runs=active_runs,
            admission=adm,
            now_s=now_ms / 1000.0,
            refresh=refresh,
        )
    except Exception:  # noqa: BLE001 - sysmon never breaks telemetry metrics
        return None


def _upsert_event(
    conn: sqlite3.Connection,
    host: str,
    session_id: str,
    ev: dict[str, Any],
    *,
    source_path: str | None = None,
) -> None:
    ts_ms = ev.get("ts_ms")
    kind = ev.get("kind")
    if not isinstance(ts_ms, int) or kind not in ("api", "tool", "hook", "human"):
        return
    dedup_key = ev.get("dedup_key")
    if not isinstance(dedup_key, str) or not dedup_key:
        dedup_key = None
    vals = (
        host,
        session_id,
        source_path,
        ts_ms,
        kind,
        str(ev.get("model")) if ev.get("model") else None,
        dedup_key,
        max(0, int(ev.get("duration_ms") or 0)),
        max(0, int(ev.get("input_tokens") or 0)),
        max(0, int(ev.get("output_tokens") or 0)),
        max(0, int(ev.get("cache_read_tokens") or 0)),
        max(0, int(ev.get("cache_write_tokens") or 0)),
        max(0, int(ev.get("context_tokens") or 0)),
        max(0, int(ev.get("tool_calls") or 0)),
        str(ev.get("tool_name")) if ev.get("tool_name") else None,
    )
    if dedup_key is not None:
        conn.execute(
            """
            INSERT INTO events (
                host, session_id, source_path, ts_ms, kind, model, dedup_key,
                duration_ms, input_tokens, output_tokens, cache_read_tokens,
                cache_write_tokens, context_tokens, tool_calls, tool_name
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(host, session_id, dedup_key) DO UPDATE SET
                source_path = COALESCE(excluded.source_path, events.source_path),
                ts_ms = excluded.ts_ms,
                kind = excluded.kind,
                model = COALESCE(excluded.model, events.model),
                duration_ms = MAX(events.duration_ms, excluded.duration_ms),
                input_tokens = MAX(events.input_tokens, excluded.input_tokens),
                output_tokens = MAX(events.output_tokens, excluded.output_tokens),
                cache_read_tokens = MAX(events.cache_read_tokens, excluded.cache_read_tokens),
                cache_write_tokens = MAX(events.cache_write_tokens, excluded.cache_write_tokens),
                context_tokens = MAX(events.context_tokens, excluded.context_tokens),
                tool_calls = MAX(events.tool_calls, excluded.tool_calls),
                tool_name = COALESCE(excluded.tool_name, events.tool_name)
            """,
            vals,
        )
    else:
        conn.execute(
            """
            INSERT INTO events (
                host, session_id, source_path, ts_ms, kind, model, dedup_key,
                duration_ms, input_tokens, output_tokens, cache_read_tokens,
                cache_write_tokens, context_tokens, tool_calls, tool_name
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            vals,
        )


def validate_windows(window_min: int | None = None, active_min: int | None = None) -> None:
    """Validate bounded aggregation and active-session window lengths."""
    if window_min is not None:
        if isinstance(window_min, bool) or not isinstance(window_min, int) or window_min <= 0 or window_min > MAX_WINDOW_MIN:
            raise TelemetryError(f"window_min must be between 1 and {MAX_WINDOW_MIN}", "usage")
    if active_min is not None:
        if isinstance(active_min, bool) or not isinstance(active_min, int) or active_min <= 0 or active_min > MAX_ACTIVE_MIN:
            raise TelemetryError(f"active_min must be between 1 and {MAX_ACTIVE_MIN}", "usage")


def sync(
    state_root: Path,
    *,
    env: Mapping[str, str] | None = None,
    adapters_root: Path | None = None,
    db_path: Path | None = None,
    now_ms: int | None = None,
    window_min: int | None = None,
    install_root: Path | None = None,
    user_root: Path | None = None,
) -> dict[str, Any]:
    """Incrementally ingest new JSONL lines from all discovered transcript adapters."""
    validate_windows(window_min=window_min)
    eff_env = os.environ if env is None else env
    allowed, reason = consent_status(env=eff_env, install_root=install_root, user_root=user_root)
    if not allowed:
        return {
            "files_scanned": 0,
            "files_updated": 0,
            "events_ingested": 0,
            "errors": [],
            "consent_disabled": True,
            "disabled_reason": reason,
        }
    now_val = int(time.time() * 1000) if now_ms is None else int(now_ms)
    since_mtime = (
        (now_val / 1000.0) - max(int(window_min), 60) * 60 - 3600
        if window_min is not None
        else None
    )
    target_db = Path(db_path) if db_path is not None else default_db_path(state_root)
    if target_db.is_symlink():
        raise TelemetryError(f"telemetry database path must not be a symlink: {target_db}", "invalid")
    is_default_db = db_path is None or target_db == default_db_path(state_root)
    mods, errors = discover_adapters(adapters_root)
    files_scanned = 0
    files_updated = 0
    events_ingested = 0

    with _sync_lock(target_db, chmod_parent=is_default_db):
        conn = _open_db(target_db, chmod_parent=is_default_db)
        try:
            bookmarks = {
                str(r["path"]): r
                for r in conn.execute(
                    "SELECT path, inode, byte_offset, file_size, mtime_ns, state_json FROM bookmarks"
                ).fetchall()
            }
            for adapter_name, mod in mods:
                try:
                    discovered = list(mod.discover_telemetry_files(eff_env))
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{adapter_name}: discover failed: {type(exc).__name__}: {exc}")
                    continue
                for host, session_id, fpath in discovered:
                    path = Path(fpath)
                    files_scanned += 1
                    try:
                        pre_st = path.lstat()
                    except OSError:
                        continue
                    if not stat.S_ISREG(pre_st.st_mode):
                        continue
                    path_key = str(path)
                    row = bookmarks.get(path_key)
                    # Fast pre-open skip for unchanged or out-of-horizon files; all mutations decide from fstat(fd).
                    if (
                        row is not None
                        and int(row["inode"]) == pre_st.st_ino
                        and int(row["file_size"]) == pre_st.st_size
                        and int(row["mtime_ns"]) == pre_st.st_mtime_ns
                    ):
                        continue
                    if row is None and since_mtime is not None and pre_st.st_mtime < since_mtime:
                        continue

                    try:
                        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                    except OSError as exc:
                        errors.append(f"{adapter_name}: read {path.name}: {exc}")
                        continue
                    try:
                        with os.fdopen(fd, "rb") as fh:
                            fd_st = os.fstat(fh.fileno())
                            if not stat.S_ISREG(fd_st.st_mode):
                                continue
                            if fd_st.st_size == 0:
                                if row is not None and (int(row["file_size"]) != 0 or int(row["inode"]) != fd_st.st_ino):
                                    with conn:
                                        conn.execute(
                                            "DELETE FROM events WHERE host = ? AND session_id = ? AND source_path = ?",
                                            (host, session_id, path_key),
                                        )
                                        conn.execute(
                                            """
                                            UPDATE bookmarks SET
                                                inode = ?, byte_offset = 0, file_size = 0,
                                                mtime_ns = ?, state_json = '{}', updated_at = ?
                                            WHERE path = ?
                                            """,
                                            (int(fd_st.st_ino), int(fd_st.st_mtime_ns), now_val, path_key),
                                        )
                                    files_updated += 1
                                continue
                            if row is None and since_mtime is not None and fd_st.st_mtime < since_mtime:
                                # Do not bookmark skipped ancient files so a wider future window can still scan them.
                                continue
                            if (
                                row is not None
                                and int(row["inode"]) == fd_st.st_ino
                                and int(row["file_size"]) == fd_st.st_size
                                and int(row["mtime_ns"]) == fd_st.st_mtime_ns
                            ):
                                continue
                            if (
                                row is not None
                                and int(row["inode"]) == fd_st.st_ino
                                and fd_st.st_size >= int(row["byte_offset"])
                                and fd_st.st_size >= int(row["file_size"])
                            ):
                                offset = int(row["byte_offset"])
                                try:
                                    state = json.loads(row["state_json"])
                                    if not isinstance(state, dict):
                                        state = {}
                                except ValueError:
                                    state = {}
                                reset_events = False
                            else:
                                offset = 0
                                state = {}
                                reset_events = row is not None

                            # For brand-new very large historical files, read only the tail starting at a newline boundary.
                            if offset == 0 and fd_st.st_size > MAX_FILE_READ_BYTES:
                                offset = fd_st.st_size - MAX_FILE_READ_BYTES
                                seek_to_newline = True
                                state["tail_seeked"] = True
                            else:
                                seek_to_newline = False

                            fh.seek(offset)
                            if seek_to_newline:
                                fh.readline()
                                offset = fh.tell()
                            raw = fh.read()
                    except OSError as exc:
                        errors.append(f"{adapter_name}: read {path.name}: {exc}")
                        continue

                    if not raw:
                        continue
                    last_nl = raw.rfind(b"\n")
                    if last_nl < 0:
                        # Partial line without trailing newline; wait for next poll.
                        continue
                    chunk = raw[: last_nl + 1]
                    new_offset = offset + len(chunk)
                    # Record exact bytes read (not post-read fstat) so concurrent appends mismatch on next poll.
                    read_end = offset + len(raw)
                    file_events: list[dict[str, Any]] = []
                    line_offset = offset
                    for bline in chunk.splitlines(keepends=True):
                        cur_line_offset = line_offset
                        line_offset += len(bline)
                        if not bline.strip():
                            continue
                        try:
                            rec = json.loads(bline.decode("utf-8", errors="replace"))
                        except ValueError:
                            continue
                        if not isinstance(rec, dict):
                            continue
                        try:
                            parsed = mod.parse_telemetry_line(rec, state)
                        except Exception:  # noqa: BLE001 - skip malformed line without halting sync
                            continue
                        if parsed:
                            for idx, ev in enumerate(parsed):
                                if not isinstance(ev, dict):
                                    continue
                                if not ev.get("dedup_key"):
                                    ev = {**ev, "dedup_key": f"ev:{path_key}:{cur_line_offset}:{idx}"}
                                file_events.append(ev)

                    with conn:
                        if reset_events:
                            conn.execute(
                                "DELETE FROM events WHERE host = ? AND session_id = ? AND source_path = ?",
                                (host, session_id, path_key),
                            )
                        for ev in file_events:
                            _upsert_event(conn, host, session_id, ev, source_path=path_key)
                        conn.execute(
                            """
                            INSERT INTO bookmarks (
                                path, host, session_id, inode, byte_offset,
                                file_size, mtime_ns, state_json, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(path) DO UPDATE SET
                                host = excluded.host,
                                session_id = excluded.session_id,
                                inode = excluded.inode,
                                byte_offset = excluded.byte_offset,
                                file_size = excluded.file_size,
                                mtime_ns = excluded.mtime_ns,
                                state_json = excluded.state_json,
                                updated_at = excluded.updated_at
                            """,
                            (
                                path_key,
                                host,
                                session_id,
                                int(fd_st.st_ino),
                                int(new_offset),
                                int(read_end),
                                int(fd_st.st_mtime_ns),
                                json.dumps(state, ensure_ascii=False),
                                now_val,
                            ),
                        )
                    files_updated += 1
                    events_ingested += len(file_events)
        except sqlite3.Error as exc:
            raise TelemetryError(f"failed to sync telemetry db: {exc}", code="invalid") from exc
        finally:
            conn.close()

    return {
        "files_scanned": files_scanned,
        "files_updated": files_updated,
        "events_ingested": events_ingested,
        "errors": errors,
        "consent_disabled": False,
        "disabled_reason": None,
    }


def _quota_summary(state_root: Path, now_ms: int) -> dict[str, Any]:
    snap = quota_runs.load_snapshot(state_root)
    if not isinstance(snap, dict):
        return {"pools": {}, "refreshed_at": None, "stale": True, "errors": {}}
    pools_out: dict[str, dict[str, Any]] = {}
    for b in snap.get("buckets") or []:
        if not isinstance(b, dict):
            continue
        pid = str(b.get("pool") or "")
        win = str(b.get("window") or "")
        if not pid or not win:
            continue
        entry = pools_out.setdefault(pid, {})
        entry[win] = {
            "remaining_fraction": b.get("remaining_fraction"),
            "reset_at": b.get("reset_at"),
            "source": b.get("source"),
        }
    refreshed_at = snap.get("refreshed_at")
    stale = True
    if isinstance(refreshed_at, str) and refreshed_at:
        try:
            dt_ref = dt.datetime.fromisoformat(refreshed_at.replace("Z", "+00:00"))
            if dt_ref.tzinfo is None:
                dt_ref = dt_ref.replace(tzinfo=dt.timezone.utc)
            stale = (now_ms / 1000.0 - dt_ref.timestamp()) > 30 * 60
        except ValueError:
            stale = True
    return {
        "pools": pools_out,
        "refreshed_at": refreshed_at,
        "stale": stale,
        "errors": snap.get("errors") or {},
    }


def snapshot(
    state_root: Path,
    *,
    window_min: int = 60,
    active_min: int = 15,
    host: str | None = None,
    refresh: bool = True,
    now_ms: int | None = None,
    env: Mapping[str, str] | None = None,
    adapters_root: Path | None = None,
    db_path: Path | None = None,
    install_root: Path | None = None,
    user_root: Path | None = None,
    include_sysmon: bool = True,
    sysmon_plugin: Any = None,
) -> dict[str, Any]:
    """Build the telemetry snapshot with duration breakdown, TPM, model latency, quota, and anomalies."""
    validate_windows(window_min=window_min, active_min=active_min)
    eff_env = os.environ if env is None else env
    now_val = int(time.time() * 1000) if now_ms is None else int(now_ms)
    allowed, reason = consent_status(env=eff_env, install_root=install_root, user_root=user_root)
    if not allowed:
        return {
            "generated_at": _utc_iso(now_val),
            "window_minutes": int(window_min),
            "active_minutes": int(active_min),
            "consent_disabled": True,
            "disabled_reason": reason,
            "sync": {
                "files_scanned": 0,
                "files_updated": 0,
                "events_ingested": 0,
                "errors": [],
                "consent_disabled": True,
                "disabled_reason": reason,
            },
            "durations_ms": {
                "api_ms": 0,
                "tool_ms": 0,
                "hook_ms": 0,
                "human_wait_ms": 0,
                "total_ms": 0,
                "shares": {"api": 0.0, "tool": 0.0, "hook": 0.0, "human_wait": 0.0},
            },
            "tokens": {
                "input": 0,
                "output": 0,
                "cache_read": 0,
                "cache_write": 0,
                "total": 0,
                "cache_hit_rate": 0.0,
            },
            "tpm": {
                "window_1m": 0,
                "window_5m": 0.0,
                "tokens_5m_total": 0,
                "by_host_1m": {},
                "by_host_5m": {},
            },
            "models": [],
            "quota": _quota_summary(state_root, now_val),
            "sysmon": _sysmon_summary(
                state_root,
                refresh=refresh,
                now_ms=now_val,
                env=eff_env,
                adapters_root=adapters_root,
                include_sysmon=include_sysmon,
                sysmon_plugin=sysmon_plugin,
            ),
            "active_sessions": [],
            "anomalies": [],
        }

    target_db = Path(db_path) if db_path is not None else default_db_path(state_root)
    sync_info = (
        sync(
            state_root,
            env=eff_env,
            adapters_root=adapters_root,
            db_path=target_db,
            now_ms=now_val,
            window_min=max(window_min, active_min),
            install_root=install_root,
            user_root=user_root,
        )
        if refresh
        else {
            "files_scanned": 0,
            "files_updated": 0,
            "events_ingested": 0,
            "errors": [],
            "consent_disabled": False,
            "disabled_reason": None,
        }
    )

    win_cutoff = max(0, now_val - int(window_min * 60 * 1000))
    active_cutoff = max(0, now_val - int(active_min * 60 * 1000))
    tpm_1m_cutoff = max(0, now_val - 60_000)
    tpm_5m_cutoff = max(0, now_val - 300_000)

    api_ms = tool_ms = hook_ms = human_wait_ms = 0
    total_in = total_out = total_cr = total_cw = 0
    tpm_1m_total = tpm_5m_total = 0
    tpm_1m_by_host: dict[str, int] = defaultdict(int)
    tpm_5m_by_host: dict[str, int] = defaultdict(int)
    model_buckets: dict[tuple[str, str], dict[str, Any]] = {}
    session_rows: dict[tuple[str, str], list[sqlite3.Row]] = defaultdict(list)

    if target_db.is_symlink():
        raise TelemetryError("refusing symlinked telemetry db", code="invalid")
    if target_db.is_file():
        conn = None
        try:
            conn = _open_db_readonly(target_db)
            params: list[Any] = [min(win_cutoff, active_cutoff, tpm_5m_cutoff)]
            where = "ts_ms >= ? AND ts_ms <= ?"
            params.append(now_val)
            if host:
                where += " AND host = ?"
                params.append(host)
            rows = conn.execute(
                f"""
                SELECT host, session_id, ts_ms, kind, model, duration_ms,
                       input_tokens, output_tokens, cache_read_tokens,
                       cache_write_tokens, context_tokens, tool_calls, tool_name
                FROM events
                WHERE {where}
                ORDER BY ts_ms ASC, id ASC
                """,
                params,
            ).fetchall()
        except sqlite3.Error as exc:
            # Handle initializing database where events table is not yet committed.
            if isinstance(exc, sqlite3.OperationalError) and "no such table" in str(exc).lower():
                rows = []
            else:
                raise TelemetryError(f"failed to read telemetry db: {exc}", code="invalid") from exc
        finally:
            if conn is not None:
                conn.close()
    else:
        rows = []

    for r in rows:
        ts_ms = int(r["ts_ms"])
        h = str(r["host"])
        sid = str(r["session_id"])
        kind = str(r["kind"])
        dur = max(0, int(r["duration_ms"] or 0))
        in_tok = max(0, int(r["input_tokens"] or 0))
        out_tok = max(0, int(r["output_tokens"] or 0))
        cr_tok = max(0, int(r["cache_read_tokens"] or 0))
        cw_tok = max(0, int(r["cache_write_tokens"] or 0))
        turn_tok = in_tok + out_tok + cr_tok + cw_tok

        if ts_ms >= active_cutoff:
            session_rows[(h, sid)].append(r)

        if kind == "api":
            if ts_ms >= tpm_5m_cutoff:
                tpm_5m_total += turn_tok
                tpm_5m_by_host[h] += turn_tok
            if ts_ms >= tpm_1m_cutoff:
                tpm_1m_total += turn_tok
                tpm_1m_by_host[h] += turn_tok

        if ts_ms < win_cutoff:
            continue

        if kind == "api":
            api_ms += dur
            total_in += in_tok
            total_out += out_tok
            total_cr += cr_tok
            total_cw += cw_tok
            model_name = str(r["model"] or "unknown")
            mb = model_buckets.setdefault(
                (h, model_name),
                {
                    "host": h,
                    "model": model_name,
                    "calls": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read_tokens": 0,
                    "cache_write_tokens": 0,
                    "timed_output_tokens": 0,
                    "api_ms": 0,
                    "latencies": [],
                },
            )
            mb["calls"] += 1
            mb["input_tokens"] += in_tok
            mb["output_tokens"] += out_tok
            mb["cache_read_tokens"] += cr_tok
            mb["cache_write_tokens"] += cw_tok
            mb["api_ms"] += dur
            if dur > 0:
                mb["timed_output_tokens"] += out_tok
                mb["latencies"].append(dur)
        elif kind == "tool":
            tool_ms += dur
        elif kind == "hook":
            hook_ms += dur
        elif kind == "human":
            human_wait_ms += dur

    total_ms = api_ms + tool_ms + hook_ms + human_wait_ms
    shares = {
        "api": round(api_ms / total_ms, 4) if total_ms > 0 else 0.0,
        "tool": round(tool_ms / total_ms, 4) if total_ms > 0 else 0.0,
        "hook": round(hook_ms / total_ms, 4) if total_ms > 0 else 0.0,
        "human_wait": round(human_wait_ms / total_ms, 4) if total_ms > 0 else 0.0,
    }

    models_out: list[dict[str, Any]] = []
    for mb in sorted(model_buckets.values(), key=lambda x: (-x["output_tokens"], -x["calls"], x["model"])):
        lats = mb["latencies"]
        ms = mb["api_ms"]
        tok_s = round(mb["timed_output_tokens"] / (ms / 1000.0), 2) if ms > 0 else 0.0
        models_out.append({
            "host": mb["host"],
            "model": mb["model"],
            "calls": mb["calls"],
            "input_tokens": mb["input_tokens"],
            "output_tokens": mb["output_tokens"],
            "cache_read_tokens": mb["cache_read_tokens"],
            "cache_write_tokens": mb["cache_write_tokens"],
            "cache_hit_rate": _cache_hit_rate(mb["input_tokens"], mb["cache_read_tokens"], mb["cache_write_tokens"]),
            "api_ms": ms,
            "tok_s": tok_s,
            "p50_latency_ms": _percentile(lats, 50),
            "p95_latency_ms": _percentile(lats, 95),
        })

    active_sessions: list[dict[str, Any]] = []
    anomalies: list[dict[str, Any]] = []
    for (h, sid), srows in sorted(session_rows.items(), key=lambda kv: -int(kv[1][-1]["ts_ms"])):
        max_ctx = 0
        last_ctx = 0
        max_api = 0
        last_model = None
        last_ts = int(srows[-1]["ts_ms"])
        cur_streak = 0
        max_streak = 0
        api_calls = 0
        for r in srows:
            kind = str(r["kind"])
            if kind == "human":
                cur_streak = 0
                continue
            if kind != "api":
                continue
            api_calls += 1
            ctx = max(0, int(r["context_tokens"] or 0))
            dur = max(0, int(r["duration_ms"] or 0))
            tc = max(0, int(r["tool_calls"] or 0))
            if r["model"]:
                last_model = str(r["model"])
            last_ctx = ctx
            if ctx > max_ctx:
                max_ctx = ctx
            if dur > max_api:
                max_api = dur
            if tc == 1:
                cur_streak += 1
                if cur_streak > max_streak:
                    max_streak = cur_streak
            else:
                cur_streak = 0
        flags: list[str] = []
        if max_ctx > CTX_ALERT_THRESHOLD:
            flags.append("ctx_over_200k")
        if max_api > API_SLOW_ALERT_MS:
            flags.append("api_over_60s")
        if max_streak >= SERIAL_SINGLE_TOOL_STREAK:
            flags.append("serial_single_tool")
        entry = {
            "host": h,
            "session_id": sid,
            "model": last_model,
            "api_calls": api_calls,
            "last_context_tokens": last_ctx,
            "max_context_tokens": max_ctx,
            "max_api_ms": max_api,
            "serial_single_tool_streak": max_streak,
            "last_ts_ms": last_ts,
            "last_at": _utc_iso(last_ts),
            "flags": flags,
        }
        active_sessions.append(entry)
        if flags:
            anomalies.append(entry)

    return {
        "generated_at": _utc_iso(now_val),
        "window_minutes": int(window_min),
        "active_minutes": int(active_min),
        "consent_disabled": False,
        "disabled_reason": None,
        "sync": sync_info,
        "durations_ms": {
            "api_ms": api_ms,
            "tool_ms": tool_ms,
            "hook_ms": hook_ms,
            "human_wait_ms": human_wait_ms,
            "total_ms": total_ms,
            "shares": shares,
        },
        "tokens": {
            "input": total_in,
            "output": total_out,
            "cache_read": total_cr,
            "cache_write": total_cw,
            "total": total_in + total_out + total_cr + total_cw,
            "cache_hit_rate": _cache_hit_rate(total_in, total_cr, total_cw),
        },
        "tpm": {
            "window_1m": tpm_1m_total,
            "window_5m": round(tpm_5m_total / 5.0, 1),
            "tokens_5m_total": tpm_5m_total,
            "by_host_1m": dict(sorted(tpm_1m_by_host.items())),
            "by_host_5m": {k: round(v / 5.0, 1) for k, v in sorted(tpm_5m_by_host.items())},
        },
        "models": models_out,
        "quota": _quota_summary(state_root, now_val),
        "sysmon": _sysmon_summary(
            state_root,
            refresh=refresh,
            now_ms=now_val,
            env=eff_env,
            adapters_root=adapters_root,
            include_sysmon=include_sysmon,
            sysmon_plugin=sysmon_plugin,
        ),
        "active_sessions": active_sessions,
        "anomalies": anomalies,
    }
