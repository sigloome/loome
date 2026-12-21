"""Remembered environment health: what keeps a run from starting for reasons no retry budget should pay for.

Standard library only. One record per scope (`pool:<name>` for an agent host's pool, `fetch:<repo>` for a
repository whose remote cannot be reached) in `<state-root>/scheduling/env-health/health.json`, written
under its own lock. A record says what failed (`cause`, a structural code), whether waiting can fix it
(`kind`: `transient`, or `config` when a host's own status command says so), where the finding came from (`source`: `check`, a host's read-only
preflight, or `run`, a structural rejection of a real run), how often in a row, and until when the scope is
not tried again (`until`: a bounded, doubling back-off). The tick opens the owner item of a record and closes
it when the record is gone; the open item (its origin names scope and cause) is the only state of it. Nothing here reads credentials or keeps account data.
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


def blocked(sr: Path, scope: str, now: datetime.datetime, model: str | None = None) -> dict | None:
    """The record of `scope` while its back-off runs (not tried again before `until`), else None. A record made
    for another model than `model` says nothing about this one; a pool-wide record (`model=None`) blocks all models."""
    rec = entries(sr).get(scope)
    until = scheduling._parse((rec or {}).get("until"))
    if not rec or until is None or until <= scheduling.as_utc(now):
        return None
    return rec if model is None or rec.get("model") is None or rec.get("model") == model else None


def report(sr: Path, scope: str, kind: str, cause: str, source: str, now: datetime.datetime, cfg: dict | None,
           model: str | None = None) -> dict:
    """Record a failure of `scope`; returns the record, with `until` set by the bounded doubling back-off.
    The same cause in a row counts up, but a failure that arrives while the back-off still runs (another launch
    that started before it) is not counted again; another cause or model starts over."""
    now = scheduling.as_utc(now)
    lo, hi = settings(cfg)["backoff_min"]
    out: dict = {}

    def change(data: dict) -> None:
        old = data.get(scope) or {}
        same = (old.get("cause"), old.get("kind"), old.get("model")) == (cause, kind, model)
        if same and (scheduling._parse(old.get("until")) or now) > now:
            out.update(old)
            return
        failures = int(old.get("failures", 0)) + 1 if same else 1
        out.update(kind=kind, cause=cause, source=source, model=model, since=old["since"] if same else _iso(now),
                   last=_iso(now), failures=failures,
                   until=_iso(now + datetime.timedelta(minutes=min(hi, lo * 2 ** (failures - 1)))))
        data[scope] = dict(out)

    _update(sr, change)
    return out


def clear(sr: Path, scope: str, source: str | None = None) -> None:
    """The problem is gone. `source` limits it to findings of that source (a passing check does not erase
    what a real run was rejected for)."""
    def change(data: dict) -> None:
        rec = data.get(scope)
        if rec is not None and not (source and rec.get("source") != source):
            del data[scope]

    if scope in entries(sr):
        _update(sr, change)


CHECK_TTL_MIN = 3  # a passing check is not asked again for this long


def _checks(sr: Path) -> dict:
    try:
        data = json.loads((_dir(sr) / "checks.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def check_fresh(sr: Path, scope: str, now: datetime.datetime, model: str | None) -> bool:
    """Whether a check of `scope` for `model` passed within `CHECK_TTL_MIN` minutes."""
    got = _checks(sr).get(scope) or {}
    at = scheduling._parse(got.get("ok_at"))
    return (at is not None and got.get("model") == model
            and scheduling.as_utc(now) - at < datetime.timedelta(minutes=CHECK_TTL_MIN))


def check_passed(sr: Path, scope: str, now: datetime.datetime, model: str | None) -> None:
    d = _dir(sr)
    d.mkdir(parents=True, exist_ok=True)
    with leases.Lock(d):
        data = _checks(sr)
        data[scope] = {"ok_at": _iso(scheduling.as_utc(now)), "model": model}
        tmp = d / f".checks.json.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, d / "checks.json")


def lasted_min(rec: dict) -> float:
    """Minutes from the first to the latest failure of the record's current run of failures: one rejection
    followed by an idle hour has lasted no time."""
    since, last = scheduling._parse(rec.get("since")), scheduling._parse(rec.get("last"))
    return 0.0 if since is None or last is None else max(0.0, (last - since).total_seconds() / 60)
