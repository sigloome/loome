"""Adaptive repo-agnostic batched full-suite scheduling and state tracking.

Tracks per-repo pending changes and observed full-suite durations under
`<state-root>/test-suite-state/<safe-repo-id>.json`, computes adaptive timings
(or honors explicit pinned overrides), and decides when a batched full-suite
run is due (`drain`, `max_wait`, or `schedule`).

Python standard library only.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import errno
import fcntl
import json
import math
import os
import re
import statistics
import tempfile
from pathlib import Path
from typing import Any

BATCHED_DEFAULTS: dict[str, Any] = {
    "small_suite_threshold_s": 60.0,
    "quiet_window_s": "auto",
    "max_wait_s": "auto",
    "schedule": "daily",
    "adaptive": True,
    "min_quiet_window_s": 60.0,
    "max_quiet_window_s": 900.0,
    "min_max_wait_s": 1800.0,
    "max_max_wait_s": 21600.0,
    "base_full_timeout_s": 1800.0,
    "jobs": "auto",
    "escalate_on_merge": False,
}

_FALLBACK_QUIET_WINDOW_S = 300.0
_FALLBACK_MAX_WAIT_S = 18000.0
_MAX_SAMPLES = 10
_MAX_PENDING = 50
_SCHEDULE_SECONDS = {
    "hourly": 3600.0,
    "daily": 86400.0,
    "weekly": 604800.0,
}


def safe_repo_id(repo: str) -> str:
    """Sanitize a logical repo name for use as a state filename."""
    return re.sub(r"[^A-Za-z0-9_-]+", "-", repo).strip("-") or "repo"


def state_path(state_root: Path, repo: str) -> Path:
    """Return the per-repo batched state file path under `state_root`."""
    return state_root / "test-suite-state" / f"{safe_repo_id(repo)}.json"


def _reject_symlink(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"refusing symlinked test-suite state path: {path}")


def _ensure_safe_state_dir(state_root: Path) -> Path:
    _reject_symlink(state_root)
    state_dir = state_root / "test-suite-state"
    _reject_symlink(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    _reject_symlink(state_dir)
    return state_dir


@contextlib.contextmanager
def _repo_lock(state_root: Path, repo: str):
    """Acquire an exclusive per-repo flock under `<state-root>/test-suite-state/<safe-repo-id>.lock`."""
    state_dir = _ensure_safe_state_dir(state_root)
    lock_path = state_dir / f"{safe_repo_id(repo)}.lock"
    _reject_symlink(lock_path)
    fd = os.open(
        str(lock_path),
        os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _empty_state(repo: str) -> dict[str, Any]:
    return {
        "repo": repo,
        "last_full_sha": None,
        "last_full_at": None,
        "last_full_outcome": None,
        "last_full_duration_s": None,
        "last_failed_sha": None,
        "last_failed_at": None,
        "effective_duration_s": None,
        "duration_samples": [],
        "pending_since": None,
        "last_change_at": None,
        "pending_commits": [],
        "pending_items": [],
    }


def load_state(state_root: Path, repo: str) -> dict[str, Any]:
    """Load per-repo batched state, rejecting symlinks on the state dir or file."""
    _reject_symlink(state_root)
    state_dir = state_root / "test-suite-state"
    _reject_symlink(state_dir)
    path = state_path(state_root, repo)
    _reject_symlink(path)
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return _empty_state(repo)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"refusing symlinked test-suite state path: {path}") from exc
        raise
    with os.fdopen(fd, "r", encoding="utf-8") as fh:
        raw = json.loads(fh.read())
    if not isinstance(raw, dict):
        raise ValueError(f"invalid test-suite state in {path}: expected JSON object")
    return {**_empty_state(repo), **raw, "repo": repo}


def save_state(state_root: Path, repo: str, state: dict[str, Any]) -> Path:
    """Atomically persist per-repo batched state with 0o600 permissions."""
    state_dir = _ensure_safe_state_dir(state_root)
    path = state_path(state_root, repo)
    _reject_symlink(path)
    payload = json.dumps(state, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{safe_repo_id(repo)}.", suffix=".tmp", dir=str(state_dir))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def _pos_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"batched.{name} must be a positive number")
    f = float(value)
    if not math.isfinite(f) or f <= 0:
        raise ValueError(f"batched.{name} must be a positive finite number")
    return f


def _auto_or_pos_float(value: Any, name: str) -> str | float:
    if isinstance(value, str):
        if value == "auto":
            return "auto"
        raise ValueError(f"batched.{name} string must be 'auto', got {value!r}")
    return _pos_float(value, name)


def _auto_or_pos_int(value: Any, name: str) -> str | int:
    if isinstance(value, str):
        if value == "auto":
            return "auto"
        raise ValueError(f"batched.{name} string must be 'auto', got {value!r}")
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"batched.{name} must be 'auto' or a positive integer")
    return int(value)


def validate_batched_config(raw: Any) -> dict[str, Any]:
    """Validate and normalize a repo's optional `batched` configuration."""
    if raw is None:
        return dict(BATCHED_DEFAULTS)
    if not isinstance(raw, dict):
        raise ValueError("batched config must be an object")
    unknown = sorted(set(raw) - set(BATCHED_DEFAULTS))
    if unknown:
        raise ValueError(f"unknown batched config key(s): {', '.join(unknown)}")
    merged = {**BATCHED_DEFAULTS, **raw}

    for bool_key in ("adaptive", "escalate_on_merge"):
        if not isinstance(merged[bool_key], bool):
            raise ValueError(f"batched.{bool_key} must be a boolean")

    if not isinstance(merged["schedule"], str) or not merged["schedule"].strip():
        raise ValueError("batched.schedule must be a non-empty string")
    merged["schedule"] = merged["schedule"].strip()

    for num_key in (
        "small_suite_threshold_s",
        "min_quiet_window_s",
        "max_quiet_window_s",
        "min_max_wait_s",
        "max_max_wait_s",
        "base_full_timeout_s",
    ):
        merged[num_key] = _pos_float(merged[num_key], num_key)

    if merged["min_quiet_window_s"] > merged["max_quiet_window_s"]:
        raise ValueError("batched.min_quiet_window_s must be <= batched.max_quiet_window_s")
    if merged["min_max_wait_s"] > merged["max_max_wait_s"]:
        raise ValueError("batched.min_max_wait_s must be <= batched.max_max_wait_s")

    merged["quiet_window_s"] = _auto_or_pos_float(merged["quiet_window_s"], "quiet_window_s")
    merged["max_wait_s"] = _auto_or_pos_float(merged["max_wait_s"], "max_wait_s")
    merged["jobs"] = _auto_or_pos_int(merged["jobs"], "jobs")
    return merged


def _clamp(value: float, low: float, high: float) -> float:
    return float(max(low, min(high, value)))


def _valid_samples(state: dict[str, Any]) -> list[float]:
    raw = state.get("duration_samples") or []
    out: list[float] = []
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            continue
        f = float(item)
        if math.isfinite(f) and f > 0:
            out.append(f)
    return out[-_MAX_SAMPLES:]


def effective_timings(batched_cfg: dict[str, Any] | None, state: dict[str, Any] | None) -> dict[str, Any]:
    """Compute effective batched timings from project config and measured durations."""
    cfg = validate_batched_config(batched_cfg)
    st = state or {}
    samples = _valid_samples(st)
    eff_dur: float | None = float(statistics.median(samples)) if samples else None
    adaptive = bool(cfg["adaptive"])
    is_small = bool(adaptive and eff_dur is not None and eff_dur < cfg["small_suite_threshold_s"])

    if cfg["quiet_window_s"] != "auto":
        quiet_s = float(cfg["quiet_window_s"])
        quiet_src = "pinned"
    elif adaptive and eff_dur is not None:
        quiet_s = _clamp(round(eff_dur * 0.5), cfg["min_quiet_window_s"], cfg["max_quiet_window_s"])
        quiet_src = "adaptive"
    else:
        quiet_s = _clamp(_FALLBACK_QUIET_WINDOW_S, cfg["min_quiet_window_s"], cfg["max_quiet_window_s"])
        quiet_src = "default"

    if cfg["max_wait_s"] != "auto":
        max_wait_s = float(cfg["max_wait_s"])
        max_wait_src = "pinned"
    elif adaptive and eff_dur is not None:
        max_wait_s = _clamp(round(eff_dur * 20), cfg["min_max_wait_s"], cfg["max_max_wait_s"])
        max_wait_src = "adaptive"
    else:
        max_wait_s = _clamp(_FALLBACK_MAX_WAIT_S, cfg["min_max_wait_s"], cfg["max_max_wait_s"])
        max_wait_src = "default"

    base_timeout = float(cfg["base_full_timeout_s"])
    if adaptive and eff_dur is not None:
        full_timeout_s = float(max(base_timeout, math.ceil(eff_dur * 2.5)))
    elif adaptive and eff_dur is None and st.get("last_full_outcome") == "error":
        # Escalate cold-start timeout after an error/timeout so a fixed base timeout does not deadlock.
        raw_last = st.get("last_full_duration_s")
        last_dur = (
            float(raw_last)
            if not isinstance(raw_last, bool)
            and isinstance(raw_last, (int, float))
            and math.isfinite(raw_last)
            and float(raw_last) > 0
            else 0.0
        )
        escalated = max(base_timeout * 1.5, last_dur * 1.5)
        full_timeout_s = float(max(base_timeout, min(7200.0, math.ceil(escalated))))
    else:
        full_timeout_s = base_timeout

    return {
        "is_small_suite": is_small,
        "quiet_window_s": quiet_s,
        "max_wait_s": max_wait_s,
        "full_timeout_s": full_timeout_s,
        "effective_duration_s": eff_dur,
        "jobs": cfg["jobs"],
        "adaptive": adaptive,
        "source": {
            "quiet_window_s": quiet_src,
            "max_wait_s": max_wait_src,
        },
    }


def _now_utc(now: dt.datetime | None) -> dt.datetime:
    if now is None:
        return dt.datetime.now(dt.timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=dt.timezone.utc)
    return now.astimezone(dt.timezone.utc)


def _iso(ts: dt.datetime) -> str:
    return ts.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(raw: Any) -> dt.datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _append_unique_capped(items: list[str], value: str, cap: int) -> list[str]:
    cleaned = [x for x in items if isinstance(x, str) and x and x != value]
    cleaned.append(value)
    return cleaned[-cap:]


def record_change(
    state_root: Path,
    repo: str,
    sha: str,
    *,
    work_item_ref: str | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Record a landed/merged change so the batched full-suite scheduler tracks it."""
    with _repo_lock(state_root, repo):
        state = load_state(state_root, repo)
        ts = _iso(_now_utc(now))
        if not state.get("pending_since"):
            state["pending_since"] = ts
        state["last_change_at"] = ts
        if sha:
            state["pending_commits"] = _append_unique_capped(state.get("pending_commits") or [], sha, _MAX_PENDING)
        if work_item_ref:
            state["pending_items"] = _append_unique_capped(state.get("pending_items") or [], work_item_ref, _MAX_PENDING)
        save_state(state_root, repo, state)
        return state


def record_full_result(
    state_root: Path,
    repo: str,
    sha: str | None,
    *,
    duration_s: float | None,
    outcome: str,
    started_at: dt.datetime | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Record a full-suite run outcome and duration sample; prune pending state up through `sha` on pass."""
    with _repo_lock(state_root, repo):
        state = load_state(state_root, repo)
        ts = _iso(_now_utc(now))
        samples = _valid_samples(state)
        if (
            duration_s is not None
            and not isinstance(duration_s, bool)
            and isinstance(duration_s, (int, float))
            and math.isfinite(duration_s)
            and float(duration_s) > 0
        ):
            dur = float(duration_s)
            state["last_full_duration_s"] = dur
            if outcome in ("passed", "failed"):
                samples = (samples + [dur])[-_MAX_SAMPLES:]
        state["duration_samples"] = samples
        state["effective_duration_s"] = float(statistics.median(samples)) if samples else None
        state["last_full_at"] = ts
        state["last_full_outcome"] = outcome
        if outcome == "passed" and sha:
            state["last_full_sha"] = sha
            state["last_failed_sha"] = None
            state["last_failed_at"] = None
            pending_commits = [c for c in (state.get("pending_commits") or []) if isinstance(c, str) and c]
            if sha in pending_commits:
                idx = pending_commits.index(sha)
                remaining_commits = pending_commits[idx + 1:]
            else:
                last_change_dt = _parse_iso(state.get("last_change_at"))
                started_dt = _now_utc(started_at) if started_at is not None else None
                if started_dt is not None and last_change_dt is not None and last_change_dt > started_dt:
                    remaining_commits = pending_commits
                else:
                    remaining_commits = []
            if remaining_commits:
                state["pending_commits"] = remaining_commits
            else:
                state["pending_since"] = None
                state["last_change_at"] = None
                state["pending_commits"] = []
                state["pending_items"] = []
        elif outcome != "passed":
            state["last_failed_sha"] = sha
            state["last_failed_at"] = ts
        save_state(state_root, repo, state)
        return state


def _schedule_interval_s(schedule: str) -> float:
    low = schedule.strip().lower()
    if low in _SCHEDULE_SECONDS:
        return _SCHEDULE_SECONDS[low]
    return 86400.0


def should_run_full_suite(
    rc: dict[str, Any],
    state: dict[str, Any],
    *,
    current_head: str | None,
    active_runs_for_repo: int = 0,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Decide whether a batched full-suite run should start now."""
    batched_cfg = validate_batched_config(rc.get("batched"))
    timings = effective_timings(batched_cfg, state)
    pending_commits = list(state.get("pending_commits") or [])
    pending_items = list(state.get("pending_items") or [])

    if not current_head or current_head == state.get("last_full_sha"):
        return {
            "run": False,
            "reason": "up_to_date",
            "timings": timings,
            "pending_commits": pending_commits,
            "pending_items": pending_items,
        }

    now_dt = _now_utc(now)
    schedule_str = str(rc.get("schedule") or batched_cfg["schedule"] or "daily")
    schedule_s = _schedule_interval_s(schedule_str)

    if state.get("last_failed_sha") == current_head:
        last_failed = _parse_iso(state.get("last_failed_at"))
        if last_failed is not None and (now_dt - last_failed).total_seconds() >= schedule_s:
            return {
                "run": True,
                "reason": "schedule",
                "timings": timings,
                "pending_commits": pending_commits,
                "pending_items": pending_items,
            }
        return {
            "run": False,
            "reason": "failed_cooldown",
            "timings": timings,
            "pending_commits": pending_commits,
            "pending_items": pending_items,
        }

    last_change = _parse_iso(state.get("last_change_at"))
    if active_runs_for_repo == 0 and last_change is not None:
        if (now_dt - last_change).total_seconds() >= timings["quiet_window_s"]:
            return {
                "run": True,
                "reason": "drain",
                "timings": timings,
                "pending_commits": pending_commits,
                "pending_items": pending_items,
            }

    pending_since = _parse_iso(state.get("pending_since"))
    if pending_since is not None:
        if (now_dt - pending_since).total_seconds() >= timings["max_wait_s"]:
            return {
                "run": True,
                "reason": "max_wait",
                "timings": timings,
                "pending_commits": pending_commits,
                "pending_items": pending_items,
            }

    last_full = _parse_iso(state.get("last_full_at"))
    if last_full is not None:
        if (now_dt - last_full).total_seconds() >= schedule_s:
            return {
                "run": True,
                "reason": "schedule",
                "timings": timings,
                "pending_commits": pending_commits,
                "pending_items": pending_items,
            }

    return {
        "run": False,
        "reason": "waiting",
        "timings": timings,
        "pending_commits": pending_commits,
        "pending_items": pending_items,
    }
