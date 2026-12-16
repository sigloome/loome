"""Remembered environment health: what keeps a run from starting for reasons no retry budget should pay for.

Standard library only. One record per scope (`pool:<name>` for an agent host's pool, `fetch:<repo>` for a
repository whose remote cannot be reached) in `<state-root>/scheduling/env-health/health.json`, written
under its own lock. A record says what failed (`cause`, a structural code), whether waiting can fix it
(`kind`: `transient` or `config`), where the finding came from (`source`: `check`, a host's read-only
preflight, or `run`, a structural rejection of a real run), how often in a row, and until when the scope is
not tried again (`until`: a bounded, doubling back-off). The tick raises the owner item (`item`) and closes
it when the record is cleared. Nothing here reads credentials or keeps account data.
"""

from __future__ import annotations

import datetime
import json
import os
from pathlib import Path

import leases
import scheduling

DEFAULTS = {"enabled": True, "backoff_min": (5.0, 60.0), "owner_after_min": 60.0}


def settings(cfg: dict | None) -> dict:
    """The `preflight` section of the scheduling config with defaults (validated by `scheduling.validate_config`)."""
    got = (cfg or {}).get("preflight") or {}
    lo, hi = got.get("backoff_min") or DEFAULTS["backoff_min"]
    return {"enabled": bool(got.get("enabled", True)), "backoff_min": (float(lo), float(hi)),
            "owner_after_min": float(got.get("owner_after_min", DEFAULTS["owner_after_min"]))}


def _dir(sr: Path) -> Path:
    return Path(sr) / "scheduling" / "env-health"


def _iso(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def entries(sr: Path) -> dict[str, dict]:
    try:
        data = json.loads((_dir(sr) / "health.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _update(sr: Path, change) -> dict:
    d = _dir(sr)
    d.mkdir(parents=True, exist_ok=True)
    with leases.Lock(d):
        data = entries(sr)
        change(data)
        tmp = d / f".health.json.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        os.replace(tmp, d / "health.json")
    return data


def blocked(sr: Path, scope: str, now: datetime.datetime) -> dict | None:
    """The record of `scope` while its back-off runs (not tried again before `until`), else None."""
    rec = entries(sr).get(scope)
    until = scheduling._parse((rec or {}).get("until"))
    return rec if rec and not rec.get("cleared") and until is not None and until > scheduling.as_utc(now) else None


def report(sr: Path, scope: str, kind: str, cause: str, source: str, now: datetime.datetime, cfg: dict | None) -> dict:
    """Record a failure of `scope`; returns the record, with `until` set by the bounded doubling back-off.
    The same cause in a row counts up; another cause, or a failure after the record was cleared, starts over."""
    now = scheduling.as_utc(now)
    lo, hi = settings(cfg)["backoff_min"]
    out: dict = {}

    def change(data: dict) -> None:
        old = data.get(scope) or {}
        same = old.get("cause") == cause and old.get("kind") == kind and not old.get("cleared")
        failures = int(old.get("failures", 0)) + 1 if same else 1
        out.update(kind=kind, cause=cause, source=source, since=old["since"] if same else _iso(now), last=_iso(now),
                   until=_iso(now + datetime.timedelta(minutes=min(hi, lo * 2 ** (failures - 1)))),
                   failures=failures, item=old.get("item"), cleared=False)
        data[scope] = dict(out)

    _update(sr, change)
    return out


def clear(sr: Path, scope: str, source: str | None = None) -> None:
    """The problem is gone. `source` limits it to findings of that source (a passing check does not erase
    what a real run was rejected for). A record with an owner item stays, marked, until the tick closed it."""
    def change(data: dict) -> None:
        rec = data.get(scope)
        if rec is None or (source and rec.get("source") != source):
            return
        if rec.get("item"):
            rec["cleared"] = True
        else:
            del data[scope]

    if scope in entries(sr):
        _update(sr, change)


def set_item(sr: Path, scope: str, item: dict | None) -> None:
    """Remember the owner item (`{"id", "cause"}`) opened for the record; None forgets it (and drops a cleared record)."""
    def change(data: dict) -> None:
        rec = data.get(scope)
        if rec is None:
            return
        rec["item"] = item
        if item is None and rec.get("cleared"):
            del data[scope]

    _update(sr, change)


def lasted_min(rec: dict, now: datetime.datetime) -> float:
    """Minutes since the record's current failure began."""
    since = scheduling._parse(rec.get("since"))
    return 0.0 if since is None else (scheduling.as_utc(now) - since).total_seconds() / 60
