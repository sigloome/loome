"""Codex quota reader: latest `rate_limits` from local rollout files (pool `codex`)."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core.runner.quota import QuotaBucket

MAX_FILES = 20
TAIL_BYTES = 512 * 1024
_WINDOW_BY_MINUTES = {300: "5h", 10080: "weekly"}
_DEFAULT_WINDOW = {"primary": "5h", "secondary": "weekly"}


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_ts(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def _num(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _buckets_from(ts: datetime, limits: dict, pool: str) -> list[QuotaBucket]:
    """Usable windows of one `rate_limits` object, read at the event's own timestamp."""
    read_at = _iso(ts)
    buckets: dict[str, QuotaBucket] = {}
    for key in ("primary", "secondary"):
        item = limits.get(key)
        if not isinstance(item, dict):
            continue
        used = _num(item.get("used_percent"))
        if used is None:
            continue
        minutes = _num(item.get("window_minutes"))
        window = _WINDOW_BY_MINUTES.get(int(minutes)) if minutes is not None else None
        window = window or _DEFAULT_WINDOW[key]
        reset = None
        at = _num(item.get("resets_at"))
        secs = _num(item.get("resets_in_seconds"))
        if at is not None:
            reset = _iso(datetime.fromtimestamp(at, timezone.utc))
        elif secs is not None:
            reset = _iso(ts + timedelta(seconds=secs))
        buckets[window] = QuotaBucket(
            pool=pool, window=window, remaining_fraction=min(1.0, max(0.0, 1 - used / 100)),
            reset_at=reset, source="codex-rollout", read_at=read_at,
        )
    return [buckets[w] for w in ("5h", "weekly") if w in buckets]


def _latest_rate_limits(path: Path, pool: str) -> list[QuotaBucket] | None:
    """Buckets of the newest usable `codex` token_count event in the file, else None.

    Events of other limits (`limit_id` other than `codex`) and events with no usable window
    are skipped, so scanning continues to older events and files.
    """
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > TAIL_BYTES:
                fh.seek(size - TAIL_BYTES)
            data = fh.read().decode("utf-8", "replace")
    except OSError:
        return None
    best: tuple[datetime, list[QuotaBucket]] | None = None
    for line in data.splitlines():
        if '"token_count"' not in line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        payload = event.get("payload") if isinstance(event, dict) else None
        if not isinstance(payload, dict) or payload.get("type") != "token_count":
            continue
        limits = payload.get("rate_limits")
        ts = _parse_ts(event.get("timestamp"))
        if not isinstance(limits, dict) or ts is None:
            continue
        if limits.get("limit_id") not in (None, "codex"):
            continue
        buckets = _buckets_from(ts, limits, pool)
        if buckets and (best is None or ts >= best[0]):
            best = (ts, buckets)
    return best[1] if best else None


class CodexQuotaReader:
    host = "codex"
    pools = ("codex",)

    def read(self, env: Mapping[str, str] | None = None,
             pools: Mapping[str, Mapping] | None = None) -> list[QuotaBucket]:
        env = os.environ if env is None else env
        home = env.get("CODEX_HOME") or os.path.join(env.get("HOME") or str(Path.home()), ".codex")
        sessions = Path(home) / "sessions"
        if not sessions.is_dir():
            return []
        files = []
        for p in sessions.rglob("rollout-*.jsonl"):
            try:
                files.append((p.stat().st_mtime, p))
            except OSError:
                continue
        files.sort(key=lambda x: x[0], reverse=True)
        ids = list(pools) if pools else list(self.pools)
        for _, path in files[:MAX_FILES]:
            found = _latest_rate_limits(path, ids[0])
            if found:
                return found + [replace(b, pool=p) for p in ids[1:] for b in found]
        return []


READER = CodexQuotaReader()

# Default pool entry merged by core's scheduling loader; `task_rank` orders pools per task type.
DEFAULT_POOLS = {
    "codex": {"host": "codex", "task_rank": {"implement": 2, "repro": 2, "review": 1, "research": 2, "chore": 1}},
}
